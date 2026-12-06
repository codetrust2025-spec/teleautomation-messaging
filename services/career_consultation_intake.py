"""Capture candidate-initiated requests for the free career consultation."""

from __future__ import annotations

import json
import os
import re

from core.block_store import is_blocked
from core.contact_link_store import get_by_telegram
from core.crm_store import record_career_consultation_request
from core.spam_detector import classify_inbound_spam
from core.whatsapp_identity import phone_to_synthetic_user_id

CONSENT_NOTICE = "I agree to be contacted on this channel about my free career consultation."
_SOURCE_CODE = re.compile(r"[a-z0-9_-]{1,40}")
_TIMELINES = {"within 30 days", "within 90 days", "exploring"}


def capture_request(
    slot: str,
    user_id: int,
    text: str,
    *,
    channel: str,
    phone: str | None = None,
) -> None:
    """Start with a candidate's own affirmative message on a configured source."""
    if len(text) > 512:
        return
    lines = [line.strip() for line in text.strip().splitlines() if line.strip()]
    if not lines or lines[0].casefold() != CONSENT_NOTICE.casefold():
        return

    fields = {}
    for line in lines[1:]:
        key, separator, value = line.partition(":")
        key = key.strip().casefold()
        if not separator or key not in {"source", "target role", "timeline"} or key in fields:
            return
        fields[key] = value.strip()
    code = fields.get("source", "").casefold()
    if not _SOURCE_CODE.fullmatch(code):
        return
    try:
        source_codes = json.loads(os.getenv("CAREER_CONSULTATION_SOURCE_CODES") or "{}")
    except ValueError:
        return
    if not isinstance(source_codes, dict):
        return
    source = source_codes.get(code)
    if source not in (channel, "referral"):
        return
    if is_blocked(slot, user_id) or classify_inbound_spam(text, user_id=user_id)["is_spam"]:
        return

    if not phone and channel == "telegram":
        link = get_by_telegram(slot, user_id)
        phone = (link or {}).get("phone_e164")
    identities = {user_id}
    if phone:
        identities.add(phone_to_synthetic_user_id(phone))
    role = fields.get("target role", "")
    timeline = fields.get("timeline", "").casefold()
    placeholder = role.casefold() in {"n/a", "na", "none", "unsure", "test"}
    qualified = (
        not placeholder and 2 <= len(role) <= 100 and any(char.isalpha() for char in role)
        and timeline in {"within 30 days", "within 90 days"}
    )
    record_career_consultation_request(
        identities,
        channel=channel,
        slot=slot,
        recipient_id=user_id,
        recipient_phone_key=phone_to_synthetic_user_id(phone) if phone else None,
        source=source,
        source_code=code,
        target_role=role if qualified else "",
        timeline=timeline if timeline in _TIMELINES else "",
        qualified=qualified,
    )
