"""Optional, non-secret configuration for the offline CLI."""

from __future__ import annotations

import os
import tomllib
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Mapping


class ConfigError(ValueError):
    """Raised when configuration cannot be loaded or contains unsafe keys."""

    def __init__(self, message: str, *, code: str = "config_error") -> None:
        super().__init__(message)
        self.code = code


ALLOWED_KEYS = frozenset({"project", "service", "cluster", "ui_base_url", "from_time", "to_time", "columns", "input_format"})
ENV_KEYS = {
    "MONIUM_PROJECT": "project",
    "MONIUM_SERVICE": "service",
    "MONIUM_CLUSTER": "cluster",
    "MONIUM_UI_BASE_URL": "ui_base_url",
    "MONIUM_FROM_TIME": "from_time",
    "MONIUM_TO_TIME": "to_time",
    "MONIUM_COLUMNS": "columns",
    "MONIUM_INPUT_FORMAT": "input_format",
}


@dataclass(frozen=True)
class EffectiveConfig:
    values: dict[str, Any]
    source: str | None = None


def _validate_values(values: Mapping[str, Any], source: str) -> dict[str, Any]:
    # ``source`` is retained in this private helper's signature so callers do
    # not need to coordinate a separate validation API.  It must never be
    # interpolated into an error: for file-backed values it is user-controlled
    # and may contain credentials or other sensitive path components.
    del source
    unknown = sorted(set(values) - ALLOWED_KEYS)
    if unknown:
        # Do not enumerate unknown keys.  A TOML key is user input and can be
        # crafted to contain a path, token, or another value that should not
        # appear in structured CLI errors.
        raise ConfigError("config contains unsupported key(s)", code="config_unknown_key")
    result: dict[str, Any] = {}
    for key, value in values.items():
        if key == "columns":
            if isinstance(value, str):
                value = [item.strip() for item in value.split(",") if item.strip()]
            if not isinstance(value, list) or not all(isinstance(item, str) for item in value):
                raise ConfigError("config columns must be a list of strings", code="config_invalid_value")
            result[key] = list(value)
        elif not isinstance(value, str):
            raise ConfigError(f"config {key} must be a string", code="config_invalid_value")
        else:
            if len(value) > 1024 or any(ord(ch) < 0x20 for ch in value):
                raise ConfigError(f"config {key} contains invalid characters", code="config_invalid_value")
            result[key] = value
    return result


def _load_file(path: str | Path) -> dict[str, Any]:
    source = Path(path)
    try:
        with source.open("rb") as handle:
            data = tomllib.load(handle)
    except FileNotFoundError:
        # Error messages intentionally omit the requested path.  Besides
        # avoiding noisy output, this prevents a credential-like argv value
        # embedded in ``--config`` from reaching JSON, logs, or dashboards.
        raise ConfigError("config file not found", code="config_missing") from None
    except UnicodeDecodeError:
        raise ConfigError("config file is not valid UTF-8", code="config_invalid_utf8") from None
    except tomllib.TOMLDecodeError:
        raise ConfigError("config file contains invalid TOML", code="config_invalid_toml") from None
    except (OSError, ValueError):
        # ``IsADirectoryError`` and permission failures are OSErrors; a path
        # containing a NUL can surface as ValueError on some platforms.  Keep
        # one bounded, stable public code for all read failures and suppress
        # the provider/OS exception text, which may echo the path.
        raise ConfigError("config file could not be read", code="config_unreadable") from None
    if not isinstance(data, dict):
        raise ConfigError("config file must contain a table", code="config_invalid_value")
    return _validate_values(data, "config file")


def resolve_config(
    *,
    config_path: str | Path | None = None,
    no_config: bool = False,
    cli_values: Mapping[str, Any] | None = None,
    environ: Mapping[str, str] | None = None,
) -> EffectiveConfig:
    """Resolve CLI > environment > TOML > defaults.

    No implicit home-directory config is loaded.  A config file is read only
    when explicitly named with ``--config``; this keeps invocation behaviour
    deterministic and prevents accidental credential/config discovery.
    """

    values: dict[str, Any] = {}
    source: str | None = None
    if config_path is not None and not no_config:
        values.update(_load_file(config_path))
        source = str(config_path)
    env = environ if environ is not None else os.environ
    for env_key, key in ENV_KEYS.items():
        raw = env.get(env_key)
        if raw is not None and raw != "":
            values[key] = [part.strip() for part in raw.split(",") if part.strip()] if key == "columns" else raw
    values.update(_validate_values({k: v for k, v in (cli_values or {}).items() if v is not None}, "CLI"))
    # Echo only allowlisted effective values.  Unknown/credential-like key
    # names are rejected by validation; values themselves are not secret-scanned.
    return EffectiveConfig(values=values, source=source)


__all__ = ["ALLOWED_KEYS", "ConfigError", "EffectiveConfig", "resolve_config"]
