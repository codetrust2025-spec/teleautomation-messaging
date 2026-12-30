"""Web push really leaves this server, and what the push service answers is acted on.

A local HTTP server stands in for the browser vendor's push service: nothing reaches a real device."""

from __future__ import annotations

import base64
import http.server
import os
import threading

import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec

from features import web_push


def _b64(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).decode().rstrip("=")


@pytest.fixture
def push_service(tmp_path, monkeypatch):
    monkeypatch.delenv("WEB_PUSH_VAPID_PUBLIC_KEY", raising=False)
    monkeypatch.delenv("WEB_PUSH_VAPID_PRIVATE_KEY", raising=False)
    monkeypatch.setattr(web_push, "DATA_DIR", str(tmp_path))
    monkeypatch.setattr(web_push, "_SUBS_PATH", str(tmp_path / "subs.json"))
    monkeypatch.setattr(web_push, "_VAPID_PATH", str(tmp_path / "vapid.json"))
    state = {"status": 201, "requests": 0}

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_POST(self):  # noqa: N802
            self.rfile.read(int(self.headers.get("Content-Length", 0)))
            state["requests"] += 1
            self.send_response(state["status"])
            self.end_headers()

        def log_message(self, *args):
            pass

    server = http.server.HTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    device = ec.generate_private_key(ec.SECP256R1()).public_key().public_bytes(
        serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint)
    web_push.register_subscription(
        username="fixture", endpoint=f"http://127.0.0.1:{server.server_port}/push/1",
        p256dh=_b64(device), auth=_b64(os.urandom(16)))
    yield state
    server.shutdown()
    server.server_close()


def _send() -> int:
    return web_push.send_to_user("fixture", title="t", body="b")


def test_a_push_signed_with_the_generated_key_reaches_the_push_service(push_service):
    assert "BEGIN" in web_push.vapid_keys()["private_key"]  # how the server stores the key it generates
    assert _send() == 1
    assert push_service["requests"] == 1


@pytest.mark.parametrize("status,left", [(404, 0), (410, 0), (403, 1), (500, 1)])
def test_only_an_expired_subscription_is_removed(push_service, status, left):
    push_service["status"] = status
    assert _send() == 0
    assert web_push.status()["total_subscriptions"] == left


def test_a_push_nobody_got_is_not_reported_as_delivered(push_service, tmp_path, monkeypatch):
    from fastapi.testclient import TestClient
    from features import service_inbox
    import main

    monkeypatch.setenv("INTERNAL_SERVICE_TOKEN", "service-fixture")
    monkeypatch.delenv("WHATSAPP_SLOTS_NOTIFY_PHONES", raising=False)
    monkeypatch.setattr(service_inbox, "_PATH", str(tmp_path / "inbox.json"))
    client = TestClient(main.app)

    def post():
        return client.post("/internal/v1/notifications", json={"title": "t", "body": "b", "tag": "t", "whatsapp_text": ""},
                           headers={"X-Internal-Service-Token": "service-fixture", "X-Idempotency-Key": "k"})

    push_service["status"] = 500
    assert post().status_code == 503  # Operations keeps it and tries again
    push_service["status"] = 201
    assert post().json()["web_push_deliveries"] == 1
