"""Unit tests for herdr-center configuration loading and env overrides."""

from __future__ import annotations

from pathlib import Path

import pytest

from herdr_center.config import Config, ConfigError, config_path, load_config


def test_defaults_when_file_missing(tmp_path: Path) -> None:
    cfg = load_config(environ={}, path=tmp_path / "missing.toml")
    assert cfg == Config(width=132, default=False, multi_pane_mode="isolate", step=10)


def test_load_from_toml(tmp_path: Path) -> None:
    toml_file = tmp_path / "config.toml"
    toml_file.write_text(
        'width = 140\ndefault = true\nmulti_pane_mode = "lone_only"\nstep = 8\n',
        encoding="utf-8",
    )
    cfg = load_config(environ={}, path=toml_file)
    assert cfg == Config(width=140, default=True, multi_pane_mode="lone_only", step=8)


def test_env_overrides_toml(tmp_path: Path) -> None:
    toml_file = tmp_path / "config.toml"
    toml_file.write_text(
        'width = 120\ndefault = false\nmulti_pane_mode = "lone_only"\nstep = 5\n',
        encoding="utf-8",
    )
    env = {
        "HERDR_CENTER_WIDTH": "96",
        "HERDR_CENTER_DEFAULT": "true",
        "HERDR_CENTER_MULTI_PANE_MODE": "isolate",
        "HERDR_CENTER_STEP": "12",
    }
    cfg = load_config(environ=env, path=toml_file)
    assert cfg == Config(width=96, default=True, multi_pane_mode="isolate", step=12)


def test_config_path_resolution(tmp_path: Path) -> None:
    explicit = tmp_path / "custom.toml"
    assert config_path({"HERDR_CENTER_CONFIG": str(explicit)}) == explicit
    assert config_path({"XDG_CONFIG_HOME": str(tmp_path)}) == (
        tmp_path / "herdr-center" / "config.toml"
    )


@pytest.mark.parametrize(
    "content",
    [
        "width = 10\n",
        "width = true\n",
        'default = "yes"\n',
        'multi_pane_mode = "bogus"\n',
        "step = 0\n",
        "unknown_key = 1\n",
        "not valid toml ===\n",
    ],
)
def test_invalid_toml_raises_config_error(tmp_path: Path, content: str) -> None:
    toml_file = tmp_path / "config.toml"
    toml_file.write_text(content, encoding="utf-8")
    with pytest.raises(ConfigError):
        load_config(environ={}, path=toml_file)


@pytest.mark.parametrize(
    "env",
    [
        {"HERDR_CENTER_WIDTH": "abc"},
        {"HERDR_CENTER_WIDTH": "5"},
        {"HERDR_CENTER_DEFAULT": "maybe"},
        {"HERDR_CENTER_MULTI_PANE_MODE": "split"},
        {"HERDR_CENTER_STEP": "0"},
    ],
)
def test_invalid_env_raises_config_error(tmp_path: Path, env: dict[str, str]) -> None:
    with pytest.raises(ConfigError):
        load_config(environ=env, path=tmp_path / "missing.toml")
