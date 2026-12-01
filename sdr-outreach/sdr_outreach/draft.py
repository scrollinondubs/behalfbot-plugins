"""One gated draft for one target. The model writes subject and body; this
decides whether they reach Gmail, and records the touch.

What gets drafted is decided here, not by the caller: step 0 for a target at
researching with a brief, or the next email step for a target at sent whose
step is due and who has not written back. A reply on record after the last
touch went out means no follow-up, whatever the clock says.

Who it goes to is one of the deal's contacts (contacts.recipient): the caller
can name a contact or a role, and every rail then runs against that person's
address. A follow-up threads onto the earlier touches to the same address;
one to someone new starts its own thread.
"""
from __future__ import annotations

import hashlib
from dataclasses import dataclass, field
from datetime import date, datetime, timezone

from . import machine
from .config import Config
from .contacts import ContactError, recipient
from .gate import UNVERIFIED, Brief, gate, rails
from .sequence import Sequence, load as load_sequence


class DraftRefused(ValueError):
    pass


@dataclass
class Result:
    status: str                      # drafted | held
    step: int | None = None
    problems: list[str] = field(default_factory=list)
    draft_id: str | None = None
    thread_id: str | None = None
    to: str | None = None


def brief_for(store, target: dict) -> Brief:
    row = store.brief(target["member_id"]) or {}
    name = (target.get("contact_name") or "").strip()
    return Brief(facts=list(row.get("facts") or []), first_name=name.split()[0] if name else None,
                 org_name=target.get("org_name"), org_domain=target.get("org_domain"))


def next_step(store, target: dict, seq: Sequence, today: date) -> int:
    """The step to draft now, or DraftRefused saying why there is none."""
    stage = target.get("stage")
    emails = [t for t in store.touches(target["member_id"]) if t["kind"] == "email"]
    if stage == "researching":
        if any(t["state"] in ("drafted", "sent") for t in emails):
            raise DraftRefused("this target already has a first touch; resume it by hand instead")
        return 0
    if stage != "sent":
        raise DraftRefused(f"a target at '{stage}' gets no draft")
    sent = [t for t in emails if t["state"] == "sent"]
    if not sent:
        raise DraftRefused("no touch has been sent yet")
    last = max(sent, key=lambda t: t["sent_at"])
    if any(i["received_at"] >= last["sent_at"] for i in store.inbound(target["member_id"])):
        raise DraftRefused("they wrote back after the last touch; no follow-up")
    done = {t["step"] for t in store.touches(target["member_id"])}
    upcoming = [s for s in seq.steps if s.index not in done]
    if not upcoming:
        raise DraftRefused("every step in the sequence is done")
    step = upcoming[0]
    if step.kind != "email":
        raise DraftRefused(f"step {step.index} is a manual step for the owner")
    due = target.get("next_step_on")
    if due is None or due > today:
        raise DraftRefused(f"step {step.index} is not due yet")
    return step.index


def digest(to: str, subject: str, body: str) -> str:
    return hashlib.sha256("\n".join((to.lower(), subject, body)).encode()).hexdigest()


def make_draft(store, mailbox, cfg: Config, member_id: int, subject: str, body: str,
               now: datetime | None = None, home=None, sequences_dir=None, contact_id: int | None = None,
               to_role: str | None = None) -> Result:
    now = now or datetime.now(timezone.utc)
    target = store.target(member_id)
    if target is None:
        raise DraftRefused("no such target on an SDR pipeline")
    seq = load_sequence(target.get("sequence") or cfg.sequence, sequences_dir)
    today = now.astimezone(cfg.window.tz).date() if cfg.window else now.date()
    step = next_step(store, target, seq, today)
    try:
        who = recipient(store, member_id, contact_id, to_role, store.touches(member_id))
    except ContactError as e:
        raise DraftRefused(str(e)) from None
    if who is not None:
        target = {**target, "contact_id": who["contact_id"], "contact_name": who["name"], "contact_email": who["email"]}
    elif contact_id is not None or to_role:
        raise DraftRefused("this deal has no contacts yet")
    to = (target.get("contact_email") or "").strip().lower()
    brief = brief_for(store, target)

    problems = rails(store, cfg, target, to, step, now, home)
    if step == 0 and not [f for f in brief.facts if f.get("kind") != "unknown"]:
        problems.append("no brief yet: run research and save the brief first")
    status = brief.email_status(to) if to else None
    if status and status.lower() in UNVERIFIED:
        problems.append(f"the address is {status}; verify it before drafting")
    problems += gate(subject, body, brief, cfg)
    if problems:
        return Result("held", step, problems, to=to or None)

    touches = store.touches(member_id)
    existing = next((t for t in touches if t["step"] == step), None)
    if existing and existing["state"] != "held":
        return Result("held", step, [f"step {step} already has a touch ({existing['state']})"])
    if existing:
        touch_id = existing["id"]
        store.update_touch(touch_id, hold_reason="creating the Gmail draft", to_address=to)
    else:
        touch_id = store.add_touch(member_id, seq.name, step, "email", "held", to_address=to,
                                   hold_reason="creating the Gmail draft")
        if touch_id is None:
            return Result("held", step, [f"step {step} is being drafted elsewhere"])

    sent = [t for t in touches if t["kind"] == "email" and t["state"] == "sent"
            and (t.get("to_address") or "").lower() == to]
    thread_id = sent[0]["thread_id"] if sent else None
    in_reply_to = max(sent, key=lambda t: t["sent_at"]).get("rfc822_id") if sent else None
    try:
        got = mailbox.create_draft(to, subject, body, thread_id=thread_id, in_reply_to=in_reply_to)
    except Exception as e:  # noqa: BLE001 - recorded on the touch, retried by the next call
        store.update_touch(touch_id, hold_reason=f"Gmail refused the draft ({type(e).__name__})")
        return Result("held", step, [f"Gmail refused the draft ({type(e).__name__})"])
    store.update_touch(touch_id, state="drafted", draft_id=got["draft_id"], thread_id=got.get("thread_id"),
                       digest=digest(to, subject, body), hold_reason=None)
    event = "brief" if step == 0 else "due"
    who = cfg.principal_name or "the principal"
    store.set_stage(member_id, machine.move(target["stage"], event), f"{who} reviews draft {step + 1} in Gmail", today)
    return Result("drafted", step, [], got["draft_id"], got.get("thread_id"), to)
