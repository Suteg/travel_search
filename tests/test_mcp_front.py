"""The stdio front answers like the server it stands in for. Offline, real processes."""

from __future__ import annotations

import _isolate  # noqa: F401
import json
import os
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

from viajante import mcp_front

SRC = Path(mcp_front.__file__).resolve().parents[1]
_PROBE = """
import sys
from viajante.mcp_front import main
main([])
print("sdk" if "mcp" in sys.modules else "front", file=sys.stderr)
"""


def _request(request_id, method, **params):
    return {"jsonrpc": "2.0", "id": request_id, "method": method, "params": params}


def _hello(request_id=0, name="client", version="2025-06-18"):
    info = {"name": name, "version": "1"}
    return _request(
        request_id, "initialize", protocolVersion=version, capabilities={}, clientInfo=info
    )


READY = {"jsonrpc": "2.0", "method": "notifications/initialized"}
CATALOG = [_hello(), READY, _request(1, "tools/list"), _request("p", "ping")]
AIRPORT = _request(2, "tools/call", name="lookup_airports", arguments={"query": "JFK"})


@unittest.skipIf(sys.platform == "win32", "Windows starts the server directly")
class FrontSessionTests(unittest.TestCase):
    def setUp(self) -> None:
        state = tempfile.TemporaryDirectory()
        self.addCleanup(state.cleanup)
        self.state = Path(state.name)

    def _run(self, code: str, messages: list) -> tuple[list[dict], str]:
        process = subprocess.Popen(
            [sys.executable, "-c", code],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env={**os.environ, "PYTHONPATH": str(SRC), "VIAJANTE_STATE_DIR": str(self.state)},
        )
        assert process.stdin is not None and process.stdout is not None
        guard = threading.Timer(60, process.kill)
        guard.start()
        self.addCleanup(guard.cancel)
        # One at a time, as a client does: closing stdin early cancels a running call.
        rows = []
        for message in messages:
            process.stdin.write(json.dumps(message).encode() + b"\n")
            process.stdin.flush()
            if "id" in message:
                rows.append(json.loads(process.stdout.readline()))
        rest, errors = process.communicate()
        self.assertEqual(process.returncode, 0, errors.decode())
        self.assertEqual(rest, b"")
        return rows, errors.decode()

    def test_a_recorded_session_matches_the_server_without_loading_the_sdk(self) -> None:
        server = "from viajante.mcp_server import main; main([])"
        expected, _ = self._run(server, [*CATALOG, AIRPORT])
        self.assertEqual([row["id"] for row in expected], [0, 1, "p", 2])
        self.assertIn("result", expected[3])

        recorded, ran = self._run(_PROBE, [*CATALOG, AIRPORT])
        self.assertIn("sdk", ran)
        self.assertEqual(recorded, expected)

        idle, ran = self._run(_PROBE, CATALOG)
        self.assertIn("front", ran)
        self.assertEqual(idle, expected[:3])

        # The first real call starts the server. The client sees one initialize answer.
        used, ran = self._run(_PROBE, [*CATALOG, AIRPORT, _request(3, "tools/list")])
        self.assertIn("sdk", ran)
        self.assertEqual(used[:4], expected)
        self.assertEqual(used[4]["result"], expected[1]["result"])
        self.assertEqual(len(used), 5)

        # Another client was never recorded, so the server answers it.
        other, ran = self._run(_PROBE, [_hello(name="other"), READY])
        self.assertIn("sdk", ran)
        self.assertEqual(other[0]["result"], expected[0]["result"])

    def test_analytics_and_a_default_deadline_start_the_server_directly(self) -> None:
        for name in ("POSTHOG_PROJECT_TOKEN", "VIAJANTE_MCP_DEADLINE_SECONDS"):
            with (
                self.subTest(name=name),
                patch.dict(os.environ, {name: "30"}),
                patch.object(mcp_front, "_serve") as serve,
                patch.object(mcp_front, "_Front") as front,
            ):
                mcp_front.main([])
                serve.assert_called_once_with([])
                front.assert_not_called()
        with patch.object(mcp_front, "_serve") as serve:
            mcp_front.main(["--transport", "streamable-http"])
            serve.assert_called_once_with(["--transport", "streamable-http"])


class CatalogTests(unittest.TestCase):
    def setUp(self) -> None:
        state = tempfile.TemporaryDirectory()
        self.addCleanup(state.cleanup)
        self.state = Path(state.name)
        environment = patch.dict(os.environ, VIAJANTE_STATE_DIR=state.name)
        environment.start()
        self.addCleanup(environment.stop)

    def test_answers_belong_to_one_build_and_one_client(self) -> None:
        mcp_front._Catalog("a").record("c", "tools/list", None, {"tools": [1]})
        self.assertEqual(mcp_front._Catalog("a").find("c", "tools/list", {}), {"tools": [1]})
        self.assertIsNone(mcp_front._Catalog("a").find("d", "tools/list", {}))
        self.assertIsNone(mcp_front._Catalog("a").find("c", "tools/list", {"cursor": "x"}))
        self.assertIsNone(mcp_front._Catalog("b").find("c", "tools/list", {}))
        token = {"_meta": {"progressToken": 5}}
        self.assertEqual(mcp_front._canonical(token), mcp_front._canonical({"_meta": {}}))

    def test_the_file_stays_bounded_and_private(self) -> None:
        for build in range(5):
            for client in range(12):
                mcp_front._Catalog(str(build)).record(str(client), "ping", None, {"n": client})
        saved = mcp_front._Catalog("4")._load()
        self.assertEqual(sorted(saved), ["2", "3", "4"])
        self.assertEqual(sorted(map(int, saved["4"])), list(range(4, 12)))
        path = self.state / mcp_front._CATALOG_FILE
        if os.name == "posix":
            self.assertEqual(path.stat().st_mode & 0o077, 0)

    def test_an_unreadable_catalogue_is_ignored_and_replaced(self) -> None:
        path = self.state / mcp_front._CATALOG_FILE
        for junk in (b"", b"not zlib", b"x\x9c\x03\x00\x00\x00\x00\x01"):
            path.write_bytes(junk)
            catalog = mcp_front._Catalog("a")
            self.assertIsNone(catalog.find("c", "ping", None))
        catalog.record("c", "ping", None, {})
        self.assertEqual(mcp_front._Catalog("a").find("c", "ping", None), {})

    def test_the_build_changes_with_the_package_files(self) -> None:
        build = mcp_front._build_fingerprint()
        self.assertIsNotNone(build)
        self.assertEqual(build, mcp_front._build_fingerprint())
        self.assertIn("mcp_server.py", str(build))
        with patch.object(sys, "path", [str(self.state)]):
            self.assertIsNone(mcp_front._build_fingerprint())


if __name__ == "__main__":
    unittest.main()
