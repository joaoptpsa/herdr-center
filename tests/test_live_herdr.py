"""Optional live integration test against a real isolated herdr 0.9.5+ server."""

from __future__ import annotations

import contextlib
import os
import shutil
import subprocess
import time
from pathlib import Path
from typing import Any

import pytest

from herdr_center.client import UnixSocketHerdrClient

REPO_ROOT = Path(__file__).resolve().parent.parent


def _find_herdr_095() -> str | None:
    candidates = [
        os.environ.get("HERDR_BIN", ""),
        str(Path.home() / ".local" / "share" / "mise" / "installs" / "herdr" / "latest" / "herdr"),
        shutil.which("herdr") or "",
    ]
    for candidate in candidates:
        if not candidate or not Path(candidate).is_file():
            continue
        res = subprocess.run([candidate, "--version"], capture_output=True, text=True, check=False)
        parts = res.stdout.strip().split()
        if len(parts) < 2:
            continue
        try:
            version = tuple(int(piece) for piece in parts[1].split(".")[:3])
        except ValueError:
            continue
        if version >= (0, 9, 5):
            return candidate
    return None


def _invoke_and_wait(
    client: UnixSocketHerdrClient,
    action_id: str,
    timeout: float = 5.0,
) -> dict[str, Any]:
    invoked = client.request(
        "plugin.action.invoke",
        {"plugin_id": "joaoptpsa.center", "action_id": action_id},
    )
    log_id = invoked["log"]["log_id"]
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        logs = client.request("plugin.log.list", {"plugin_id": "joaoptpsa.center", "limit": 20})[
            "logs"
        ]
        for entry in logs:
            if entry.get("log_id") == log_id and entry.get("status") != "running":
                return entry
        time.sleep(0.05)
    raise AssertionError(f"action {action_id} ({log_id}) did not finish within {timeout}s")


HERDR_BIN = _find_herdr_095()


@pytest.mark.skipif(HERDR_BIN is None, reason="herdr >= 0.9.5 binary not available")
def test_live_herdr_095_single_and_multi_pane_flow(tmp_path: Path) -> None:
    assert HERDR_BIN is not None
    home = tmp_path / "home"
    (home / ".config" / "herdr").mkdir(parents=True)
    (home / ".local" / "share").mkdir(parents=True)
    runtime_dir = tmp_path / "run"
    runtime_dir.mkdir(parents=True)

    env = os.environ.copy()
    for key in list(env):
        if key.startswith("HERDR_"):
            del env[key]
    env["HOME"] = str(home)
    env["XDG_CONFIG_HOME"] = str(home / ".config")
    env["XDG_DATA_HOME"] = str(home / ".local" / "share")
    env["XDG_RUNTIME_DIR"] = str(runtime_dir)
    # Headless herdr 0.9.5 starts with 120-col area; use width=60 so ratios stay unclamped
    env["HERDR_CENTER_WIDTH"] = "60"
    env["HERDR_CENTER_STEP"] = "10"

    sock_path = home / ".config" / "herdr" / "herdr.sock"
    server = subprocess.Popen(
        [HERDR_BIN, "server"],
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        for _ in range(50):
            if sock_path.exists():
                break
            time.sleep(0.1)
        assert sock_path.exists(), "isolated herdr server failed to open socket"

        client = UnixSocketHerdrClient(str(sock_path))
        linked = client.request("plugin.link", {"path": str(REPO_ROOT), "enabled": True})
        assert linked["plugin"]["plugin_id"] == "joaoptpsa.center"

        ws = client.request("workspace.create", {"cwd": str(tmp_path)})
        p0 = ws["root_pane"]["pane_id"]
        t0 = ws["tab"]["tab_id"]

        # 1. Single-pane toggle ON via real herdr plugin.action.invoke
        log_on = _invoke_and_wait(client, "toggle")
        assert log_on["status"] == "succeeded", log_on

        layout_on = client.request("pane.layout", {"pane_id": p0})["layout"]
        assert len(layout_on["panes"]) == 3
        rects = {p["pane_id"]: p["rect"] for p in layout_on["panes"]}
        assert rects[p0]["width"] == 60
        assert layout_on["focused_pane_id"] == p0

        # 2. Live focus bounce: focusing a spacer bounces back to p0 via real pane.focused hook
        spacer_id = next(pid for pid in rects if pid != p0)
        client.request("pane.focus", {"pane_id": spacer_id})
        deadline = time.monotonic() + 3.0
        bounced = False
        while time.monotonic() < deadline:
            cur = client.request("pane.layout", {"pane_id": p0})["layout"]["focused_pane_id"]
            if cur == p0:
                bounced = True
                break
            time.sleep(0.05)
        assert bounced, "real herdr pane.focused hook did not bounce focus off spacer"

        # 3. Wider action (+10 -> 70 cols)
        log_wider = _invoke_and_wait(client, "wider")
        assert log_wider["status"] == "succeeded", log_wider
        layout_wide = client.request("pane.layout", {"pane_id": p0})["layout"]
        wide_rects = {p["pane_id"]: p["rect"] for p in layout_wide["panes"]}
        assert wide_rects[p0]["width"] == 70

        # 4. Single-pane toggle OFF
        log_off = _invoke_and_wait(client, "toggle")
        assert log_off["status"] == "succeeded", log_off
        layout_off = client.request("pane.layout", {"pane_id": p0})["layout"]
        assert len(layout_off["panes"]) == 1

        # 5. Multi-pane isolate and exact restore
        p1 = client.request("pane.split", {"pane_id": p0, "direction": "right"})["pane"]["pane_id"]
        client.request("layout.set_split_ratio", {"tab_id": t0, "path": [], "ratio": 0.35})
        client.request("pane.focus", {"pane_id": p0})

        log_iso = _invoke_and_wait(client, "toggle")
        assert log_iso["status"] == "succeeded", log_iso
        iso_layout = client.request("pane.layout", {"pane_id": p0})["layout"]
        assert iso_layout["tab_id"] != t0
        assert len(iso_layout["panes"]) == 3

        log_restore = _invoke_and_wait(client, "toggle")
        assert log_restore["status"] == "succeeded", log_restore
        restored = client.request("layout.export", {"tab_id": t0})["layout"]["root"]
        assert restored["type"] == "split"
        assert restored["first"]["pane_id"] == p0
        assert restored["second"]["pane_id"] == p1
        assert restored["ratio"] == pytest.approx(0.35, abs=1e-3)
    finally:
        with contextlib.suppress(Exception):
            UnixSocketHerdrClient(str(sock_path)).request("server.stop")
        server.wait(timeout=5)
