"""Capture candidate-initiated requests for the free career consultation.

A request starts only with the candidate's own affirmative consent message
(prefilled by an approved placement link). Formatting slips are tolerated, a
missing role or timeline can be supplied in a later reply, and "delete my data"
erases the request everywhere.
"""

from __future__ import annotations

import json
import os
import re
from urllib.parse import urlsplit

from core.block_store import is_blocked
from core.contact_link_store import get_by_telegram
from core.crm_store import record_career_consultation_request, record_career_erasure, unqualified_request
from core.spam_detector import classify_inbound_spam
from core.whatsapp_identity import phone_to_synthetic_user_id

CONSENT_NOTICE = "I agree to be contacted on this channel about my free career consultation."
_SOURCE_CODE = re.compile(r"[a-z0-9_-]{1,40}")
_PUNCTUATION = re.compile(r"[^\w\s]", re.UNICODE)
_FIELD_KEYS = {
    "source": "source", "src": "source", "ref": "source", "code": "source",
    "target role": "role", "role": "role", "job role": "role", "desired role": "role", "position": "role",
    "timeline": "timeline", "when": "timeline", "start": "timeline", "joining": "timeline",
}
_TIMELINES = {
    "within 30 days": ("within 30 days", "30 days", "1 month", "one month", "a month", "within a month",
                       "this month", "immediately", "immediate", "asap", "now", "urgent"),
    "within 90 days": ("within 90 days", "90 days", "60 days", "2 months", "two months", "3 months",
                       "three months", "within 3 months", "within three months"),
    "exploring": ("exploring", "just exploring", "not sure", "unsure", "later", "6 months", "six months"),
}
_PLACEHOLDER_ROLES = {"n/a", "na", "none", "unsure", "test", "any", "anything", "-", "?"}
_ERASE_COMMANDS = {
    "delete my data", "erase my data", "remove my data", "forget me", "delete my details",
    "मेरा डेटा हटाओ", "मेरा डेटा डिलीट करो", "mera data delete karo", "mera data hatao",
    "నా డేటా తొలగించండి", "naa data delete cheyandi", "میرا ڈیٹا حذف کرو",
}


def _norm(text: str) -> str:
    return " ".join(_PUNCTUATION.sub(" ", text.casefold()).split())


_NOTICE = _norm(CONSENT_NOTICE)


def privacy_notice_url() -> str | None:
    url = os.getenv("CAREER_PRIVACY_NOTICE_URL", "").strip()
    parts = urlsplit(url)
    return url if parts.scheme == "https" and parts.hostname else None


def _timeline(value: str) -> str:
    value = _norm(value)
    for canonical, spellings in _TIMELINES.items():
        if value in {_norm(s) for s in spellings}:
            return canonical
    return ""


def _fields(lines: list[str]) -> dict[str, str] | None:
    """Recognised 'key: value' lines. Conflicting repeats make the message ambiguous."""
    fields: dict[str, str] = {}
    for line in lines:
        key, separator, value = line.partition(":")
        name = _FIELD_KEYS.get(_norm(key))
        if not separator or not name:
            continue
        if name in fields and _norm(fields[name]) != _norm(value):
            return None
        fields[name] = value.strip()
    return fields


def _qualification(fields: dict[str, str]) -> tuple[bool, str, str]:
    role = " ".join(fields.get("role", "").split())[:100]
    timeline = _timeline(fields.get("timeline", ""))
    qualified = (
        role.casefold() not in _PLACEHOLDER_ROLES and 2 <= len(role) <= 100
        and any(char.isalpha() for char in role) and timeline in ("within 30 days", "within 90 days")
    )
    return qualified, role if qualified else "", timeline


def _identities(slot: str, user_id: int, channel: str, phone: str | None) -> set[int]:
    if not phone and channel == "telegram":
        phone = (get_by_telegram(slot, user_id) or {}).get("phone_e164")
    identities = {user_id}
    if phone:
        identities.add(phone_to_synthetic_user_id(phone))
    return identities


def capture_request(
    slot: str,
    user_id: int,
    text: str,
    *,
    channel: str,
    phone: str | None = None,
) -> str | None:
    """Return what the message did: 'request', 'qualified', 'erased' or None."""
    if not text or len(text) > 1024:
        return None
    if _norm(text) in {_norm(command) for command in _ERASE_COMMANDS}:
        return "erased" if record_career_erasure(_identities(slot, user_id, channel, phone), channel=channel) else None
    lines = [line.strip() for line in text.strip().splitlines() if line.strip()]
    if not lines or privacy_notice_url() is None:
        return None
    consent = _norm(lines[0]) == _NOTICE or _norm(lines[0]).startswith(_NOTICE)
    fields = _fields(lines[1:] if consent else lines)
    if fields is None:
        return None
    if not consent:
        # A reply that supplies the missing role/timeline completes a live request.
        if not fields:
            return None
        identities = _identities(slot, user_id, channel, phone)
        record = unqualified_request(identities)
        qualified, role, timeline = _qualification(fields)
        if not record or not qualified:
            return None
        record_career_consultation_request(
            identities, channel=channel, source=record["source"], source_code=record["source_code"],
            target_role=role, timeline=timeline, qualified=True, consent_message=False,
        )
        return "qualified"

    try:
        source_codes = json.loads(os.getenv("CAREER_CONSULTATION_SOURCE_CODES") or "{}")
    except ValueError:
        return None
    if not isinstance(source_codes, dict):
        return None
    code = fields.get("source", "").casefold().strip() or "direct"
    if not _SOURCE_CODE.fullmatch(code):
        return None
    source = source_codes.get(code)
    if source not in (channel, "referral"):
        return None
    if is_blocked(slot, user_id) or classify_inbound_spam(text, user_id=user_id)["is_spam"]:
        return None
    qualified, role, timeline = _qualification(fields)
    record_career_consultation_request(
        _identities(slot, user_id, channel, phone),
        channel=channel,
        slot=slot,
        recipient_id=user_id,
        recipient_phone_key=phone_to_synthetic_user_id(phone) if phone else None,
        source=source,
        source_code=code,
        target_role=role,
        timeline=timeline,
        qualified=qualified,
    )
    return "request"
