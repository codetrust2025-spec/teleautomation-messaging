import asyncio
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import AsyncMock, Mock

import httpx
import pytest

from core import contact_link_store, crm_store, dm_store
from services import career_consultation_dispatch as dispatch, career_consultation_intake as intake

TOKEN = "12345678-1234-1234-1234-123456789012." + "a" * 64
REQUEST = f"{intake.CONSENT_NOTICE}\nSource: source\nTarget role: Data analyst\nTimeline: within 30 days"


@pytest.fixture
def fixture(monkeypatch, tmp_path):
    monkeypatch.setattr(crm_store, "_CRM_FILE", str(tmp_path / "crm.json"))
    monkeypatch.setattr(contact_link_store, "_LINKS_FILE", str(tmp_path / "links.json"))
    monkeypatch.setattr(dm_store, "STATE_DIR", str(tmp_path / "inbox"))
    monkeypatch.setattr(dispatch, "_handled_by_staff", lambda record: False)
    monkeypatch.setattr(dispatch, "_last_purge", float("inf"))
    for key, value in {
        "CAREER_FUNNEL_ENABLED": "true", "CAREER_AUTOMATED_FOLLOWUPS": "true",
        "CAREER_CONSULTATION_SOURCE_CODES": '{"source":"telegram","site":"whatsapp"}',
        "CAREER_PRIVACY_NOTICE_URL": "https://example.test/privacy",
        "OPERATIONS_INTERNAL_URL": "http://operations.test", "OPERATIONS_PUBLIC_URL": "https://operations.example.test",
        "INTERNAL_SERVICE_TOKEN": "fixture-token",
    }.items():
        monkeypatch.setenv(key, value)
    intake.capture_request("account1", 542137, REQUEST, channel="telegram")
    return crm_store.career_dispatch_records()[0]


class Peer:
    """A stand-in Operations service recording what Messaging sends it."""

    def __init__(self, *, booked=False, contract=2):
        self.enquiries, self.acks, self.notifications = [], [], []
        self.booked, self.contract = booked, contract
        self.reject = set()
        self.pending = set()

    def __call__(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path.endswith("/contract"):
            return httpx.Response(200, json={"contract": self.contract})
        if path.endswith("/career-enquiries"):
            body = json.loads(request.content)
            self.enquiries.append(body)
            if body["id"] in self.reject:
                return httpx.Response(422, json={})
            if body["id"] in self.pending:
                return httpx.Response(409, json={"detail": {"code": "pending"}})
            return httpx.Response(200, json={"booked": self.booked, "withdrawn": body["withdrawn"],
                                              "erased": body["erase"], "booking_token": TOKEN,
                                              "slots_available": True})
        if path.endswith("/claim"):
            notes, self.notifications = self.notifications, []
            return httpx.Response(200, json={"notifications": notes})
        if path.endswith("/ack"):
            self.acks.append(json.loads(request.content)["outcome"])
            return httpx.Response(200, json={"ok": True})
        return httpx.Response(404, json={})


def install(monkeypatch, peer):
    factory = httpx.AsyncClient
    monkeypatch.setattr(dispatch.httpx, "AsyncClient", lambda **kwargs: factory(
        transport=httpx.MockTransport(peer), **kwargs))
    return peer


def run():
    asyncio.run(dispatch.sync_and_follow_up())


def test_invites_once_with_privacy_notice_then_stops_when_booked(monkeypatch, fixture):
    peer = install(monkeypatch, Peer())
    sender = AsyncMock(return_value={"message": {"id": 7}})
    monkeypatch.setattr(dispatch, "dispatch_lead_reply", sender)
    run()
    run()
    assert len(peer.enquiries) == 1
    sender.assert_awaited_once()
    text = sender.call_args.args[2]
    assert sender.call_args.kwargs == {"sent_by": "career_consultation", "channel": "telegram"}
    assert "career-consultation#" in text and "Reply STOP" in text and "https://example.test/privacy" in text


def test_contract_mismatch_pauses_projection_and_sending(monkeypatch, fixture):
    peer = install(monkeypatch, Peer(contract=1))
    sender = AsyncMock()
    monkeypatch.setattr(dispatch, "dispatch_lead_reply", sender)
    run()
    assert peer.enquiries == [] and not sender.await_count


def test_one_rejected_enquiry_does_not_block_the_rest(monkeypatch, fixture):
    intake.capture_request("account1", 777001, REQUEST, channel="telegram")
    peer = install(monkeypatch, Peer())
    peer.reject.add(fixture["id"])
    monkeypatch.setattr(dispatch, "dispatch_lead_reply", AsyncMock(return_value={"message": {"id": 1}}))
    run()
    assert {body["id"] for body in peer.enquiries} == {r["id"] for r in crm_store.career_dispatch_records()}
    saved = {r["id"]: r for r in crm_store.career_dispatch_records()}
    assert saved[fixture["id"]]["projection_error"] == "422"
    assert sum(1 for r in saved.values() if r.get("operations_projection")) == 1


def test_withdrawal_after_claim_blocks_provider(monkeypatch, fixture):
    install(monkeypatch, Peer())
    provider = Mock()

    async def withdraw_then_send(slot, user_id, *_args, **_kwargs):
        crm_store.record_automated_reply_opt_out(user_id, channel="telegram")
        crm_store.assert_career_delivery_allowed(slot, user_id, "telegram")
        provider()

    monkeypatch.setattr(dispatch, "dispatch_lead_reply", withdraw_then_send)
    run()
    run()
    provider.assert_not_called()
    saved = crm_store.career_dispatch_records()[0]
    assert saved["withdrawn"] and saved["operations_projection"]["withdrawn"]


def test_no_retry_when_provider_acceptance_is_uncertain(monkeypatch, fixture):
    install(monkeypatch, Peer())
    sent = AsyncMock(side_effect=TimeoutError)
    monkeypatch.setattr(dispatch, "dispatch_lead_reply", sent)
    run()
    run()
    sent.assert_awaited_once()
    assert crm_store.career_dispatch_records()[0]["followup_stopped"] == "delivery_review"


def test_booked_enquiry_gets_no_reminder(monkeypatch, fixture):
    peer = install(monkeypatch, Peer(booked=True))
    crm_store.update_career_dispatch(fixture["id"], invite_at=(datetime.now(timezone.utc) - timedelta(hours=19)).isoformat())
    sender = AsyncMock()
    monkeypatch.setattr(dispatch, "dispatch_lead_reply", sender)
    run()
    assert len(peer.enquiries) == 1
    sender.assert_not_awaited()
    assert crm_store.career_dispatch_records()[0]["followup_stopped"] == "already_booked"


def test_missing_answers_get_one_question(monkeypatch, fixture):
    intake.capture_request("account1", 777002, f"{intake.CONSENT_NOTICE}\nSource: source", channel="telegram")
    install(monkeypatch, Peer())
    sender = AsyncMock(return_value={"message": {"id": 1}})
    monkeypatch.setattr(dispatch, "dispatch_lead_reply", sender)
    run()
    run()
    questions = [call for call in sender.call_args_list if "Target role:" in call.args[2]]
    assert len(questions) == 1 and questions[0].args[1] == 777002


def test_merges_are_projected_after_their_survivor_and_erasure_drops_contacts(monkeypatch, fixture):
    from core.whatsapp_identity import phone_to_synthetic_user_id

    phone = "919000000009"
    intake.capture_request("account1", phone_to_synthetic_user_id(phone),
                           f"{intake.CONSENT_NOTICE}\nSource: site", channel="whatsapp", phone=phone)
    contact_link_store.link_phone("account1", 542137, phone, linked_by="operator")
    intake.capture_request("account1", 542137, REQUEST, channel="telegram")
    peer = install(monkeypatch, Peer())
    monkeypatch.setattr(dispatch, "dispatch_lead_reply", AsyncMock(return_value={"message": {"id": 1}}))
    run()
    merged = [body for body in peer.enquiries if body["merged_into"]]
    assert len(merged) == 1
    assert peer.enquiries.index(merged[0]) > [b["id"] for b in peer.enquiries].index(merged[0]["merged_into"])

    assert intake.capture_request("account1", 542137, "delete my data", channel="telegram") == "erased"
    run()
    erased = [body for body in peer.enquiries if body["erase"]]
    assert erased and all(body["contact_user_id"] is None and body["target_role"] == "" for body in erased)
    stored = json.loads(Path(crm_store._CRM_FILE).read_text())["career_consultation_requests"]
    assert all(r["contact_ids"] == [] for r in stored.values() if r.get("erase_projected_at"))


def test_operations_messages_are_delivered_and_acknowledged(monkeypatch, fixture):
    peer = install(monkeypatch, Peer(booked=True))
    lead_id = "-".join([fixture["id"][:8], fixture["id"][8:12], fixture["id"][12:16], fixture["id"][16:20], fixture["id"][20:]])
    starts = (datetime.now(timezone.utc) + timedelta(days=1)).isoformat()
    peer.notifications = [
        {"id": 1, "claim_token": "a" * 32, "kind": "booking_confirmed", "lead": {"id": lead_id},
         "payload": {"starts_at": starts, "meeting_url": "https://meet.google.com/abc-defg-hij",
                     "booking_link": "https://operations.example.test/career-consultation#x"}},
        {"id": 2, "claim_token": "b" * 32, "kind": "quote", "lead": {"id": lead_id},
         "payload": {"offer": "Career coaching", "amount_minor": 1500000, "payment_link": "https://rzp.io/i/x"}},
        {"id": 3, "claim_token": "c" * 32, "kind": "quote", "lead": {"id": "00000000-0000-0000-0000-000000000000"},
         "payload": {"offer": "x", "amount_minor": 100, "payment_link": "https://rzp.io/i/y"}},
    ]
    sender = AsyncMock(return_value={"message": {"id": 1}})
    monkeypatch.setattr(dispatch, "dispatch_lead_reply", sender)
    run()
    texts = [call.args[2] for call in sender.call_args_list]
    assert any("meet.google.com" in text and "IST" in text for text in texts)
    assert any("₹15,000" in text and "rzp.io" in text for text in texts)
    assert peer.acks == ["delivered", "delivered", "undeliverable"]


def test_whatsapp_outside_window_without_template_is_handed_to_staff(monkeypatch, fixture):
    from services import whatsapp_send_service

    crm_store.update_career_dispatch(fixture["id"], consent_channel="whatsapp")
    peer = install(monkeypatch, Peer(booked=True))
    lead_id = "-".join([fixture["id"][:8], fixture["id"][8:12], fixture["id"][12:16], fixture["id"][16:20], fixture["id"][20:]])
    peer.notifications = [{"id": 9, "claim_token": "d" * 32, "kind": "payment_reminder", "lead": {"id": lead_id},
                           "payload": {"offer": "Resume review", "amount_minor": 300000, "payment_link": "https://rzp.io/i/z"}}]
    monkeypatch.setattr(whatsapp_send_service, "_within_24h_window", lambda *a: False)
    sender = AsyncMock()
    monkeypatch.setattr(dispatch, "dispatch_lead_reply", sender)
    run()
    assert peer.acks == ["window_closed"]
    sender.assert_not_awaited()


def test_indian_rupee_grouping():
    assert dispatch.rupees(50000000) == "₹5,00,000"
    assert dispatch.rupees(300000) == "₹3,000"
    assert dispatch.rupees(99) == "₹0"


def test_a_cycle_writes_the_store_once_and_caps_projections(monkeypatch, fixture):
    old = (datetime.now(timezone.utc) - timedelta(days=3)).isoformat()
    data = json.loads(Path(crm_store._CRM_FILE).read_text())
    for i in range(700):
        data["career_consultation_requests"][f"{i:032x}"] = {
            "contact_ids": [10**8 + i], "source": "telegram", "source_code": "source", "consent_channel": "telegram",
            "consent_notice_version": 2, "consented_at": old, "qualified_at": old, "target_role": "R",
            "timeline": "within 30 days", "recipient_slot": "account1", "recipient_id": 10**8 + i}
    Path(crm_store._CRM_FILE).write_text(json.dumps(data))
    peer = install(monkeypatch, Peer())
    monkeypatch.setattr(dispatch, "dispatch_lead_reply", AsyncMock(return_value={"message": {"id": 1}}))
    saves = Mock(wraps=crm_store._save)
    monkeypatch.setattr(crm_store, "_save", saves)
    run()
    assert len(peer.enquiries) == dispatch.MAX_PROJECTIONS_PER_CYCLE
    assert saves.call_count <= 5  # the invite for the one live enquiry, then one batch write
    for _ in range(3):
        run()
    assert len(peer.enquiries) == 701
    before = saves.call_count
    run()
    assert saves.call_count == before  # steady state: nothing changed, nothing written
