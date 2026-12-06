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
    monkeypatch.setenv("CAREER_PRIVACY_NOTICE_URL", "https://example.test/privacy")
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
    # A follow-up answer never re-enrols someone who opted out ...
    assert career_consultation_intake.capture_request(
        SLOT, USER_ID, "Target role: Analyst\nTimeline: 1 month", channel="telegram") is None
    assert crm_store.career_consultation_reporting_records() == []
    # ... but sending the consent message again is a fresh, recorded opt-in.
    assert career_consultation_intake.capture_request(SLOT, USER_ID, message, channel="telegram") == "request"
    assert not crm_store.automated_reply_opted_out(SLOT, USER_ID)
    saved = json.loads(Path(crm_store._CRM_FILE).read_text(encoding="utf-8"))
    assert saved["automated_reply_opt_ins"][str(USER_ID)]["via"] == "consent"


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


def test_formatting_slips_are_tolerated_and_missing_answers_can_follow():
    sloppy = ("i agree to be contacted on this channel about my free career consultation\n"
              "source : MEMBER\nRole: \nwhen: 1 month")
    assert career_consultation_intake.capture_request(SLOT, USER_ID, sloppy, channel="telegram") == "request"
    record = crm_store.career_consultation_reporting_records()[0]
    assert record["qualified_at"] is None
    assert career_consultation_intake.capture_request(
        SLOT, USER_ID, "Role: Business analyst\nTimeline: within 3 months", channel="telegram") == "qualified"
    assert crm_store.career_consultation_reporting_records()[0]["qualified_at"]
    # An unrelated contact cannot qualify itself without consent.
    assert career_consultation_intake.capture_request(
        SLOT, USER_ID + 1, "Role: Analyst\nTimeline: 1 month", channel="telegram") is None


def test_intake_is_off_until_a_privacy_notice_is_published(monkeypatch):
    monkeypatch.delenv("CAREER_PRIVACY_NOTICE_URL")
    assert career_consultation_intake.capture_request(
        SLOT, USER_ID, request_message("member", role="Analyst", timeline="within 30 days"), channel="telegram") is None


def test_delete_my_data_erases_details_and_stops_messages():
    career_consultation_intake.capture_request(
        SLOT, USER_ID, request_message("member", role="Analyst", timeline="within 30 days"), channel="telegram")
    assert career_consultation_intake.capture_request(SLOT, USER_ID, "Mera data delete karo", channel="telegram") == "erased"
    saved = json.loads(Path(crm_store._CRM_FILE).read_text(encoding="utf-8"))
    record = next(iter(saved["career_consultation_requests"].values()))
    assert record["erase_requested_at"] and "target_role" not in record
    assert crm_store.automated_reply_opted_out(SLOT, USER_ID)
    assert not crm_store.has_career_consultation_request(SLOT, USER_ID)


def test_smart_reply_returns_after_the_consultation_window(monkeypatch):
    career_consultation_intake.capture_request(SLOT, USER_ID, request_message("member"), channel="telegram")
    assert crm_store.has_career_consultation_request(SLOT, USER_ID)
    data = json.loads(Path(crm_store._CRM_FILE).read_text(encoding="utf-8"))
    for record in data["career_consultation_requests"].values():
        record["consented_at"] = "2020-01-01T00:00:00+00:00"
    Path(crm_store._CRM_FILE).write_text(json.dumps(data), encoding="utf-8")
    assert not crm_store.has_career_consultation_request(SLOT, USER_ID)
    assert crm_store.purge_career_requests(180) == 1


def test_merged_duplicates_leave_a_tombstone_and_are_not_counted():
    from core.whatsapp_identity import phone_to_synthetic_user_id

    career_consultation_intake.capture_request(SLOT, USER_ID, request_message("community"), channel="telegram")
    career_consultation_intake.capture_request(
        SLOT, phone_to_synthetic_user_id(PHONE), request_message("website"), channel="whatsapp", phone=PHONE)
    assert len(crm_store.career_consultation_reporting_records()) == 2
    contact_link_store.link_phone(SLOT, USER_ID, PHONE, linked_by="operator")
    career_consultation_intake.capture_request(
        SLOT, USER_ID, request_message("community", role="Analyst", timeline="within 30 days"), channel="telegram")
    saved = json.loads(Path(crm_store._CRM_FILE).read_text(encoding="utf-8"))["career_consultation_requests"]
    assert len(saved) == 2
    merged = [record for record in saved.values() if record.get("merged_into")]
    assert len(merged) == 1 and merged[0]["merged_into"] in saved
    assert len(crm_store.career_consultation_reporting_records()) == 1
