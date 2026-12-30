"""Newline-delimited JSON client for Herdr's Unix socket API."""

from __future__ import annotations

import itertools
import json
import os
import socket
from collections.abc import Mapping
from pathlib import Path
from typing import Any, Protocol


class HerdrApiError(RuntimeError):
    """Structured error returned by the Herdr socket server."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


class HerdrClient(Protocol):
    """Minimal protocol for sending requests to Herdr."""

    def request(self, method: str, params: Mapping[str, Any] | None = None) -> dict[str, Any]: ...


def herdr_socket_path(environ: Mapping[str, str] | None = None) -> str:
    """Resolve the active Herdr Unix socket path from environment variables."""
    env = os.environ if environ is None else environ
    explicit = env.get("HERDR_SOCKET_PATH")
    if explicit:
        return explicit

    xdg_config = env.get("XDG_CONFIG_HOME")
    config_root = Path(xdg_config).expanduser() if xdg_config else Path.home() / ".config"
    herdr_dir = config_root / "herdr"

    session = env.get("HERDR_SESSION")
    if session and session != "default":
        return str(herdr_dir / "sessions" / session / "herdr.sock")
    return str(herdr_dir / "herdr.sock")


class UnixSocketHerdrClient:
    """Synchronous Unix-socket client speaking Herdr's NDJSON protocol."""

    def __init__(self, socket_path: str, timeout: float = 5.0) -> None:
        self._socket_path = socket_path
        self._timeout = timeout
        self._counter = itertools.count(1)

    @property
    def socket_path(self) -> str:
        """Return the configured Unix socket path."""
        return self._socket_path

    def request(self, method: str, params: Mapping[str, Any] | None = None) -> dict[str, Any]:
        """Send one request over the Unix socket and return its result payload."""
        request_id = f"herdr-center-{os.getpid()}-{next(self._counter)}"
        envelope = {
            "id": request_id,
            "method": method,
            "params": dict(params) if params is not None else {},
        }
        payload = json.dumps(envelope, separators=(",", ":")).encode("utf-8") + b"\n"

        try:
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
                sock.settimeout(self._timeout)
                sock.connect(self._socket_path)
                sock.sendall(payload)
                with sock.makefile("rb") as stream:
                    line = stream.readline()
        except OSError as error:
            raise RuntimeError(f"could not reach Herdr at {self._socket_path}: {error}") from error

        if not line:
            raise RuntimeError("Herdr closed the socket without a response")

        try:
            response = json.loads(line)
        except (UnicodeDecodeError, json.JSONDecodeError) as error:
            raise RuntimeError("Herdr returned invalid JSON") from error

        if not isinstance(response, dict):
            raise RuntimeError("Herdr returned a non-object response")
        if response.get("id") != request_id:
            raise RuntimeError("Herdr returned a mismatched request id")

        error_obj = response.get("error")
        if isinstance(error_obj, dict):
            code = str(error_obj.get("code", "error"))
            message = str(error_obj.get("message", "unknown error"))
            raise HerdrApiError(code, message)

        result = response.get("result")
        if isinstance(result, dict):
            return result
        return {}
