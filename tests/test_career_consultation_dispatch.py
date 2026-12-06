import asyncio
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, Mock

import httpx
import pytest

from core import crm_store
from services import career_consultation_dispatch as dispatch, career_consultation_intake as intake


@pytest.fixture
def fixture(monkeypatch, tmp_path):
    monkeypatch.setattr(crm_store, "_CRM_FILE", str(tmp_path / "crm.json"))
    monkeypatch.setattr(dispatch, "_handled_by_staff", lambda record: False)
    monkeypatch.setenv("CAREER_FUNNEL_ENABLED", "true")
    monkeypatch.setenv("CAREER_AUTOMATED_FOLLOWUPS", "true")
    monkeypatch.setenv("CAREER_CONSULTATION_SOURCE_CODES", '{"source":"telegram"}')
    monkeypatch.setenv("OPERATIONS_INTERNAL_URL", "http://operations.test")
    monkeypatch.setenv("OPERATIONS_PUBLIC_URL", "https://operations.example.test")
    monkeypatch.setenv("INTERNAL_SERVICE_TOKEN", "fixture-token")
    intake.capture_request("account1", 542137, (
        f"{intake.CONSENT_NOTICE}\nSource: source\nTarget role: Data analyst\nTimeline: within 30 days"
    ), channel="telegram")
    return crm_store.career_dispatch_records()[0]


def install_peer(monkeypatch, *, booked=False):
    calls = []

    def response(request):
        calls.append(request)
        return httpx.Response(200, json={
            "booked": booked, "withdrawn": False,
            "booking_token": "12345678-1234-1234-1234-123456789012." + "a" * 64,
        })

    factory = httpx.AsyncClient
    monkeypatch.setattr(dispatch.httpx, "AsyncClient", lambda **kwargs: factory(
        transport=httpx.MockTransport(response), **kwargs,
    ))
    return calls


def test_invites_once_then_stops_when_booked(monkeypatch, fixture):
    calls = install_peer(monkeypatch)
    sender = AsyncMock(return_value={"message": {"id": 7}})
    monkeypatch.setattr(dispatch, "dispatch_lead_reply", sender)
    asyncio.run(dispatch.sync_and_follow_up())
    asyncio.run(dispatch.sync_and_follow_up())
    assert len(calls) == 1
    sender.assert_awaited_once()
    call = sender.call_args
    assert call.kwargs == {"sent_by": "career_consultation", "channel": "telegram"}
    assert "free career consultation" in call.args[2]
    assert "Reply STOP" in call.args[2]
    assert "career-consultation#" in call.args[2]
    assert calls[0].headers["X-Internal-Service-Token"] == "fixture-token"


def test_withdrawal_after_claim_blocks_provider(monkeypatch, fixture):
    install_peer(monkeypatch)
    provider = Mock()

    async def withdraw_then_send(slot, user_id, *_args, **_kwargs):
        crm_store.record_automated_reply_opt_out(user_id, channel="telegram")
        crm_store.assert_career_delivery_allowed(slot, user_id, "telegram")
        provider()

    monkeypatch.setattr(dispatch, "dispatch_lead_reply", withdraw_then_send)
    asyncio.run(dispatch.sync_and_follow_up())
    asyncio.run(dispatch.sync_and_follow_up())
    provider.assert_not_called()
    saved = crm_store.career_dispatch_records()[0]
    assert saved["withdrawn"]
    assert saved["operations_projection"]["withdrawn"]


def test_no_retry_when_provider_acceptance_is_uncertain(monkeypatch, fixture):
    install_peer(monkeypatch)
    sent = AsyncMock(side_effect=TimeoutError)
    monkeypatch.setattr(dispatch, "dispatch_lead_reply", sent)
    asyncio.run(dispatch.sync_and_follow_up())
    asyncio.run(dispatch.sync_and_follow_up())
    sent.assert_awaited_once()
    assert crm_store.career_dispatch_records()[0]["followup_stopped"] == "delivery_review"


def test_booked_enquiry_gets_no_reminder(monkeypatch, fixture):
    calls = install_peer(monkeypatch, booked=True)
    crm_store.update_career_dispatch(
        fixture["id"], invite_at=(datetime.now(timezone.utc) - timedelta(hours=19)).isoformat(),
    )
    sender = AsyncMock()
    monkeypatch.setattr(dispatch, "dispatch_lead_reply", sender)
    asyncio.run(dispatch.sync_and_follow_up())
    assert len(calls) == 1
    sender.assert_not_awaited()
    assert crm_store.career_dispatch_records()[0]["followup_stopped"] == "already_booked"
