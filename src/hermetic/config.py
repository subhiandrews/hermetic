"""`hermetic.toml`: where each service's spec, design documents and test suite are kept.

The file is committed in the repository that holds the suites, which may be the service's own
or one kept for tests. It records what would otherwise be repeated as options on every command;
an option given on the command line still wins. It holds no credential and no publisher setting:
those stay in the environment.
"""

from __future__ import annotations

import tomllib
from dataclasses import dataclass
from pathlib import Path

from hermetic.service import is_valid_service

CONFIG_NAME = "hermetic.toml"
CONFIG_VERSION = 1
MAX_CONFIG_BYTES = 256 * 1024
_SERVICE_KEYS = {"spec", "docs", "suite"}


class ConfigError(Exception):
    """The configuration file cannot be read, or says something Hermetic does not understand.

    The file is committed, so what it says, and what a parser quotes from it, is not to be
    trusted in a message a terminal will show. Every message is made printable here, once, so no
    place that raises one and no command that prints one has to remember to.
    """

    def __init__(self, message: str) -> None:
        super().__init__(
            "".join(
                c if c.isprintable() else c.encode("unicode_escape").decode("ascii")
                for c in message
            )
        )


@dataclass(frozen=True)
class ServiceConfig:
    """One service's entry; each path is already resolved against the file's folder."""

    spec: Path | None = None
    docs: Path | None = None
    suite: Path | None = None


@dataclass(frozen=True)
class Config:
    services: dict[str, ServiceConfig]

    def only_service(self) -> str | None:
        """The service the file is about, when it names exactly one."""
        return next(iter(self.services)) if len(self.services) == 1 else None


def load_config(path: Path | None = None) -> Config | None:
    """Read `path`, or `hermetic.toml` in the current directory; None when that one is absent.

    Only the current directory is looked in, never a parent, so which file a command reads does
    not depend on a folder above the one it runs in. A file named with `path` must exist.
    """
    named = path is not None
    path = Path(CONFIG_NAME) if path is None else path
    if path.is_symlink():
        raise ConfigError(f"{path} is a symlink")
    try:
        with path.open("rb") as handle:
            raw = handle.read(MAX_CONFIG_BYTES + 1)
    except FileNotFoundError as exc:
        if named:
            raise ConfigError(f"{path} does not exist") from exc
        return None
    except OSError as exc:
        raise ConfigError(f"cannot read {path}: {type(exc).__name__}") from exc
    if len(raw) > MAX_CONFIG_BYTES:
        raise ConfigError(f"{path} is larger than {MAX_CONFIG_BYTES} bytes")
    try:
        data = tomllib.loads(raw.decode("utf-8"))
    except (tomllib.TOMLDecodeError, UnicodeDecodeError, RecursionError) as exc:  # deep nesting
        raise ConfigError(f"{path} is not valid TOML: {exc}") from exc
    return _config(data, path)


def _config(data: dict[str, object], path: Path) -> Config:
    unknown = sorted(set(data) - {"version", "services"})
    if unknown:
        raise ConfigError(f"{path} has an unknown key: {unknown[0]!r}")
    version = data.get("version")
    if type(version) is not int or version != CONFIG_VERSION:  # not `true`, and not `1.0`
        raise ConfigError(f"{path} must say `version = {CONFIG_VERSION}`")
    services = data.get("services", {})
    if not isinstance(services, dict):
        raise ConfigError(f"{path}: `services` must be a table of services")
    found: dict[str, ServiceConfig] = {}
    for name, entry in services.items():
        if not is_valid_service(name):
            raise ConfigError(
                f"{path}: {name!r} is not a service id (lowercase letters, digits and hyphens)"
            )
        if not isinstance(entry, dict):
            raise ConfigError(f"{path}: services.{name} must be a table")
        unknown = sorted(set(entry) - _SERVICE_KEYS)
        if unknown:
            raise ConfigError(f"{path}: services.{name} has an unknown key: {unknown[0]!r}")
        paths: dict[str, Path] = {}
        for key, value in entry.items():
            # A path ends up in other modules' messages ("cannot read spec ..."), so it must be
            # one a terminal can show as it is. That also rules out a NUL.
            if not isinstance(value, str) or not value or not value.isprintable():
                raise ConfigError(f"{path}: services.{name}.{key} must be a path")
            paths[key] = path.parent / value  # an absolute value stays as it is
        found[name] = ServiceConfig(**paths)
    return Config(found)
