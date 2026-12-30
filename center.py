#!/usr/bin/env python3
"""Plugin command entrypoint invoked by Herdr from herdr-plugin.toml."""

from __future__ import annotations

import sys

from herdr_center.cli import main

if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
