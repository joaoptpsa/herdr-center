# Herdr Center

Center the active Herdr pane on wide screens using blank spacer splits and automatic ratio fitting.

## Prerequisites

- Linux or macOS
- Herdr 0.9.5 or newer
- Python 3.12 or newer (standard library only, no third-party runtime dependencies)

## Install

Install from GitHub with the Herdr CLI:

```bash
herdr plugin install joaoptpsa/herdr-center
```

Bind the toggle action in `~/.config/herdr/config.toml` (for example, `prefix+Z` to avoid colliding with Herdr's default `prefix+z` zoom key):

```toml
[[keys.command]]
key = "prefix+Z"
type = "plugin_action"
command = "joaoptpsa.center.toggle"
description = "Toggle centered pane"
```

Reload the running server so the new keybinding takes effect:

```bash
herdr server reload-config
```

## Actions

- `joaoptpsa.center.toggle` toggles centering on or off for the active tab.
- `joaoptpsa.center.off` turns centering off and opts the tab out of auto-centering.
- `joaoptpsa.center.fit` recalculates split ratios for the current viewport width.
- `joaoptpsa.center.wider` increases the centered pane width by `step` columns.
- `joaoptpsa.center.narrower` decreases the centered pane width by `step` columns.
- `joaoptpsa.center.reset` resets the tab's centered width back to the configured default.

## Configuration

Copy [config.example.toml](config.example.toml) to `~/.config/herdr-center/config.toml`:

```toml
width = 132
default = false
multi_pane_mode = "isolate"
step = 10
```

Every option can also be overridden by an environment variable:

| Setting | Env Variable | Default | Description |
| --- | --- | --- | --- |
| `width` | `HERDR_CENTER_WIDTH` | `132` | Target centered pane width in columns (minimum `20`) |
| `default` | `HERDR_CENTER_DEFAULT` | `false` | Automatically center new single-pane tabs |
| `multi_pane_mode` | `HERDR_CENTER_MULTI_PANE_MODE` | `"isolate"` | `"isolate"` moves the active pane into a temporary centered tab and restores it on toggle-off; `"lone_only"` skips multi-pane tabs |
| `step` | `HERDR_CENTER_STEP` | `10` | Column increment used by `wider` and `narrower` |

For one-off width overrides when invoking `center.py` directly, pass `--width <cols>` to `toggle`, `fit`, or `reset`:

```bash
python3 center.py action toggle --width 100
python3 center.py action fit --width 140
```

## Behavior

- Single-pane tabs wrap the active pane with blank left and right spacer panes and keep ratios fitted when the window resizes.
- Multi-pane tabs (with `multi_pane_mode = "isolate"`) move the active pane into a temporary centered tab without restarting its process, then move it back beside a surviving sibling and restore the saved split ratios when centering turns off.
- Narrow viewports (`area.width <= width`) collapse spacers automatically so the pane keeps the full width, and re-expand them when the viewport grows wider again.
- Herdr 0.9.5 clamps split ratios to `[0.1, 0.9]`, so viewports between `width` and `1.25 * width` use clamped margins.
- Focusing a spacer pane bounces focus back to the centered pane; splitting or closing the centered pane automatically removes its spacers.

## Testing

Run the formatting, lint, type, and test checks with `uv`:

```bash
uv run --group dev ruff format --check .
uv run --group dev ruff check .
uv run --group dev basedpyright
uv run --group dev pytest
```
