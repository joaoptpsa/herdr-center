"""Tests for flock-serialized atomic session state persistence."""

from __future__ import annotations

import threading
import time
from pathlib import Path

from herdr_center.state import (
    CenteredTab,
    IsolationOrigin,
    SessionState,
    SplitRatioRecord,
    StateStore,
    runtime_state_dir,
    session_key,
)


def test_state_round_trip(tmp_path: Path) -> None:
    store = StateStore(tmp_path, session_key("/tmp/herdr.sock"))
    origin = IsolationOrigin(
        original_tab_id="w1:t1",
        original_workspace_id="w1",
        neighbor_pane_id="w1:p2",
        fallback_sibling_ids=("w1:p3",),
        split_direction="down",
        was_first=True,
        parent_ratio=0.35,
        saved_splits=(
            SplitRatioRecord(path=(), ratio=0.35),
            SplitRatioRecord(path=(True,), ratio=0.6),
        ),
    )
    entry = CenteredTab(
        tab_id="w1:t2",
        workspace_id="w1",
        center_pane_id="w1:p1",
        left_spacer_id="w1:p4",
        right_spacer_id="w1:p5",
        target_width=103,
        collapsed=False,
        isolation=origin,
    )
    state = SessionState(tabs={"w1:t2": entry}, opted_out_tabs={"w1:t9"})

    with store.locked():
        store.save(state)
        loaded = store.load()

    assert loaded.tabs == {"w1:t2": entry}
    assert loaded.opted_out_tabs == {"w1:t9"}
    assert loaded.updated_at.endswith("+00:00")


def test_corrupt_state_recovers_cleanly(tmp_path: Path) -> None:
    store = StateStore(tmp_path, "session-corrupt")
    store.state_path.write_text("{truncated json", encoding="utf-8")
    loaded = store.load()
    assert loaded.tabs == {}
    assert loaded.opted_out_tabs == set()


def test_concurrent_flock_updates_never_lose_writes(tmp_path: Path) -> None:
    store = StateStore(tmp_path, "session-race")
    workers = 8
    errors: list[Exception] = []

    def worker(idx: int) -> None:
        try:
            with store.locked():
                state = store.load()
                time.sleep(0.01)
                state.opted_out_tabs.add(f"w1:t{idx}")
                store.save(state)
        except Exception as exc:  # pragma: no cover
            errors.append(exc)

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(workers)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert not errors
    final = store.load()
    assert final.opted_out_tabs == {f"w1:t{i}" for i in range(workers)}


def test_runtime_state_dir_precedence(tmp_path: Path) -> None:
    assert runtime_state_dir({"HERDR_CENTER_STATE_DIR": str(tmp_path / "explicit")}) == (
        tmp_path / "explicit"
    )
    assert runtime_state_dir({"XDG_RUNTIME_DIR": str(tmp_path / "xdg")}) == (
        tmp_path / "xdg" / "herdr-center"
    )
    key_a = session_key("/tmp/a/herdr.sock")
    key_b = session_key("/tmp/b/herdr.sock")
    assert key_a != key_b
