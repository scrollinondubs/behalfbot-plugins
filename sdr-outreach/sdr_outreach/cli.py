"""sdr - the bizdev pipeline on the chassis CRM. Drafts only; nothing here sends mail.

    sdr status                                    the rails right now
    sdr pipelines                                 SDR pipelines and their targets by stage
    sdr seed --list NAME FILE.md [--apply]        a markdown table into a pipeline (dry run by default)
    sdr research MEMBER [--web]                   the free sources; --web reads the org's home page (taints)
    sdr brief MEMBER [--facts F.json [--warm W.json]]  show the brief, or save a sourced one
    sdr enrich MEMBER OP [--full-name N] [--email A] [--role R] [--query Q]   paid, capped, after research
    sdr draft MEMBER --subject S --body FILE      one gated Gmail draft
    sdr ratify LIST                               the proof-of-concept draft was approved: continue
    sdr sweep                                     the clock: sent, replies, what is due (JSON)
    sdr reply MEMBER                              untriaged replies, fenced (taints the session)
    sdr triage INBOUND_ID INTENT [--summary S]    sort one reply into a stage
    sdr move MEMBER EVENT                         book | yes | no | skip | resume
    sdr owed [--json]                             replies waiting on an answer
    sdr suppress (--address A | --domain D) [--reason R]

MEMBER is the CRM membership id of a target (shown by `sdr pipelines`).
Exit 0 on success, 1 when refused or failed, 2 on bad usage.
"""
from __future__ import annotations

import argparse
import json
import pathlib
import sys
from datetime import date, datetime, timezone

from . import config as config_mod
from . import enrich, machine, research, seed, triage
from .draft import DraftRefused, make_draft

from .sequence import SequenceError
from .status import status as get_status, text as status_text
from .sweep import sweep as run_sweep
from . import taint

MANUAL_EVENTS = ("book", "yes", "no", "skip", "resume")


def _json(obj) -> str:
    return json.dumps(obj, default=lambda o: o.isoformat() if isinstance(o, (date, datetime)) else str(o),
                      sort_keys=True, indent=1)


def _today(cfg) -> date:
    now = datetime.now(timezone.utc)
    return now.astimezone(cfg.window.tz).date() if cfg.window else now.date()


class Ctx:
    def __init__(self, store=None, mailbox=None, cfg=None) -> None:
        self._store, self._mailbox, self._cfg = store, mailbox, cfg

    @property
    def cfg(self):
        if self._cfg is None:
            self._cfg = config_mod.load()
        return self._cfg

    @property
    def store(self):
        if self._store is None:
            from .store import PgStore
            self._store = PgStore()
        return self._store

    @property
    def mailbox(self):
        if self._mailbox is None:
            from .mailbox import Mailbox
            self._mailbox = Mailbox(from_name=self.cfg.from_name or None)
        return self._mailbox


def cmd_status(ctx, a) -> int:
    s = get_status(ctx.store, ctx.cfg)
    print(_json(s) if a.json else status_text(s))
    return 0


def cmd_pipelines(ctx, a) -> int:
    for p in ctx.store.pipelines():
        print(f"{p['list_id']}  {p['name']}  style {'ratified' if p['style_ratified'] else 'not ratified'}")
        for t in ctx.store.targets(list_id=p["list_id"]):
            who = t.get("contact_name") or "no contact"
            due = f" due {t['next_step_on']}" if t.get("next_step_on") else ""
            print(f"   {t['member_id']:>5}  {t['stage'] or '-':<11} {t.get('org_name') or who} ({who})"
                  f"  owner {t.get('owner') or '-'}  next: {t.get('next_step') or '-'}{due}")
    return 0


def cmd_seed(ctx, a) -> int:
    plan = seed.parse(pathlib.Path(a.file).read_text(encoding="utf-8"))
    c = seed.apply_plan(ctx.store, plan, a.list, ctx.cfg.sequence, a.owner or ctx.cfg.drafter_owner, a.apply)
    print(f"Read {c['rows']} rows from a markdown table" + (f" ({c['skipped_rows']} skipped: no organisation)."
                                                           if c["skipped_rows"] else "."))
    print(f"+ {c['targets_new']} targets   + {c['contacts_new']} contacts   + {c['orgs_new']} organisations"
          + (f"   = {c['targets_existing']} already on the list" if c["targets_existing"] else ""))
    print(f"! {c['no_contact']} targets have no contact address: stage researching")
    print("! 0 addresses guessed. Empty stays empty.")
    print("Applied." if a.apply else "Dry run. Add --apply to write.")
    return 0


def cmd_research(ctx, a) -> int:
    print(_json(research.research(ctx.store, ctx.mailbox, a.member, web=a.web)))
    return 0


def fenced_brief(brief: dict | None) -> dict | None:
    """Facts that came from the web or a paid lookup are outside text: shown fenced."""
    if not brief:
        return brief
    facts = []
    for f in brief.get("facts") or []:
        if f.get("taint") == "web":
            f = {**f, "text": triage.fence(f.get("text", ""), f"fact from {f.get('source', 'the web')}")}
        facts.append(f)
    return {**brief, "facts": facts}


def cmd_brief(ctx, a) -> int:
    if not a.facts:
        target = ctx.store.target(a.member)
        if target is None:
            print("no such target", file=sys.stderr)
            return 1
        print(_json({"target": {k: target.get(k) for k in ("member_id", "stage", "org_name", "org_domain",
                                                            "contact_name", "contact_email", "owner")},
                     "brief": fenced_brief(ctx.store.brief(a.member)),
                     "touches": [{k: t.get(k) for k in ("step", "kind", "state", "sent_at")}
                                 for t in ctx.store.touches(a.member)]}))
        return 0
    facts = research.load_json_file(a.facts)
    warm = research.load_json_file(a.warm) if a.warm else None
    saved = research.save_brief(ctx.store, a.member, facts, warm)
    print(f"brief saved: {len([f for f in saved if f['kind'] != 'unknown'])} facts, "
          f"{len([f for f in saved if f['kind'] == 'unknown'])} unknown")
    return 0


def cmd_enrich(ctx, a) -> int:
    kw = {k: v for k, v in (("full_name", a.full_name), ("email", a.email), ("role", a.role),
                            ("query", a.query)) if v}
    print(_json(enrich.run(ctx.store, ctx.cfg, a.op, a.member, **kw)))
    return 0


def cmd_draft(ctx, a) -> int:
    body = pathlib.Path(a.body).read_text(encoding="utf-8")
    r = make_draft(ctx.store, ctx.mailbox, ctx.cfg, a.member, a.subject, body)
    print(_json({"status": r.status, "step": r.step, "problems": r.problems, "draft_id": r.draft_id}))
    return 0 if r.status == "drafted" else 1


def cmd_ratify(ctx, a) -> int:
    lid = int(a.list) if a.list.isdigit() else (ctx.store.find_list(a.list) or {}).get("id")
    if not lid or not ctx.store.ratify(lid):
        print("no SDR pipeline by that id or name", file=sys.stderr)
        return 1
    print(f"pipeline {lid}: style ratified; drafting continues within the caps")
    return 0


def cmd_sweep(ctx, a) -> int:
    print(json.dumps(run_sweep(ctx.store, ctx.mailbox, ctx.cfg), default=str, sort_keys=True))
    return 0


def cmd_reply(ctx, a) -> int:
    target = ctx.store.target(a.member)
    if target is None:
        print("no such target", file=sys.stderr)
        return 1
    rows = [i for i in ctx.store.inbound(a.member) if i.get("triaged_at") is None or a.all]
    if not rows:
        print("no untriaged replies")
        return 0
    taint.mark("reply")
    print(f"Replies for {target.get('org_name') or target.get('contact_name')}. Triage each with "
          f"`sdr triage <id> <{'|'.join(triage.INTENTS)}>`. This session can no longer draft.\n")
    for i in rows:
        text = ctx.mailbox.message_text(i["message_id"])
        print(f"inbound id {i['id']}  received {i['received_at']}")
        print(triage.fence(text, f"email {i['id']}"))
        print()
    return 0


def cmd_triage(ctx, a) -> int:
    print(_json(triage.apply(ctx.store, a.inbound_id, a.intent, a.summary, _today(ctx.cfg))))
    return 0


def cmd_move(ctx, a) -> int:
    target = ctx.store.target(a.member)
    if target is None:
        print("no such target", file=sys.stderr)
        return 1
    to = machine.move(target["stage"], a.event)
    if a.event == "skip":
        for t in ctx.store.touches(a.member):
            if t["state"] == "drafted":
                ctx.store.update_touch(t["id"], state="skipped", hold_reason="skipped; delete the draft in Gmail")
    step = {"book": "prepare for the call", "yes": "agreed", "no": "closed", "skip": "skipped; resume by hand",
            "resume": "write the brief"}[a.event]
    ctx.store.set_stage(a.member, to, step, _today(ctx.cfg) if a.event in ("book", "resume") else None)
    print(f"{target['member_id']}: {target['stage']} -> {to}")
    return 0


def cmd_owed(ctx, a) -> int:
    rows = ctx.store.owed()
    today = _today(ctx.cfg)
    if a.json:
        print(_json(rows))
        return 0
    if not rows:
        print("Bizdev: no replies owed")
        return 0
    print(f"Bizdev · reply owed ({len(rows)})")
    for r in rows:
        days = (today - r["since"].date()).days if r.get("since") else 0
        when = "today" if days <= 0 else f"{days} day{'s' if days != 1 else ''}"
        print(f"- {r.get('org_name') or r.get('contact_name')}: {when}"
              + (f" · {r['summary']}" if r.get("summary") else " · not triaged yet"))
    return 0


def cmd_suppress(ctx, a) -> int:
    from .seed import norm_domain
    address = (a.address or "").strip().lower() or None
    domain = norm_domain(a.domain) if a.domain else None
    if not (address or domain):
        print("give --address or --domain", file=sys.stderr)
        return 2
    added = ctx.store.suppress(a.reason, address=address, domain=domain, note="sdr suppress")
    print("added" if added else "already suppressed")
    return 0


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="sdr", description=__doc__.split("\n\n")[0])
    sub = p.add_subparsers(dest="command", required=True)
    s = sub.add_parser("status"); s.add_argument("--json", action="store_true"); s.set_defaults(func=cmd_status)
    s = sub.add_parser("pipelines"); s.set_defaults(func=cmd_pipelines)
    s = sub.add_parser("seed"); s.add_argument("--list", required=True); s.add_argument("file")
    s.add_argument("--owner", default=None); s.add_argument("--apply", action="store_true"); s.set_defaults(func=cmd_seed)
    s = sub.add_parser("research"); s.add_argument("member", type=int); s.add_argument("--web", action="store_true")
    s.set_defaults(func=cmd_research)
    s = sub.add_parser("brief"); s.add_argument("member", type=int); s.add_argument("--facts")
    s.add_argument("--warm"); s.set_defaults(func=cmd_brief)
    s = sub.add_parser("enrich"); s.add_argument("member", type=int); s.add_argument("op", choices=enrich.OPERATIONS)
    for opt in ("--full-name", "--email", "--role", "--query"):
        s.add_argument(opt)
    s.set_defaults(func=cmd_enrich)
    s = sub.add_parser("draft"); s.add_argument("member", type=int); s.add_argument("--subject", required=True)
    s.add_argument("--body", required=True, help="file holding the plain-text body"); s.set_defaults(func=cmd_draft)
    s = sub.add_parser("ratify"); s.add_argument("list"); s.set_defaults(func=cmd_ratify)
    s = sub.add_parser("sweep"); s.set_defaults(func=cmd_sweep)
    s = sub.add_parser("reply"); s.add_argument("member", type=int); s.add_argument("--all", action="store_true")
    s.set_defaults(func=cmd_reply)
    s = sub.add_parser("triage"); s.add_argument("inbound_id", type=int); s.add_argument("intent", choices=triage.INTENTS)
    s.add_argument("--summary"); s.set_defaults(func=cmd_triage)
    s = sub.add_parser("move"); s.add_argument("member", type=int); s.add_argument("event", choices=MANUAL_EVENTS)
    s.set_defaults(func=cmd_move)
    s = sub.add_parser("owed"); s.add_argument("--json", action="store_true"); s.set_defaults(func=cmd_owed)
    s = sub.add_parser("suppress"); s.add_argument("--address"); s.add_argument("--domain")
    s.add_argument("--reason", default="manual", choices=("opt_out", "bounce", "complaint", "manual"))
    s.set_defaults(func=cmd_suppress)
    return p


def main(argv: list[str] | None = None, ctx: Ctx | None = None) -> int:
    a = build_parser().parse_args(argv)
    ctx = ctx or Ctx()
    try:
        return a.func(ctx, a)
    except (config_mod.ConfigError, DraftRefused, SequenceError, research.BriefError, seed.SeedError,
            triage.TriageError, enrich.EnrichRefused, machine.IllegalMove, OSError, RuntimeError) as e:
        print(f"sdr {a.command}: {e}", file=sys.stderr)
        return 1
    except Exception as e:  # noqa: BLE001 - a database or network error: one line, never a traceback with data in it
        print(f"sdr {a.command}: {type(e).__name__}: {str(e).splitlines()[0][:200] if str(e) else ''}", file=sys.stderr)
        return 1



