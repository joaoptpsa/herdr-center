"""Configuration loading for herdr-center."""

from __future__ import annotations

import os
import tomllib
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

MultiPaneMode = Literal["isolate", "lone_only"]

DEFAULT_WIDTH = 120
MIN_WIDTH = 20
DEFAULT_STEP = 10
DEFAULT_MULTI_PANE_MODE: MultiPaneMode = "isolate"

_ALLOWED_KEYS = frozenset({"width", "default", "multi_pane_mode", "step"})
_TRUTHY = frozenset({"1", "true", "yes", "on"})
_FALSY = frozenset({"0", "false", "no", "off"})


class ConfigError(ValueError):
    """Raised when configuration values are invalid."""


@dataclass(frozen=True)
class Config:
    """Resolved runtime settings for herdr-center."""

    width: int = DEFAULT_WIDTH
    default: bool = False
    multi_pane_mode: MultiPaneMode = DEFAULT_MULTI_PANE_MODE
    step: int = DEFAULT_STEP


def config_path(environ: Mapping[str, str] | None = None) -> Path:
    """Return the path to herdr-center's TOML config file."""
    env = os.environ if environ is None else environ
    explicit = env.get("HERDR_CENTER_CONFIG")
    if explicit:
        return Path(explicit).expanduser()
    xdg_config = env.get("XDG_CONFIG_HOME")
    base = Path(xdg_config).expanduser() if xdg_config else Path.home() / ".config"
    return base / "herdr-center" / "config.toml"


def _parse_int(value: object, name: str, minimum: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise ConfigError(f"{name} must be an integer, got {value!r}")
    if value < minimum:
        raise ConfigError(f"{name} must be at least {minimum}, got {value}")
    return value


def _parse_env_int(raw: str, name: str, minimum: int) -> int:
    try:
        parsed = int(raw.strip())
    except ValueError as error:
        raise ConfigError(f"{name} must be an integer, got {raw!r}") from error
    if parsed < minimum:
        raise ConfigError(f"{name} must be at least {minimum}, got {parsed}")
    return parsed


def _parse_bool(value: object, name: str) -> bool:
    if not isinstance(value, bool):
        raise ConfigError(f"{name} must be a boolean, got {value!r}")
    return value


def _parse_env_bool(raw: str, name: str) -> bool:
    normalized = raw.strip().lower()
    if normalized in _TRUTHY:
        return True
    if normalized in _FALSY:
        return False
    raise ConfigError(f"{name} must be a boolean (true/false), got {raw!r}")


def _parse_mode(value: object, name: str) -> MultiPaneMode:
    if value == "isolate":
        return "isolate"
    if value == "lone_only":
        return "lone_only"
    raise ConfigError(f"{name} must be 'isolate' or 'lone_only', got {value!r}")


def load_config(
    environ: Mapping[str, str] | None = None,
    path: Path | None = None,
) -> Config:
    """Load config from TOML and apply environment variable overrides."""
    env = os.environ if environ is None else environ
    target_path = config_path(env) if path is None else path

    width = DEFAULT_WIDTH
    default = False
    multi_pane_mode: MultiPaneMode = DEFAULT_MULTI_PANE_MODE
    step = DEFAULT_STEP

    if target_path.exists():
        try:
            raw_data = tomllib.loads(target_path.read_text(encoding="utf-8"))
        except (OSError, tomllib.TOMLDecodeError) as error:
            raise ConfigError(f"failed to read config {target_path}: {error}") from error

        unknown = sorted(set(raw_data.keys()) - _ALLOWED_KEYS)
        if unknown:
            joined = ", ".join(unknown)
            raise ConfigError(f"unknown config keys in {target_path}: {joined}")

        if "width" in raw_data:
            width = _parse_int(raw_data["width"], "width", MIN_WIDTH)
        if "default" in raw_data:
            default = _parse_bool(raw_data["default"], "default")
        if "multi_pane_mode" in raw_data:
            multi_pane_mode = _parse_mode(raw_data["multi_pane_mode"], "multi_pane_mode")
        if "step" in raw_data:
            step = _parse_int(raw_data["step"], "step", 1)

    env_width = env.get("HERDR_CENTER_WIDTH")
    if env_width:
        width = _parse_env_int(env_width, "HERDR_CENTER_WIDTH", MIN_WIDTH)

    env_default = env.get("HERDR_CENTER_DEFAULT")
    if env_default:
        default = _parse_env_bool(env_default, "HERDR_CENTER_DEFAULT")

    env_mode = env.get("HERDR_CENTER_MULTI_PANE_MODE")
    if env_mode:
        multi_pane_mode = _parse_mode(env_mode.strip(), "HERDR_CENTER_MULTI_PANE_MODE")

    env_step = env.get("HERDR_CENTER_STEP")
    if env_step:
        step = _parse_env_int(env_step, "HERDR_CENTER_STEP", 1)

    return Config(
        width=width,
        default=default,
        multi_pane_mode=multi_pane_mode,
        step=step,
    )
