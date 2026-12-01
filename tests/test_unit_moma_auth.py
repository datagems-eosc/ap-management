import json
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest
from fastapi.security import HTTPAuthorizationCredentials

from ap_management.di import get_moma_svc


@pytest.fixture
def fake_moma(monkeypatch):
    """A local stand-in for moma-management that records the Authorization header it gets."""
    seen = []

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            seen.append(self.headers.get("Authorization"))
            body = json.dumps({"aps": []}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    server = HTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    monkeypatch.setenv("MOMA_MANAGEMENT_BASE_URL",
                       f"http://127.0.0.1:{server.server_port}")
    yield seen
    server.shutdown()


@pytest.mark.asyncio
async def test_caller_token_is_forwarded_to_moma(fake_moma):
    """moma-management rejects anonymous calls, so it must see the caller's own token."""
    creds = HTTPAuthorizationCredentials(scheme="Bearer", credentials="user-token")
    await get_moma_svc(creds).api.v1.aps.empty_path_segment.get()
    assert fake_moma == ["Bearer user-token"]


@pytest.mark.asyncio
async def test_no_token_means_anonymous_call(fake_moma):
    await get_moma_svc(None).api.v1.aps.empty_path_segment.get()
    assert fake_moma == [None]
