"""The weekday clock. No model runs here.

For each target on an SDR pipeline:

  drafted  the draft is still in Gmail: wait. Gone, and the thread has a SENT
           message newer than the draft: the touch was sent, the next step is
           dated from the first touch. Gone with nothing sent: skipped, paused.
  sent     any mail from the org (its domain, or the addresses touches went to
           and the primary's, when the org has no domain of its own) after the
           first touch: replied,
           the clock stops. Otherwise a due email step is listed for drafting,
           a due manual step is recorded for the owner, and after the last
           step and its quiet days the target pauses.
  replied  listed as a reply owed until someone moves it on.

The summary carries CRM names and counts only. It never carries text from an
inbound message (not a subject, not a sender name), so the session that drafts
the due steps never reads anything the target wrote.
"""
from __future__ import annotations

from datetime import date, datetime, timedelta, timezone

from . import flags, machine
from .config import Config
from .sequence import Sequence, load as load_sequence

FREEMAIL = {"gmail.com", "googlemail.com", "outlook.com", "hotmail.com", "live.com", "yahoo.com", "icloud.com",
            "me.com", "proton.me", "protonmail.com", "gmx.com", "gmx.de", "aol.com", "sapo.pt", "mail.com"}


def _ms(dt: datetime) -> int:
    return int(dt.timestamp() * 1000)


def _from_ms(ms: int) -> datetime:
    return datetime.fromtimestamp(ms / 1000, tz=timezone.utc)


def from_org(sender: str, target: dict, wrote_to: set[str] | frozenset = frozenset()) -> bool:
    sender = (sender or "").lower()
    contact = (target.get("contact_email") or "").lower()
    if (contact and sender == contact) or sender in wrote_to:
        return True
    domain = (target.get("org_domain") or "").lower()
    if not domain or domain in FREEMAIL:
        return False
    host = sender.rsplit("@", 1)[-1]
    return host == domain or host.endswith("." + domain)


def replies(mailbox, target: dict, sent: list[dict]) -> list:
    """Every message from the org after the first touch went out, in our threads or any new one."""
    if not sent:
        return []
    since = min(t["sent_at"] for t in sent)
    wrote_to = {(t.get("to_address") or "").lower() for t in sent} - {""}
    seen, out = set(), []

    def take(messages):
        for m in messages:
            if m.id in seen or "SENT" in m.label_ids or "DRAFT" in m.label_ids:
                continue
            if m.internal_ms >= _ms(since) and from_org(m.sender, target, wrote_to):
                seen.add(m.id)
                out.append(m)

    for tid in {t["thread_id"] for t in sent if t.get("thread_id")}:
        take(mailbox.thread(tid))
    domain = (target.get("org_domain") or "").lower()
    people = sorted(wrote_to | ({target["contact_email"].lower()} if target.get("contact_email") else set()))
    who = f"from:@{domain}" if domain and domain not in FREEMAIL else (
        "(" + " OR ".join(f"from:{a}" for a in people) + ")" if people else None)
    if who:
        after = (since - timedelta(days=1)).strftime("%Y/%m/%d")
        for tid in mailbox.search_threads(f"{who} after:{after}"):
            take(mailbox.thread(tid))
    return out


def find_sent(mailbox, touch: dict):
    """The message the principal sent for this touch, or None. First the thread
    the draft was made in; then, because Gmail can give a draft that was edited
    and saved a new id and thread, any sent thread to the same address since
    the draft was made."""
    made = _ms(touch["created_at"]) - 60_000

    def sent_in(messages):
        hits = [m for m in messages if "SENT" in m.label_ids and m.internal_ms >= made]
        return min(hits, key=lambda x: x.internal_ms) if hits else None

    if touch.get("thread_id"):
        m = sent_in(mailbox.thread(touch["thread_id"]))
        if m:
            return m
    if not touch.get("to_address"):
        return None
    after = (touch["created_at"] - timedelta(days=1)).strftime("%Y/%m/%d")
    found = [sent_in(mailbox.thread(tid)) for tid in mailbox.search_threads(f"in:sent to:{touch['to_address']} after:{after}")]
    found = [m for m in found if m]
    return min(found, key=lambda x: x.internal_ms) if found else None


def still_drafting(mailbox, touch: dict) -> bool:
    """A draft to the same address is still in Gmail (an edit gave it a new id)."""
    return bool(touch.get("to_address")) and bool(mailbox.search_threads(f"in:drafts to:{touch['to_address']}"))


def _first_sent(store, member_id: int) -> datetime | None:
    first = [t for t in store.touches(member_id) if t["kind"] == "email" and t["step"] == 0 and t["state"] == "sent"]
    return first[0]["sent_at"] if first else None


def schedule_after(store, target: dict, seq: Sequence, step: int, today: date) -> tuple[str, date]:
    """The next step's label and date, counted from the first touch."""
    first = _first_sent(store, target["member_id"])
    base = (first.date() if first else today)
    nxt = seq.after(step)
    if nxt is None:
        return (f"last step sent; pauses if quiet for {seq.quiet_days_after_last} days",
                base + timedelta(days=seq.steps[-1].day + seq.quiet_days_after_last))
    return f"step {nxt.index + 1} ({nxt.kind}): {nxt.intent}", base + timedelta(days=nxt.day)


def sweep(store, mailbox, cfg: Config, now: datetime | None = None, home=None, sequences_dir=None) -> dict:
    now = now or datetime.now(timezone.utc)
    today = now.astimezone(cfg.window.tz).date() if cfg.window else now.date()
    out = {"count": 0, "sent": 0, "due": [], "manual": [], "replies": [], "paused": [], "owed": [], "errors": []}
    if not cfg.enabled:
        out["disabled"] = True
        return out
    if flags.halted(home, now):
        out["halted"] = True
        return out

    # Due email steps are listed only inside the drafting window, so the model
    # is not started just to be held. Sends and replies are tracked every run.
    window_open = bool(cfg.window and cfg.window.open_at(now))
    for target in store.targets(stages=("drafted", "sent", "replied")):
        label = target.get("org_name") or target.get("contact_name") or f"target {target['member_id']}"
        try:
            seq = load_sequence(target.get("sequence") or cfg.sequence, sequences_dir)
            _one(store, mailbox, seq, target, label, today, out, window_open)
        except Exception as e:  # noqa: BLE001 - one bad target never stops the sweep
            out["errors"].append({"member_id": target["member_id"], "target": label, "error": type(e).__name__})
    out["count"] = len(out["due"]) + len(out["manual"]) + len(out["replies"]) + len(out["errors"])
    return out


def _one(store, mailbox, seq: Sequence, target: dict, label: str, today: date, out: dict,
         window_open: bool = True) -> None:
    mid = target["member_id"]
    touches = store.touches(mid)
    sent = [t for t in touches if t["kind"] == "email" and t["state"] == "sent"]
    stage = target["stage"]

    if stage in machine.CLOCK_STAGES and sent:
        found = replies(mailbox, target, sent)
        new = [m for m in found if store.add_inbound(mid, m.id, m.thread_id, m.sender, _from_ms(m.internal_ms))]
        if found:
            waiting = [t for t in touches if t["kind"] == "email" and t["state"] == "drafted"]
            for t in waiting:
                store.update_touch(t["id"], state="skipped", hold_reason="they replied; delete this draft in Gmail")
            store.set_stage(mid, machine.move(stage, "reply"), "reply owed", today)
            if new:
                out["replies"].append({"member_id": mid, "target": label, "messages": len(new),
                                       "unsent_draft_to_delete": bool(waiting)})
            return

    if stage == "drafted":
        waiting = [t for t in touches if t["kind"] == "email" and t["state"] == "drafted"]
        if not waiting:
            return
        touch = waiting[-1]
        if touch.get("draft_id") and mailbox.draft_exists(touch["draft_id"]):
            return
        m = find_sent(mailbox, touch)
        if m is None and still_drafting(mailbox, touch):
            return
        if m is not None:
            store.update_touch(touch["id"], state="sent", sent_at=_from_ms(m.internal_ms), rfc822_id=m.rfc822_id,
                               thread_id=m.thread_id or touch.get("thread_id"))
            next_step, next_on = schedule_after(store, target, seq, touch["step"], today)
            store.set_stage(mid, machine.move(stage, "sent"), next_step, next_on)
            out["sent"] += 1
        else:
            store.update_touch(touch["id"], state="skipped", hold_reason="the draft was deleted in Gmail")
            store.set_stage(mid, machine.move(stage, "skip"), "draft deleted; resume by hand", None)
            out["paused"].append({"member_id": mid, "target": label, "why": "draft deleted"})
        return

    if stage == "sent":
        due = target.get("next_step_on")
        if due is None or due > today:
            return
        done = {t["step"] for t in touches}
        upcoming = [s for s in seq.steps if s.index not in done]
        if not upcoming:
            store.set_stage(mid, machine.move(stage, "quiet"), "no reply after the last step; resume by hand", None)
            out["paused"].append({"member_id": mid, "target": label, "why": "no reply after the last step"})
            return
        step = upcoming[0]
        if step.kind == "manual":
            store.add_touch(mid, seq.name, step.index, "manual", "held", hold_reason=f"for the owner: {step.intent}")
            next_step, next_on = schedule_after(store, target, seq, step.index, today)
            store.set_stage(mid, "sent", next_step, next_on)
            out["manual"].append({"member_id": mid, "target": label, "step": step.index + 1, "intent": step.intent})
            return
        if window_open:
            out["due"].append({"member_id": mid, "target": label, "step": step.index + 1, "intent": step.intent})
        return

    if stage == "replied":
        untriaged = [i for i in store.inbound(mid) if i.get("triaged_at") is None]
        out["owed"].append({"member_id": mid, "target": label, "untriaged": len(untriaged)})
