import asyncio
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from telethon.tl.types import User

from core import ai_smart_reply, contact_link_store, crm_store, dm_store
from services import dm_inbox_service, whatsapp_inbox_service, whatsapp_send_service
from services.whatsapp_bsp import InboundWaMessage
from services.whatsapp_dispatch import dispatch_lead_reply

SLOT = "account1"
CANDIDATE = 40321
PHONE = "919000000001"


@pytest.fixture(autouse=True)
def isolated_stores(monkeypatch, tmp_path):
    monkeypatch.setattr(crm_store, "_CRM_FILE", str(tmp_path / "crm.json"))
    monkeypatch.setattr(contact_link_store, "_LINKS_FILE", str(tmp_path / "links.json"))
    monkeypatch.setattr(dm_store, "STATE_DIR", str(tmp_path / "inbox"))


def test_telegram_inbound_opt_out_blocks_queued_and_forced_reply(monkeypatch):
    received = SimpleNamespace(message=SimpleNamespace(id=9, message="STOP!"))
    monkeypatch.setattr(dm_inbox_service, "validate_incoming_dm", AsyncMock(
        return_value=(True, {"user_id": CANDIDATE, "username": "", "name": "Test candidate"}),
    ))
    monkeypatch.setattr(dm_inbox_service, "append_message", Mock(return_value=({}, {}, False)))
    monkeypatch.setattr(ai_smart_reply, "is_enabled", Mock(side_effect=AssertionError("AI path entered")))

    async def scenario():
        # A redelivery can arrive after the inbox stored the message but before consent did.
        await dm_inbox_service._handle_dm_event(SLOT, received, direction="in", increment_unread=True)
        for force in (False, True):
            assert await ai_smart_reply.generate_and_send(
                SLOT, CANDIDATE, user_message_id=8, user_text="Please reply", force=force,
            ) == {"ok": False, "reason": "user_opt_out"}
        await ai_smart_reply.maybe_schedule_ai_reply(
            SLOT, CANDIDATE, message_id=10, text="Another enquiry", lead={},
        )

    asyncio.run(scenario())
    assert crm_store.automated_reply_opted_out("account2", CANDIDATE)


def test_whatsapp_inbound_opt_out_blocks_provider_and_survives_link_and_deletion(monkeypatch):
    monkeypatch.setattr(whatsapp_inbox_service, "is_whatsapp_enabled", lambda: True)
    monkeypatch.setattr(whatsapp_inbox_service, "_default_slot", lambda: SLOT)
    monkeypatch.setattr(whatsapp_inbox_service, "ACCOUNTS", {SLOT})
    monkeypatch.setattr(whatsapp_inbox_service, "_broadcast_inbox", AsyncMock())
    monkeypatch.setattr("services.block_service.ensure_blocked_lead_status", Mock())
    monkeypatch.setattr("services.crm_service.enrich_conversation", lambda slot, conversation: conversation)
    monkeypatch.setattr(whatsapp_send_service, "is_whatsapp_enabled", lambda: True)
    monkeypatch.setattr(whatsapp_send_service, "ACCOUNTS", {SLOT})
    monkeypatch.setattr(whatsapp_send_service, "_within_24h_window", lambda *args: True)
    provider = SimpleNamespace(configured=True, send_text=AsyncMock(return_value={"ok": False}))
    monkeypatch.setattr(whatsapp_send_service, "get_bsp_client", lambda: provider)

    async def scenario():
        message = InboundWaMessage(PHONE, "test-opt-out", "Please stop messaging me!", None, "")
        first = await whatsapp_inbox_service.handle_inbound_message(message)
        assert first["ok"] and first["wa_only"]
        before = json.loads(Path(crm_store._CRM_FILE).read_text(encoding="utf-8"))
        assert (await whatsapp_inbox_service.handle_inbound_message(message))["duplicate"]
        after = json.loads(Path(crm_store._CRM_FILE).read_text(encoding="utf-8"))
        assert before["automated_reply_opt_outs"] == after["automated_reply_opt_outs"]

        contact_link_store.link_phone(SLOT, CANDIDATE, PHONE, linked_by="operator")
        assert crm_store.automated_reply_opted_out(SLOT, CANDIDATE)
        assert crm_store.delete_lead(SLOT, first["user_id"])
        with pytest.raises(crm_store.AutomatedReplyOptOut):
            await dispatch_lead_reply(SLOT, CANDIDATE, "Automated", sent_by="ai", channel="whatsapp")
        provider.send_text.assert_not_awaited()
        await whatsapp_send_service.send_text(SLOT, CANDIDATE, "Manual assistance", sent_by="manual")
        provider.send_text.assert_awaited_once_with(PHONE, "Manual assistance")

    asyncio.run(scenario())


def test_telegram_rechecks_opt_out_after_loading_the_provider_recipient(monkeypatch):
    from core import telegram_client

    async def resolve_entity(user_id):
        crm_store.record_automated_reply_opt_out(user_id, channel="telegram")
        return User(id=user_id)

    provider = SimpleNamespace(get_entity=resolve_entity, send_message=AsyncMock())

    async def run_operation(slot, run):
        return await run(provider)

    monkeypatch.setattr(telegram_client, "run_dm_operation", run_operation)
    monkeypatch.setattr(dm_inbox_service, "_is_logged_in", lambda slot: True)
    monkeypatch.setattr(dm_inbox_service, "attach_handlers", AsyncMock())
    monkeypatch.setattr(dm_inbox_service, "_broadcast_inbox", AsyncMock())
    monkeypatch.setattr("services.block_service.assert_not_blocked", Mock())

    with pytest.raises(crm_store.AutomatedReplyOptOut):
        asyncio.run(dm_inbox_service.run_dm_send(SLOT, CANDIDATE, "Automated", sent_by="ai"))
    provider.send_message.assert_not_awaited()


def test_unrelated_text_does_not_opt_out():
    from services.crm_service import capture_automated_reply_opt_out

    capture_automated_reply_opt_out("Can you tell me when to stop?", CANDIDATE, channel="telegram")
    assert not crm_store.automated_reply_opted_out(SLOT, CANDIDATE)


def test_telegram_history_sync_captures_candidate_opt_out(monkeypatch):
    monkeypatch.setattr("services.block_service.assert_not_blocked", Mock())
    candidate = User(id=CANDIDATE, first_name="Candidate")

    async def messages(entity, **kwargs):
        yield SimpleNamespace(id=8, message="STOP", out=False, date=None, media=None)

    client = SimpleNamespace(get_entity=AsyncMock(return_value=candidate), iter_messages=messages)
    asyncio.run(dm_inbox_service._sync_conversation_with_client(
        client, SLOT, CANDIDATE, touch_crm=False,
    ))
    assert crm_store.automated_reply_opted_out(SLOT, CANDIDATE)
