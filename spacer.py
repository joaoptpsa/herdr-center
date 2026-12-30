#!/usr/bin/env python3
"""Spacer pane entrypoint invoked by Herdr from herdr-plugin.toml."""

from __future__ import annotations

from herdr_center.spacer import main

if __name__ == "__main__":
    raise SystemExit(main())
