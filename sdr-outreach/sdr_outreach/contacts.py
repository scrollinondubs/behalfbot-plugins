"""The people on a deal and who a draft goes to.

A target (a deal) can have several contacts in the chassis CRM, each with a
role in that deal (crm_deal_contacts, chassis 005_crm_deal_contacts.sql). One
is the primary, mirrored in crm_memberships.contact_id.

recipient() picks who a draft is addressed to, from the deal's contacts only:
  --contact ID   that contact, if it is on the deal
  --to-role R    the one contact with that role; none or several is refused
  neither        a follow-up goes to whoever got the earlier touch, so it stays
                 in that thread; otherwise the primary
"""
from __future__ import annotations

ROLES = ("champion", "decision_maker", "budget_owner", "technical", "gatekeeper", "finance", "legal", "user",
         "other")


class ContactError(ValueError):
    pass


def clean_role(value) -> str:
    text = ("" if value is None else str(value)).strip().lower().replace(" ", "_").replace("-", "_")
    if not text:
        return "other"
    if text not in ROLES:
        raise ContactError(f"role must be one of {', '.join(ROLES)}")
    return text


def describe(c: dict) -> str:
    return f"{c['contact_id']} {c['name']} ({c['role']}{', primary' if c.get('is_primary') else ''})"


def recipient(store, member_id: int, contact_id: int | None = None, to_role: str | None = None,
              touches: list[dict] | None = None) -> dict | None:
    """The deal contact a draft goes to, or None when the deal has no contacts."""
    people = store.deal_contacts(member_id)
    on_deal = "; ".join(describe(c) for c in people) or "nobody"
    if contact_id is not None:
        hit = next((c for c in people if c["contact_id"] == contact_id), None)
        if hit is None:
            raise ContactError(f"contact {contact_id} is not on this deal. On it: {on_deal}")
        return hit
    if to_role:
        role = clean_role(to_role)
        hits = [c for c in people if c["role"] == role]
        if not hits:
            raise ContactError(f"nobody on this deal is {role}. On it: {on_deal}")
        if len(hits) > 1:
            raise ContactError(f"{len(hits)} contacts on this deal are {role}; pass --contact with one of "
                               f"{', '.join(str(c['contact_id']) for c in hits)}")
        return hits[0]
    sent = [t for t in touches or [] if t.get("kind") == "email" and t.get("state") == "sent" and t.get("to_address")]
    if sent:
        last = max(sent, key=lambda t: t["sent_at"])["to_address"].lower()
        hit = next((c for c in people if (c.get("email") or "").lower() == last), None)
        if hit:
            return hit
    return next((c for c in people if c.get("is_primary")), None)
