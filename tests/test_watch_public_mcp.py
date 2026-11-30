import os
import subprocess
import sys
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, HTTPServer
from threading import Thread

import pytest


@pytest.mark.parametrize("readiness", [HTTPStatus.OK, HTTPStatus.SERVICE_UNAVAILABLE])
def test_protected_watchdog_uses_connector_readiness_not_anonymous_mcp(
    readiness: HTTPStatus,
) -> None:
    requests: list[tuple[str, str]] = []

    class Connector(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            requests.append(("GET", self.path))
            self.send_response(readiness if self.path == "/ready" else HTTPStatus.NOT_FOUND)
            self.end_headers()

        def do_POST(self) -> None:
            requests.append(("POST", self.path))
            self.send_response(HTTPStatus.UNAUTHORIZED)
            self.end_headers()

    with HTTPServer(("127.0.0.1", 0), Connector) as server:
        port = server.server_port
        thread = Thread(target=server.serve_forever)
        thread.start()
        try:
            result = subprocess.run(
                [sys.executable, "-c", "from scripts.watch_public_mcp import ok; print(ok())"],
                env={
                    **os.environ,
                    "CF_METRICS_PORT": str(port),
                    "PUBLIC_BASE_URL": f"http://127.0.0.1:{port}",
                },
                capture_output=True,
                text=True,
                timeout=5,
            )
        finally:
            server.shutdown()
            thread.join()

    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == str(readiness == HTTPStatus.OK)
    assert requests == [("GET", "/ready")]
