"""Shared user config storage and typed Host Settings, without host mutation."""
from __future__ import annotations

import os
import re
import tomllib
import warnings as python_warnings
from collections.abc import Callable, MutableMapping
from contextlib import contextmanager
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Iterator, Literal

UpdateMode = Literal["auto", "check", "off"]
_PROVIDER = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")


def config_path() -> Path:
    base = os.environ.get("XDG_CONFIG_HOME", "").strip()
    home = Path(base).expanduser() if base else Path.home() / ".config"
    return home / "agents-live" / "config.toml"


def read() -> dict:
    path = config_path()
    try:
        with path.open("rb") as stream:
            return tomllib.load(stream)
    except FileNotFoundError:
        return {}
    except (OSError, ValueError) as exc:
        raise ValueError(f"user config unreadable: {path}: {exc}") from exc


@contextmanager
def locked(operation: str) -> Iterator[None]:
    try:
        from ..runtime.hosts import system
    except ImportError:
        from runtime.hosts import system
    with system.exclusive_lock(
        config_path().parent / ".config.lock", blocking=True, kind="registry",
        operation=operation,
    ):
        yield


def write_sections(sections: dict) -> None:
    """Replace named sections under the shared lock, retaining all other TOML."""
    import tomlkit

    try:
        from .. import paths
    except ImportError:
        import paths
    path = config_path()
    try:
        document = tomlkit.parse(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        document = tomlkit.document()
    for key, value in sections.items():
        if value is None:
            document.pop(key, None)
        elif isinstance(value, dict) and isinstance(document.get(key), MutableMapping):
            _replace_table(document[key], value)
        else:
            document[key] = value
    paths.atomic_write_text(path, tomlkit.dumps(document), mode=0o600)


def _replace_table(table: MutableMapping, values: dict) -> None:
    for key in list(table):
        if key not in values:
            del table[key]
    for key, value in values.items():
        if isinstance(value, dict) and isinstance(table.get(key), MutableMapping):
            _replace_table(table[key], value)
        else:
            table[key] = value


@dataclass(frozen=True)
class UpdateSettings:
    agents_live: UpdateMode = "auto"
    provider_default: UpdateMode = "check"
    providers: dict[str, UpdateMode] = field(default_factory=dict)

    def provider_mode(self, name: str) -> UpdateMode:
        return self.providers.get(name, self.provider_default)


@dataclass(frozen=True)
class WslSettings:
    keep_alive: bool = False


@dataclass(frozen=True)
class DashboardSettings:
    auto_start: bool = False
    port: int = 8231
    auto_open_browser: bool = False


@dataclass(frozen=True)
class HostSettings:
    updates: UpdateSettings = field(default_factory=UpdateSettings)
    wsl: WslSettings = field(default_factory=WslSettings)
    dashboard: DashboardSettings = field(default_factory=DashboardSettings)

    def to_dict(self) -> dict:
        return asdict(self)


def _warn(message: str, warnings: list[str] | None, *, edit_only: bool = False) -> None:
    recovery = ("edit config.toml directly" if edit_only else
                "use `agents-live config reset <key>` to remove the bad setting "
                "or edit config.toml directly")
    message = (
        f"Host Settings in {config_path()}: {message}; {recovery}")
    if warnings is None:
        python_warnings.warn(message, stacklevel=3)
    else:
        warnings.append(message)


def _table(
    data: dict, key: str, allowed: set[str], warnings: list[str] | None,
) -> dict:
    value = data.get(key, {})
    if not isinstance(value, dict):
        recovery = "; component updates disabled (off)" if key == "updates" else ""
        _warn(f"{key} must be a TOML table{recovery}", warnings, edit_only=True)
        return {}
    unknown = value.keys() - allowed
    for name in sorted(unknown):
        _warn(
            f"unknown Host Setting {key}.{name}; "
            f"allowed keys: {', '.join(sorted(allowed))}", warnings)
    return value


def _mode(value: object, key: str) -> UpdateMode:
    if value == "auto":
        return "auto"
    if value == "check":
        return "check"
    if value == "off":
        return "off"
    raise ValueError(f"{key} must be auto, check, or off")


def _boolean(value: object, key: str) -> bool:
    if not isinstance(value, bool):
        raise ValueError(f"{key} must be true or false (a TOML boolean)")
    return value


def _port(value: object) -> int:
    if type(value) is not int or not 1 <= value <= 65535:
        raise ValueError("dashboard.port must be an integer from 1 to 65535")
    return value


def _provider_name(name: str) -> None:
    if not _PROVIDER.fullmatch(name):
        raise ValueError(
            "provider CLI name must start with a letter or number and contain "
            "only letters, numbers, '.', '_', or '-'")


def _settings(data: dict, warnings: list[str] | None = None) -> HostSettings:
    def checked[T](
        validate: Callable[..., T], value: object, default: T, *args: str,
    ) -> T:
        try:
            return validate(value, *args)
        except ValueError as exc:
            detail = f"{exc}; update policy disabled (off)" if validate is _mode else str(exc)
            _warn(detail, warnings)
            return default

    malformed_updates = "updates" in data and not isinstance(data["updates"], dict)
    updates = _table(
        data, "updates", {"agents_live", "provider_default", "providers"}, warnings)
    overrides = updates.get("providers", {})
    malformed_providers = not isinstance(overrides, dict)
    if malformed_providers:
        _warn("updates.providers must be a TOML table of CLI update modes; "
              "inherited provider updates disabled (off)", warnings)
        overrides = {}
    providers = {}
    for name, value in overrides.items():
        try:
            _provider_name(name)
            providers[name] = _mode(value, f"updates.providers.{name}")
        except ValueError as exc:
            providers[name] = "off"
            _warn(f"updates.providers.{name}: {exc}; update policy disabled (off)", warnings)
    wsl = _table(data, "wsl", {"keep_alive"}, warnings)
    dashboard = _table(
        data, "dashboard", {"auto_start", "port", "auto_open_browser"}, warnings)
    return HostSettings(
        UpdateSettings(
            checked(_mode, updates.get("agents_live", "off" if malformed_updates else "auto"), "off",
                    "updates.agents_live"),
            "off" if malformed_providers else checked(
                _mode, updates.get("provider_default", "off" if malformed_updates else "check"),
                "off", "updates.provider_default"),
            providers,
        ),
        WslSettings(checked(_boolean, wsl.get("keep_alive", False), False,
                            "wsl.keep_alive")),
        DashboardSettings(
            checked(_boolean, dashboard.get("auto_start", False), False,
                    "dashboard.auto_start"),
            checked(_port, dashboard.get("port", 8231), 8231),
            checked(_boolean, dashboard.get("auto_open_browser", False), False,
                    "dashboard.auto_open_browser"),
        ),
    )


def load_host_settings(warnings: list[str] | None = None) -> HostSettings:
    """Load valid settings, disabling invalid update policies rather than defaulting.

    Append every unknown/invalid setting diagnostic to ``warnings`` when supplied;
    otherwise emit Python warnings. Unreadable TOML still raises ``ValueError``.
    Non-update values retain their normal defaults. No settings are written.
    """
    try:
        data = read()
    except ValueError as exc:
        raise ValueError(
            f"Host Settings in {config_path()}: {exc}; "
            "edit config.toml directly") from exc
    return _settings(data, warnings)


def change_host_setting(
    key: str, value: str | None, warnings: list[str] | None = None,
) -> HostSettings:
    """Strictly validate one override, or remove it to restore its default.

    Other invalid settings recover with the same warning policy as loading.
    """
    parts = key.split(".", 2)
    defaults = HostSettings().to_dict()
    provider = (len(parts) == 3 and parts[:2] == ["updates", "providers"]
                and bool(parts[2]))
    setting = len(parts) == 2 and parts[0] in defaults and bool(parts[1])
    known = (setting and parts[1] in defaults[parts[0]]
             and parts[1] != "providers")
    if provider:
        if value is not None:
            _provider_name(parts[2])
    elif not setting or (value is not None and not known):
        raise ValueError(
            f"unknown Host Setting {key!r}; use a supported section.key "
            "or updates.providers.<cli-name>; reset can remove existing unknown keys")
    parsed: object = value
    if value is not None:
        if provider or parts[0] == "updates":
            parsed = _mode(value, key)
        elif key == "dashboard.port":
            try:
                parsed = _port(int(value))
            except ValueError as exc:
                raise ValueError("dashboard.port must be an integer from 1 to 65535") from exc
        elif value not in {"true", "false"}:
            raise ValueError(f"{key} must be true or false")
        else:
            parsed = value == "true"
    with locked("host-config"):
        data = read()
        section = data.setdefault(parts[0], {})
        if not isinstance(section, dict):
            raise ValueError(f"{parts[0]} must be a TOML table; edit config.toml")
        target = section.setdefault("providers", {}) if provider else section
        if not isinstance(target, dict):
            raise ValueError("updates.providers must be a TOML table; edit config.toml")
        leaf = parts[2] if provider else parts[1]
        if value is None:
            if not provider and not known and leaf not in target:
                raise ValueError(
                    f"unknown Host Setting {key!r} is not present in config.toml")
            target.pop(leaf, None)
            if provider and not target:
                section.pop("providers", None)
        else:
            target[leaf] = parsed
        settings = _settings(data, warnings)
        sections = {parts[0]: section}
        if value is None:
            for name in defaults:
                table = data.get(name)
                if isinstance(table, dict):
                    if name == "updates" and table.get("providers") == {}:
                        table.pop("providers")
                        sections[name] = table
                    if not table:
                        sections[name] = None
        write_sections(sections)
    return settings
