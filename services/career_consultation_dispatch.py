"""Project durable CRM enquiries and send only scoped consultation messages."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
import logging
import os
import re
from urllib.parse import urlsplit

import httpx

from core import crm_store
from core.block_store import is_blocked
from core.dm_store import load_inbox
from services.whatsapp_dispatch import dispatch_lead_reply

logger = logging.getLogger(__name__)
REMINDER_DELAY = timedelta(hours=18)
CONTACT_WINDOW = timedelta(hours=23)
RETRY_DELAY = timedelta(minutes=5)
_TOKEN = re.compile(r"[0-9a-f-]{36}\.[0-9a-f]{64}")


def _eligible(record: dict, now: datetime) -> bool:
    if (
        record["withdrawn"] or not record.get("qualified_at") or not record.get("recipient_slot")
        or record.get("followup_stopped") or record.get("delivery_claim")
    ):
        return False
    consented = datetime.fromisoformat(record["consented_at"])
    if not timedelta(0) <= now - consented < CONTACT_WINDOW:
        return False
    invite = record.get("invite_at")
    return not invite or (not record.get("reminder_at") and now - datetime.fromisoformat(invite) >= REMINDER_DELAY)


def _handled_by_staff(record: dict) -> bool:
    slot, recipient = record["recipient_slot"], record["recipient_id"]
    if is_blocked(slot, recipient):
        return True
    conversation = (load_inbox(slot).get("conversations") or {}).get(str(recipient), {})
    return any(
        m.get("direction") == "out" and (m.get("timestamp") or "") >= record["consented_at"]
        and (m.get("sent_by") or "") in {"manual", "operator", "native", "telegram", "telegram_app", "ai_approved"}
        for m in conversation.get("messages") or []
    )


def _booking_link(token: str) -> str | None:
    base = os.getenv("OPERATIONS_PUBLIC_URL", "").strip().rstrip("/")
    origin = urlsplit(base)
    if (
        origin.scheme != "https" or not origin.hostname or origin.username or origin.password
        or origin.path or origin.query or origin.fragment or not _TOKEN.fullmatch(token)
    ):
        return None
    return f"{base}/career-consultation#{token}"


async def sync_and_follow_up() -> None:
    if os.getenv("CAREER_FUNNEL_ENABLED") != "true":
        return
    peer_url = os.getenv("OPERATIONS_INTERNAL_URL", "").rstrip("/")
    service_token = os.getenv("INTERNAL_SERVICE_TOKEN", "").strip()
    if not peer_url or not service_token:
        return
    may_send = os.getenv("CAREER_AUTOMATED_FOLLOWUPS") == "true"
    now = datetime.now(timezone.utc)
    async with httpx.AsyncClient(timeout=8) as client:
        for record in crm_store.career_dispatch_records():
            lead_id = record["id"]
            snapshot = {key: record.get(key) for key in (
                "id", "source", "source_code", "consented_at", "qualified_at", "target_role", "withdrawn",
            )}
            snapshot.update(
                target_role=snapshot["target_role"] or "",
                contact_slot=record.get("recipient_slot"),
                contact_user_id=record.get("recipient_id"),
            )
            send_due = may_send and _eligible(record, now)
            if not send_due and snapshot == record.get("operations_projection"):
                continue
            next_check = record.get("check_after")
            if next_check and snapshot == record.get("operations_projection") and now < datetime.fromisoformat(next_check):
                continue
            try:
                result = await client.post(
                    f"{peer_url}/internal/v1/career-enquiries",
                    json=snapshot, headers={"X-Internal-Service-Token": service_token},
                )
                result.raise_for_status()
                state = result.json()
            except (httpx.HTTPError, ValueError):
                logger.warning("Career enquiry projection unavailable")
                break
            crm_store.update_career_dispatch(
                lead_id, operations_projection=snapshot, check_after=(now + RETRY_DELAY).isoformat(),
                **({"followup_stopped": "already_booked"} if state.get("booked") else {}),
            )
            if not send_due or state.get("withdrawn") or state.get("booked"):
                continue
            link = _booking_link(str(state.get("booking_token") or ""))
            if not link:
                continue
            if _handled_by_staff(record):
                crm_store.update_career_dispatch(lead_id, followup_stopped="operator_handling")
                continue
            reminder = bool(record.get("invite_at"))
            if not crm_store.update_career_dispatch(lead_id, delivery_claim="reminder" if reminder else "invite"):
                continue
            intro = (
                "A reminder about the free career consultation you requested."
                if reminder else "Thanks for requesting a free career consultation with TeleAutomation."
            )
            try:
                result = await dispatch_lead_reply(
                    record["recipient_slot"], record["recipient_id"],
                    f"{intro} Choose a 30-minute call: {link}\nReply STOP to end automated messages.",
                    sent_by="career_consultation", channel=record["consent_channel"],
                )
            except Exception as exc:
                # The provider may have accepted the request before a timeout. Do not repeat it.
                logger.warning("Career consultation delivery requires review: %s", type(exc).__name__)
                crm_store.update_career_dispatch(lead_id, delivery_claim=None, followup_stopped="delivery_review")
            else:
                if result.get("message"):
                    field = "reminder_at" if reminder else "invite_at"
                    crm_store.update_career_dispatch(lead_id, delivery_claim=None, **{field: now.isoformat()})
                else:
                    crm_store.update_career_dispatch(lead_id, delivery_claim=None, followup_stopped="delivery_review")
