"""Real Unix-socket fake Herdr 0.9.5 server for herdr-center tests."""

from __future__ import annotations

import itertools
import json
import socketserver
import threading
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any


@dataclass
class FakePane:
    pane_id: str
    tab_id: str
    workspace_id: str
    label: str | None = None
    plugin_id: str | None = None
    entrypoint: str | None = None
    cwd: str = "/tmp"


@dataclass
class FakeTab:
    tab_id: str
    workspace_id: str
    number: int
    root: dict[str, Any]
    focused_pane_id: str
    zoomed: bool = False
    area_width: int = 240
    area_height: int = 50


def _collect_leaves(node: dict[str, Any]) -> list[str]:
    if node["type"] == "pane":
        return [str(node["pane_id"])]
    return _collect_leaves(node["first"]) + _collect_leaves(node["second"])


def _replace_leaf(
    node: dict[str, Any],
    target_pane_id: str,
    replacement: dict[str, Any],
) -> tuple[dict[str, Any], bool]:
    if node["type"] == "pane":
        if node["pane_id"] == target_pane_id:
            return replacement, True
        return node, False
    new_first, replaced = _replace_leaf(node["first"], target_pane_id, replacement)
    if replaced:
        return {**node, "first": new_first}, True
    new_second, replaced = _replace_leaf(node["second"], target_pane_id, replacement)
    if replaced:
        return {**node, "second": new_second}, True
    return node, False


def _remove_leaf(node: dict[str, Any], target_pane_id: str) -> tuple[dict[str, Any] | None, bool]:
    if node["type"] == "pane":
        if node["pane_id"] == target_pane_id:
            return None, True
        return node, False
    new_first, removed = _remove_leaf(node["first"], target_pane_id)
    if removed:
        if new_first is None:
            return node["second"], True
        return {**node, "first": new_first}, True
    new_second, removed = _remove_leaf(node["second"], target_pane_id)
    if removed:
        if new_second is None:
            return node["first"], True
        return {**node, "second": new_second}, True
    return node, False


def _swap_leaves(node: dict[str, Any], a: str, b: str) -> dict[str, Any]:
    if node["type"] == "pane":
        if node["pane_id"] == a:
            return {**node, "pane_id": b}
        if node["pane_id"] == b:
            return {**node, "pane_id": a}
        return node
    return {
        **node,
        "first": _swap_leaves(node["first"], a, b),
        "second": _swap_leaves(node["second"], a, b),
    }


def _set_ratio_at_path(
    node: dict[str, Any],
    path: list[bool],
    ratio: float,
) -> tuple[dict[str, Any], bool]:
    clamped = max(0.1, min(0.9, float(ratio)))
    if not path:
        if node["type"] != "split":
            return node, False
        return {**node, "ratio": clamped}, True
    if node["type"] != "split":
        return node, False
    key = "second" if path[0] else "first"
    updated_child, ok = _set_ratio_at_path(node[key], path[1:], clamped)
    if not ok:
        return node, False
    return {**node, key: updated_child}, True


def _compute_rects(
    node: dict[str, Any],
    x: int,
    y: int,
    width: int,
    height: int,
    focused_pane_id: str,
    panes_out: list[dict[str, Any]],
    splits_out: list[dict[str, Any]],
    split_id_prefix: str = "split_0",
) -> None:
    if node["type"] == "pane":
        pid = str(node["pane_id"])
        panes_out.append(
            {
                "pane_id": pid,
                "focused": pid == focused_pane_id,
                "rect": {"x": x, "y": y, "width": width, "height": height},
            }
        )
        return

    ratio = float(node["ratio"])
    direction = str(node["direction"])
    splits_out.append(
        {
            "id": split_id_prefix,
            "direction": direction,
            "ratio": ratio,
            "rect": {"x": x, "y": y, "width": width, "height": height},
        }
    )
    if direction == "right":
        first_w = max(1, round(width * ratio))
        second_w = max(1, width - first_w)
        _compute_rects(
            node["first"],
            x,
            y,
            first_w,
            height,
            focused_pane_id,
            panes_out,
            splits_out,
            f"{split_id_prefix}_0",
        )
        _compute_rects(
            node["second"],
            x + first_w,
            y,
            second_w,
            height,
            focused_pane_id,
            panes_out,
            splits_out,
            f"{split_id_prefix}_1",
        )
    else:
        first_h = max(1, round(height * ratio))
        second_h = max(1, height - first_h)
        _compute_rects(
            node["first"],
            x,
            y,
            width,
            first_h,
            focused_pane_id,
            panes_out,
            splits_out,
            f"{split_id_prefix}_0",
        )
        _compute_rects(
            node["second"],
            x,
            y + first_h,
            width,
            second_h,
            focused_pane_id,
            panes_out,
            splits_out,
            f"{split_id_prefix}_1",
        )


@dataclass
class FakeHerdrState:
    area_width: int = 240
    area_height: int = 50
    panes: dict[str, FakePane] = field(default_factory=dict)
    tabs: dict[str, FakeTab] = field(default_factory=dict)
    focused_tab_id: str = "w1:t1"
    calls: list[tuple[str, dict[str, Any]]] = field(default_factory=list)
    _pane_seq: itertools.count[int] = field(default_factory=lambda: itertools.count(1))
    _tab_seq: itertools.count[int] = field(default_factory=lambda: itertools.count(1))
    lock: threading.Lock = field(default_factory=threading.Lock)

    def __post_init__(self) -> None:
        if not self.tabs:
            self.create_tab("w1", focus=True)

    def create_tab(self, workspace_id: str = "w1", *, focus: bool = True) -> tuple[str, str]:
        tab_num = next(self._tab_seq)
        tab_id = f"{workspace_id}:t{tab_num}"
        pane_id = f"{workspace_id}:p{next(self._pane_seq)}"
        pane = FakePane(pane_id=pane_id, tab_id=tab_id, workspace_id=workspace_id)
        tab = FakeTab(
            tab_id=tab_id,
            workspace_id=workspace_id,
            number=tab_num,
            root={"type": "pane", "pane_id": pane_id},
            focused_pane_id=pane_id,
            area_width=self.area_width,
            area_height=self.area_height,
        )
        self.panes[pane_id] = pane
        self.tabs[tab_id] = tab
        if focus:
            self.focused_tab_id = tab_id
        return tab_id, pane_id

    def split_pane(
        self,
        target_pane_id: str,
        direction: str = "right",
        *,
        focus: bool = False,
        plugin_id: str | None = None,
        entrypoint: str | None = None,
        label: str | None = None,
    ) -> FakePane:
        target = self.panes[target_pane_id]
        tab = self.tabs[target.tab_id]
        new_id = f"{target.workspace_id}:p{next(self._pane_seq)}"
        new_pane = FakePane(
            pane_id=new_id,
            tab_id=target.tab_id,
            workspace_id=target.workspace_id,
            label=label,
            plugin_id=plugin_id,
            entrypoint=entrypoint,
        )
        split_node: dict[str, Any] = {
            "type": "split",
            "direction": direction,
            "ratio": 0.5,
            "first": {"type": "pane", "pane_id": target_pane_id},
            "second": {"type": "pane", "pane_id": new_id},
        }
        tab.root, _ = _replace_leaf(tab.root, target_pane_id, split_node)
        self.panes[new_id] = new_pane
        if focus:
            tab.focused_pane_id = new_id
            self.focused_tab_id = tab.tab_id
        return new_pane

    def set_viewport_width(self, width: int, tab_id: str | None = None) -> None:
        with self.lock:
            self.area_width = width
            targets = [self.tabs[tab_id]] if tab_id else list(self.tabs.values())
            for tab in targets:
                tab.area_width = width

    def layout_snapshot(self, tab: FakeTab) -> dict[str, Any]:
        panes_out: list[dict[str, Any]] = []
        splits_out: list[dict[str, Any]] = []
        _compute_rects(
            tab.root,
            0,
            0,
            tab.area_width,
            tab.area_height,
            tab.focused_pane_id,
            panes_out,
            splits_out,
        )
        return {
            "workspace_id": tab.workspace_id,
            "tab_id": tab.tab_id,
            "zoomed": tab.zoomed,
            "area": {"x": 0, "y": 0, "width": tab.area_width, "height": tab.area_height},
            "focused_pane_id": tab.focused_pane_id,
            "panes": panes_out,
            "splits": splits_out,
        }

    def pane_info(self, pane: FakePane) -> dict[str, Any]:
        tab = self.tabs.get(pane.tab_id)
        focused = tab is not None and tab.focused_pane_id == pane.pane_id
        return {
            "pane_id": pane.pane_id,
            "terminal_id": f"term_{pane.pane_id}",
            "workspace_id": pane.workspace_id,
            "tab_id": pane.tab_id,
            "focused": focused and self.focused_tab_id == pane.tab_id,
            "label": pane.label,
            "cwd": pane.cwd,
            "agent_status": "unknown",
            "revision": 0,
        }

    def handle_request(self, method: str, params: dict[str, Any]) -> dict[str, Any]:
        with self.lock:
            self.calls.append((method, dict(params)))
            return self._dispatch(method, params)

    def _dispatch(self, method: str, params: dict[str, Any]) -> dict[str, Any]:
        if method == "ping":
            return {"type": "pong", "version": "0.9.5"}

        if method == "pane.list":
            ws_filter = params.get("workspace_id")
            panes = [
                self.pane_info(p)
                for p in self.panes.values()
                if not ws_filter or p.workspace_id == ws_filter
            ]
            return {"type": "pane_list", "panes": panes}

        if method == "pane.layout":
            pane_id = params.get("pane_id")
            if pane_id:
                if pane_id not in self.panes:
                    raise _RpcError("not_found", f"pane {pane_id} not found")
                tab = self.tabs[self.panes[pane_id].tab_id]
            else:
                if self.focused_tab_id not in self.tabs:
                    raise _RpcError("not_found", "no focused tab")
                tab = self.tabs[self.focused_tab_id]
            return {"type": "pane_layout", "layout": self.layout_snapshot(tab)}

        if method == "layout.export":
            tab_id = params.get("tab_id")
            pane_id = params.get("pane_id")
            if not tab_id and pane_id:
                if pane_id not in self.panes:
                    raise _RpcError("not_found", f"pane {pane_id} not found")
                tab_id = self.panes[pane_id].tab_id
            if not tab_id:
                tab_id = self.focused_tab_id
            if tab_id not in self.tabs:
                raise _RpcError("not_found", f"tab {tab_id} not found")
            tab = self.tabs[tab_id]
            return {
                "type": "layout_export",
                "layout": {
                    "workspace_id": tab.workspace_id,
                    "tab_id": tab.tab_id,
                    "zoomed": tab.zoomed,
                    "focused_pane_id": tab.focused_pane_id,
                    "root": json.loads(json.dumps(tab.root)),
                },
            }

        if method == "layout.set_split_ratio":
            tab_id = params.get("tab_id")
            pane_id = params.get("pane_id")
            if not tab_id and pane_id and pane_id in self.panes:
                tab_id = self.panes[pane_id].tab_id
            if not tab_id or tab_id not in self.tabs:
                raise _RpcError("not_found", f"tab {tab_id} not found")
            tab = self.tabs[tab_id]
            path = [bool(x) for x in params.get("path", [])]
            ratio = float(params["ratio"])
            new_root, ok = _set_ratio_at_path(tab.root, path, ratio)
            if not ok:
                raise _RpcError("invalid_request", f"invalid split path {path}")
            tab.root = new_root
            return {
                "type": "layout_split_ratio_set",
                "layout": {
                    "workspace_id": tab.workspace_id,
                    "tab_id": tab.tab_id,
                    "zoomed": tab.zoomed,
                    "focused_pane_id": tab.focused_pane_id,
                    "root": json.loads(json.dumps(tab.root)),
                },
            }

        if method == "plugin.pane.open":
            target_id = params.get("target_pane_id")
            if not target_id or target_id not in self.panes:
                raise _RpcError("not_found", f"target pane {target_id} not found")
            direction = str(params.get("direction") or "right")
            new_pane = self.split_pane(
                target_id,
                direction=direction,
                focus=bool(params.get("focus", False)),
                plugin_id=str(params["plugin_id"]),
                entrypoint=str(params["entrypoint"]),
                label=" ",
            )
            return {
                "type": "plugin_pane_opened",
                "plugin_pane": {
                    "plugin_id": new_pane.plugin_id,
                    "entrypoint": new_pane.entrypoint,
                    "pane": self.pane_info(new_pane),
                },
            }

        if method in ("plugin.pane.close", "pane.close"):
            pane_id = str(params["pane_id"])
            if pane_id not in self.panes:
                raise _RpcError("not_found", f"pane {pane_id} not found")
            pane = self.panes[pane_id]
            if method == "plugin.pane.close" and pane.plugin_id is None:
                raise _RpcError("invalid_request", f"{pane_id} is not a plugin pane")
            self._close_pane(pane_id)
            if method == "plugin.pane.close":
                return {"type": "plugin_pane_closed", "pane_id": pane_id}
            return {"type": "ok"}

        if method == "pane.swap":
            src = str(params["source_pane_id"])
            dst = str(params["target_pane_id"])
            if src not in self.panes or dst not in self.panes:
                raise _RpcError("not_found", "pane not found for swap")
            if self.panes[src].tab_id != self.panes[dst].tab_id:
                raise _RpcError("invalid_request", "panes must be in the same tab")
            tab = self.tabs[self.panes[src].tab_id]
            tab.root = _swap_leaves(tab.root, src, dst)
            return {
                "type": "pane_swap",
                "swap": {
                    "changed": True,
                    "source_pane_id": src,
                    "target_pane_id": dst,
                    "focused_pane_id": tab.focused_pane_id,
                    "layout": self.layout_snapshot(tab),
                },
            }

        if method == "pane.focus":
            pane_id = str(params["pane_id"])
            if pane_id not in self.panes:
                raise _RpcError("not_found", f"pane {pane_id} not found")
            pane = self.panes[pane_id]
            tab = self.tabs[pane.tab_id]
            tab.focused_pane_id = pane_id
            self.focused_tab_id = tab.tab_id
            return {"type": "ok"}

        if method == "tab.focus":
            tab_id = str(params["tab_id"])
            if tab_id not in self.tabs:
                raise _RpcError("not_found", f"tab {tab_id} not found")
            self.focused_tab_id = tab_id
            return {"type": "ok"}

        if method == "pane.move":
            return self._handle_pane_move(params)

        raise _RpcError("unknown_method", f"unsupported fake method: {method}")

    def _close_pane(self, pane_id: str) -> None:
        pane = self.panes.pop(pane_id)
        tab = self.tabs[pane.tab_id]
        new_root, _ = _remove_leaf(tab.root, pane_id)
        if new_root is None:
            del self.tabs[pane.tab_id]
            if self.focused_tab_id == pane.tab_id:
                self.focused_tab_id = next(iter(self.tabs), "")
            return
        tab.root = new_root
        if tab.focused_pane_id == pane_id:
            tab.focused_pane_id = _collect_leaves(new_root)[0]

    def _handle_pane_move(self, params: dict[str, Any]) -> dict[str, Any]:
        pane_id = str(params["pane_id"])
        if pane_id not in self.panes:
            raise _RpcError("not_found", f"pane {pane_id} not found")
        pane = self.panes[pane_id]
        prev_tab_id = pane.tab_id
        prev_tab = self.tabs[prev_tab_id]
        dest = params["destination"]
        dest_type = dest["type"]
        focus = bool(params.get("focus", False))

        new_prev_root, _ = _remove_leaf(prev_tab.root, pane_id)
        closed_tab_id: str | None = None
        source_layout: dict[str, Any] | None = None
        if new_prev_root is None:
            del self.tabs[prev_tab_id]
            closed_tab_id = prev_tab_id
        else:
            prev_tab.root = new_prev_root
            if prev_tab.focused_pane_id == pane_id:
                prev_tab.focused_pane_id = _collect_leaves(new_prev_root)[0]
            source_layout = self.layout_snapshot(prev_tab)

        created_tab: dict[str, Any] | None = None
        if dest_type == "new_tab":
            ws_id = dest.get("workspace_id") or pane.workspace_id
            tab_num = next(self._tab_seq)
            new_tab_id = f"{ws_id}:t{tab_num}"
            pane.tab_id = new_tab_id
            pane.workspace_id = ws_id
            new_tab = FakeTab(
                tab_id=new_tab_id,
                workspace_id=ws_id,
                number=tab_num,
                root={"type": "pane", "pane_id": pane_id},
                focused_pane_id=pane_id,
                area_width=self.area_width,
                area_height=self.area_height,
            )
            self.tabs[new_tab_id] = new_tab
            target_tab = new_tab
            created_tab = {
                "tab_id": new_tab_id,
                "workspace_id": ws_id,
                "number": tab_num,
                "label": str(tab_num),
                "focused": focus,
                "pane_count": 1,
                "agent_status": "unknown",
            }
        elif dest_type == "tab":
            target_tab_id = str(dest["tab_id"])
            if target_tab_id not in self.tabs:
                raise _RpcError("not_found", f"target tab {target_tab_id} not found")
            target_tab = self.tabs[target_tab_id]
            target_pane_id = str(dest.get("target_pane_id") or target_tab.focused_pane_id)
            split_dir = str(dest["split"])
            ratio = max(0.1, min(0.9, float(dest.get("ratio") or 0.5)))
            pane.tab_id = target_tab_id
            pane.workspace_id = target_tab.workspace_id
            split_node: dict[str, Any] = {
                "type": "split",
                "direction": split_dir,
                "ratio": ratio,
                "first": {"type": "pane", "pane_id": target_pane_id},
                "second": {"type": "pane", "pane_id": pane_id},
            }
            target_tab.root, ok = _replace_leaf(target_tab.root, target_pane_id, split_node)
            if not ok:
                raise _RpcError("not_found", f"target pane {target_pane_id} not in {target_tab_id}")
        else:
            raise _RpcError("invalid_request", f"unsupported destination type {dest_type}")

        if focus:
            target_tab.focused_pane_id = pane_id
            self.focused_tab_id = target_tab.tab_id

        return {
            "type": "pane_move",
            "move_result": {
                "changed": True,
                "previous_pane_id": pane_id,
                "previous_workspace_id": pane.workspace_id,
                "previous_tab_id": prev_tab_id,
                "pane": self.pane_info(pane),
                "created_tab": created_tab,
                "closed_tab_id": closed_tab_id,
                "source_layout": source_layout,
                "target_layout": self.layout_snapshot(target_tab),
                "focused_pane_id": target_tab.focused_pane_id,
            },
        }


class _RpcError(Exception):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


class FakeHerdrServer:
    """Context manager running a real AF_UNIX NDJSON server backed by FakeHerdrState."""

    def __init__(self, socket_path: Path, area_width: int = 240) -> None:
        self.socket_path = socket_path
        self.state = FakeHerdrState(area_width=area_width)
        self._server: _ThreadedUnixServer | None = None
        self._thread: threading.Thread | None = None

    def __enter__(self) -> FakeHerdrServer:
        if self.socket_path.exists():
            self.socket_path.unlink()
        self.socket_path.parent.mkdir(parents=True, exist_ok=True)
        server = _ThreadedUnixServer(str(self.socket_path), _RequestHandler)
        server.herdr_state = self.state
        self._server = server
        self._thread = threading.Thread(target=server.serve_forever, daemon=True)
        self._thread.start()
        return self

    def __exit__(self, *_: object) -> None:
        if self._server is not None:
            self._server.shutdown()
            self._server.server_close()
        if self._thread is not None:
            self._thread.join(timeout=2.0)
        if self.socket_path.exists():
            self.socket_path.unlink()


class _ThreadedUnixServer(socketserver.ThreadingMixIn, socketserver.UnixStreamServer):
    daemon_threads = True
    herdr_state: FakeHerdrState


class _RequestHandler(socketserver.StreamRequestHandler):
    def handle(self) -> None:
        line = self.rfile.readline()
        if not line:
            return
        req = json.loads(line.decode("utf-8"))
        req_id = req.get("id", "0")
        method = str(req.get("method", ""))
        params = req.get("params") or {}
        server = self.server
        assert isinstance(server, _ThreadedUnixServer)
        try:
            result = server.herdr_state.handle_request(method, params)
            resp: dict[str, Any] = {"id": req_id, "result": result}
        except _RpcError as err:
            resp = {"id": req_id, "error": {"code": err.code, "message": err.message}}
        self.wfile.write((json.dumps(resp, separators=(",", ":")) + "\n").encode("utf-8"))
        self.wfile.flush()
