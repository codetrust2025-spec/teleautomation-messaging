import asyncio
import hashlib
import hmac
import json
from pathlib import Path
from unittest.mock import Mock

import httpx
import pytest
from fastapi import FastAPI

from core import ai_smart_reply, block_store, contact_link_store, crm_store, dm_store
from core.whatsapp_api import install_whatsapp_routes
from services import career_consultation_intake, crm_service, whatsapp_inbox_service
from services.whatsapp_bsp import InboundWaMessage

SLOT = "account1"
PHONE = "919000000001"
USER_ID = 553322


@pytest.fixture(autouse=True)
def isolated_stores(monkeypatch, tmp_path):
    monkeypatch.setattr(crm_store, "_CRM_FILE", str(tmp_path / "crm.json"))
    monkeypatch.setattr(block_store, "_BLOCK_FILE", str(tmp_path / "blocked.json"))
    monkeypatch.setattr(contact_link_store, "_LINKS_FILE", str(tmp_path / "links.json"))
    monkeypatch.setattr(dm_store, "STATE_DIR", str(tmp_path / "inbox"))
    monkeypatch.setenv("CAREER_CONSULTATION_SOURCE_CODES", json.dumps({
        "community": "telegram", "website": "whatsapp", "member": "referral",
    }))


def request_message(code, *, role="", timeline=""):
    return (
        f"{career_consultation_intake.CONSENT_NOTICE}\nSource: {code}\n"
        f"Target role: {role}\nTimeline: {timeline}"
    )


def test_candidate_qualifies_once_and_retains_first_source_after_linked_whatsapp_redelivery(monkeypatch):
    telegram = request_message("community")
    career_consultation_intake.capture_request(SLOT, USER_ID, telegram, channel="telegram")
    contact_link_store.link_phone(SLOT, USER_ID, PHONE, linked_by="operator")
    whatsapp = InboundWaMessage(
        PHONE, "sandbox-intake", request_message("member", role="Data analyst", timeline="within 30 days"),
        None, "",
    )
    monkeypatch.setattr(whatsapp_inbox_service, "is_whatsapp_enabled", lambda: True)
    monkeypatch.setattr(whatsapp_inbox_service, "ACCOUNTS", {SLOT})
    monkeypatch.setattr(whatsapp_inbox_service, "append_message", Mock(return_value=({}, {}, False)))
    for _ in range(2):
        assert asyncio.run(whatsapp_inbox_service.handle_inbound_message(whatsapp))["duplicate"]

    records = crm_store.career_consultation_reporting_records()
    assert len(records) == 1
    assert records[0]["source"] == "telegram"
    assert records[0]["qualified_at"]
    stats = crm_service.compute_crm_stats()["career_consultation"]
    assert stats["new_today"] == 1
    assert stats["qualified_this_month"] == 1
    assert stats["by_source"]["referral"]["new_today"] == 0
    saved = json.loads(Path(crm_store._CRM_FILE).read_text(encoding="utf-8"))
    first = next(iter(saved["career_consultation_requests"].values()))
    assert first["consent_channel"] == "telegram"
    assert first["target_role"] == "Data analyst"


@pytest.mark.parametrize("message", [
    "Source: member\nTarget role: Data analyst\nTimeline: within 30 days",
    request_message("unknown"),
    request_message("website"),
    request_message("member") + "\nSource: community",
])
def test_no_implicit_consent_or_unrecognized_source(message):
    career_consultation_intake.capture_request(SLOT, USER_ID, message, channel="telegram")
    assert crm_store.career_consultation_reporting_records() == []


def test_intake_stays_off_without_source_configuration_and_respects_revocation(monkeypatch):
    message = request_message("member", role="Software engineer", timeline="within 90 days")
    monkeypatch.delenv("CAREER_CONSULTATION_SOURCE_CODES")
    career_consultation_intake.capture_request(SLOT, USER_ID, message, channel="telegram")
    assert crm_service._career_consultation_stats() is None
    monkeypatch.setenv("CAREER_CONSULTATION_SOURCE_CODES", '{"member":"referral"}')
    crm_store.record_automated_reply_opt_out(USER_ID, channel="telegram")
    career_consultation_intake.capture_request(SLOT, USER_ID, message, channel="telegram")
    assert crm_store.career_consultation_reporting_records() == []


def test_legacy_ai_paths_cannot_take_over_consultation_thread(monkeypatch):
    career_consultation_intake.capture_request(SLOT, USER_ID, request_message("member"), channel="telegram")
    monkeypatch.setattr(ai_smart_reply, "is_enabled", Mock(side_effect=AssertionError("Legacy AI invoked")))
    with pytest.raises(crm_store.CareerConsultationManualOnly):
        crm_store.assert_automated_reply_allowed(SLOT, USER_ID, "ai")
    crm_store.assert_automated_reply_allowed(SLOT, USER_ID, "manual")
    assert asyncio.run(ai_smart_reply.generate_and_send(
        SLOT, USER_ID, user_message_id=3, user_text="Can you help?", force=True,
    )) == {"ok": False, "reason": "career_consultation"}
    assert asyncio.run(ai_smart_reply.generate_suggestion(
        SLOT, USER_ID, user_message_id=3, user_text="Can you help?",
    )) == {"ok": False, "reason": "career_consultation"}


def test_signed_provider_webhook_records_one_source_attributed_request(monkeypatch):
    monkeypatch.setenv("WHATSAPP_WEBHOOK_SECRET", "fixture-signing-secret")
    monkeypatch.setattr("core.config.is_whatsapp_enabled", lambda: True)
    monkeypatch.setattr(whatsapp_inbox_service, "is_whatsapp_enabled", lambda: True)
    monkeypatch.setattr(whatsapp_inbox_service, "_default_slot", lambda: SLOT)
    monkeypatch.setattr(whatsapp_inbox_service, "ACCOUNTS", {SLOT})
    app = FastAPI()
    install_whatsapp_routes(app)
    payload = {
        "object": "whatsapp_business_account",
        "entry": [{"changes": [{"value": {"messages": [{
            "from": PHONE,
            "id": "sandbox-whatsapp-intake",
            "type": "text",
            "text": {"body": request_message("website", role="Developer", timeline="within 90 days")},
        }]}}]}],
    }
    raw = json.dumps(payload).encode()
    headers = {
        "X-Hub-Signature-256": "sha256=" + hmac.new(
            b"fixture-signing-secret", raw, hashlib.sha256,
        ).hexdigest(),
    }

    async def scenario():
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test",
        ) as client:
            unsigned = await client.post("/webhooks/whatsapp", content=raw)
            assert unsigned.status_code == 403
            assert crm_store.career_consultation_reporting_records() == []
            accepted = await client.post("/webhooks/whatsapp", content=raw, headers=headers)
            assert accepted.json()["inbound"][0]["ok"]
            replay = await client.post("/webhooks/whatsapp", content=raw, headers=headers)
            assert replay.json()["inbound"][0]["duplicate"]

    asyncio.run(scenario())
    assert crm_service.compute_crm_stats()["career_consultation"]["by_source"]["whatsapp"] == {
        "new_today": 1, "qualified_this_month": 1,
    }
