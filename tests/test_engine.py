"""End-to-end action tests over a real Unix-socket FakeHerdrServer."""

from __future__ import annotations

import json
import signal
import subprocess
import sys
from pathlib import Path

import pytest

from herdr_center.cli import main as cli_main
from herdr_center.client import UnixSocketHerdrClient
from herdr_center.config import Config
from herdr_center.engine import (
    compute_split_ratios,
    current_split_ratio,
    handle_event,
    has_expected_centered_tree,
    run_action,
)
from herdr_center.state import CenteredTab, SessionState, StateStore, session_key
from tests.fake_herdr import FakeHerdrServer

REPO_ROOT = Path(__file__).resolve().parent.parent


def _make_deps(
    server: FakeHerdrServer,
    tmp_path: Path,
) -> tuple[UnixSocketHerdrClient, StateStore]:
    sock = str(server.socket_path)
    return UnixSocketHerdrClient(sock), StateStore(tmp_path / "state", session_key(sock))


def test_single_pane_toggle_on_and_off(tmp_path: Path) -> None:
    sock = tmp_path / "herdr.sock"
    with FakeHerdrServer(sock, area_width=240) as server:
        client, store = _make_deps(server, tmp_path)
        cfg = Config(width=120)

        on = run_action("toggle", client, store, cfg, environ={})
        assert on.changed is True

        state = store.load()
        entry = state.tabs["w1:t1"]
        assert entry.center_pane_id == "w1:p1"
        assert entry.left_spacer_id is not None
        assert entry.right_spacer_id is not None
        assert entry.collapsed is False

        tab = server.state.tabs["w1:t1"]
        assert tab.focused_pane_id == "w1:p1"
        assert has_expected_centered_tree(
            tab.root,
            entry.left_spacer_id,
            entry.center_pane_id,
            entry.right_spacer_id,
        )

        expected_outer, expected_inner = compute_split_ratios(240, 120)
        assert current_split_ratio(tab.root, ()) == pytest.approx(expected_outer, abs=1e-4)
        assert current_split_ratio(tab.root, (False,)) == pytest.approx(expected_inner, abs=1e-4)

        snapshot = server.state.layout_snapshot(tab)
        rects = {p["pane_id"]: p["rect"] for p in snapshot["panes"]}
        assert rects["w1:p1"]["width"] in (119, 120, 121)
        assert (
            abs(rects[entry.left_spacer_id]["width"] - rects[entry.right_spacer_id]["width"]) <= 1
        )

        off = run_action("toggle", client, store, cfg, environ={})
        assert off.changed is True
        assert store.load().tabs == {}
        assert "w1:t1" in store.load().opted_out_tabs
        assert server.state.tabs["w1:t1"].root == {"type": "pane", "pane_id": "w1:p1"}


def test_wider_narrower_reset_and_fit(tmp_path: Path) -> None:
    sock = tmp_path / "herdr.sock"
    with FakeHerdrServer(sock, area_width=240) as server:
        client, store = _make_deps(server, tmp_path)
        cfg = Config(width=100, step=20)

        run_action("toggle", client, store, cfg, environ={})
        assert store.load().tabs["w1:t1"].target_width == 100

        run_action("wider", client, store, cfg, environ={})
        assert store.load().tabs["w1:t1"].target_width == 120
        expected_outer, expected_inner = compute_split_ratios(240, 120)
        root = server.state.tabs["w1:t1"].root
        assert current_split_ratio(root, ()) == pytest.approx(expected_outer, abs=1e-4)
        assert current_split_ratio(root, (False,)) == pytest.approx(expected_inner, abs=1e-4)

        run_action("narrower", client, store, cfg, environ={})
        run_action("narrower", client, store, cfg, environ={})
        assert store.load().tabs["w1:t1"].target_width == 80

        # Repeated narrower clamps at MIN_WIDTH = 20
        for _ in range(10):
            run_action("narrower", client, store, cfg, environ={})
        assert store.load().tabs["w1:t1"].target_width == 20

        run_action("reset", client, store, cfg, environ={})
        assert store.load().tabs["w1:t1"].target_width == 100

        # Resize viewport and run explicit fit
        server.state.set_viewport_width(300)
        fit = run_action("fit", client, store, cfg, environ={})
        assert fit.changed is True
        expected_outer, expected_inner = compute_split_ratios(300, 100)
        root = server.state.tabs["w1:t1"].root
        assert current_split_ratio(root, ()) == pytest.approx(expected_outer, abs=1e-4)
        assert current_split_ratio(root, (False,)) == pytest.approx(expected_inner, abs=1e-4)


def test_narrow_screen_collapses_and_expands_on_resize(tmp_path: Path) -> None:
    sock = tmp_path / "herdr.sock"
    with FakeHerdrServer(sock, area_width=90) as server:
        client, store = _make_deps(server, tmp_path)
        cfg = Config(width=120)

        # Toggle ON while narrow: stays collapsed with no spacers
        run_action("toggle", client, store, cfg, environ={})
        entry = store.load().tabs["w1:t1"]
        assert entry.collapsed is True
        assert entry.left_spacer_id is None
        assert entry.right_spacer_id is None
        assert server.state.tabs["w1:t1"].root == {"type": "pane", "pane_id": "w1:p1"}

        # Terminal widens -> layout.updated spawns spacers
        server.state.set_viewport_width(240)
        snap = server.state.layout_snapshot(server.state.tabs["w1:t1"])
        ev_env = {
            "HERDR_PLUGIN_EVENT": "layout.updated",
            "HERDR_PLUGIN_EVENT_JSON": json.dumps(
                {"event": "layout_updated", "data": {"type": "layout_updated", "layout": snap}}
            ),
        }
        res = handle_event("layout.updated", client, store, cfg, environ=ev_env)
        assert res.changed is True
        expanded = store.load().tabs["w1:t1"]
        assert expanded.collapsed is False
        assert expanded.left_spacer_id is not None
        assert expanded.right_spacer_id is not None

        # Terminal narrows again -> spacers collapse cleanly
        server.state.set_viewport_width(80)
        snap2 = server.state.layout_snapshot(server.state.tabs["w1:t1"])
        ev_env2 = {
            "HERDR_PLUGIN_EVENT": "layout.updated",
            "HERDR_PLUGIN_EVENT_JSON": json.dumps(
                {"event": "layout_updated", "data": {"type": "layout_updated", "layout": snap2}}
            ),
        }
        res2 = handle_event("layout.updated", client, store, cfg, environ=ev_env2)
        assert res2.changed is True
        collapsed = store.load().tabs["w1:t1"]
        assert collapsed.collapsed is True
        assert server.state.tabs["w1:t1"].root == {"type": "pane", "pane_id": "w1:p1"}


@pytest.mark.parametrize(
    ("direction", "focus_first", "initial_ratio"),
    [
        ("right", True, 0.3),
        ("right", False, 0.7),
        ("down", True, 0.4),
        ("down", False, 0.65),
    ],
)
def test_multi_pane_isolate_and_exact_restore(
    tmp_path: Path,
    direction: str,
    focus_first: bool,
    initial_ratio: float,
) -> None:
    sock = tmp_path / "herdr.sock"
    with FakeHerdrServer(sock, area_width=240) as server:
        client, store = _make_deps(server, tmp_path)
        cfg = Config(width=120, multi_pane_mode="isolate")

        p2 = server.state.split_pane("w1:p1", direction=direction, focus=not focus_first)
        client.request(
            "layout.set_split_ratio",
            {"tab_id": "w1:t1", "path": [], "ratio": initial_ratio},
        )
        focused = "w1:p1" if focus_first else p2.pane_id
        client.request("pane.focus", {"pane_id": focused})

        # Toggle ON -> isolates active pane into temp tab w1:t2 with spacers
        run_action("toggle", client, store, cfg, environ={})
        state = store.load()
        assert "w1:t2" in state.tabs
        entry = state.tabs["w1:t2"]
        assert entry.center_pane_id == focused
        assert entry.isolation is not None
        assert entry.isolation.original_tab_id == "w1:t1"
        assert entry.isolation.split_direction == direction
        assert entry.isolation.was_first is focus_first
        assert server.state.focused_tab_id == "w1:t2"

        # Toggle OFF -> closes spacers, moves back, restores side + ratio, closes temp tab
        run_action("toggle", client, store, cfg, environ={})
        assert store.load().tabs == {}
        assert "w1:t2" not in server.state.tabs
        assert server.state.focused_tab_id == "w1:t1"

        restored_root = server.state.tabs["w1:t1"].root
        assert restored_root["type"] == "split"
        assert restored_root["direction"] == direction
        assert restored_root["ratio"] == pytest.approx(initial_ratio, abs=1e-4)
        assert restored_root["first"]["pane_id"] == "w1:p1"
        assert restored_root["second"]["pane_id"] == p2.pane_id
        assert server.state.tabs["w1:t1"].focused_pane_id == focused


def test_multi_pane_restore_fallback_when_neighbor_closed(tmp_path: Path) -> None:
    sock = tmp_path / "herdr.sock"
    with FakeHerdrServer(sock, area_width=240) as server:
        client, store = _make_deps(server, tmp_path)
        cfg = Config(width=120, multi_pane_mode="isolate")

        p2 = server.state.split_pane("w1:p1", direction="right")
        p3 = server.state.split_pane(p2.pane_id, direction="down")
        client.request("pane.focus", {"pane_id": "w1:p1"})

        run_action("toggle", client, store, cfg, environ={})
        # Immediate neighbor p2 closes while p1 is isolated
        client.request("pane.close", {"pane_id": p2.pane_id})

        # Toggle OFF still restores p1 back into w1:t1 beside surviving sibling p3!
        run_action("toggle", client, store, cfg, environ={})
        assert "w1:t2" not in server.state.tabs
        assert server.state.panes["w1:p1"].tab_id == "w1:t1"
        assert p3.pane_id in server.state.panes


def test_multi_pane_restore_preserves_was_first_ratio_when_tree_path_changes(
    tmp_path: Path,
) -> None:
    sock = tmp_path / "herdr.sock"
    with FakeHerdrServer(sock, area_width=240) as server:
        client, store = _make_deps(server, tmp_path)
        cfg = Config(width=120, multi_pane_mode="isolate")

        # Initial tree: split([], 0.3, first=p1, second=p2)
        p2 = server.state.split_pane("w1:p1", direction="right")
        client.request("layout.set_split_ratio", {"tab_id": "w1:t1", "path": [], "ratio": 0.3})
        client.request("pane.focus", {"pane_id": "w1:p1"})

        run_action("toggle", client, store, cfg, environ={})
        # While p1 is isolated, p2 splits twice so p2 sits deeper than saved_splits ([])
        p3 = server.state.split_pane(p2.pane_id, direction="down")
        server.state.split_pane(p2.pane_id, direction="down")
        # Close p2 so fallback restores onto p3 at path [True], outside saved_splits
        client.request("pane.close", {"pane_id": p2.pane_id})
        client.request("layout.set_split_ratio", {"tab_id": "w1:t1", "path": [], "ratio": 0.5})

        run_action("toggle", client, store, cfg, environ={})
        root = server.state.tabs["w1:t1"].root
        # The new split around p3 (at path [True]) must keep parent_ratio=0.3 for p1 (first),
        # not inverted 0.7.
        restored_split = root["second"]
        assert restored_split["type"] == "split"
        assert restored_split["first"]["pane_id"] == "w1:p1"
        assert restored_split["second"]["pane_id"] == p3.pane_id
        assert restored_split["ratio"] == pytest.approx(0.3, abs=1e-4)


def test_multi_pane_restore_graceful_when_original_tab_closed(tmp_path: Path) -> None:
    sock = tmp_path / "herdr.sock"
    with FakeHerdrServer(sock, area_width=240) as server:
        client, store = _make_deps(server, tmp_path)
        cfg = Config(width=120, multi_pane_mode="isolate")

        p2 = server.state.split_pane("w1:p1", direction="right")
        client.request("pane.focus", {"pane_id": "w1:p1"})

        run_action("toggle", client, store, cfg, environ={})
        # Original tab closes completely while p1 is centered
        client.request("pane.close", {"pane_id": p2.pane_id})
        assert "w1:t1" not in server.state.tabs

        # Toggle OFF cleanly uncenters p1 in its current tab without crashing
        off = run_action("toggle", client, store, cfg, environ={})
        assert off.changed is True
        assert store.load().tabs == {}
        assert server.state.tabs["w1:t2"].root == {"type": "pane", "pane_id": "w1:p1"}


def test_multi_pane_lone_only_skips(tmp_path: Path) -> None:
    sock = tmp_path / "herdr.sock"
    with FakeHerdrServer(sock, area_width=240) as server:
        client, store = _make_deps(server, tmp_path)
        cfg = Config(width=120, multi_pane_mode="lone_only")

        server.state.split_pane("w1:p1", direction="right")
        res = run_action("toggle", client, store, cfg, environ={})
        assert res.changed is False
        assert store.load().tabs == {}
        assert len(server.state.tabs) == 1


def test_stale_state_recovery_cleans_orphaned_spacer(tmp_path: Path) -> None:
    sock = tmp_path / "herdr.sock"
    with FakeHerdrServer(sock, area_width=240) as server:
        client, store = _make_deps(server, tmp_path)
        cfg = Config(width=120)

        # Create a second tab and leave a bogus stale state pointing at a dead center pane
        t2, orphan_spacer = server.state.create_tab("w1", focus=False)
        server.state.panes[orphan_spacer].plugin_id = "joaoptpsa.center"
        stale_entry = CenteredTab(
            tab_id=t2,
            workspace_id="w1",
            center_pane_id="w1:p999",
            left_spacer_id=orphan_spacer,
            right_spacer_id="w1:p998",
            target_width=120,
        )
        with store.locked():
            store.save(SessionState(tabs={t2: stale_entry}))

        # Toggling tab 1 reconciles and removes the orphaned spacer + stale entry
        run_action("toggle", client, store, cfg, environ={})
        assert orphan_spacer not in server.state.panes
        assert t2 not in store.load().tabs
        assert "w1:t1" in store.load().tabs


def test_cli_dry_run_and_actions(tmp_path: Path) -> None:
    sock = tmp_path / "herdr.sock"
    with FakeHerdrServer(sock, area_width=240) as server:
        env = {
            "HERDR_SOCKET_PATH": str(sock),
            "HERDR_CENTER_STATE_DIR": str(tmp_path / "state"),
            "HERDR_CENTER_CONFIG": str(tmp_path / "missing.toml"),
        }
        code = cli_main(["--dry-run", "action", "toggle"], environ=env)
        assert code == 0
        # Dry run must not mutate server layout
        assert server.state.tabs["w1:t1"].root == {"type": "pane", "pane_id": "w1:p1"}

        assert cli_main(["action", "toggle"], environ=env) == 0
        assert len(server.state.panes) == 3

        assert cli_main(["action", "off"], environ=env) == 0
        assert len(server.state.panes) == 1

        # Invalid config returns exit code 1
        bad_env = {**env, "HERDR_CENTER_WIDTH": "not-an-int"}
        assert cli_main(["action", "toggle"], environ=bad_env) == 1


def test_cli_default_132_and_width_override(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    sock = tmp_path / "herdr.sock"
    with FakeHerdrServer(sock, area_width=260) as server:
        state_dir = tmp_path / "state"
        env = {
            "HERDR_SOCKET_PATH": str(sock),
            "HERDR_CENTER_STATE_DIR": str(state_dir),
            "HERDR_CENTER_CONFIG": str(tmp_path / "missing.toml"),
        }
        store = StateStore(state_dir, session_key(str(sock)))

        # Default width without config or flag is 132
        assert cli_main(["--dry-run", "action", "toggle"], environ=env) == 0
        assert "to 132" in capsys.readouterr().out

        # --width overrides config width on toggle (including dry-run)
        assert cli_main(["--dry-run", "action", "toggle", "--width", "104"], environ=env) == 0
        assert "to 104" in capsys.readouterr().out

        assert cli_main(["action", "toggle", "--width", "104"], environ=env) == 0
        assert store.load().tabs["w1:t1"].target_width == 104
        expected_outer, expected_inner = compute_split_ratios(260, 104)
        root = server.state.tabs["w1:t1"].root
        assert current_split_ratio(root, ()) == pytest.approx(expected_outer, abs=1e-4)
        assert current_split_ratio(root, (False,)) == pytest.approx(expected_inner, abs=1e-4)

        # --width on fit updates target_width and refits
        assert cli_main(["action", "fit", "--width", "148"], environ=env) == 0
        assert store.load().tabs["w1:t1"].target_width == 148
        expected_outer, expected_inner = compute_split_ratios(260, 148)
        root = server.state.tabs["w1:t1"].root
        assert current_split_ratio(root, ()) == pytest.approx(expected_outer, abs=1e-4)
        assert current_split_ratio(root, (False,)) == pytest.approx(expected_inner, abs=1e-4)

        # reset without --width returns to configured default (132)
        assert cli_main(["action", "reset"], environ=env) == 0
        assert store.load().tabs["w1:t1"].target_width == 132

        # Invalid --width values or unsupported actions exit with usage error (2)
        for bad_argv in (
            ["action", "toggle", "--width", "10"],
            ["action", "toggle", "--width", "wide"],
            ["action", "off", "--width", "100"],
        ):
            with pytest.raises(SystemExit) as exc_info:
                cli_main(bad_argv, environ=env)
            assert exc_info.value.code == 2


def test_spacer_script_exits_cleanly_on_eof_and_sigterm() -> None:
    # EOF exit
    eof_res = subprocess.run(
        [sys.executable, str(REPO_ROOT / "spacer.py")],
        input=b"ignored bytes",
        capture_output=True,
        timeout=5,
        check=False,
    )
    assert eof_res.returncode == 0
    assert b"\x1b[?25l" in eof_res.stdout
    assert b"ignored bytes" not in eof_res.stdout

    # SIGTERM exit: wait until spacer emits its initial blank screen so the handler is armed
    proc = subprocess.Popen(
        [sys.executable, str(REPO_ROOT / "spacer.py")],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    try:
        assert proc.stdout is not None
        assert proc.stdout.read(1) == b"\x1b"
        proc.send_signal(signal.SIGTERM)
        code = proc.wait(timeout=5)
        assert code == 0
    finally:
        if proc.poll() is None:
            proc.kill()
