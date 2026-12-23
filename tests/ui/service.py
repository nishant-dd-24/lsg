"""A stand-in for the background service: it answers on a real socket for a made-up computer."""
from __future__ import annotations

import json
import socketserver
import threading
from pathlib import Path
from typing import Any

from tests import samples


class Service:
    def __init__(self, path: Path, kind: str = "normal") -> None:
        self.path, self.data = path, samples.snapshot(kind)
        self.asked: list[dict[str, Any]] = []
        self.replies: dict[str, Any] = {}  # answers that differ from the usual ones; None closes the connection
        self.hold = threading.Event()  # cleared while a test wants every answer to wait
        self.hold.set()
        self._other = samples.answer(kind)
        service = self

        class Handler(socketserver.StreamRequestHandler):
            def handle(self) -> None:
                request = json.loads(self.rfile.readline())
                service.asked.append(request)
                service.hold.wait(10)
                answer = service.answer(request)
                if answer is not None:
                    try:
                        self.wfile.write((json.dumps(answer) + "\n").encode())
                    except OSError:
                        pass  # nobody waited for it

        class Server(socketserver.ThreadingUnixStreamServer):
            daemon_threads = True

        self._server = Server(str(path), Handler)
        threading.Thread(target=self._server.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True).start()

    def answer(self, request: dict[str, Any]) -> dict[str, Any] | None:
        cmd, data = request["cmd"], self.data
        if cmd in self.replies:
            return self.replies[cmd]
        if cmd == "status":
            return {"ok": True, "recovery_report": data["recovery"], **{k: data[k] for k in ("paused", "deep", "boot_id", "started_at", "readings", "procmon_connected")}}
        if cmd == "events":
            return {"ok": True, "events": data["events"][: request["limit"]]}
        if cmd == "series":
            return {"ok": True, "series": {name: data["series"].get(name, []) for name in request["metrics"]}}
        if cmd in ("pause", "resume"):
            data["paused"] = cmd == "pause"
            return {"ok": True, "paused": data["paused"]}
        return self._other(cmd, {k: v for k, v in request.items() if k != "cmd"})

    def requests(self, cmd: str) -> list[dict[str, Any]]:
        return [request for request in list(self.asked) if request["cmd"] == cmd]

    def stop(self) -> None:
        self.hold.set()
        self._server.shutdown()
        self._server.server_close()
        self.path.unlink(missing_ok=True)
