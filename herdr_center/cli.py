"""CLI entrypoint for herdr-center actions and event hooks."""

from __future__ import annotations

import argparse
import logging
import os
import sys
from collections.abc import Mapping, Sequence

from herdr_center.client import HerdrApiError, UnixSocketHerdrClient, herdr_socket_path
from herdr_center.config import MIN_WIDTH, ConfigError, load_config
from herdr_center.engine import handle_event, run_action
from herdr_center.state import StateStore, runtime_state_dir, session_key

logger = logging.getLogger("herdr_center")

ACTIONS = ("toggle", "off", "fit", "wider", "narrower", "reset")
WIDTH_ACTIONS = frozenset({"toggle", "fit", "reset"})
EVENTS = (
    "layout.updated",
    "pane.focused",
    "pane.closed",
    "pane.exited",
    "pane.created",
    "tab.created",
    "tab.closed",
    "layout_updated",
    "pane_focused",
    "pane_closed",
    "pane_exited",
    "pane_created",
    "tab_created",
    "tab_closed",
)


def _parse_cli_width(raw: str) -> int:
    try:
        parsed = int(raw.strip())
    except ValueError as error:
        raise argparse.ArgumentTypeError(f"--width must be an integer, got {raw!r}") from error
    if parsed < MIN_WIDTH:
        raise argparse.ArgumentTypeError(f"--width must be at least {MIN_WIDTH}, got {parsed}")
    return parsed


def build_parser() -> argparse.ArgumentParser:
    """Construct the command-line parser for herdr-center."""
    parser = argparse.ArgumentParser(
        prog="center.py",
        description="Center the active Herdr pane on wide screens.",
        epilog="Exit codes: 0 ok, 1 runtime or config error, 2 usage error.",
    )
    parser.add_argument(
        "--dry-run",
        "-n",
        action="store_true",
        help="Inspect state and report what an action would do without mutating Herdr.",
    )
    parser.add_argument(
        "--verbose",
        "-v",
        action="store_true",
        help="Enable debug logging to stderr.",
    )

    subparsers = parser.add_subparsers(dest="command", required=True)

    action_parser = subparsers.add_parser("action", help="Run a user centering action.")
    action_parser.add_argument("name", choices=ACTIONS, help="Action to run.")
    action_parser.add_argument(
        "--width",
        type=_parse_cli_width,
        default=None,
        help=(f"Override target width in columns (minimum {MIN_WIDTH}) for toggle, fit, or reset."),
    )

    event_parser = subparsers.add_parser("event", help="Handle a Herdr plugin event hook.")
    event_parser.add_argument("name", choices=EVENTS, help="Event name from Herdr.")

    return parser


def _configure_logging(verbose: bool) -> None:
    level = logging.DEBUG if verbose else logging.WARNING
    logging.basicConfig(
        level=level,
        format="herdr-center: %(levelname)s: %(message)s",
        stream=sys.stderr,
    )


def _run_action_command(
    name: str,
    dry_run: bool,
    environ: Mapping[str, str],
    width_override: int | None = None,
) -> int:
    config = load_config(environ)
    socket_path = herdr_socket_path(environ)
    client = UnixSocketHerdrClient(socket_path)
    store = StateStore(runtime_state_dir(environ), session_key(socket_path))

    logger.debug("running action %s (dry_run=%s, width=%s)...", name, dry_run, width_override)
    outcome = run_action(
        name,
        client,
        store,
        config,
        environ,
        dry_run=dry_run,
        width_override=width_override,
    )
    logger.info("%s: %s", outcome.action, outcome.detail)
    if dry_run:
        print(outcome.detail)
    return 0


def _run_event_command(name: str, environ: Mapping[str, str]) -> int:
    config = load_config(environ)
    socket_path = herdr_socket_path(environ)
    client = UnixSocketHerdrClient(socket_path)
    store = StateStore(runtime_state_dir(environ), session_key(socket_path))

    logger.debug("handling event %s...", name)
    outcome = handle_event(name, client, store, config, environ)
    logger.info("%s: %s", outcome.action, outcome.detail)
    return 0


def main(
    argv: Sequence[str] | None = None,
    environ: Mapping[str, str] | None = None,
) -> int:
    """Parse arguments, dispatch action or event, and map errors to exit codes."""
    parser = build_parser()
    args = parser.parse_args(list(argv) if argv is not None else None)
    _configure_logging(bool(args.verbose))
    env = os.environ if environ is None else environ

    try:
        if args.command == "action":
            action_name = str(args.name)
            width_override: int | None = args.width
            if width_override is not None and action_name not in WIDTH_ACTIONS:
                parser.error("--width is only supported with toggle, fit, and reset")
            return _run_action_command(
                action_name,
                bool(args.dry_run),
                env,
                width_override=width_override,
            )
        if args.command == "event":
            return _run_event_command(str(args.name), env)
    except (ConfigError, HerdrApiError, RuntimeError, ValueError) as error:
        logger.error("%s", error)
        return 1

    return 2
