"""Built-in coverage sources: readers of the report files coverage tools write.

Nothing here knows a service or how its coverage is produced. The service (or its test harness)
writes a standard report to a path Hermetic can read, and `--coverage lcov=PATH`,
`cobertura=PATH` or `jacoco=PATH` reads it once the tests are over. Reports are untrusted input:
their size is capped before they are parsed, and an XML report that declares an entity, or a
DOCTYPE with an internal subset, is refused before any parser sees it. The bare DOCTYPE with an
external id that JaCoCo, Cobertura, coverage.py and c8 write is read: the parser never fetches the
external DTD it names.
"""

from __future__ import annotations

import errno
import os
import re
import stat
import xml.etree.ElementTree as ET
from pathlib import Path

from hermetic.contract.coverage import CodeCoverage, FileCoverage
from hermetic.coverage.sources import CoverageSourceError, CoverageSourceFactory

MAX_REPORT_BYTES = 32 * 1024 * 1024  # a report larger than this is refused unread
_ENTITY = re.compile(r"<!\s*ENTITY", re.IGNORECASE)
_DOCTYPE = re.compile(r"<!\s*DOCTYPE", re.IGNORECASE)
_LITERAL = r"""(?:"[^"]*"|'[^']*')"""
# A DOCTYPE that names its DTD and declares nothing itself (no `[ ... ]` internal subset).
_BARE_DOCTYPE = re.compile(
    rf"<!DOCTYPE\s+[\w:.-]+(?:\s+(?:SYSTEM\s+{_LITERAL}|PUBLIC\s+{_LITERAL}\s+{_LITERAL}))?\s*>"
)
_CONDITION = re.compile(r"\((\d+)/(\d+)\)\s*$")


def _count(text: str | None, what: str) -> int:
    """A non-negative whole number a report wrote, or CoverageSourceError."""
    try:
        value = int(text) if text is not None else -1
    except ValueError:
        value = -1
    if value < 0:
        raise CoverageSourceError(f"the report has an invalid {what}")
    return value


class ReportFile:
    """A coverage report in a file. Subclasses say how to read one.

    The report is written by the service, usually as it stops or on request, so it is read in
    `collect`, not when the source is made. `begin` notes the file as it is, so a report left by
    an earlier run is not mistaken for this run's.
    """

    kind = ""
    tool = ""

    def __init__(self, where: str) -> None:
        self._where = where
        self._path = Path(where)
        self._before: tuple[int, int] | None = None

    def _stat(self) -> os.stat_result | None:
        try:
            return self._path.stat()
        except OSError:
            return None

    @staticmethod
    def _stamp(info: os.stat_result | None) -> tuple[int, int] | None:
        return None if info is None else (info.st_mtime_ns, info.st_size)

    def begin(self) -> None:
        self._before = self._stamp(self._stat())

    def collect(self) -> CodeCoverage:
        data = self._read()
        try:
            return self.parse(data)
        except CoverageSourceError:
            raise
        except ValueError as exc:  # counts that cannot be (more covered than total)
            raise CoverageSourceError(f"the {self.tool} report is inconsistent: {exc}") from None

    def _read(self) -> bytes:
        """The report's bytes, from one descriptor that is checked and read.

        Opened once, without blocking (a FIFO would otherwise hang the open) and refusing a link
        as the last component of the path (`O_NOFOLLOW`; a symlinked parent directory is still
        followed), and every check is made on that descriptor, so a file swapped in at the path
        after the open cannot be what is read.
        """
        flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
        try:
            fd = os.open(self._path, flags)
        except FileNotFoundError:
            raise CoverageSourceError(
                f"no {self.tool} report at {self._where}: the service must write it before the "
                "run ends (see docs/writing-coverage-sources.md)"
            ) from None
        except OSError as exc:
            if exc.errno == errno.ELOOP:
                raise CoverageSourceError(f"{self._where} is a symbolic link, not read") from None
            raise CoverageSourceError(f"cannot read {self._where}: {exc.strerror}") from None
        try:
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode):
                raise CoverageSourceError(f"{self._where} is not a regular file")
            if self._stamp(info) == self._before:
                raise CoverageSourceError(
                    f"the report at {self._where} was not written during the run: it is the one "
                    "that was there before it began"
                )
            chunks: list[bytes] = []
            size = 0
            while size <= MAX_REPORT_BYTES:
                chunk = os.read(fd, min(1 << 20, MAX_REPORT_BYTES + 1 - size))
                if not chunk:
                    break
                chunks.append(chunk)
                size += len(chunk)
            data = b"".join(chunks)
        except OSError as exc:
            raise CoverageSourceError(f"cannot read {self._where}: {exc.strerror}") from None
        finally:
            os.close(fd)
        if len(data) > MAX_REPORT_BYTES:
            raise CoverageSourceError(
                f"the report at {self._where} is larger than {MAX_REPORT_BYTES >> 20} MiB"
            )
        return data

    def parse(self, data: bytes) -> CodeCoverage:
        raise NotImplementedError

    def _result(
        self,
        lines: tuple[int, int],
        branches: tuple[int, int] | None,
        files: list[FileCoverage],
    ) -> CodeCoverage:
        return CodeCoverage(
            source=f"{self.kind}:{self._where}",
            tool=self.tool,
            lines_covered=lines[0],
            lines_total=lines[1],
            branches_covered=branches[0] if branches else None,
            branches_total=branches[1] if branches else None,
            files=files,
        )


class LcovReport(ReportFile):
    """`lcov=PATH`: an lcov tracefile (genhtml's input; also written by c8, nyc, Istanbul,
    gcov through lcov, Go and Rust converters)."""

    kind = "lcov"
    tool = "lcov"

    def parse(self, data: bytes) -> CodeCoverage:
        files: dict[str, dict[int, int]] = {}
        branches: dict[str, dict[tuple[str, str, str], bool]] = {}
        current: str | None = None
        seen_branch = False
        for number, raw in enumerate(data.decode("utf-8", errors="replace").splitlines(), 1):
            key, _, value = raw.strip().partition(":")
            try:
                if key == "SF":
                    current = value
                    files.setdefault(current, {})
                    branches.setdefault(current, {})
                elif key == "DA" and current is not None:
                    line, hits = value.split(",")[:2]
                    seen = files[current]
                    seen[int(line)] = max(seen.get(int(line), 0), int(hits))
                elif key == "BRDA" and current is not None:
                    line, block, branch, taken = value.split(",")[:4]
                    seen_branch = True
                    mark = (line, block, branch)
                    hit = taken != "-" and int(taken) > 0  # "-": the block never ran
                    branches[current][mark] = branches[current].get(mark, False) or hit
                elif key == "end_of_record":
                    current = None
            except (ValueError, KeyError):
                raise CoverageSourceError(
                    f"line {number} of the lcov report is not valid"
                ) from None
        if not files:
            raise CoverageSourceError("the lcov report names no source file (is it an lcov file?)")
        rows = [
            FileCoverage(
                path=path,
                lines_covered=sum(1 for hits in seen.values() if hits > 0),
                lines_total=len(seen),
            )
            for path, seen in files.items()
        ]
        total_branches = (
            (
                sum(sum(b.values()) for b in branches.values()),
                sum(len(b) for b in branches.values()),
            )
            if seen_branch
            else None
        )
        return self._result(
            (sum(r.lines_covered for r in rows), sum(r.lines_total for r in rows)),
            total_branches,
            rows,
        )


def _xml(data: bytes, tool: str) -> ET.Element:
    """The root of an XML report, which may not declare an entity or a DOCTYPE with an internal
    subset.

    Those are what make an XML bomb or an external read possible, and no coverage tool writes
    them, so a report that has one is refused before it is parsed. A DOCTYPE that only names its
    DTD (JaCoCo and Cobertura reports start with one) is read: expat does not fetch an external
    DTD, so nothing it names is opened. The text is read as UTF-8 whatever the declaration says,
    so no other encoding can hide a declaration from the check.
    """
    try:
        text = data.decode("utf-8-sig")
    except UnicodeDecodeError:
        raise CoverageSourceError(f"the {tool} report is not UTF-8 text") from None
    if _ENTITY.search(text) or any(
        not _BARE_DOCTYPE.match(text, found.start()) for found in _DOCTYPE.finditer(text)
    ):
        raise CoverageSourceError(
            f"the {tool} report declares an entity or a DOCTYPE with an internal subset: refused"
        )
    parser = ET.XMLParser(encoding="utf-8")
    try:
        parser.feed(text.encode("utf-8"))
        return parser.close()
    except ET.ParseError:
        raise CoverageSourceError(f"the {tool} report is not valid XML") from None


class CoberturaReport(ReportFile):
    """`cobertura=PATH`: a Cobertura XML report (coverage.py's `coverage xml`, c8 and Istanbul's
    cobertura reporter, Cobertura itself)."""

    kind = "cobertura"
    tool = "Cobertura"

    def parse(self, data: bytes) -> CodeCoverage:
        root = _xml(data, self.tool)
        if root.tag != "coverage":
            raise CoverageSourceError("the cobertura report does not start with <coverage>")
        files: dict[str, dict[int, int]] = {}
        branch_covered = branch_total = 0
        branch_lines = False
        for cls in root.iter("class"):
            seen = files.setdefault(cls.get("filename") or "(unnamed)", {})
            # Only the class's own <lines>: a method's lines repeat them.
            for lines in cls.findall("lines"):
                for line in lines.findall("line"):
                    number, hits = (
                        _count(line.get("number"), "line number"),
                        _count(line.get("hits"), "hit count"),
                    )
                    seen[number] = max(seen.get(number, 0), hits)
                    if line.get("branch") == "true":
                        found = _CONDITION.search(line.get("condition-coverage") or "")
                        if found:
                            branch_lines = True
                            branch_covered += int(found.group(1))
                            branch_total += int(found.group(2))
        if not files:
            raise CoverageSourceError("the cobertura report lists no class")
        rows = [
            FileCoverage(
                path=path,
                lines_covered=sum(1 for hits in seen.values() if hits > 0),
                lines_total=len(seen),
            )
            for path, seen in files.items()
        ]
        branches: tuple[int, int] | None = (branch_covered, branch_total) if branch_lines else None
        if branches is None and root.get("branches-valid") not in (None, "0"):
            branches = (
                _count(root.get("branches-covered"), "branches-covered"),
                _count(root.get("branches-valid"), "branches-valid"),
            )
        return self._result(
            (sum(r.lines_covered for r in rows), sum(r.lines_total for r in rows)), branches, rows
        )


class JacocoReport(ReportFile):
    """`jacoco=PATH`: a JaCoCo XML report (`jacoco:report`, the Gradle `jacocoTestReport`)."""

    kind = "jacoco"
    tool = "JaCoCo"

    @staticmethod
    def _counter(parent: ET.Element, kind: str) -> tuple[int, int] | None:
        for counter in parent.findall("counter"):
            if counter.get("type") == kind:
                missed = _count(counter.get("missed"), "missed count")
                covered = _count(counter.get("covered"), "covered count")
                return covered, covered + missed
        return None

    def parse(self, data: bytes) -> CodeCoverage:
        root = _xml(data, self.tool)
        if root.tag != "report":
            raise CoverageSourceError("the jacoco report does not start with <report>")
        rows: list[FileCoverage] = []
        for package in root.iter("package"):  # a <group> (nested or not) wraps packages
            for source in package.findall("sourcefile"):
                counted = self._counter(source, "LINE")
                if counted is not None:
                    name = f"{package.get('name') or ''}/{source.get('name') or ''}".lstrip("/")
                    rows.append(
                        FileCoverage(path=name, lines_covered=counted[0], lines_total=counted[1])
                    )
        lines = self._counter(root, "LINE")
        if lines is None:  # a report without its own totals: add the files up
            if not rows:
                raise CoverageSourceError("the jacoco report has no line counter")
            lines = (sum(r.lines_covered for r in rows), sum(r.lines_total for r in rows))
        return self._result(lines, self._counter(root, "BRANCH"), rows)


BUILTIN_COVERAGE_SOURCES: dict[str, CoverageSourceFactory] = {
    "lcov": LcovReport,
    "cobertura": CoberturaReport,
    "jacoco": JacocoReport,
}
