"""Per-session persistent state with file locking and atomic JSON writes."""

from __future__ import annotations

import fcntl
import hashlib
import json
import os
import tempfile
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal

SplitDirection = Literal["right", "down"]
STATE_VERSION = 1


@dataclass(frozen=True)
class SplitRatioRecord:
    """One split node's tree path and ratio."""

    path: tuple[bool, ...]
    ratio: float


@dataclass(frozen=True)
class IsolationOrigin:
    """Original tab context for a pane isolated from a multi-pane tab."""

    original_tab_id: str
    original_workspace_id: str
    neighbor_pane_id: str
    fallback_sibling_ids: tuple[str, ...]
    split_direction: SplitDirection
    was_first: bool
    parent_ratio: float
    saved_splits: tuple[SplitRatioRecord, ...]


@dataclass(frozen=True)
class CenteredTab:
    """Active centering state for one Herdr tab."""

    tab_id: str
    workspace_id: str
    center_pane_id: str
    left_spacer_id: str | None
    right_spacer_id: str | None
    target_width: int
    collapsed: bool = False
    isolation: IsolationOrigin | None = None


@dataclass
class SessionState:
    """All tracked centering state for one Herdr server session."""

    version: int = STATE_VERSION
    tabs: dict[str, CenteredTab] = field(default_factory=dict)
    opted_out_tabs: set[str] = field(default_factory=set)
    updated_at: str = ""


def runtime_state_dir(environ: Mapping[str, str] | None = None) -> Path:
    """Resolve the runtime directory for state JSON and flock files."""
    env = os.environ if environ is None else environ
    explicit = env.get("HERDR_CENTER_STATE_DIR")
    if explicit:
        return Path(explicit).expanduser()

    xdg_runtime = env.get("XDG_RUNTIME_DIR")
    if xdg_runtime:
        return Path(xdg_runtime) / "herdr-center"

    uid = os.getuid()
    run_user = Path(f"/run/user/{uid}")
    if run_user.is_dir() and os.access(run_user, os.W_OK):
        return run_user / "herdr-center"

    return Path(tempfile.gettempdir()) / f"herdr-center-{uid}"


def session_key(socket_path: str) -> str:
    """Return a filesystem-safe deterministic key for a Herdr socket path."""
    digest = hashlib.sha256(socket_path.encode("utf-8")).hexdigest()
    return f"session-{digest[:16]}"


def _serialize_isolation(origin: IsolationOrigin) -> dict[str, Any]:
    return {
        "original_tab_id": origin.original_tab_id,
        "original_workspace_id": origin.original_workspace_id,
        "neighbor_pane_id": origin.neighbor_pane_id,
        "fallback_sibling_ids": list(origin.fallback_sibling_ids),
        "split_direction": origin.split_direction,
        "was_first": origin.was_first,
        "parent_ratio": origin.parent_ratio,
        "saved_splits": [
            {"path": list(record.path), "ratio": record.ratio} for record in origin.saved_splits
        ],
    }


def _deserialize_isolation(raw: object) -> IsolationOrigin | None:
    if not isinstance(raw, dict):
        return None
    direction_raw = raw.get("split_direction")
    direction: SplitDirection = "down" if direction_raw == "down" else "right"

    saved_raw = raw.get("saved_splits")
    saved_splits: list[SplitRatioRecord] = []
    if isinstance(saved_raw, list):
        for item in saved_raw:
            if not isinstance(item, dict):
                continue
            path_raw = item.get("path")
            ratio_raw = item.get("ratio")
            if not isinstance(path_raw, list) or not isinstance(ratio_raw, int | float):
                continue
            path_tuple = tuple(bool(step) for step in path_raw)
            saved_splits.append(SplitRatioRecord(path=path_tuple, ratio=float(ratio_raw)))

    fallbacks_raw = raw.get("fallback_sibling_ids")
    fallbacks = (
        tuple(str(item) for item in fallbacks_raw if isinstance(item, str))
        if isinstance(fallbacks_raw, list)
        else ()
    )

    original_tab_id = raw.get("original_tab_id")
    original_workspace_id = raw.get("original_workspace_id")
    neighbor_pane_id = raw.get("neighbor_pane_id")
    parent_ratio = raw.get("parent_ratio")
    if (
        not isinstance(original_tab_id, str)
        or not isinstance(original_workspace_id, str)
        or not isinstance(neighbor_pane_id, str)
        or not isinstance(parent_ratio, int | float)
    ):
        return None

    return IsolationOrigin(
        original_tab_id=original_tab_id,
        original_workspace_id=original_workspace_id,
        neighbor_pane_id=neighbor_pane_id,
        fallback_sibling_ids=fallbacks,
        split_direction=direction,
        was_first=bool(raw.get("was_first", False)),
        parent_ratio=float(parent_ratio),
        saved_splits=tuple(saved_splits),
    )


def _serialize_tab(tab: CenteredTab) -> dict[str, Any]:
    return {
        "tab_id": tab.tab_id,
        "workspace_id": tab.workspace_id,
        "center_pane_id": tab.center_pane_id,
        "left_spacer_id": tab.left_spacer_id,
        "right_spacer_id": tab.right_spacer_id,
        "target_width": tab.target_width,
        "collapsed": tab.collapsed,
        "isolation": _serialize_isolation(tab.isolation) if tab.isolation is not None else None,
    }


def _deserialize_tab(raw: object) -> CenteredTab | None:
    if not isinstance(raw, dict):
        return None
    tab_id = raw.get("tab_id")
    workspace_id = raw.get("workspace_id")
    center_pane_id = raw.get("center_pane_id")
    target_width = raw.get("target_width")
    if (
        not isinstance(tab_id, str)
        or not isinstance(workspace_id, str)
        or not isinstance(center_pane_id, str)
        or not isinstance(target_width, int)
        or isinstance(target_width, bool)
    ):
        return None

    left_raw = raw.get("left_spacer_id")
    right_raw = raw.get("right_spacer_id")
    left_spacer_id = left_raw if isinstance(left_raw, str) else None
    right_spacer_id = right_raw if isinstance(right_raw, str) else None
    isolation = _deserialize_isolation(raw.get("isolation"))

    return CenteredTab(
        tab_id=tab_id,
        workspace_id=workspace_id,
        center_pane_id=center_pane_id,
        left_spacer_id=left_spacer_id,
        right_spacer_id=right_spacer_id,
        target_width=target_width,
        collapsed=bool(raw.get("collapsed", False)),
        isolation=isolation,
    )


class StateStore:
    """Flock-serialized, atomically written JSON state store for one session."""

    def __init__(self, directory: Path, key: str) -> None:
        self._directory = directory
        self._key = key
        self._state_path = directory / f"{key}.json"
        self._lock_path = directory / f"{key}.lock"

    @property
    def state_path(self) -> Path:
        """Return the path to the session's state JSON file."""
        return self._state_path

    @property
    def lock_path(self) -> Path:
        """Return the path to the session's advisory lock file."""
        return self._lock_path

    @contextmanager
    def locked(self) -> Iterator[None]:
        """Acquire an exclusive advisory lock around state and Herdr mutations."""
        self._directory.mkdir(parents=True, exist_ok=True)
        with self._lock_path.open("a+", encoding="utf-8") as lock_file:
            fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)

    def load(self) -> SessionState:
        """Load session state, returning a clean state if missing or unreadable."""
        if not self._state_path.exists():
            return SessionState()

        try:
            raw_text = self._state_path.read_text(encoding="utf-8")
            data = json.loads(raw_text)
        except (OSError, json.JSONDecodeError):
            return SessionState()

        if not isinstance(data, dict):
            return SessionState()

        tabs: dict[str, CenteredTab] = {}
        tabs_raw = data.get("tabs")
        if isinstance(tabs_raw, dict):
            for tab_id, entry_raw in tabs_raw.items():
                if not isinstance(tab_id, str):
                    continue
                entry = _deserialize_tab(entry_raw)
                if entry is not None:
                    tabs[tab_id] = entry

        opted_raw = data.get("opted_out_tabs")
        opted_out = (
            {str(item) for item in opted_raw if isinstance(item, str)}
            if isinstance(opted_raw, list)
            else set()
        )

        updated_raw = data.get("updated_at")
        updated_at = updated_raw if isinstance(updated_raw, str) else ""

        return SessionState(
            version=STATE_VERSION,
            tabs=tabs,
            opted_out_tabs=opted_out,
            updated_at=updated_at,
        )

    def save(self, state: SessionState) -> None:
        """Persist session state atomically via temp file + Path.replace()."""
        self._directory.mkdir(parents=True, exist_ok=True)
        state.updated_at = datetime.now(UTC).isoformat(timespec="seconds")
        payload = {
            "version": STATE_VERSION,
            "updated_at": state.updated_at,
            "tabs": {tab_id: _serialize_tab(tab) for tab_id, tab in sorted(state.tabs.items())},
            "opted_out_tabs": sorted(state.opted_out_tabs),
        }
        serialized = json.dumps(payload, indent=2, sort_keys=True) + "\n"

        tmp_path: Path | None = None
        try:
            with tempfile.NamedTemporaryFile(
                mode="w",
                encoding="utf-8",
                dir=self._directory,
                prefix=f".{self._key}.",
                suffix=".tmp",
                delete=False,
            ) as tmp_file:
                tmp_path = Path(tmp_file.name)
                tmp_file.write(serialized)
                tmp_file.flush()
                os.fsync(tmp_file.fileno())
            tmp_path.replace(self._state_path)
            tmp_path = None
        finally:
            if tmp_path is not None and tmp_path.exists():
                tmp_path.unlink(missing_ok=True)
