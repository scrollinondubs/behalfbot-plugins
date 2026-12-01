"""In-memory stand-ins for the store, the Gmail mailbox and provider HTTP.

MemoryStore has the same methods as sdr_outreach.store.PgStore and the same
semantics the tests rely on (unique touch per step, unique inbound message,
caps counted on drafted and sent touches, ledger sums). tests/test_pg_store.py
runs the real PgStore against Postgres when a throwaway DSN is given.
"""
from __future__ import annotations

import itertools
from datetime import date, datetime, timezone

from sdr_outreach.mailbox import Message


class MemoryStore:
    def __init__(self) -> None:
        self.ids = itertools.count(1)
        self.lists: dict[int, dict] = {}
        self.pipes: dict[int, dict] = {}
        self.orgs: dict[int, dict] = {}
        self.contacts: dict[int, dict] = {}
        self.members: dict[int, dict] = {}
        self.touch_rows: dict[int, dict] = {}
        self.briefs: dict[int, dict] = {}
        self.inbound_rows: dict[int, dict] = {}
        self.supp: list[dict] = []
        self.ledger: dict[int, dict] = {}
        self.links: dict[tuple[int, int], dict] = {}  # crm_deal_contacts
        self.tick = itertools.count(1)
        self.writes = 0
        self.fail: str | None = None
        self.clock: datetime | None = None  # what NOW() returns for new rows

    def _check(self, name: str) -> None:
        if self.fail and (self.fail == "*" or self.fail == name):
            raise RuntimeError(f"store down ({name})")

    def _w(self) -> None:
        self.writes += 1

    # setup helpers for tests
    def make_target(self, stage="researching", email="ana@example.org", org="Example Org", domain="example.org",
                    owner="jax", ratified=True, list_id=None, contact_name="Ana Silva"):
        if list_id is None:
            list_id = self.create_pipeline(f"Bizdev {next(self.ids)}", ["researching", "drafted", "sent", "replied",
                                                                        "meeting", "won", "lost", "paused"],
                                           "bizdev-default")
            self.pipes[list_id]["style_ratified"] = ratified
        oid = self.add_org(org, domain)
        cid = self.add_contact(contact_name, email, oid) if contact_name else None
        mid = self.add_target(list_id, oid, cid, stage, owner, None, None)
        return mid

    # pipelines
    def find_list(self, name):
        return next(({"id": l["id"], "name": l["name"], "stages": l["stages"]} for l in self.lists.values()
                     if l["name"].lower() == name.lower()), None)

    def create_pipeline(self, name, stages, sequence):
        self._w()
        lid = next(self.ids)
        self.lists[lid] = {"id": lid, "name": name, "stages": stages}
        self.pipes[lid] = {"list_id": lid, "sequence": sequence, "style_ratified": False}
        return lid

    def register_pipeline(self, list_id, sequence):
        self.pipes.setdefault(list_id, {"list_id": list_id, "sequence": sequence, "style_ratified": False})

    def pipeline(self, list_id):
        self._check("pipeline")
        p = self.pipes.get(list_id)
        return {**p, "name": self.lists[list_id]["name"], "stages": self.lists[list_id]["stages"]} if p else None

    def pipelines(self):
        return [self.pipeline(lid) for lid in self.pipes]

    def ratify(self, list_id):
        if list_id not in self.pipes:
            return False
        self.pipes[list_id]["style_ratified"] = True
        return True

    def drafts_made(self, list_id):
        self._check("drafts_made")
        return sum(1 for t in self.touch_rows.values() if self.members[t["membership_id"]]["list_id"] == list_id
                   and t["kind"] == "email" and t["state"] in ("drafted", "sent"))

    # orgs, contacts, targets
    def find_org(self, domain, name):
        for o in self.orgs.values():
            if (domain and o["domain"] == domain) or (not domain and not o["domain"] and o["name"].lower() == name.lower()):
                return o["id"]
        return None

    def add_org(self, name, domain, website=None):
        self._w()
        oid = next(self.ids)
        self.orgs[oid] = {"id": oid, "name": name, "domain": domain, "website": website}
        return oid

    def find_contact(self, email, name):
        for c in self.contacts.values():
            if (email and (c["email"] or "").lower() == email.lower()) or \
                    (not email and not c["email"] and c["name"].lower() == (name or "").lower()):
                return c["id"]
        return None

    def add_contact(self, name, email, org_id):
        self._w()
        cid = next(self.ids)
        self.contacts[cid] = {"id": cid, "name": name, "email": email, "org_id": org_id}
        return cid

    def target_on_list(self, list_id, org_id, contact_id):
        return next((m["id"] for m in self.members.values() if m["list_id"] == list_id and
                     ((org_id and m["org_id"] == org_id) or (contact_id and m["contact_id"] == contact_id))), None)

    def add_target(self, list_id, org_id, contact_id, stage, owner, next_step, raw_source):
        if self.target_on_list(list_id, org_id, contact_id):
            return None
        self._w()
        mid = next(self.ids)
        self.members[mid] = {"id": mid, "list_id": list_id, "org_id": org_id, "contact_id": contact_id,
                             "stage": stage, "owner": owner, "next_step": next_step, "next_step_on": None,
                             "raw_source": raw_source}
        self._sync_primary(mid)
        return mid

    # contacts on a deal; _sync_primary is what the chassis 005 trigger does
    def _sync_primary(self, mid):
        cid = self.members[mid]["contact_id"]
        for (m2, c2), d in self.links.items():
            if m2 == mid:
                d["is_primary"] = c2 == cid
        if cid is not None and (mid, cid) not in self.links:
            self.links[(mid, cid)] = {"role": "other", "notes": None, "is_primary": True, "order": next(self.tick)}

    def _taken(self, mid, cid):
        lid = self.members[mid]["list_id"]
        return any(m["list_id"] == lid and m["contact_id"] == cid and m["id"] != mid for m in self.members.values())

    def deal_contacts(self, member_id):
        self._check("deal_contacts")
        rows = [{"contact_id": cid, "name": self.contacts[cid]["name"], "email": self.contacts[cid]["email"], **d}
                for (mid, cid), d in self.links.items() if mid == member_id]
        return [{k: v for k, v in r.items() if k != "order"}
                for r in sorted(rows, key=lambda r: (not r["is_primary"], r["order"]))]

    def deal_contact_counts(self, list_id):
        out = {}
        for (mid, _), _d in self.links.items():
            if self.members[mid]["list_id"] == list_id:
                out[mid] = out.get(mid, 0) + 1
        return out

    def contact(self, contact_id):
        return self.contacts.get(contact_id)

    def add_deal_contact(self, member_id, contact_id, role, notes):
        if (member_id, contact_id) in self.links:
            return False
        self._w()
        self.links[(member_id, contact_id)] = {"role": role, "notes": notes, "is_primary": False,
                                               "order": next(self.tick)}
        if self.members[member_id]["contact_id"] is None and not self._taken(member_id, contact_id):
            self.members[member_id]["contact_id"] = contact_id
            self._sync_primary(member_id)
        return True

    def set_deal_role(self, member_id, contact_id, role, notes=None):
        d = self.links.get((member_id, contact_id))
        if d is None:
            return False
        self._w()
        d["role"] = role
        if notes is not None:
            d["notes"] = notes
        return True

    def set_primary(self, member_id, contact_id):
        from sdr_outreach.contacts import ContactError
        if (member_id, contact_id) not in self.links:
            return False
        if self._taken(member_id, contact_id):
            raise ContactError("that contact is already the primary of another deal on this list")
        self._w()
        self.members[member_id]["contact_id"] = contact_id
        self._sync_primary(member_id)
        return True

    def remove_deal_contact(self, member_id, contact_id):
        from sdr_outreach.contacts import ContactError
        if (member_id, contact_id) not in self.links:
            return False
        m = self.members[member_id]
        if m["contact_id"] == contact_id:
            rest = [cid for (mid, cid), d in sorted(self.links.items(), key=lambda kv: kv[1]["order"])
                    if mid == member_id and cid != contact_id and not self._taken(member_id, cid)]
            if not rest and m["org_id"] is None:
                raise ContactError("this deal has no organisation, so it needs a contact; add another first")
            m["contact_id"] = rest[0] if rest else None
            self._sync_primary(member_id)
        self._w()
        del self.links[(member_id, contact_id)]
        return True

    def target(self, member_id):
        self._check("target")
        m = self.members.get(member_id)
        if not m or m["list_id"] not in self.pipes:
            return None
        o = self.orgs.get(m["org_id"]) or {}
        c = self.contacts.get(m["contact_id"]) or {}
        p = self.pipes[m["list_id"]]
        return {"member_id": m["id"], "list_id": m["list_id"], "list_name": self.lists[m["list_id"]]["name"],
                "stage": m["stage"], "owner": m["owner"], "next_step": m["next_step"],
                "next_step_on": m["next_step_on"], "org_id": m["org_id"], "org_name": o.get("name"),
                "org_domain": o.get("domain"), "org_website": o.get("website"), "contact_id": m["contact_id"],
                "contact_name": c.get("name"), "contact_email": c.get("email"), "sequence": p["sequence"],
                "style_ratified": p["style_ratified"]}

    def targets(self, stages=None, list_id=None):
        self._check("targets")
        out = [self.target(mid) for mid in self.members]
        return [t for t in out if t and (not stages or t["stage"] in stages) and (not list_id or t["list_id"] == list_id)]

    def set_stage(self, member_id, stage, next_step, next_step_on):
        self._w()
        self.members[member_id].update(stage=stage, next_step=next_step, next_step_on=next_step_on)
        return True

    def contacts_at_org(self, org_id):
        return [c for c in self.contacts.values() if c["org_id"] == org_id]

    def warm_paths(self, org_id, org_name):
        return [{"contact_id": c["id"], "name": c["name"], "role": None} for c in self.contacts_at_org(org_id)]

    # touches
    def touches(self, member_id):
        return sorted((dict(t) for t in self.touch_rows.values() if t["membership_id"] == member_id),
                      key=lambda t: (t["step"], t["id"]))

    def add_touch(self, member_id, sequence, step, kind, state, **fields):
        if any(t["membership_id"] == member_id and t["sequence"] == sequence and t["step"] == step
               for t in self.touch_rows.values()):
            return None
        self._w()
        tid = next(self.ids)
        self.touch_rows[tid] = {"id": tid, "membership_id": member_id, "sequence": sequence, "step": step,
                                "kind": kind, "state": state, "to_address": None, "draft_id": None,
                                "thread_id": None, "rfc822_id": None, "digest": None, "hold_reason": None,
                                "sent_at": None, "created_at": fields.pop("created_at", None)
                                or self.clock or datetime.now(timezone.utc), **fields}
        return tid

    def update_touch(self, touch_id, **fields):
        self._w()
        self.touch_rows[touch_id].update(fields)

    def first_touches_since(self, since):
        self._check("first_touches_since")
        return sum(1 for t in self.touch_rows.values() if t["step"] == 0 and t["kind"] == "email"
                   and t["state"] in ("drafted", "sent") and t["created_at"] >= since)

    def org_touches_since(self, org_id, since):
        self._check("org_touches_since")
        return sum(1 for t in self.touch_rows.values() if self.members[t["membership_id"]]["org_id"] == org_id
                   and t["kind"] == "email" and t["state"] in ("drafted", "sent") and t["created_at"] >= since)

    # briefs
    def brief(self, member_id):
        return self.briefs.get(member_id)

    def save_facts(self, member_id, facts, warm_path):
        self._w()
        b = self.briefs.setdefault(member_id, {"facts": [], "warm_path": None, "sources_checked": []})
        b.update(facts=facts, warm_path=warm_path)

    def mark_checked(self, member_id, sources):
        self._w()
        b = self.briefs.setdefault(member_id, {"facts": [], "warm_path": None, "sources_checked": []})
        b["sources_checked"] = sorted(set(b["sources_checked"]) | set(sources))

    # inbound
    def add_inbound(self, member_id, message_id, thread_id, from_address, received_at):
        if any(i["message_id"] == message_id for i in self.inbound_rows.values()):
            return False
        self._w()
        iid = next(self.ids)
        self.inbound_rows[iid] = {"id": iid, "membership_id": member_id, "message_id": message_id,
                                  "thread_id": thread_id, "from_address": from_address, "received_at": received_at,
                                  "intent": None, "summary": None, "triaged_at": None}
        return True

    def inbound(self, member_id):
        return sorted((i for i in self.inbound_rows.values() if i["membership_id"] == member_id),
                      key=lambda i: i["received_at"])

    def inbound_row(self, inbound_id):
        return self.inbound_rows.get(inbound_id)

    def triage_inbound(self, inbound_id, intent, summary):
        self._w()
        self.inbound_rows[inbound_id].update(intent=intent, summary=summary, triaged_at=datetime.now(timezone.utc))
        return True

    def owed(self):
        out = []
        for t in self.targets(stages=("replied",)):
            rows = self.inbound(t["member_id"])
            if rows:
                out.append({**t, "since": rows[0]["received_at"],
                            "untriaged": sum(1 for r in rows if not r["triaged_at"]),
                            "summary": next((r["summary"] for r in reversed(rows) if r["summary"]), None)})
        return out

    # suppression
    def suppressed(self, address):
        self._check("suppressed")
        domain = address.rsplit("@", 1)[-1]
        return next((s for s in self.supp if s["address"] == address or s["domain"] == domain), None)

    def suppress(self, reason, address=None, domain=None, note=None):
        if any((address and s["address"] == address) or (domain and s["domain"] == domain) for s in self.supp):
            return False
        self._w()
        self.supp.append({"id": len(self.supp) + 1, "address": address, "domain": domain, "reason": reason})
        return True

    def unsuppress(self, *a, **kw):  # the real store has no such method; tests assert triage never needs one
        raise AssertionError("nothing in the plugin may remove a suppression")

    def suppression_counts(self):
        return {"addresses": sum(1 for s in self.supp if s["address"]),
                "domains": sum(1 for s in self.supp if s["domain"])}

    # ledger
    def ledger_spent(self, provider, since):
        self._check("ledger")
        return sum((r["units_used"] if r["units_used"] is not None else r["units_reserved"])
                   for r in self.ledger.values() if r["provider"] == provider and r["created_at"] >= since)

    def reserve(self, provider, operation, member_id, units, cap, since):
        self._check("ledger")
        if self.ledger_spent(provider, since) + units > cap:
            return None
        lid = next(self.ids)
        self.ledger[lid] = {"provider": provider, "operation": operation, "units_reserved": units,
                            "units_used": None, "outcome": None, "created_at": since}
        return lid

    def settle(self, ledger_id, units_used, outcome):
        self.ledger[ledger_id].update(units_used=units_used, outcome=outcome)


class FakeMailbox:
    """Records every call. Threads are lists of Message; drafts are a set of ids."""

    def __init__(self) -> None:
        self.calls: list[tuple] = []
        self.drafts: dict[str, dict] = {}
        self.threads: dict[str, list[Message]] = {}
        self.searches: dict[str, list[str]] = {}
        self.texts: dict[str, str] = {}
        self.n = itertools.count(1)

    def create_draft(self, to, subject, body, thread_id=None, in_reply_to=None):
        self.calls.append(("create_draft", to, subject))
        n = next(self.n)
        did, tid = f"d{n}", thread_id or f"t{n}"
        self.drafts[did] = {"to": to, "subject": subject, "body": body, "thread_id": tid, "in_reply_to": in_reply_to}
        self.threads.setdefault(tid, [])
        return {"draft_id": did, "message_id": f"m{n}", "thread_id": tid}

    def draft_exists(self, draft_id):
        self.calls.append(("draft_exists", draft_id))
        return draft_id in self.drafts

    def thread(self, thread_id):
        self.calls.append(("thread", thread_id))
        return list(self.threads.get(thread_id, []))

    def search_threads(self, query, limit=10):
        self.calls.append(("search", query))
        return [tid for q, tids in self.searches.items() if q in query for tid in tids]

    def message_text(self, message_id):
        self.calls.append(("message_text", message_id))
        return self.texts.get(message_id, "")

    # test helpers
    def send_draft(self, draft_id, at: datetime, rfc822="<sent@example>"):
        d = self.drafts.pop(draft_id)
        self.threads[d["thread_id"]].append(Message(f"s-{draft_id}", d["thread_id"], ("SENT",), "jax@assistant.example",
                                                    int(at.timestamp() * 1000), rfc822, False))

    def send_after_edit(self, draft_id, at: datetime, rfc822="<sent-edited@example>"):
        """Gmail re-saved the edited draft under a new id and thread, then it was sent."""
        d = self.drafts.pop(draft_id)
        self.threads.pop(d["thread_id"], None)
        tid = f"t-edited-{draft_id}"
        self.threads[tid] = [Message(f"s-{draft_id}", tid, ("SENT",), "jax@assistant.example",
                                     int(at.timestamp() * 1000), rfc822, False)]
        self.searches[f"in:sent to:{d['to']}"] = [tid]
        return tid

    def edit_draft(self, draft_id):
        """Gmail gave the edited draft a new id; it is still a draft."""
        d = self.drafts.pop(draft_id)
        self.drafts[draft_id + "-edited"] = d
        self.searches[f"in:drafts to:{d['to']}"] = [d["thread_id"]]

    def receive(self, thread_id, sender, at: datetime, mid=None, auto=False, text=""):
        mid = mid or f"in{next(self.n)}"
        self.threads.setdefault(thread_id, []).append(
            Message(mid, thread_id, ("INBOX",), sender, int(at.timestamp() * 1000), f"<{mid}@x>", auto))
        self.texts[mid] = text
        return mid


def as_date(dt: datetime) -> date:
    return dt.date()
