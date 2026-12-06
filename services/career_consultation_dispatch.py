"""Project consultation enquiries to Operations and deliver candidate messages.

Each cycle (every 30 s, from the Operations outbox loop):
1. checks that the serving Operations speaks the same contract version;
2. projects every changed enquiry (including merges, withdrawals and erasure);
   one rejected record never blocks the others;
3. sends the consented first-touch messages (invite, one reminder, or one
   question asking for a missing role/timeline) inside the provider window;
4. claims queued Operations messages (booking confirmations and reminders,
   cancellations, no-show re-booking, quotes, payment reminders, receipts,
   refunds), delivers each on the consent channel and acknowledges the outcome.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
import logging
import os
import re
import time
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo

import httpx

from core import crm_store
from core.block_store import is_blocked
from core.dm_store import load_inbox
from services.whatsapp_dispatch import dispatch_lead_reply

logger = logging.getLogger(__name__)
CONTRACT_VERSION = 2
REMINDER_DELAY = timedelta(hours=18)
CONTACT_WINDOW = timedelta(hours=23)
RETRY_DELAY = timedelta(minutes=5)
PENDING_RETRY = timedelta(seconds=30)
STALE_CLAIM = timedelta(minutes=10)
PURGE_INTERVAL_SEC = 3600
MAX_PROJECTIONS_PER_CYCLE = 300
IST = ZoneInfo("Asia/Kolkata")
_TOKEN = re.compile(r"[0-9a-f-]{36}\.[0-9a-f]{64}")
_last_purge = 0.0
STOP_FOOTER = "\nReply STOP to end automated messages."


class ContractMismatch(RuntimeError):
    """The Operations release does not match this Messaging release."""


def _eligible(record: dict, now: datetime) -> bool:
    if (
        record["withdrawn"] or not record.get("qualified_at") or not record.get("recipient_slot")
        or record.get("followup_stopped") or record.get("delivery_claim")
        or record.get("merged_into") or record.get("erase_requested_at")
    ):
        return False
    consented = datetime.fromisoformat(record["consented_at"])
    if not timedelta(0) <= now - consented < CONTACT_WINDOW:
        return False
    invite = record.get("invite_at")
    return not invite or (not record.get("reminder_at") and now - datetime.fromisoformat(invite) >= REMINDER_DELAY)


def _needs_question(record: dict, now: datetime) -> bool:
    return (
        not record["withdrawn"] and not record.get("qualified_at") and record.get("recipient_slot")
        and not record.get("qualification_asked_at") and not record.get("delivery_claim")
        and not record.get("merged_into") and not record.get("erase_requested_at")
        and not record.get("followup_stopped")
        and timedelta(0) <= now - datetime.fromisoformat(record["consented_at"]) < CONTACT_WINDOW
    )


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


def _snapshot(record: dict) -> dict:
    erase = bool(record.get("erase_requested_at"))
    return {
        "id": record["id"], "source": record["source"], "source_code": record["source_code"],
        "consent_channel": record.get("consent_channel"),
        "consent_notice_version": int(record.get("consent_notice_version") or 1),
        "consented_at": record["consented_at"], "qualified_at": record.get("qualified_at"),
        "target_role": "" if erase else (record.get("target_role") or ""),
        "timeline": "" if erase else (record.get("timeline") or ""),
        "withdrawn": bool(record["withdrawn"] or erase), "erase": erase,
        "merged_into": record.get("merged_into"),
        "contact_slot": None if erase else record.get("recipient_slot"),
        "contact_user_id": None if erase else record.get("recipient_id"),
    }


def rupees(amount_minor: int) -> str:
    whole = f"{int(amount_minor) // 100}"
    head, tail = whole[:-3], whole[-3:]
    groups = []
    while len(head) > 2:
        groups.insert(0, head[-2:])
        head = head[:-2]
    if head:
        groups.insert(0, head)
    return "₹" + ",".join(groups + [tail]) if groups else "₹" + tail


def _when(iso: str) -> str:
    return datetime.fromisoformat(iso).astimezone(IST).strftime("%a %d %b, %I:%M %p")


def render(kind: str, payload: dict) -> str | None:
    """Plain-language candidate messages for each Operations notification."""
    link = payload.get("booking_link") or ""
    texts = {
        "slots_available": f"New times for your free career consultation are open. Choose a 30-minute call: {link}",
        "booking_confirmed": (
            f"Your free career consultation is booked for {_when(payload['starts_at'])} IST. "
            f"Join here: {payload.get('meeting_url')}\nNeed another time? {link}") if payload.get("starts_at") else None,
        "booking_reminder_24h": (
            f"Reminder: your career consultation is on {_when(payload['starts_at'])} IST. "
            f"Join here: {payload.get('meeting_url')}\nNeed another time? {link}") if payload.get("starts_at") else None,
        "booking_reminder_1h": (
            f"Your career consultation starts in about an hour ({_when(payload['starts_at'])} IST). "
            f"Join here: {payload.get('meeting_url')}") if payload.get("starts_at") else None,
        "booking_cancelled": (
            "Sorry, our consultant can no longer make your consultation time. "
            f"Please choose a new time: {link}"),
        "no_show_rebook": f"We missed you at your consultation. You can choose a new time here: {link}",
        "quote": (
            f"Thank you for the consultation. As discussed, {payload.get('offer')} is "
            f"{rupees(payload.get('amount_minor') or 0)}. Pay securely here: {payload.get('payment_link')}"),
        "payment_reminder": (
            f"A reminder that your payment link for {payload.get('offer')} "
            f"({rupees(payload.get('amount_minor') or 0)}) is still open: {payload.get('payment_link')}"),
        "payment_received": (
            f"We have received your payment of {rupees(payload.get('amount_minor') or 0)}. Thank you!"
            + (" The remaining balance can be paid with the same link." if payload.get("status") == "partially_paid" else "")),
        "refund_processed": (
            f"Your refund of {rupees(payload.get('amount_minor') or 0)} has been processed by our payment provider."),
    }
    text = texts.get(kind)
    if not text or ("http" not in text and kind not in ("payment_received", "refund_processed")):
        return None
    return text + STOP_FOOTER


def _template_params(kind: str, payload: dict) -> list[str]:
    return [str(value) for value in (
        _when(payload["starts_at"]) if payload.get("starts_at") else "",
        payload.get("meeting_url") or "", payload.get("booking_link") or "",
        payload.get("offer") or "", rupees(payload.get("amount_minor") or 0), payload.get("payment_link") or "",
    )]


async def _deliver(record: dict, kind: str, text: str, payload: dict) -> str:
    """Send one message on the consent channel. Returns an Operations ack outcome."""
    from services import whatsapp_send_service
    from core.whatsapp_templates import get_template

    slot, recipient, channel = record["recipient_slot"], record["recipient_id"], record["consent_channel"]
    if channel == "whatsapp" and not whatsapp_send_service._within_24h_window(slot, recipient):
        template = get_template(f"career_{kind}")
        if not template:
            return "window_closed"
        if not crm_store.update_career_dispatch(record["id"], delivery_claim=kind,
                                                delivery_claimed_at=datetime.now(timezone.utc).isoformat()):
            return "withdrawn"
        try:
            result = await whatsapp_send_service.send_template(
                slot, recipient, f"career_{kind}", _template_params(kind, payload), sent_by="career_consultation")
        except Exception as exc:  # noqa: BLE001
            logger.warning("Career template delivery needs review: %s", type(exc).__name__)
            return "uncertain"
        finally:
            crm_store.update_career_dispatch(record["id"], delivery_claim=None)
        return "delivered" if result.get("ok") else "failed"
    if not crm_store.update_career_dispatch(record["id"], delivery_claim=kind,
                                            delivery_claimed_at=datetime.now(timezone.utc).isoformat()):
        return "withdrawn"
    try:
        result = await dispatch_lead_reply(slot, recipient, text, sent_by="career_consultation", channel=channel)
    except crm_store.AutomatedReplyOptOut:
        return "withdrawn"
    except Exception as exc:  # noqa: BLE001 - the provider may have accepted it; never repeat
        logger.warning("Career consultation delivery requires review: %s", type(exc).__name__)
        return "uncertain"
    finally:
        crm_store.update_career_dispatch(record["id"], delivery_claim=None)
    return "delivered" if result.get("message") else "uncertain"


def _release_stale_claims(records: list[dict], now: datetime) -> None:
    for record in records:
        claimed = record.get("delivery_claimed_at")
        if record.get("delivery_claim") and (not claimed or now - datetime.fromisoformat(claimed) > STALE_CLAIM):
            crm_store.update_career_dispatch(record["id"], delivery_claim=None, followup_stopped="delivery_review")
            record["delivery_claim"] = None
            record["followup_stopped"] = "delivery_review"


async def _check_contract(client: httpx.AsyncClient, peer_url: str, headers: dict) -> None:
    response = await client.get(f"{peer_url}/internal/v1/career-funnel/contract", headers=headers)
    response.raise_for_status()
    if response.json().get("contract") != CONTRACT_VERSION:
        raise ContractMismatch("Operations career-funnel contract differs from Messaging")


async def _project(client, peer_url, headers, record, now, may_send) -> tuple[dict | None, dict]:
    """Send the enquiry to Operations when it changed. Returns Operations' state (or
    None when nothing was sent) and the bookkeeping fields to store for the record.
    Raises httpx errors only when Operations itself is unavailable."""
    snapshot = _snapshot(record)
    unchanged = snapshot == record.get("operations_projection")
    send_due = may_send and _eligible(record, now)
    next_check = record.get("check_after")
    if unchanged and (not send_due or (next_check and now < datetime.fromisoformat(next_check))):
        return None, {}
    if not unchanged and next_check and record.get("projection_pending") and now < datetime.fromisoformat(next_check):
        return None, {}
    result = await client.post(f"{peer_url}/internal/v1/career-enquiries", json=snapshot, headers=headers)
    if result.status_code == 409:
        return None, {"projection_pending": True, "check_after": (now + PENDING_RETRY).isoformat()}
    if 400 <= result.status_code < 500:
        # This record is malformed for Operations; report it and keep going.
        logger.warning("Career enquiry %s rejected by Operations: %s", record["id"][:8], result.status_code)
        return None, {"projection_error": f"{result.status_code}", "check_after": (now + RETRY_DELAY).isoformat()}
    result.raise_for_status()
    state = result.json()
    fields = {"operations_projection": snapshot, "check_after": (now + RETRY_DELAY).isoformat(),
              "projection_pending": False, "projection_error": None}
    if state.get("booked"):
        fields["followup_stopped"] = "already_booked"
    if state.get("erased") and record.get("erase_requested_at"):
        fields.update(erase_projected_at=now.isoformat(), contact_ids=[])
    return state, fields


async def _first_touch(record: dict, state: dict | None, now: datetime) -> None:
    if _needs_question(record, now):
        if _handled_by_staff(record):
            crm_store.update_career_dispatch(record["id"], followup_stopped="operator_handling")
            return
        text = ("Thanks for requesting a free career consultation. To book it, please reply with:\n"
                "Target role: <the job you want>\nTimeline: within 30 days / within 90 days / exploring")
        outcome = await _deliver(record, "qualification_question", text + STOP_FOOTER, {})
        crm_store.update_career_dispatch(record["id"], qualification_asked_at=now.isoformat(),
                                         **({"followup_stopped": "delivery_review"} if outcome == "uncertain" else {}))
        return
    if state is None or not _eligible(record, now) or state.get("withdrawn") or state.get("booked"):
        return
    link = _booking_link(str(state.get("booking_token") or ""))
    if not link:
        return
    if _handled_by_staff(record):
        crm_store.update_career_dispatch(record["id"], followup_stopped="operator_handling")
        return
    reminder = bool(record.get("invite_at"))
    intro = (
        "A reminder about the free career consultation you requested."
        if reminder else "Thanks for requesting a free career consultation with TeleAutomation."
    )
    waiting = "" if state.get("slots_available", True) else (
        " No times are free right now; the link will show new times and we will message you when they open.")
    notice = ""
    from services.career_consultation_intake import privacy_notice_url
    if not reminder and privacy_notice_url():
        notice = f"\nHow we use your details: {privacy_notice_url()}"
    text = f"{intro} Choose a 30-minute call: {link}{waiting}{notice}{STOP_FOOTER}"
    outcome = await _deliver(record, "reminder" if reminder else "invite", text, {})
    if outcome == "delivered":
        crm_store.update_career_dispatch(record["id"], **{("reminder_at" if reminder else "invite_at"): now.isoformat()})
    elif outcome != "withdrawn":
        crm_store.update_career_dispatch(record["id"], followup_stopped="delivery_review")


async def _deliver_notifications(client, peer_url, headers) -> int:
    response = await client.post(f"{peer_url}/internal/v1/career-notifications/claim",
                                 json={"limit": 25}, headers=headers)
    response.raise_for_status()
    records = {record["id"]: record for record in crm_store.career_dispatch_records()}
    delivered = 0
    for note in response.json().get("notifications") or []:
        record = records.get(note["lead"]["id"].replace("-", ""))
        text = render(note["kind"], note.get("payload") or {})
        if not record or record.get("erase_requested_at") or not record.get("recipient_slot") or not text:
            outcome = "undeliverable"
        elif record["withdrawn"]:
            outcome = "withdrawn"
        else:
            outcome = await _deliver(record, note["kind"], text, note.get("payload") or {})
        delivered += outcome == "delivered"
        await client.post(f"{peer_url}/internal/v1/career-notifications/{note['id']}/ack",
                          json={"claim_token": note["claim_token"], "outcome": outcome}, headers=headers)
    return delivered


async def sync_and_follow_up() -> None:
    global _last_purge
    if os.getenv("CAREER_FUNNEL_ENABLED") != "true":
        return
    if time.monotonic() - _last_purge > PURGE_INTERVAL_SEC:
        _last_purge = time.monotonic()
        crm_store.purge_career_requests(int(os.getenv("CAREER_RETENTION_DAYS", "180") or 180))
    peer_url = os.getenv("OPERATIONS_INTERNAL_URL", "").rstrip("/")
    service_token = os.getenv("INTERNAL_SERVICE_TOKEN", "").strip()
    if not peer_url or not service_token:
        return
    headers = {"X-Internal-Service-Token": service_token}
    may_send = os.getenv("CAREER_AUTOMATED_FOLLOWUPS") == "true"
    now = datetime.now(timezone.utc)
    records = crm_store.career_dispatch_records()
    _release_stale_claims(records, now)
    # Survivors before their duplicates, so a merge finds its target already projected.
    records.sort(key=lambda record: bool(record.get("merged_into")))
    async with httpx.AsyncClient(timeout=8) as client:
        try:
            await _check_contract(client, peer_url, headers)
        except (httpx.HTTPError, ValueError, ContractMismatch) as error:
            logger.warning("Career funnel paused: %s", type(error).__name__)
            return
        pending: dict[str, dict] = {}
        posted = 0
        for record in records:
            if not record["contact_ids"] and record.get("erase_projected_at"):
                continue
            if posted >= MAX_PROJECTIONS_PER_CYCLE:
                break
            try:
                state, fields = await _project(client, peer_url, headers, record, now, may_send)
            except (httpx.HTTPError, ValueError):
                logger.warning("Career enquiry projection unavailable")
                break  # Operations is down: stop this cycle, nothing is lost
            posted += state is not None or bool(fields)
            if fields:
                record.update(fields)
                pending[record["id"]] = {**pending.get(record["id"], {}), **fields}
            if may_send and (_needs_question(record, now) or (state is not None and _eligible(record, now))):
                crm_store.update_career_dispatch_many({record["id"]: pending.pop(record["id"], {})})
                await _first_touch(record, state, now)
        crm_store.update_career_dispatch_many(pending)
        if may_send:
            try:
                await _deliver_notifications(client, peer_url, headers)
            except (httpx.HTTPError, ValueError):
                logger.warning("Career notification delivery unavailable")
