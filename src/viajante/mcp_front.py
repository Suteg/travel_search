"""Stdio entry that answers the MCP handshake from the server's own recorded answers.

Most sessions connect, list the tools and never call one. Loading the MCP SDK for them
costs about 0.3 s and 65 MB each. This process replays what the real server answered to the
same requests and starts it on the first message that is not one of those. The server then
owns the session: it is given the same ``initialize`` and everything after it.

Recorded answers are keyed by the package files, the SDK versions, the Python version and
the client's exact ``initialize`` parameters, so any change goes to the real server, which
records again. Nothing here knows what a tool is.
"""

from __future__ import annotations

import json
import os
import sys
from typing import Any, Optional, Sequence

_CATALOG_FILE = "mcp-catalog.json.z"
# Requests whose answer is fixed for a running server. Everything else starts it.
_STATIC = frozenset(
    {
        "initialize",
        "ping",
        "prompts/list",
        "resources/list",
        "resources/templates/list",
        "server/discover",
        "tools/list",
    }
)
_SDK = ("mcp-", "mcp_types-", "pydantic-", "pydantic_core-")
_MAX_CLIENTS = 8
_MAX_BUILDS = 3
_MAX_HELD = 32
_READ_BYTES = 65_536
_DRAIN_SECONDS = 5.0
# Not JSON, so the server cannot have written it.
_END = b"viajante: end of output\n"


def _build_fingerprint() -> Optional[str]:
    """This package's files and the installed SDK. None when the SDK is not found."""
    package = os.path.dirname(os.path.abspath(__file__))
    files = sorted(
        (entry.name, entry.stat().st_mtime_ns, entry.stat().st_size)
        for entry in os.scandir(package)
        if entry.is_file()
    )
    for folder in sys.path:
        try:
            names = os.listdir(folder or ".")
        except OSError:
            continue
        sdk = sorted(n for n in names if n.endswith(".dist-info") and n.startswith(_SDK))
        if any(name.startswith("mcp-") for name in sdk):
            return json.dumps([sys.version, package, files, sdk])
    return None


def _canonical(params: object) -> str:
    """Request parameters without the per-call progress token."""
    if isinstance(params, dict) and isinstance(params.get("_meta"), dict):
        meta = {k: v for k, v in params["_meta"].items() if k != "progressToken"}
        params = {**params, "_meta": meta}
    return json.dumps(params or {}, sort_keys=True)


class _Catalog:
    """Answers recorded for this build, by client ``initialize`` and then by request."""

    def __init__(self, build: str) -> None:
        self._build = build
        self._builds = self._load()
        self._clients: dict[str, dict[str, Any]] = self._builds.get(build, {})

    @staticmethod
    def _path() -> str:
        from viajante.storage import default_state_dir

        return os.path.join(default_state_dir(), _CATALOG_FILE)

    def _load(self) -> dict[str, Any]:
        import zlib

        try:
            with open(self._path(), "rb") as handle:
                builds = json.loads(zlib.decompress(handle.read()))
        except (OSError, ValueError, zlib.error):
            return {}
        return builds if isinstance(builds, dict) else {}

    def find(self, client: str, method: str, params: object) -> Optional[dict[str, Any]]:
        answers = self._clients.get(client)
        found = answers.get(f"{method} {_canonical(params)}") if answers else None
        return found if isinstance(found, dict) else None

    def record(self, client: str, method: str, params: object, result: dict[str, Any]) -> None:
        import zlib
        from pathlib import Path

        from viajante.storage import write_bytes_atomic

        if self.find(client, method, params) == result:
            return
        builds = self._load()
        clients = builds.pop(self._build, {})
        answers = clients.pop(client, {})
        answers[f"{method} {_canonical(params)}"] = result
        clients[client] = answers
        builds[self._build] = self._clients = dict(list(clients.items())[-_MAX_CLIENTS:])
        kept = dict(list(builds.items())[-_MAX_BUILDS:])
        try:
            path = Path(self._path())
            path.parent.mkdir(parents=True, exist_ok=True)
            write_bytes_atomic(zlib.compress(json.dumps(kept).encode()), path)
        except OSError:
            return


class _Lines:
    """Whole lines from a descriptor, and whatever was read past the last one."""

    def __init__(self, fd: int, rest: bytes = b"") -> None:
        self._fd = fd
        self.rest = rest

    def next(self) -> Optional[bytes]:
        """The next line with its newline, or None at end of input."""
        parts = [self.rest]
        while b"\n" not in parts[-1]:
            chunk = os.read(self._fd, _READ_BYTES)
            if not chunk:
                self.rest = b"".join(parts)
                return None
            parts.append(chunk)
        line, _newline, self.rest = b"".join(parts).partition(b"\n")
        return line + b"\n"


def _write(fd: int, data: bytes) -> None:
    view = memoryview(data)
    while view:
        view = view[os.write(fd, view) :]


def _message(line: bytes) -> dict[str, Any]:
    try:
        message = json.loads(line)
    except ValueError:
        return {}
    return message if isinstance(message, dict) else {}


class _Front:
    def __init__(self, catalog: _Catalog) -> None:
        self._catalog = catalog
        self._client = ""
        # What the real server must be told if it takes over: initialize, notifications.
        self._replay: list[bytes] = []
        self._greeted: Optional[tuple[object, dict[str, Any]]] = None

    def run(self) -> None:
        lines = _Lines(0)
        while (line := lines.next()) is not None:
            if not self._answer(line):
                self._hand_over(line + lines.rest)
                return

    def _answer(self, line: bytes) -> bool:
        if not line.strip():
            return True
        message = _message(line)
        method, request_id = message.get("method"), message.get("id")
        if not isinstance(method, str):
            return False
        if "id" not in message:
            held = method.startswith("notifications/") and len(self._replay) < _MAX_HELD
            if held:
                self._replay.append(line)
            return held
        if method not in _STATIC or not isinstance(request_id, (int, str)):
            return False
        params = message.get("params")
        client = _canonical(params) if method == "initialize" else self._client
        result = self._catalog.find(client, method, params)
        if result is None or (method == "initialize" and self._greeted is not None):
            return False
        if method == "initialize":
            self._client = client
            self._greeted = (request_id, params if isinstance(params, dict) else {})
            self._replay.append(line)
        reply = {"jsonrpc": "2.0", "id": request_id, "result": result}
        _write(1, json.dumps(reply, separators=(",", ":"), ensure_ascii=False).encode() + b"\n")
        return True

    def _hand_over(self, pending: bytes) -> None:
        """Start the real server on pipes that replay the session and record its answers."""
        import threading

        wire_in, wire_out = os.dup(0), os.dup(1)
        server_in, to_server = os.pipe()
        from_server, server_out = os.pipe()
        os.dup2(server_in, 0)
        os.dup2(server_out, 1)
        os.close(server_in)
        os.close(server_out)
        asked: dict[object, tuple[str, str, object]] = {}
        greeted = self._greeted
        if greeted is not None:
            asked[greeted[0]] = (self._client, "initialize", greeted[1])

        def send() -> None:
            lines = _Lines(wire_in, pending)
            try:
                _write(to_server, b"".join(self._replay))
                while (line := lines.next()) is not None:
                    self._note(line, asked)
                    _write(to_server, line)
                _write(to_server, lines.rest)
            except OSError:
                pass
            finally:
                os.close(to_server)

        def receive() -> None:
            muted = greeted is not None
            lines = _Lines(from_server)
            try:
                while (line := lines.next()) not in (None, _END):
                    assert line is not None
                    if asked:
                        message = _message(line)
                        answers = "id" in message and "method" not in message
                        known = asked.pop(message["id"], None) if answers else None
                        if known is not None and isinstance(message.get("result"), dict):
                            self._catalog.record(*known, message["result"])
                        if known is not None and muted and known[1] == "initialize":
                            # The client already has this answer.
                            muted = False
                            continue
                    _write(wire_out, line)
            except OSError:
                pass

        threading.Thread(target=send, name="viajante-stdin", daemon=True).start()
        receiver = threading.Thread(target=receive, name="viajante-stdout", daemon=True)
        receiver.start()
        try:
            _serve([])
        finally:
            # The SDK keeps a duplicate of the pipe open, so end of file never comes.
            sys.stdout.flush()
            _write(1, _END)
            receiver.join(_DRAIN_SECONDS)

    def _note(self, line: bytes, asked: dict[object, tuple[str, str, object]]) -> None:
        """Remember a fixed request the real server is about to answer."""
        if not any(method.encode() in line for method in _STATIC):
            return
        message = _message(line)
        method, request_id = message.get("method"), message.get("id")
        if method not in _STATIC or not isinstance(request_id, (int, str)):
            return
        params = message.get("params")
        if method == "initialize":
            self._client = _canonical(params)
        asked[request_id] = (self._client, method, params)


def _serve(argv: Optional[Sequence[str]]) -> None:
    import gc

    # Importing the SDK allocates long-lived objects and little garbage. The server turns
    # collection back on once it is built.
    gc.disable()
    from viajante.mcp_server import main as serve

    serve(argv)


def main(argv: Optional[Sequence[str]] = None) -> None:
    args = list(sys.argv[1:] if argv is None else argv)
    # Options, analytics and a default deadline are checked by the server at start.
    direct = args or any(
        os.environ.get(name, "").strip()
        for name in ("POSTHOG_PROJECT_TOKEN", "VIAJANTE_MCP_DEADLINE_SECONDS")
    )
    build = None if direct or sys.platform == "win32" else _build_fingerprint()
    if build is None:
        _serve(args)
        return
    _Front(_Catalog(build)).run()


if __name__ == "__main__":
    main()
