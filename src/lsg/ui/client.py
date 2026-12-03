from __future__ import annotations

from pathlib import Path
from typing import Any

from lsg.common.client import query_daemon as _common_query_daemon
from lsg.daemon.service import default_socket_path


def query_daemon(
    cmd: str,
    extra: dict[str, Any] | None = None,
    timeout: float = 2.0,
    socket_path: Path | None = None,
) -> dict[str, Any] | None:
    """Backward-compatible UI client wrapper preserving lsg.ui.client.default_socket_path patching."""
    target = socket_path if socket_path is not None else default_socket_path()
    return _common_query_daemon(cmd, extra=extra, timeout=timeout, socket_path=target)
