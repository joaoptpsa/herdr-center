"""Event hook tests: focus bounce, auto-uncenter, default auto-center, concurrency."""

from __future__ import annotations

import json
import threading
from pathlib import Path
from typing import Any

from herdr_center.client import UnixSocketHerdrClient
from herdr_center.config import Config
from herdr_center.engine import handle_event, run_action
from herdr_center.state import StateStore, session_key
from tests.fake_herdr import FakeHerdrServer


def _event_env(dot_name: str, snake_name: str, data: dict[str, Any]) -> dict[str, str]:
    payload = {"event": snake_name, "data": {"type": snake_name, **data}}
    return {
        "HERDR_PLUGIN_EVENT": dot_name,
        "HERDR_PLUGIN_EVENT_JSON": json.dumps(payload),
    }


def _make_deps(
    server: FakeHerdrServer,
    tmp_path: Path,
) -> tuple[UnixSocketHerdrClient, StateStore]:
    sock = str(server.socket_path)
    return UnixSocketHerdrClient(sock), StateStore(tmp_path / "state", session_key(sock))


def test_focus_on_spacer_bounces_back_to_center_pane(tmp_path: Path) -> None:
    sock = tmp_path / "herdr.sock"
    with FakeHerdrServer(sock, area_width=240) as server:
        client, store = _make_deps(server, tmp_path)
        cfg = Config(width=103)

        run_action("toggle", client, store, cfg, environ={})
        entry = store.load().tabs["w1:t1"]
        assert entry.left_spacer_id is not None
        assert entry.right_spacer_id is not None

        # Simulate focus landing on left spacer
        client.request("pane.focus", {"pane_id": entry.left_spacer_id})
        assert server.state.tabs["w1:t1"].focused_pane_id == entry.left_spacer_id

        env = _event_env(
            "pane.focused",
            "pane_focused",
            {"pane_id": entry.left_spacer_id, "workspace_id": "w1"},
        )
        handle_event("pane.focused", client, store, cfg, environ=env)
        assert server.state.tabs["w1:t1"].focused_pane_id == "w1:p1"

        # Simulate focus landing on right spacer
        client.request("pane.focus", {"pane_id": entry.right_spacer_id})
        env_r = _event_env(
            "pane.focused",
            "pane_focused",
            {"pane_id": entry.right_spacer_id, "workspace_id": "w1"},
        )
        handle_event("pane.focused", client, store, cfg, environ=env_r)
        assert server.state.tabs["w1:t1"].focused_pane_id == "w1:p1"

        # Normal pane focus makes ZERO Herdr socket calls
        calls_before = len(server.state.calls)
        env_normal = _event_env(
            "pane.focused",
            "pane_focused",
            {"pane_id": "w1:p1", "workspace_id": "w1"},
        )
        handle_event("pane.focused", client, store, cfg, environ=env_normal)
        assert len(server.state.calls) == calls_before


def test_layout_updated_avoids_redundant_ratio_feedback_loop(tmp_path: Path) -> None:
    sock = tmp_path / "herdr.sock"
    with FakeHerdrServer(sock, area_width=240) as server:
        client, store = _make_deps(server, tmp_path)
        cfg = Config(width=103)

        run_action("toggle", client, store, cfg, environ={})
        snap = server.state.layout_snapshot(server.state.tabs["w1:t1"])
        env = _event_env("layout.updated", "layout_updated", {"layout": snap})

        # Already fitted -> should NOT call layout.set_split_ratio again
        calls_before = len(server.state.calls)
        res = handle_event("layout.updated", client, store, cfg, environ=env)
        assert res.changed is False
        new_methods = [m for m, _ in server.state.calls[calls_before:]]
        assert "layout.set_split_ratio" not in new_methods


def test_layout_updated_ignores_stale_two_pane_snapshot_on_centered_tab(tmp_path: Path) -> None:
    sock = tmp_path / "herdr.sock"
    with FakeHerdrServer(sock, area_width=240) as server:
        client, store = _make_deps(server, tmp_path)
        cfg = Config(width=103)

        run_action("toggle", client, store, cfg, environ={})
        entry = store.load().tabs["w1:t1"]
        assert entry.left_spacer_id is not None
        assert entry.right_spacer_id is not None

        # Simulate an intermediate 2-pane layout.updated emitted while _open_spacers held the lock
        stale_snap = {
            "workspace_id": "w1",
            "tab_id": "w1:t1",
            "zoomed": False,
            "area": {"x": 0, "y": 0, "width": 240, "height": 50},
            "focused_pane_id": "w1:p1",
            "panes": [
                {
                    "pane_id": "w1:p1",
                    "focused": True,
                    "rect": {"x": 0, "y": 0, "width": 120, "height": 50},
                },
                {
                    "pane_id": entry.right_spacer_id,
                    "focused": False,
                    "rect": {"x": 120, "y": 0, "width": 120, "height": 50},
                },
            ],
            "splits": [],
        }
        env = _event_env("layout.updated", "layout_updated", {"layout": stale_snap})
        res = handle_event("layout.updated", client, store, cfg, environ=env)
        assert res.changed is False
        assert "w1:t1" in store.load().tabs
        assert len(server.state.panes) == 3


def test_layout_updated_ignores_stale_two_pane_snapshot_on_collapsed_tab(tmp_path: Path) -> None:
    sock = tmp_path / "herdr.sock"
    with FakeHerdrServer(sock, area_width=240) as server:
        client, store = _make_deps(server, tmp_path)
        cfg = Config(width=103)

        run_action("toggle", client, store, cfg, environ={})
        entry = store.load().tabs["w1:t1"]
        assert entry.right_spacer_id is not None

        # Narrow viewport collapses spacers to 1 pane
        server.state.set_viewport_width(80)
        snap = server.state.layout_snapshot(server.state.tabs["w1:t1"])
        handle_event(
            "layout.updated",
            client,
            store,
            cfg,
            environ=_event_env("layout.updated", "layout_updated", {"layout": snap}),
        )
        assert store.load().tabs["w1:t1"].collapsed is True

        # Delayed 2-pane layout.updated emitted during collapse must NOT drop the collapsed entry
        stale_snap = {
            "workspace_id": "w1",
            "tab_id": "w1:t1",
            "zoomed": False,
            "area": {"x": 0, "y": 0, "width": 80, "height": 50},
            "focused_pane_id": "w1:p1",
            "panes": [
                {
                    "pane_id": "w1:p1",
                    "focused": True,
                    "rect": {"x": 0, "y": 0, "width": 40, "height": 50},
                },
                {
                    "pane_id": entry.right_spacer_id,
                    "focused": False,
                    "rect": {"x": 40, "y": 0, "width": 40, "height": 50},
                },
            ],
            "splits": [],
        }
        res = handle_event(
            "layout.updated",
            client,
            store,
            cfg,
            environ=_event_env("layout.updated", "layout_updated", {"layout": stale_snap}),
        )
        assert res.changed is False
        assert store.load().tabs["w1:t1"].collapsed is True

        # Widening later still re-expands cleanly
        server.state.set_viewport_width(240)
        wide_snap = server.state.layout_snapshot(server.state.tabs["w1:t1"])
        res_wide = handle_event(
            "layout.updated",
            client,
            store,
            cfg,
            environ=_event_env("layout.updated", "layout_updated", {"layout": wide_snap}),
        )
        assert res_wide.changed is True
        assert store.load().tabs["w1:t1"].collapsed is False
        assert len(server.state.panes) == 3


def test_layout_updated_skips_when_zoomed(tmp_path: Path) -> None:
    sock = tmp_path / "herdr.sock"
    with FakeHerdrServer(sock, area_width=240) as server:
        client, store = _make_deps(server, tmp_path)
        cfg = Config(width=103)

        run_action("toggle", client, store, cfg, environ={})
        server.state.set_viewport_width(80)
        server.state.tabs["w1:t1"].zoomed = True
        snap = server.state.layout_snapshot(server.state.tabs["w1:t1"])
        env = _event_env("layout.updated", "layout_updated", {"layout": snap})

        res = handle_event("layout.updated", client, store, cfg, environ=env)
        assert res.changed is False
        assert store.load().tabs["w1:t1"].collapsed is False


def test_pane_created_auto_uncenters_on_user_split_but_ignores_spacers(tmp_path: Path) -> None:
    sock = tmp_path / "herdr.sock"
    with FakeHerdrServer(sock, area_width=240) as server:
        client, store = _make_deps(server, tmp_path)
        cfg = Config(width=103)

        run_action("toggle", client, store, cfg, environ={})
        entry = store.load().tabs["w1:t1"]
        assert entry.left_spacer_id is not None

        # Delayed pane_created for our own spacer is ignored
        spacer_ev = _event_env(
            "pane.created",
            "pane_created",
            {"pane": server.state.pane_info(server.state.panes[entry.left_spacer_id])},
        )
        res_spacer = handle_event("pane.created", client, store, cfg, environ=spacer_ev)
        assert res_spacer.changed is False
        assert "w1:t1" in store.load().tabs

        # User splits the centered pane -> spacers close automatically, user split stays intact
        new_pane = server.state.split_pane("w1:p1", direction="right", focus=True)
        split_ev = _event_env(
            "pane.created",
            "pane_created",
            {"pane": server.state.pane_info(new_pane)},
        )
        res_split = handle_event("pane.created", client, store, cfg, environ=split_ev)
        assert res_split.changed is True
        assert store.load().tabs == {}
        assert set(server.state.panes.keys()) == {"w1:p1", new_pane.pane_id}


def test_pane_exited_and_closed_clean_up_spacers(tmp_path: Path) -> None:
    sock = tmp_path / "herdr.sock"
    with FakeHerdrServer(sock, area_width=240) as server:
        client, store = _make_deps(server, tmp_path)
        cfg = Config(width=103)

        # Isolate pane from a 2-pane tab, then simulate center pane exiting
        p2 = server.state.split_pane("w1:p1", direction="right")
        client.request("pane.focus", {"pane_id": "w1:p1"})
        run_action("toggle", client, store, cfg, environ={})
        assert "w1:t2" in store.load().tabs
        entry = store.load().tabs["w1:t2"]

        client.request("pane.close", {"pane_id": "w1:p1"})
        ev = _event_env(
            "pane.exited",
            "pane_exited",
            {"pane_id": "w1:p1", "workspace_id": "w1"},
        )
        res = handle_event("pane.exited", client, store, cfg, environ=ev)
        assert res.changed is True
        assert store.load().tabs == {}
        assert entry.left_spacer_id not in server.state.panes
        assert entry.right_spacer_id not in server.state.panes
        assert server.state.focused_tab_id == "w1:t1"
        assert p2.pane_id in server.state.panes


def test_manual_spacer_close_uncenters_and_opts_out(tmp_path: Path) -> None:
    sock = tmp_path / "herdr.sock"
    with FakeHerdrServer(sock, area_width=240) as server:
        client, store = _make_deps(server, tmp_path)
        cfg = Config(width=103)

        run_action("toggle", client, store, cfg, environ={})
        entry = store.load().tabs["w1:t1"]
        assert entry.left_spacer_id is not None
        assert entry.right_spacer_id is not None

        client.request("plugin.pane.close", {"pane_id": entry.left_spacer_id})
        ev = _event_env(
            "pane.closed",
            "pane_closed",
            {"pane_id": entry.left_spacer_id, "workspace_id": "w1"},
        )
        res = handle_event("pane.closed", client, store, cfg, environ=ev)
        assert res.changed is True
        assert store.load().tabs == {}
        assert "w1:t1" in store.load().opted_out_tabs
        assert entry.right_spacer_id not in server.state.panes
        assert "w1:p1" in server.state.panes


def test_default_true_auto_centers_and_respects_manual_opt_out(tmp_path: Path) -> None:
    sock = tmp_path / "herdr.sock"
    with FakeHerdrServer(sock, area_width=240) as server:
        client, store = _make_deps(server, tmp_path)
        cfg = Config(width=103, default=True)

        tab_id, pane_id = server.state.create_tab("w1", focus=True)

        # Both tab.created and pane.created arrive for the new tab -> centered once, idempotently
        tab_ev = _event_env(
            "tab.created",
            "tab_created",
            {"tab": {"tab_id": tab_id, "workspace_id": "w1", "number": 2}},
        )
        r1 = handle_event("tab.created", client, store, cfg, environ=tab_ev)
        assert r1.changed is True
        assert tab_id in store.load().tabs

        pane_ev = _event_env(
            "pane.created",
            "pane_created",
            {"pane": server.state.pane_info(server.state.panes[pane_id])},
        )
        r2 = handle_event("pane.created", client, store, cfg, environ=pane_ev)
        assert r2.changed is False
        assert len([p for p in server.state.panes.values() if p.tab_id == tab_id]) == 3

        # User manually uncenters -> opted out; subsequent events do not re-center
        run_action("off", client, store, cfg, environ={})
        assert tab_id in store.load().opted_out_tabs
        assert tab_id not in store.load().tabs

        r3 = handle_event("tab.created", client, store, cfg, environ=tab_ev)
        assert r3.changed is False
        assert tab_id not in store.load().tabs

        # tab.closed cleans opt-out set
        close_ev = _event_env("tab.closed", "tab_closed", {"tab_id": tab_id, "workspace_id": "w1"})
        handle_event("tab.closed", client, store, cfg, environ=close_ev)
        assert tab_id not in store.load().opted_out_tabs


def test_concurrent_event_burst_is_serialized_cleanly(tmp_path: Path) -> None:
    sock = tmp_path / "herdr.sock"
    with FakeHerdrServer(sock, area_width=240) as server:
        client, store = _make_deps(server, tmp_path)
        cfg = Config(width=103)

        run_action("toggle", client, store, cfg, environ={})
        entry = store.load().tabs["w1:t1"]
        assert entry.left_spacer_id is not None

        server.state.set_viewport_width(280)
        snap = server.state.layout_snapshot(server.state.tabs["w1:t1"])
        errors: list[Exception] = []

        def fire_layout() -> None:
            try:
                env = _event_env("layout.updated", "layout_updated", {"layout": snap})
                handle_event("layout.updated", client, store, cfg, environ=env)
            except Exception as exc:  # pragma: no cover
                errors.append(exc)

        def fire_focus() -> None:
            try:
                assert entry.left_spacer_id is not None
                env = _event_env(
                    "pane.focused",
                    "pane_focused",
                    {"pane_id": entry.left_spacer_id, "workspace_id": "w1"},
                )
                handle_event("pane.focused", client, store, cfg, environ=env)
            except Exception as exc:  # pragma: no cover
                errors.append(exc)

        threads = [
            threading.Thread(target=fire_layout if i % 2 == 0 else fire_focus) for i in range(10)
        ]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        assert not errors
        assert "w1:t1" in store.load().tabs
        assert server.state.tabs["w1:t1"].focused_pane_id == "w1:p1"
