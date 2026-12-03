from __future__ import annotations

import json
import socket
from pathlib import Path
from typing import Any

from lsg.daemon.service import default_socket_path


def query_daemon(
    cmd: str,
    extra: dict[str, Any] | None = None,
    timeout: float = 2.0,
    socket_path: Path | None = None,
) -> dict[str, Any] | None:
    """Query the LSG daemon over a UNIX domain socket and return the JSON object."""
    sock_path = Path(socket_path).expanduser() if socket_path is not None else default_socket_path()
    if not sock_path.exists():
        return None
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
            s.settimeout(timeout)
            s.connect(str(sock_path))
            payload = {"cmd": cmd, **(extra or {})}
            s.sendall((json.dumps(payload) + "\n").encode())
            chunks = []
            while True:
                buf = s.recv(65536)
                if not buf:
                    break
                chunks.append(buf)
                if b"\n" in buf:
                    break
            raw = b"".join(chunks).decode().strip()
            if not raw:
                return None
            parsed = json.loads(raw)
            return parsed if isinstance(parsed, dict) else None
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return None
