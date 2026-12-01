"""Pack a suite into a zip: its test modules and its committed files, under `<service>/`."""

from __future__ import annotations

import os
import stat
import tempfile
import zipfile
from pathlib import Path

from hermetic.diffing.manifest import MAX_MANIFEST_BYTES
from hermetic.discover.store import DEPENDENCIES_NAME, MAX_FILE_BYTES
from hermetic.generate.access import ACCESS_NAME, MAX_ACCESS_BYTES
from hermetic.generate.suite import MANIFEST_NAME
from hermetic.generate.validate import MAX_SOURCE_BYTES

# The earliest time a zip can record and a fixed mode, so the same suite always packs to the
# same bytes: the archive does not depend on when the files were written or on the user's umask.
ZIP_EPOCH = (1980, 1, 1, 0, 0, 0)
_FILE_MODE = 0o100644  # a regular file, rw-r--r--
_UNIX = 3  # the "created on" system of every entry, whichever machine packs it

# The files kept beside the tests that are meant to be committed, each with the most its own
# reader accepts. The access file and the dependencies are written or corrected by people, so a
# suite delivered without them would lose that work.
_COMMITTED = (
    (MANIFEST_NAME, MAX_MANIFEST_BYTES),
    (ACCESS_NAME, MAX_ACCESS_BYTES),
    (DEPENDENCIES_NAME, MAX_FILE_BYTES),
)


class ExportError(Exception):
    """The suite could not be packed."""


def suite_files(suite_dir: Path) -> list[tuple[str, int]]:
    """The files that make up the suite, as (path inside the suite, size limit), sorted.

    That is every `test_*.py` module in the suite directory, its manifest, and the access file
    and the dependencies when it has them. A symlink is not followed, since it could name a file
    outside the suite, and anything else in the directory (a cache, a helper, a note) is not part
    of the suite.
    """
    found: list[tuple[str, int]] = []
    if suite_dir.is_dir():
        found.extend(
            (path.name, MAX_SOURCE_BYTES)
            for path in suite_dir.glob("test_*.py")
            if path.is_file() and not path.is_symlink()
        )
        for name, limit in _COMMITTED:
            kept = suite_dir / name
            if kept.is_file() and not kept.is_symlink() and not kept.parent.is_symlink():
                found.append((name.as_posix(), limit))
    return sorted(found)


def require_tests(suite_dir: Path) -> list[tuple[str, int]]:
    """The suite's files (see `suite_files`), or ExportError when it holds no generated test."""
    files = suite_files(suite_dir)
    if not any(name.startswith("test_") for name, _ in files):
        raise ExportError(f"no generated tests in {suite_dir}; run `hermetic generate` first")
    return files


def _open_beneath(suite_dir: Path, name: str) -> int:
    """Open `name` inside `suite_dir` for reading, following no symlink below `suite_dir`.

    Each directory on the way is opened relative to the one before it, so a folder swapped for
    a link after `suite_files` listed it is refused as surely as the file itself. Non-blocking,
    so a FIFO swapped in does not hang the open before the caller can look at what it got.
    """
    nofollow = getattr(os, "O_NOFOLLOW", 0)
    *folders, leaf = Path(name).parts
    current = os.open(suite_dir, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
    try:
        for folder in folders:
            below = os.open(
                folder, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | nofollow, dir_fd=current
            )
            os.close(current)
            current = below
        return os.open(leaf, os.O_RDONLY | nofollow | getattr(os, "O_NONBLOCK", 0), dir_fd=current)
    finally:
        os.close(current)


def _read_limited(suite_dir: Path, name: str, limit: int) -> bytes:
    """Read a regular file of at most `limit` bytes from the suite, following no symlink.

    The checks run on the open handle, so a file or folder swapped for a link, or a file
    swapped for something else, after `suite_files` listed it is refused, and at most
    `limit + 1` bytes are ever read.
    """
    fd = _open_beneath(suite_dir, name)
    if not stat.S_ISREG(os.fstat(fd).st_mode):
        os.close(fd)
        raise ExportError(f"{name} is not a regular file")
    with os.fdopen(fd, "rb") as handle:
        data = handle.read(limit + 1)
    if len(data) > limit:
        raise ExportError(f"{name} is larger than {limit} bytes; it is not a suite file")
    return data


def read_suite(suite_dir: Path) -> list[tuple[str, bytes]]:
    """The suite's files as (path inside the suite, content), sorted, each read within its limit.

    Raises ExportError when the suite holds no generated test or a file is not what was
    generated (see `_read_limited`).
    """
    return [
        (name, _read_limited(suite_dir, name, limit)) for name, limit in require_tests(suite_dir)
    ]


def write_suite_zip(service: str, suite_dir: Path, destination: Path) -> list[str]:
    """Write the suite to `destination` and return the names packed, in archive order.

    The entries are `<service>/<file>`, so unpacking cannot scatter files into the current
    directory. The archive is written beside its destination and moved into place, so a failure
    leaves no half-written file and an existing archive is replaced whole.
    """
    contents = read_suite(suite_dir)

    fd, tmp = tempfile.mkstemp(dir=destination.parent, prefix=".export-", suffix=".tmp")
    try:
        with os.fdopen(fd, "wb") as handle, zipfile.ZipFile(handle, "w") as archive:
            for name, data in contents:
                entry = zipfile.ZipInfo(f"{service}/{name}", date_time=ZIP_EPOCH)
                entry.compress_type = zipfile.ZIP_DEFLATED
                entry.create_system = _UNIX
                entry.external_attr = _FILE_MODE << 16
                archive.writestr(entry, data, compresslevel=9)
        os.chmod(tmp, 0o644)  # mkstemp makes it 0600; the archive is meant to be shared
        os.replace(tmp, destination)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise
    return [f"{service}/{name}" for name, _ in contents]
