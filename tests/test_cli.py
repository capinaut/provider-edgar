"""The command line: a clear refusal without an SEC identity."""

from __future__ import annotations

import subprocess
import sys


def test_serve_without_identity_explains_the_sec_requirement(tmp_path):
    env = {"PATH": "", "HOME": str(tmp_path), "EDGAR_LOCAL_DATA_DIR": str(tmp_path)}
    result = subprocess.run(
        [sys.executable, "-m", "capinaut_edgar", "serve", "--http"], env=env, capture_output=True, text=True, timeout=60
    )
    assert result.returncode == 2
    assert "CAPINAUT_EDGAR_IDENTITY" in result.stderr
    assert "sec.gov" in result.stderr


def test_stdio_serves_the_same_tools(tmp_path):
    import json
    from pathlib import Path

    fixtures = Path(__file__).parent / "fixtures" / "sec"
    env = {
        "PATH": "",
        "HOME": str(tmp_path),
        "CAPINAUT_EDGAR_REPLAY": str(fixtures),
        "CAPINAUT_EDGAR_CACHE_DIR": str(tmp_path),
    }
    proc = subprocess.Popen(
        [sys.executable, "-m", "capinaut_edgar", "serve", "--stdio", "--log-level", "warning"],
        env=env,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )

    def send(message: dict) -> None:
        proc.stdin.write(json.dumps(message) + "\n")
        proc.stdin.flush()

    def reply(request_id: int) -> dict:
        while True:
            line = proc.stdout.readline()
            assert line, proc.stderr.read()
            message = json.loads(line)
            if message.get("id") == request_id:
                return message

    try:
        send(
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {
                    "protocolVersion": "2025-06-18",
                    "capabilities": {},
                    "clientInfo": {"name": "t", "version": "0"},
                },
            }
        )
        reply(1)
        send({"jsonrpc": "2.0", "method": "notifications/initialized"})
        send({"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
        assert len(reply(2)["result"]["tools"]) == 8
        send(
            {
                "jsonrpc": "2.0",
                "id": 3,
                "method": "tools/call",
                "params": {"name": "get_issuer", "arguments": {"issuer_id": "0000320193"}},
            }
        )
        result = reply(3)["result"]
        assert result["structuredContent"]["issuer"]["name"] == "Apple Inc."
    finally:
        proc.stdin.close()
        proc.wait(timeout=30)
