"""CRM lead records — separate from forwarding and raw DM history."""

from __future__ import annotations

import json
import os
from datetime import datetime, timezone
from threading import RLock
from uuid import uuid4

from core.config import DATA_DIR

CRM_STATUSES = frozenset({
    "new",
    "interested",
    "follow_up",
    "not_interested",
    "converted",
    "spam",
})

# Not counted toward active pipeline / daily engagement metrics
CRM_INACTIVE_STATUSES = frozenset({"converted", "not_interested", "spam"})

_CRM_FILE = os.path.join(DATA_DIR, "crm", "leads.json")
_lock = RLock()
_UNSET = object()


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _lead_key(slot: str, user_id: int) -> str:
    return f"{slot}:{int(user_id)}"


def _empty() -> dict:
    return {"leads": {}, "updated_at": _now_iso()}


def _load(*, strict: bool = False) -> dict:
    with _lock:
        if not os.path.exists(_CRM_FILE):
            return _empty()
        try:
            with open(_CRM_FILE, encoding="utf-8") as f:
                data = json.load(f)
            if not isinstance(data, dict):
                raise ValueError("Invalid CRM store")
            data.setdefault("leads", {})
            return data
        except (ValueError, OSError):
            if strict:
                raise
            return _empty()


def _save(data: dict) -> None:
    os.makedirs(os.path.dirname(_CRM_FILE), exist_ok=True)
    data["updated_at"] = _now_iso()
    with _lock:
        tmp = _CRM_FILE + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
        os.replace(tmp, _CRM_FILE)


def get_lead(slot: str, user_id: int) -> dict | None:
    key = _lead_key(slot, user_id)
    lead = _load().get("leads", {}).get(key)
    return dict(lead) if lead else None


def list_leads() -> dict[str, dict]:
    return dict(_load().get("leads") or {})


def upsert_lead(
    slot: str,
    user_id: int,
    *,
    status: str | None = None,
    notes: str | None = None,
    reminder_timestamp: str | float | None = _UNSET,
    touch_contact: bool = False,
    incoming: bool = False,
    outgoing: bool = False,
    mark_handled: bool = False,
    last_user_message_at: str | None = _UNSET,
    last_reply_at: str | None = _UNSET,
    reply_handled_at: str | None = _UNSET,
    name: str | None = None,
    username: str | None = None,
) -> dict:
    """Create or update a lead. reminder_timestamp=__unset__ means do not change."""
    with _lock:
        data = _load(strict=True)
        key = _lead_key(slot, user_id)
        now = _now_iso()
        lead = dict(data["leads"].get(key) or {})
        if not lead:
            lead = {
                "user_id": int(user_id),
                "account_id": slot,
                "status": "new",
                "notes": "",
                "reminder_timestamp": None,
                "created_at": now,
                "last_contact_time": now,
                "first_message_at": None,
                "last_user_message_at": None,
                "last_reply_at": None,
                "reply_handled_at": None,
                "name": "",
                "username": "",
            }
        if name is not None:
            lead["name"] = str(name).strip()
        if username is not None:
            lead["username"] = str(username).strip().lstrip("@")
        if status is not None:
            st = str(status).strip().lower().replace(" ", "_").replace("/", "_")
            if st in ("spam_timepass", "timepass"):
                st = "spam"
            if st in CRM_STATUSES:
                lead["status"] = st
                if st == "spam":
                    lead["reminder_timestamp"] = None
        if notes is not None:
            lead["notes"] = str(notes)
        if reminder_timestamp is not _UNSET:
            if reminder_timestamp is None:
                lead["reminder_timestamp"] = None
            elif isinstance(reminder_timestamp, (int, float)):
                lead["reminder_timestamp"] = datetime.fromtimestamp(
                    float(reminder_timestamp), tz=timezone.utc
                ).isoformat()
            else:
                lead["reminder_timestamp"] = str(reminder_timestamp)
        if last_user_message_at is not _UNSET:
            lead["last_user_message_at"] = last_user_message_at
        if last_reply_at is not _UNSET:
            lead["last_reply_at"] = last_reply_at
        if reply_handled_at is not _UNSET:
            lead["reply_handled_at"] = reply_handled_at
        if touch_contact:
            lead["last_contact_time"] = now
        if incoming and not lead.get("first_message_at"):
            lead["first_message_at"] = now
        if incoming:
            lead["last_user_message_at"] = now
            lead["last_contact_time"] = now
        if outgoing:
            lead["last_reply_at"] = now
            lead["last_contact_time"] = now
        if mark_handled:
            lead["reply_handled_at"] = now
        data["leads"][key] = lead
        _save(data)
        return dict(lead)


def delete_lead(slot: str, user_id: int) -> bool:
    with _lock:
        data = _load(strict=True)
        key = _lead_key(slot, user_id)
        if key not in data.get("leads", {}):
            return False
        del data["leads"][key]
        _save(data)
        return True


def record_automated_reply_opt_out(*user_ids: int, channel: str) -> None:
    """Keep suppression separate from mutable CRM lead status and inbox deletion."""
    with _lock:
        data = _load(strict=True)
        opt_outs = data.setdefault("automated_reply_opt_outs", {})
        new_keys = {str(int(user_id)) for user_id in user_ids} - opt_outs.keys()
        if new_keys:
            record = {"recorded_at": _now_iso(), "channel": channel}
            opt_outs.update(dict.fromkeys(new_keys, record))
            _save(data)


def automated_reply_opted_out(slot: str, user_id: int) -> bool:
    from core.contact_link_store import get_by_telegram
    from core.whatsapp_identity import phone_to_synthetic_user_id

    opt_outs = _load(strict=True).get("automated_reply_opt_outs", {})
    if str(int(user_id)) in opt_outs:
        return True
    if not opt_outs or int(user_id) < 0:
        return False
    link = get_by_telegram(slot, user_id)
    return bool(link and str(phone_to_synthetic_user_id(link["phone_e164"])) in opt_outs)


class CareerConsultationManualOnly(RuntimeError):
    """The consultation is routed outside the legacy Smart Reply workflow."""


class AutomatedReplyOptOut(RuntimeError):
    """The candidate has withdrawn permission for automated replies."""


def assert_automated_reply_allowed(slot: str, user_id: int, sent_by: str) -> None:
    if sent_by != "ai":
        return
    if automated_reply_opted_out(slot, user_id):
        raise AutomatedReplyOptOut("Candidate opted out of automated replies")
    if has_career_consultation_request(slot, user_id):
        raise CareerConsultationManualOnly("Career consultation requires manual handling")


def _contact_identities(slot: str, user_id: int) -> set[int]:
    from core.contact_link_store import get_by_telegram
    from core.whatsapp_identity import phone_to_synthetic_user_id

    identities = {int(user_id)}
    if user_id > 0:
        link = get_by_telegram(slot, user_id)
        if link:
            identities.add(phone_to_synthetic_user_id(link["phone_e164"]))
    return identities


def has_career_consultation_request(slot: str, user_id: int) -> bool:
    requests = _load(strict=True).get("career_consultation_requests", {})
    if not requests:
        return False
    identities = _contact_identities(slot, user_id)
    return any(identities.intersection(record["contact_ids"]) for record in requests.values())


def record_career_consultation_request(
    identities: set[int],
    *,
    channel: str,
    source: str,
    source_code: str,
    target_role: str,
    timeline: str,
    qualified: bool,
    slot: str = "",
    recipient_id: int | None = None,
    recipient_phone_key: int | None = None,
) -> None:
    with _lock:
        data = _load(strict=True)
        opt_outs = data.get("automated_reply_opt_outs", {})
        if any(str(user_id) in opt_outs for user_id in identities):
            return
        requests = data.setdefault("career_consultation_requests", {})
        matches = sorted(
            ((key, record) for key, record in requests.items()
             if identities.intersection(record["contact_ids"])),
            key=lambda match: match[1]["consented_at"],
        )
        if matches:
            key, record = matches[0]
            if len(matches) == 1 and identities.issubset(record["contact_ids"]) and record.get("recipient_id"):
                if record.get("qualified_at") or not qualified:
                    return
            for other_key, other in matches[1:]:
                identities = identities.union(other["contact_ids"])
                if other.get("qualified_at") and (
                    not record.get("qualified_at") or other["qualified_at"] < record["qualified_at"]
                ):
                    for field in ("qualified_at", "target_role", "timeline"):
                        record[field] = other[field]
                del requests[other_key]
            record["contact_ids"] = sorted(identities.union(record["contact_ids"]))
        else:
            key = uuid4().hex
            record = {
                "contact_ids": sorted(identities),
                "source": source,
                "source_code": source_code,
                "consent_channel": channel,
                "consent_notice_version": 1,
                "consented_at": _now_iso(),
            }
        if slot and recipient_id and channel == record.get("consent_channel") and not record.get("recipient_id"):
            record.update(recipient_slot=slot, recipient_id=recipient_id, recipient_phone_key=recipient_phone_key)
        if qualified and not record.get("qualified_at"):
            record.update(qualified_at=_now_iso(), target_role=target_role, timeline=timeline)
        requests[key] = record
        _save(data)


def career_consultation_reporting_records() -> list[dict]:
    """Return only the data used for aggregate acquisition reporting."""
    return [
        {key: record.get(key) for key in ("source", "consented_at", "qualified_at")}
        for record in _load(strict=True).get("career_consultation_requests", {}).values()
    ]


def career_dispatch_records() -> list[dict]:
    data = _load(strict=True)
    withdrawn_ids = data.get("automated_reply_opt_outs", {})
    return [
        {"id": key, **record, "withdrawn": any(str(uid) in withdrawn_ids for uid in record["contact_ids"])}
        for key, record in data.get("career_consultation_requests", {}).items()
    ]


def update_career_dispatch(lead_id: str, **fields) -> bool:
    with _lock:
        data = _load(strict=True)
        record = data.get("career_consultation_requests", {}).get(lead_id)
        if not record:
            return False
        if fields.get("delivery_claim") and (
            record.get("delivery_claim") or any(
                str(uid) in data.get("automated_reply_opt_outs", {}) for uid in record["contact_ids"]
            )
        ):
            return False
        record.update(fields)
        _save(data)
        return True


def assert_career_delivery_allowed(slot: str, user_id: int, channel: str, *, phone_key: int | None = None) -> None:
    from core.block_store import is_blocked

    if is_blocked(slot, user_id) or automated_reply_opted_out(slot, user_id):
        raise AutomatedReplyOptOut("Career consultation contact is unavailable")
    if any(
        record.get("recipient_slot") == slot and record.get("recipient_id") == user_id
        and record.get("consent_channel") == channel and record.get("delivery_claim")
        and not record["withdrawn"] and (channel != "whatsapp" or
            (phone_key is not None and record.get("recipient_phone_key") == phone_key))
        for record in career_dispatch_records()
    ):
        return
    raise AutomatedReplyOptOut("No matching consent and delivery claim")
