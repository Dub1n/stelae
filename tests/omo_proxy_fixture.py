"""Disposable HTTP MCP listener backed by the real Stelae commands."""

import json
import os
import socket
import subprocess
import sys
import time
from contextlib import contextmanager
from http.client import HTTPConnection
from pathlib import Path

from test_omo_bundle import install_omo

ROOT = Path(__file__).resolve().parents[1]


@contextmanager
def proxy(binary: str, config: Path):
    install_omo(config)
    # The test drives the outbox explicitly; do not start any systemd units.
    (config / "bundles" / "omo" / "events.enabled").unlink()
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        addr = f"127.0.0.1:{sock.getsockname()[1]}"
    base = f"http://{addr}"
    env = {
        "STELAE_CONFIG_HOME": str(config), "STELAE_STATE_HOME": str(config / "state"),
        "STELAE_CUSTOM_TOOLS_CONFIG": str(config / "custom_tools.json"),
    }
    spec = {
        "mcpProxy": {"baseURL": base, "addr": addr, "name": "isolated-omo", "version": "1",
                     "type": "streamable-http", "eventsCommand": {
                         "command": sys.executable, "args": [str(ROOT / "scripts/omo_jobs.py"), "events"], "env": env,
                     }},
        "mcpServers": {"custom": {"type": "stdio", "command": sys.executable, "env": env,
                                  "args": [str(ROOT / "scripts/custom_tools_server.py")]}},
    }
    source = config / "disposable-proxy.json"
    source.write_text(json.dumps(spec))
    isolated = {k: v for k, v in os.environ.items() if not k.startswith("STELAE_")}

    def http(method, path, data=None):
        conn = HTTPConnection(addr, timeout=5)
        try:
            conn.request(method, path, data, {
                "Content-Type": "application/json", "Accept": "application/json, text/event-stream",
            })
            response = conn.getresponse()
            return response.status, response.headers.get_content_type(), response.read().decode()
        finally:
            conn.close()

    with subprocess.Popen([binary, "--config", str(source)], cwd=config, env=isolated) as process:
        try:
            for _ in range(80):
                try:
                    if http("GET", "/.well-known/mcp/manifest.json")[0] == 200:
                        break
                except OSError:
                    if process.poll() is not None:
                        raise
                    time.sleep(0.05)
            else:
                raise AssertionError("isolated MCP listener did not start")

            def rpc(method, params=None):
                data = json.dumps({"jsonrpc": "2.0", "id": "fixture", "method": method,
                                   "params": params or {}}).encode()
                status, content_type, body = http("POST", "/mcp", data)
                assert status == 200, body
                if content_type == "text/event-stream":
                    body = next(line[6:] for line in body.splitlines() if line.startswith("data: "))
                envelope = json.loads(body)
                assert "result" in envelope, envelope
                return envelope["result"]

            yield rpc
        finally:
            process.terminate()
            try:
                process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                process.kill()
