"""Core centering engine, BSP ratio math, multi-pane isolation, and event hooks."""

from __future__ import annotations

import contextlib
import json
import os
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from typing import Any

from herdr_center import PLUGIN_ID, SPACER_ENTRYPOINT
from herdr_center.client import HerdrApiError, HerdrClient
from herdr_center.config import MIN_WIDTH, Config
from herdr_center.state import (
    CenteredTab,
    IsolationOrigin,
    SessionState,
    SplitDirection,
    SplitRatioRecord,
    StateStore,
)

MIN_SPLIT_RATIO = 0.1
MAX_SPLIT_RATIO = 0.9
RATIO_EPSILON = 0.005


@dataclass(frozen=True)
class ActionOutcome:
    """Summary of what an action or event handler did."""

    action: str
    changed: bool
    detail: str


def clamp_ratio(ratio: float) -> float:
    """Clamp a BSP split ratio to Herdr 0.9.5's supported [0.1, 0.9] range."""
    if ratio < MIN_SPLIT_RATIO:
        return MIN_SPLIT_RATIO
    if ratio > MAX_SPLIT_RATIO:
        return MAX_SPLIT_RATIO
    return ratio


def should_collapse(area_width: int, target_width: int) -> bool:
    """Return True when the viewport is too narrow to hold spacers around target_width."""
    return area_width <= target_width


def compute_split_ratios(area_width: int, target_width: int) -> tuple[float, float]:
    """Compute (outer_ratio, inner_ratio) for split(split(left, center), right).

    When area_width <= target_width (or non-positive), returns clamped boundary ratios
    so callers never divide by zero or send out-of-range ratios.
    """
    if area_width <= 0 or area_width <= target_width:
        return MAX_SPLIT_RATIO, MIN_SPLIT_RATIO

    outer_raw = (area_width + target_width) / (2.0 * area_width)
    inner_raw = (area_width - target_width) / (area_width + target_width)
    outer_ratio = clamp_ratio(outer_raw)
    inner_ratio = clamp_ratio(inner_raw)
    return outer_ratio, inner_ratio


def _as_dict(value: object) -> dict[str, Any]:
    if isinstance(value, dict):
        return value
    return {}


def _as_list(value: object) -> list[Any]:
    if isinstance(value, list):
        return value
    return []


def _node_at_path(root: Mapping[str, Any], path: Sequence[bool]) -> Mapping[str, Any] | None:
    current: Mapping[str, Any] = root
    for go_second in path:
        if current.get("type") != "split":
            return None
        key = "second" if go_second else "first"
        child = current.get(key)
        if not isinstance(child, dict):
            return None
        current = child
    return current


def current_split_ratio(root: Mapping[str, Any], path: Sequence[bool]) -> float | None:
    """Return the split ratio at `path`, or None if `path` does not point to a split."""
    node = _node_at_path(root, path)
    if node is None or node.get("type") != "split":
        return None
    ratio = node.get("ratio")
    if isinstance(ratio, int | float) and not isinstance(ratio, bool):
        return float(ratio)
    return None


def extract_split_ratios(
    root: Mapping[str, Any],
    prefix: tuple[bool, ...] = (),
) -> tuple[SplitRatioRecord, ...]:
    """Collect every split node's (path, ratio) in pre-order (parent before children)."""
    if root.get("type") != "split":
        return ()

    ratio_raw = root.get("ratio")
    records: list[SplitRatioRecord] = []
    if isinstance(ratio_raw, int | float) and not isinstance(ratio_raw, bool):
        records.append(SplitRatioRecord(path=prefix, ratio=float(ratio_raw)))

    first = root.get("first")
    if isinstance(first, dict):
        records.extend(extract_split_ratios(first, (*prefix, False)))

    second = root.get("second")
    if isinstance(second, dict):
        records.extend(extract_split_ratios(second, (*prefix, True)))

    return tuple(records)


def _collect_leaf_ids(node: Mapping[str, Any]) -> list[str]:
    if node.get("type") == "pane":
        pane_id = node.get("pane_id")
        return [pane_id] if isinstance(pane_id, str) and pane_id else []
    if node.get("type") != "split":
        return []
    leaves: list[str] = []
    first = node.get("first")
    if isinstance(first, dict):
        leaves.extend(_collect_leaf_ids(first))
    second = node.get("second")
    if isinstance(second, dict):
        leaves.extend(_collect_leaf_ids(second))
    return leaves


def _edge_leaf_id(node: Mapping[str, Any], prefer_first: bool) -> str | None:
    current: Mapping[str, Any] = node
    while current.get("type") == "split":
        key = "first" if prefer_first else "second"
        child = current.get(key)
        if not isinstance(child, dict):
            return None
        current = child
    pane_id = current.get("pane_id")
    if isinstance(pane_id, str) and pane_id:
        return pane_id
    return None


def _find_parent_split(
    node: Mapping[str, Any],
    pane_id: str,
) -> tuple[Mapping[str, Any], bool] | None:
    if node.get("type") != "split":
        return None

    first = node.get("first")
    if isinstance(first, dict) and first.get("type") == "pane" and first.get("pane_id") == pane_id:
        return node, True

    second = node.get("second")
    if (
        isinstance(second, dict)
        and second.get("type") == "pane"
        and second.get("pane_id") == pane_id
    ):
        return node, False

    if isinstance(first, dict):
        found = _find_parent_split(first, pane_id)
        if found is not None:
            return found
    if isinstance(second, dict):
        return _find_parent_split(second, pane_id)
    return None


def build_isolation_origin(
    root: Mapping[str, Any],
    pane_id: str,
    original_tab_id: str,
    original_workspace_id: str,
) -> IsolationOrigin | None:
    """Capture enough pre-isolation layout context to restore `pane_id` to its original tab."""
    found = _find_parent_split(root, pane_id)
    if found is None:
        return None

    parent, was_first = found
    sibling_key = "second" if was_first else "first"
    sibling = parent.get(sibling_key)
    if not isinstance(sibling, dict):
        return None

    neighbor_id = _edge_leaf_id(sibling, prefer_first=was_first)
    if neighbor_id is None:
        return None

    all_leaves = _collect_leaf_ids(root)
    fallbacks = tuple(lid for lid in all_leaves if lid not in (pane_id, neighbor_id))
    direction_raw = parent.get("direction")
    direction: SplitDirection = "down" if direction_raw == "down" else "right"
    ratio_raw = parent.get("ratio")
    parent_ratio = float(ratio_raw) if isinstance(ratio_raw, int | float) else 0.5
    saved_splits = extract_split_ratios(root)

    return IsolationOrigin(
        original_tab_id=original_tab_id,
        original_workspace_id=original_workspace_id,
        neighbor_pane_id=neighbor_id,
        fallback_sibling_ids=fallbacks,
        split_direction=direction,
        was_first=was_first,
        parent_ratio=parent_ratio,
        saved_splits=saved_splits,
    )


def has_expected_centered_tree(
    root: Mapping[str, Any],
    left_spacer_id: str,
    center_pane_id: str,
    right_spacer_id: str,
) -> bool:
    """Return True when `root` has the exact 3-pane centered BSP structure."""
    if root.get("type") != "split" or root.get("direction") != "right":
        return False
    inner = root.get("first")
    right = root.get("second")
    if not isinstance(inner, dict) or not isinstance(right, dict):
        return False
    if right.get("type") != "pane" or right.get("pane_id") != right_spacer_id:
        return False
    if inner.get("type") != "split" or inner.get("direction") != "right":
        return False
    left = inner.get("first")
    center = inner.get("second")
    if not isinstance(left, dict) or not isinstance(center, dict):
        return False
    left_ok = left.get("type") == "pane" and left.get("pane_id") == left_spacer_id
    center_ok = center.get("type") == "pane" and center.get("pane_id") == center_pane_id
    return left_ok and center_ok


def _close_pane_safe(client: HerdrClient, pane_id: str | None) -> None:
    if not pane_id:
        return
    try:
        client.request("plugin.pane.close", {"pane_id": pane_id})
        return
    except HerdrApiError:
        pass
    with contextlib.suppress(HerdrApiError):
        client.request("pane.close", {"pane_id": pane_id})


def _focus_pane_safe(client: HerdrClient, pane_id: str) -> bool:
    try:
        client.request("pane.focus", {"pane_id": pane_id})
        return True
    except HerdrApiError:
        return False


def _list_panes(client: HerdrClient, workspace_id: str | None = None) -> list[dict[str, Any]]:
    params: dict[str, Any] = {}
    if workspace_id:
        params["workspace_id"] = workspace_id
    result = client.request("pane.list", params)
    raw_panes = _as_list(result.get("panes"))
    return [pane for pane in raw_panes if isinstance(pane, dict)]


def _pane_layout_snapshot(client: HerdrClient, pane_id: str | None = None) -> dict[str, Any]:
    params: dict[str, Any] = {"pane_id": pane_id} if pane_id else {}
    result = client.request("pane.layout", params)
    return _as_dict(result.get("layout"))


def _export_layout_root(client: HerdrClient, tab_id: str) -> dict[str, Any]:
    result = client.request("layout.export", {"tab_id": tab_id})
    layout = _as_dict(result.get("layout"))
    return _as_dict(layout.get("root"))


def _extract_area_width(snapshot: Mapping[str, Any]) -> int:
    area = snapshot.get("area")
    if not isinstance(area, dict):
        return 0
    width = area.get("width")
    if isinstance(width, int) and not isinstance(width, bool):
        return width
    return 0


def _resolve_focused_pane_id(
    client: HerdrClient,
    environ: Mapping[str, str],
) -> str:
    raw_context = environ.get("HERDR_PLUGIN_CONTEXT_JSON", "")
    if raw_context:
        try:
            context = json.loads(raw_context)
        except json.JSONDecodeError:
            context = {}
        if isinstance(context, dict):
            pane_id = context.get("focused_pane_id")
            if isinstance(pane_id, str) and pane_id:
                return pane_id

    env_pane = environ.get("HERDR_PANE_ID")
    if env_pane:
        return env_pane

    snapshot = _pane_layout_snapshot(client)
    focused = snapshot.get("focused_pane_id")
    if isinstance(focused, str) and focused:
        return focused

    raise RuntimeError("could not determine the focused pane")


def _find_entry_by_spacer(state: SessionState, pane_id: str) -> CenteredTab | None:
    for entry in state.tabs.values():
        if pane_id in (entry.left_spacer_id, entry.right_spacer_id):
            return entry
    return None


def _find_entry_by_pane(state: SessionState, pane_id: str) -> CenteredTab | None:
    for entry in state.tabs.values():
        if pane_id in (entry.center_pane_id, entry.left_spacer_id, entry.right_spacer_id):
            return entry
    return None


def _reconcile_state(
    client: HerdrClient,
    state: SessionState,
    live_panes: Sequence[Mapping[str, Any]],
) -> bool:
    live_pane_ids = {
        str(pane["pane_id"]) for pane in live_panes if isinstance(pane.get("pane_id"), str)
    }
    live_tab_ids = {
        str(pane["tab_id"]) for pane in live_panes if isinstance(pane.get("tab_id"), str)
    }
    changed = False

    for tab_id, entry in list(state.tabs.items()):
        center_alive = entry.center_pane_id in live_pane_ids
        if not center_alive:
            _close_pane_safe(client, entry.left_spacer_id)
            _close_pane_safe(client, entry.right_spacer_id)
            del state.tabs[tab_id]
            changed = True
            continue

        if entry.collapsed:
            continue

        left_alive = entry.left_spacer_id is not None and entry.left_spacer_id in live_pane_ids
        right_alive = entry.right_spacer_id is not None and entry.right_spacer_id in live_pane_ids
        if not left_alive or not right_alive:
            _close_pane_safe(client, entry.left_spacer_id)
            _close_pane_safe(client, entry.right_spacer_id)
            del state.tabs[tab_id]
            changed = True

    stale_opt_outs = state.opted_out_tabs - live_tab_ids
    if stale_opt_outs:
        state.opted_out_tabs.difference_update(stale_opt_outs)
        changed = True

    return changed


def _apply_ratios_if_needed(
    client: HerdrClient,
    tab_id: str,
    outer_ratio: float,
    inner_ratio: float,
    root: Mapping[str, Any] | None = None,
) -> bool:
    tree = _export_layout_root(client, tab_id) if root is None else root
    cur_outer = current_split_ratio(tree, ())
    cur_inner = current_split_ratio(tree, (False,))
    changed = False

    if cur_outer is None or abs(cur_outer - outer_ratio) > RATIO_EPSILON:
        client.request(
            "layout.set_split_ratio",
            {"tab_id": tab_id, "path": [], "ratio": outer_ratio},
        )
        changed = True

    if cur_inner is None or abs(cur_inner - inner_ratio) > RATIO_EPSILON:
        client.request(
            "layout.set_split_ratio",
            {"tab_id": tab_id, "path": [False], "ratio": inner_ratio},
        )
        changed = True

    return changed


def _open_spacers(
    client: HerdrClient,
    center_pane_id: str,
    tab_id: str,
    area_width: int,
    target_width: int,
) -> tuple[str, str]:
    right_id: str | None = None
    left_id: str | None = None
    try:
        right_res = client.request(
            "plugin.pane.open",
            {
                "plugin_id": PLUGIN_ID,
                "entrypoint": SPACER_ENTRYPOINT,
                "placement": "split",
                "direction": "right",
                "target_pane_id": center_pane_id,
                "focus": False,
            },
        )
        right_id = str(_as_dict(_as_dict(right_res.get("plugin_pane")).get("pane"))["pane_id"])

        left_res = client.request(
            "plugin.pane.open",
            {
                "plugin_id": PLUGIN_ID,
                "entrypoint": SPACER_ENTRYPOINT,
                "placement": "split",
                "direction": "right",
                "target_pane_id": center_pane_id,
                "focus": False,
            },
        )
        left_id = str(_as_dict(_as_dict(left_res.get("plugin_pane")).get("pane"))["pane_id"])

        client.request(
            "pane.swap",
            {"source_pane_id": center_pane_id, "target_pane_id": left_id},
        )
        outer_ratio, inner_ratio = compute_split_ratios(area_width, target_width)
        client.request(
            "layout.set_split_ratio",
            {"tab_id": tab_id, "path": [], "ratio": outer_ratio},
        )
        client.request(
            "layout.set_split_ratio",
            {"tab_id": tab_id, "path": [False], "ratio": inner_ratio},
        )
        _focus_pane_safe(client, center_pane_id)
        return left_id, right_id
    except Exception:
        _close_pane_safe(client, left_id)
        _close_pane_safe(client, right_id)
        raise


def _center_single_pane(
    client: HerdrClient,
    state: SessionState,
    pane_id: str,
    tab_id: str,
    workspace_id: str,
    target_width: int,
    isolation: IsolationOrigin | None = None,
) -> CenteredTab:
    snapshot = _pane_layout_snapshot(client, pane_id)
    area_width = _extract_area_width(snapshot)

    if should_collapse(area_width, target_width):
        entry = CenteredTab(
            tab_id=tab_id,
            workspace_id=workspace_id,
            center_pane_id=pane_id,
            left_spacer_id=None,
            right_spacer_id=None,
            target_width=target_width,
            collapsed=True,
            isolation=isolation,
        )
        state.tabs[tab_id] = entry
        state.opted_out_tabs.discard(tab_id)
        return entry

    left_id, right_id = _open_spacers(client, pane_id, tab_id, area_width, target_width)
    entry = CenteredTab(
        tab_id=tab_id,
        workspace_id=workspace_id,
        center_pane_id=pane_id,
        left_spacer_id=left_id,
        right_spacer_id=right_id,
        target_width=target_width,
        collapsed=False,
        isolation=isolation,
    )
    state.tabs[tab_id] = entry
    state.opted_out_tabs.discard(tab_id)
    return entry


def _restore_isolated_pane(
    client: HerdrClient,
    center_pane_id: str,
    origin: IsolationOrigin,
) -> tuple[bool, str]:
    live_panes = _list_panes(client, origin.original_workspace_id)
    surviving = [
        str(pane["pane_id"])
        for pane in live_panes
        if pane.get("tab_id") == origin.original_tab_id and isinstance(pane.get("pane_id"), str)
    ]
    if not surviving:
        return False, center_pane_id

    target_pane_id = _pick_restore_target(origin, surviving)
    # pane.swap exchanges leaves in place without inverting ratio, so parent_ratio
    # applies directly whether the restored pane ends up first or second.
    initial_ratio = clamp_ratio(origin.parent_ratio)

    move_res = client.request(
        "pane.move",
        {
            "pane_id": center_pane_id,
            "destination": {
                "type": "tab",
                "tab_id": origin.original_tab_id,
                "target_pane_id": target_pane_id,
                "split": origin.split_direction,
                "ratio": initial_ratio,
            },
            "focus": True,
        },
    )
    moved_pane = _as_dict(_as_dict(move_res.get("move_result")).get("pane"))
    restored_id = str(moved_pane.get("pane_id") or center_pane_id)

    if origin.was_first:
        client.request(
            "pane.swap",
            {"source_pane_id": target_pane_id, "target_pane_id": restored_id},
        )

    _restore_saved_split_ratios(client, origin.original_tab_id, origin.saved_splits)
    _focus_pane_safe(client, restored_id)
    return True, restored_id


def _pick_restore_target(origin: IsolationOrigin, surviving: Sequence[str]) -> str:
    surviving_set = set(surviving)
    if origin.neighbor_pane_id in surviving_set:
        return origin.neighbor_pane_id
    for candidate in origin.fallback_sibling_ids:
        if candidate in surviving_set:
            return candidate
    return surviving[0]


def _restore_saved_split_ratios(
    client: HerdrClient,
    tab_id: str,
    saved_splits: Sequence[SplitRatioRecord],
) -> None:
    if not saved_splits:
        return
    root = _export_layout_root(client, tab_id)
    for record in saved_splits:
        if current_split_ratio(root, record.path) is None:
            continue
        try:
            client.request(
                "layout.set_split_ratio",
                {
                    "tab_id": tab_id,
                    "path": list(record.path),
                    "ratio": clamp_ratio(record.ratio),
                },
            )
        except HerdrApiError:
            continue


def _uncenter_tab(
    client: HerdrClient,
    state: SessionState,
    tab_id: str,
    *,
    record_opt_out: bool,
    restore_isolation: bool,
) -> ActionOutcome:
    entry = state.tabs.pop(tab_id, None)
    if entry is None:
        return ActionOutcome(action="off", changed=False, detail=f"tab {tab_id} is not centered")

    _close_pane_safe(client, entry.left_spacer_id)
    _close_pane_safe(client, entry.right_spacer_id)

    if restore_isolation and entry.isolation is not None:
        restored, restored_id = _restore_isolated_pane(
            client, entry.center_pane_id, entry.isolation
        )
        if restored:
            if record_opt_out:
                state.opted_out_tabs.add(entry.isolation.original_tab_id)
            return ActionOutcome(
                action="off",
                changed=True,
                detail=f"restored {restored_id} to tab {entry.isolation.original_tab_id}",
            )

    if record_opt_out:
        state.opted_out_tabs.add(tab_id)
    _focus_pane_safe(client, entry.center_pane_id)
    return ActionOutcome(action="off", changed=True, detail=f"uncentered tab {tab_id}")


def _fit_entry(
    client: HerdrClient,
    state: SessionState,
    entry: CenteredTab,
    snapshot: Mapping[str, Any] | None = None,
) -> tuple[bool, str]:
    layout = _pane_layout_snapshot(client, entry.center_pane_id) if snapshot is None else snapshot
    if bool(layout.get("zoomed", False)):
        return False, "skipped fit while zoomed"

    area_width = _extract_area_width(layout)
    if should_collapse(area_width, entry.target_width):
        if entry.collapsed:
            return False, "already collapsed for narrow viewport"
        _close_pane_safe(client, entry.left_spacer_id)
        _close_pane_safe(client, entry.right_spacer_id)
        state.tabs[entry.tab_id] = replace(
            entry,
            left_spacer_id=None,
            right_spacer_id=None,
            collapsed=True,
        )
        _focus_pane_safe(client, entry.center_pane_id)
        return True, f"collapsed spacers at viewport width {area_width}"

    if entry.collapsed:
        left_id, right_id = _open_spacers(
            client,
            entry.center_pane_id,
            entry.tab_id,
            area_width,
            entry.target_width,
        )
        state.tabs[entry.tab_id] = replace(
            entry,
            left_spacer_id=left_id,
            right_spacer_id=right_id,
            collapsed=False,
        )
        return True, f"expanded spacers to target width {entry.target_width}"

    if entry.left_spacer_id is None or entry.right_spacer_id is None:
        del state.tabs[entry.tab_id]
        return True, "removed incomplete centering entry"

    root = _export_layout_root(client, entry.tab_id)
    if not has_expected_centered_tree(
        root, entry.left_spacer_id, entry.center_pane_id, entry.right_spacer_id
    ):
        _close_pane_safe(client, entry.left_spacer_id)
        _close_pane_safe(client, entry.right_spacer_id)
        del state.tabs[entry.tab_id]
        return True, "layout changed externally; uncentered tab"

    outer_ratio, inner_ratio = compute_split_ratios(area_width, entry.target_width)
    applied = _apply_ratios_if_needed(client, entry.tab_id, outer_ratio, inner_ratio, root=root)
    if applied:
        return True, f"fitted tab {entry.tab_id} to width {entry.target_width}"
    return False, f"tab {entry.tab_id} already fitted"


def _resolve_active_context(
    client: HerdrClient,
    state: SessionState,
    live_panes: Sequence[Mapping[str, Any]],
    environ: Mapping[str, str],
) -> tuple[str, str, str]:
    pane_id = _resolve_focused_pane_id(client, environ)
    spacer_entry = _find_entry_by_spacer(state, pane_id)
    if spacer_entry is not None:
        pane_id = spacer_entry.center_pane_id

    for pane in live_panes:
        if pane.get("pane_id") != pane_id:
            continue
        tab_id = str(pane.get("tab_id") or "")
        workspace_id = str(pane.get("workspace_id") or "")
        if tab_id and workspace_id:
            return pane_id, tab_id, workspace_id

    raise RuntimeError(f"focused pane {pane_id} was not found in pane.list")


def run_action(
    action: str,
    client: HerdrClient,
    store: StateStore,
    config: Config,
    environ: Mapping[str, str] | None = None,
    *,
    dry_run: bool = False,
    width_override: int | None = None,
) -> ActionOutcome:
    """Execute one user-invoked centering action under the session lock."""
    env = os.environ if environ is None else environ
    if width_override is not None and width_override < MIN_WIDTH:
        raise ValueError(f"width must be at least {MIN_WIDTH}, got {width_override}")
    effective_config = (
        replace(config, width=width_override) if width_override is not None else config
    )

    with store.locked():
        state = store.load()
        live_panes = _list_panes(client)
        reconciled = _reconcile_state(client, state, live_panes) if not dry_run else False
        pane_id, tab_id, workspace_id = _resolve_active_context(client, state, live_panes, env)

        if dry_run:
            return _preview_action(
                action,
                state,
                live_panes,
                pane_id,
                tab_id,
                effective_config,
                width_override=width_override,
            )

        if action == "toggle":
            outcome = _action_toggle(
                client, state, live_panes, pane_id, tab_id, workspace_id, effective_config
            )
        elif action == "off":
            outcome = _action_off(client, state, tab_id)
        elif action == "fit":
            outcome = _action_fit(client, state, tab_id, width_override=width_override)
        elif action == "wider":
            outcome = _action_adjust_width(client, state, tab_id, effective_config.step, "wider")
        elif action == "narrower":
            outcome = _action_adjust_width(
                client, state, tab_id, -effective_config.step, "narrower"
            )
        elif action == "reset":
            outcome = _action_reset(client, state, tab_id, effective_config.width)
        else:
            raise ValueError(f"unknown action: {action}")

        if reconciled or outcome.changed:
            store.save(state)
        return outcome


def _preview_action(
    action: str,
    state: SessionState,
    live_panes: Sequence[Mapping[str, Any]],
    pane_id: str,
    tab_id: str,
    config: Config,
    *,
    width_override: int | None = None,
) -> ActionOutcome:
    tab_panes = [pane for pane in live_panes if pane.get("tab_id") == tab_id]
    centered = tab_id in state.tabs
    if action == "toggle" and centered:
        return ActionOutcome(action=action, changed=False, detail=f"would uncenter tab {tab_id}")
    if action == "toggle" and len(tab_panes) > 1 and config.multi_pane_mode == "lone_only":
        return ActionOutcome(
            action=action,
            changed=False,
            detail=f"would skip multi-pane tab {tab_id} (lone_only)",
        )
    if action == "toggle" and len(tab_panes) > 1:
        return ActionOutcome(
            action=action,
            changed=False,
            detail=f"would isolate {pane_id} from tab {tab_id} and center to {config.width}",
        )
    if action == "toggle":
        return ActionOutcome(
            action=action,
            changed=False,
            detail=f"would center {pane_id} in tab {tab_id} to {config.width}",
        )
    if action == "fit" and width_override is not None:
        return ActionOutcome(
            action=action,
            changed=False,
            detail=f"would fit tab {tab_id} to {width_override} (centered={centered})",
        )
    return ActionOutcome(
        action=action,
        changed=False,
        detail=f"would run {action} on tab {tab_id} (centered={centered})",
    )


def _action_toggle(
    client: HerdrClient,
    state: SessionState,
    live_panes: Sequence[Mapping[str, Any]],
    pane_id: str,
    tab_id: str,
    workspace_id: str,
    config: Config,
) -> ActionOutcome:
    if tab_id in state.tabs:
        return _uncenter_tab(client, state, tab_id, record_opt_out=True, restore_isolation=True)

    tab_panes = [pane for pane in live_panes if pane.get("tab_id") == tab_id]
    if len(tab_panes) <= 1:
        entry = _center_single_pane(client, state, pane_id, tab_id, workspace_id, config.width)
        return ActionOutcome(
            action="toggle",
            changed=True,
            detail=f"centered {pane_id} in tab {tab_id} (collapsed={entry.collapsed})",
        )

    if config.multi_pane_mode == "lone_only":
        return ActionOutcome(
            action="toggle",
            changed=False,
            detail=f"skipped multi-pane tab {tab_id} (multi_pane_mode=lone_only)",
        )

    root = _export_layout_root(client, tab_id)
    origin = build_isolation_origin(root, pane_id, tab_id, workspace_id)
    move_res = client.request(
        "pane.move",
        {"pane_id": pane_id, "destination": {"type": "new_tab"}, "focus": True},
    )
    moved_pane = _as_dict(_as_dict(move_res.get("move_result")).get("pane"))
    new_pane_id = str(moved_pane.get("pane_id") or pane_id)
    new_tab_id = str(moved_pane.get("tab_id") or "")
    new_workspace_id = str(moved_pane.get("workspace_id") or workspace_id)
    if not new_tab_id:
        raise RuntimeError("pane.move did not return a destination tab_id")

    entry = _center_single_pane(
        client,
        state,
        new_pane_id,
        new_tab_id,
        new_workspace_id,
        config.width,
        isolation=origin,
    )
    return ActionOutcome(
        action="toggle",
        changed=True,
        detail=f"isolated {new_pane_id} into tab {new_tab_id} (collapsed={entry.collapsed})",
    )


def _action_off(client: HerdrClient, state: SessionState, tab_id: str) -> ActionOutcome:
    if tab_id in state.tabs:
        return _uncenter_tab(client, state, tab_id, record_opt_out=True, restore_isolation=True)
    if tab_id not in state.opted_out_tabs:
        state.opted_out_tabs.add(tab_id)
        return ActionOutcome(action="off", changed=True, detail=f"opted out tab {tab_id}")
    return ActionOutcome(action="off", changed=False, detail=f"tab {tab_id} is not centered")


def _action_fit(
    client: HerdrClient,
    state: SessionState,
    tab_id: str,
    *,
    width_override: int | None = None,
) -> ActionOutcome:
    entry = state.tabs.get(tab_id)
    if entry is None:
        return ActionOutcome(action="fit", changed=False, detail=f"tab {tab_id} is not centered")
    if width_override is not None:
        updated = replace(entry, target_width=width_override)
        state.tabs[tab_id] = updated
        fitted, detail = _fit_entry(client, state, updated)
        changed = fitted or width_override != entry.target_width
        return ActionOutcome(
            action="fit",
            changed=changed,
            detail=f"width={width_override}; {detail}",
        )
    changed, detail = _fit_entry(client, state, entry)
    return ActionOutcome(action="fit", changed=changed, detail=detail)


def _action_adjust_width(
    client: HerdrClient,
    state: SessionState,
    tab_id: str,
    delta: int,
    action: str,
) -> ActionOutcome:
    entry = state.tabs.get(tab_id)
    if entry is None:
        return ActionOutcome(action=action, changed=False, detail=f"tab {tab_id} is not centered")

    snapshot = _pane_layout_snapshot(client, entry.center_pane_id)
    area_width = _extract_area_width(snapshot)
    candidate = entry.target_width + delta
    if delta > 0 and area_width > 0:
        cap = max(area_width, entry.target_width)
        new_width = min(candidate, cap)
    else:
        new_width = max(MIN_WIDTH, candidate)

    updated = replace(entry, target_width=new_width)
    state.tabs[tab_id] = updated
    fitted, detail = _fit_entry(client, state, updated, snapshot=snapshot)
    changed = fitted or new_width != entry.target_width
    return ActionOutcome(action=action, changed=changed, detail=f"width={new_width}; {detail}")


def _action_reset(
    client: HerdrClient,
    state: SessionState,
    tab_id: str,
    default_width: int,
) -> ActionOutcome:
    entry = state.tabs.get(tab_id)
    if entry is None:
        return ActionOutcome(action="reset", changed=False, detail=f"tab {tab_id} is not centered")
    updated = replace(entry, target_width=default_width)
    state.tabs[tab_id] = updated
    fitted, detail = _fit_entry(client, state, updated)
    changed = fitted or default_width != entry.target_width
    return ActionOutcome(action="reset", changed=changed, detail=f"width={default_width}; {detail}")


def _normalize_event_name(name: str) -> str:
    return name.strip().replace(".", "_")


def _parse_event_data(
    environ: Mapping[str, str], fallback_event: str
) -> tuple[str, dict[str, Any]]:
    raw_json = environ.get("HERDR_PLUGIN_EVENT_JSON", "")
    parsed: dict[str, Any] = {}
    if raw_json:
        try:
            loaded = json.loads(raw_json)
            if isinstance(loaded, dict):
                parsed = loaded
        except json.JSONDecodeError:
            parsed = {}

    envelope_event = parsed.get("event")
    env_event = environ.get("HERDR_PLUGIN_EVENT", "")
    raw_name = (
        str(envelope_event)
        if isinstance(envelope_event, str) and envelope_event
        else env_event or fallback_event
    )
    event_name = _normalize_event_name(raw_name)

    data = parsed.get("data")
    if isinstance(data, dict):
        return event_name, data
    return event_name, parsed


def handle_event(
    event_arg: str,
    client: HerdrClient,
    store: StateStore,
    config: Config,
    environ: Mapping[str, str] | None = None,
) -> ActionOutcome:
    """Handle one Herdr plugin event hook serialized by the session lock."""
    env = os.environ if environ is None else environ
    event_name, data = _parse_event_data(env, event_arg)

    with store.locked():
        state = store.load()
        if event_name == "pane_focused":
            outcome = _on_pane_focused(client, state, data)
        elif event_name == "layout_updated":
            outcome = _on_layout_updated(client, state, data)
        elif event_name in ("pane_closed", "pane_exited"):
            outcome = _on_pane_closed_or_exited(client, state, data, event_name)
        elif event_name == "pane_created":
            outcome = _on_pane_created(client, state, data, config)
        elif event_name == "tab_created":
            outcome = _on_tab_created(client, state, data, config)
        elif event_name == "tab_closed":
            outcome = _on_tab_closed(state, data)
        else:
            return ActionOutcome(
                action=event_name, changed=False, detail=f"ignored event {event_name}"
            )

        if outcome.changed:
            store.save(state)
        return outcome


def _on_pane_focused(
    client: HerdrClient,
    state: SessionState,
    data: Mapping[str, Any],
) -> ActionOutcome:
    pane_id = data.get("pane_id")
    if not isinstance(pane_id, str) or not pane_id:
        return ActionOutcome(action="pane_focused", changed=False, detail="missing pane_id")

    entry = _find_entry_by_spacer(state, pane_id)
    if entry is None:
        return ActionOutcome(action="pane_focused", changed=False, detail="not a spacer pane")

    if _focus_pane_safe(client, entry.center_pane_id):
        return ActionOutcome(
            action="pane_focused",
            changed=False,
            detail=f"bounced focus from spacer {pane_id} to {entry.center_pane_id}",
        )

    _close_pane_safe(client, entry.left_spacer_id)
    _close_pane_safe(client, entry.right_spacer_id)
    state.tabs.pop(entry.tab_id, None)
    return ActionOutcome(
        action="pane_focused",
        changed=True,
        detail=f"cleaned stale centered tab {entry.tab_id} after focus failure",
    )


def _on_layout_updated(
    client: HerdrClient,
    state: SessionState,
    data: Mapping[str, Any],
) -> ActionOutcome:
    event_layout = _as_dict(data.get("layout"))
    tab_id = event_layout.get("tab_id")
    if not isinstance(tab_id, str) or tab_id not in state.tabs:
        return ActionOutcome(action="layout_updated", changed=False, detail="untracked tab")

    entry = state.tabs[tab_id]
    try:
        layout = _pane_layout_snapshot(client, entry.center_pane_id)
    except HerdrApiError:
        _close_pane_safe(client, entry.left_spacer_id)
        _close_pane_safe(client, entry.right_spacer_id)
        del state.tabs[tab_id]
        return ActionOutcome(
            action="layout_updated",
            changed=True,
            detail=f"center pane {entry.center_pane_id} gone; cleaned spacers",
        )

    if layout.get("tab_id") != tab_id:
        _close_pane_safe(client, entry.left_spacer_id)
        _close_pane_safe(client, entry.right_spacer_id)
        del state.tabs[tab_id]
        return ActionOutcome(
            action="layout_updated",
            changed=True,
            detail=f"center pane moved out of tab {tab_id}; cleaned spacers",
        )

    if bool(layout.get("zoomed", False)):
        return ActionOutcome(action="layout_updated", changed=False, detail="tab is zoomed")

    panes = _as_list(layout.get("panes"))
    pane_ids = {
        str(pane["pane_id"])
        for pane in panes
        if isinstance(pane, dict) and isinstance(pane.get("pane_id"), str)
    }

    if entry.center_pane_id not in pane_ids:
        _close_pane_safe(client, entry.left_spacer_id)
        _close_pane_safe(client, entry.right_spacer_id)
        del state.tabs[tab_id]
        return ActionOutcome(
            action="layout_updated",
            changed=True,
            detail=f"center pane left tab {tab_id}; cleaned spacers",
        )

    if entry.collapsed and len(pane_ids) > 1:
        del state.tabs[tab_id]
        return ActionOutcome(
            action="layout_updated",
            changed=True,
            detail=f"collapsed tab {tab_id} gained panes; uncentered",
        )

    if not entry.collapsed:
        expected = {
            pid
            for pid in (entry.left_spacer_id, entry.center_pane_id, entry.right_spacer_id)
            if pid is not None
        }
        if pane_ids != expected:
            _close_pane_safe(client, entry.left_spacer_id)
            _close_pane_safe(client, entry.right_spacer_id)
            del state.tabs[tab_id]
            return ActionOutcome(
                action="layout_updated",
                changed=True,
                detail=f"tab {tab_id} pane set diverged; uncentered",
            )

    changed, detail = _fit_entry(client, state, entry, snapshot=layout)
    return ActionOutcome(action="layout_updated", changed=changed, detail=detail)


def _on_pane_closed_or_exited(
    client: HerdrClient,
    state: SessionState,
    data: Mapping[str, Any],
    event_name: str,
) -> ActionOutcome:
    pane_id = data.get("pane_id")
    if not isinstance(pane_id, str) or not pane_id:
        return ActionOutcome(action=event_name, changed=False, detail="missing pane_id")

    entry = _find_entry_by_pane(state, pane_id)
    if entry is None:
        return ActionOutcome(action=event_name, changed=False, detail="untracked pane")

    del state.tabs[entry.tab_id]
    if pane_id == entry.center_pane_id:
        _close_pane_safe(client, entry.left_spacer_id)
        _close_pane_safe(client, entry.right_spacer_id)
        if entry.isolation is not None:
            with contextlib.suppress(HerdrApiError):
                client.request("tab.focus", {"tab_id": entry.isolation.original_tab_id})
        return ActionOutcome(
            action=event_name,
            changed=True,
            detail=f"centered pane {pane_id} exited; closed spacers",
        )

    other_spacer = (
        entry.right_spacer_id if pane_id == entry.left_spacer_id else entry.left_spacer_id
    )
    _close_pane_safe(client, other_spacer)
    state.opted_out_tabs.add(entry.tab_id)
    _focus_pane_safe(client, entry.center_pane_id)
    return ActionOutcome(
        action=event_name,
        changed=True,
        detail=f"spacer {pane_id} closed; uncentered tab {entry.tab_id}",
    )


def _on_pane_created(
    client: HerdrClient,
    state: SessionState,
    data: Mapping[str, Any],
    config: Config,
) -> ActionOutcome:
    pane = _as_dict(data.get("pane"))
    pane_id = pane.get("pane_id")
    tab_id = pane.get("tab_id")
    workspace_id = pane.get("workspace_id")
    if (
        not isinstance(pane_id, str)
        or not isinstance(tab_id, str)
        or not isinstance(workspace_id, str)
    ):
        return ActionOutcome(action="pane_created", changed=False, detail="incomplete pane event")

    entry = state.tabs.get(tab_id)
    if entry is not None:
        known = {entry.center_pane_id, entry.left_spacer_id, entry.right_spacer_id}
        if pane_id in known:
            return ActionOutcome(action="pane_created", changed=False, detail="ignored spacer pane")
        _close_pane_safe(client, entry.left_spacer_id)
        _close_pane_safe(client, entry.right_spacer_id)
        del state.tabs[tab_id]
        return ActionOutcome(
            action="pane_created",
            changed=True,
            detail=f"new pane {pane_id} split centered tab {tab_id}; uncentered",
        )

    if not config.default or tab_id in state.opted_out_tabs:
        return ActionOutcome(action="pane_created", changed=False, detail="auto-center skipped")

    panes_in_tab = [p for p in _list_panes(client, workspace_id) if p.get("tab_id") == tab_id]
    if len(panes_in_tab) != 1 or panes_in_tab[0].get("pane_id") != pane_id:
        return ActionOutcome(action="pane_created", changed=False, detail="tab is not a lone pane")

    _center_single_pane(client, state, pane_id, tab_id, workspace_id, config.width)
    return ActionOutcome(
        action="pane_created",
        changed=True,
        detail=f"auto-centered lone pane {pane_id} in tab {tab_id}",
    )


def _on_tab_created(
    client: HerdrClient,
    state: SessionState,
    data: Mapping[str, Any],
    config: Config,
) -> ActionOutcome:
    if not config.default:
        return ActionOutcome(action="tab_created", changed=False, detail="default=false")

    tab = _as_dict(data.get("tab"))
    tab_id = tab.get("tab_id")
    workspace_id = tab.get("workspace_id")
    if not isinstance(tab_id, str) or not isinstance(workspace_id, str):
        return ActionOutcome(action="tab_created", changed=False, detail="incomplete tab event")

    if tab_id in state.tabs or tab_id in state.opted_out_tabs:
        return ActionOutcome(action="tab_created", changed=False, detail="tab tracked or opted out")

    panes_in_tab = [p for p in _list_panes(client, workspace_id) if p.get("tab_id") == tab_id]
    if len(panes_in_tab) != 1:
        return ActionOutcome(action="tab_created", changed=False, detail="tab has != 1 pane")

    pane_id = panes_in_tab[0].get("pane_id")
    if not isinstance(pane_id, str) or not pane_id:
        return ActionOutcome(action="tab_created", changed=False, detail="missing root pane_id")

    _center_single_pane(client, state, pane_id, tab_id, workspace_id, config.width)
    return ActionOutcome(
        action="tab_created",
        changed=True,
        detail=f"auto-centered new tab {tab_id} ({pane_id})",
    )


def _on_tab_closed(state: SessionState, data: Mapping[str, Any]) -> ActionOutcome:
    tab_id = data.get("tab_id")
    if not isinstance(tab_id, str) or not tab_id:
        return ActionOutcome(action="tab_closed", changed=False, detail="missing tab_id")

    removed_tab = state.tabs.pop(tab_id, None) is not None
    removed_opt = tab_id in state.opted_out_tabs
    state.opted_out_tabs.discard(tab_id)
    changed = removed_tab or removed_opt
    return ActionOutcome(
        action="tab_closed",
        changed=changed,
        detail=f"cleaned tab {tab_id}" if changed else "untracked tab",
    )
