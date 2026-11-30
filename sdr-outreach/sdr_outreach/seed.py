"""A markdown table of targets into a pipeline. Dry run unless apply=True.

Columns are matched by header name, any order, case-insensitive:
  organisation | organization | org | target | name   (required)
  domain | website | url
  contact | person
  email
  owner
  notes

A row with no contact address stays at researching with "find the contact"
as its next step. Nothing is guessed: an empty email cell stays empty.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field

from .machine import STAGES

HEADERS = {
    "org": ("organisation", "organization", "org", "target", "name", "company"),
    "domain": ("domain", "website", "url", "site"),
    "contact": ("contact", "person", "contact name"),
    "email": ("email", "e-mail", "contact email"),
    "owner": ("owner",),
    "notes": ("notes", "note", "why"),
}
EMAIL_RE = re.compile(r"^[^@\s]+@[a-z0-9-]+(\.[a-z0-9-]+)+$", re.I)


class SeedError(ValueError):
    pass


@dataclass
class Plan:
    rows: list[dict] = field(default_factory=list)
    skipped: list[str] = field(default_factory=list)

    @property
    def with_contact(self) -> int:
        return sum(1 for r in self.rows if r["email"])


def _cells(line: str) -> list[str]:
    line = line.strip()
    if line.startswith("|"):
        line = line[1:]
    if line.endswith("|"):
        line = line[:-1]
    return [c.strip() for c in line.split("|")]


def norm_domain(value: str) -> str | None:
    text = (value or "").strip().lower()
    if not text or text in ("-", "n/a", "none"):
        return None
    text = re.sub(r"^[a-z][a-z0-9+.-]*://", "", text).split("/", 1)[0].split("?", 1)[0].strip(".")
    text = text[4:] if text.startswith("www.") else text
    if not re.fullmatch(r"[a-z0-9-]+(\.[a-z0-9-]+)+", text):
        return None
    return text


def parse(text: str) -> Plan:
    lines = [l for l in text.splitlines() if l.strip().startswith("|")]
    if len(lines) < 2:
        raise SeedError("no markdown table found (a header row, a --- row, then one row per target)")
    header = [h.lower() for h in _cells(lines[0])]
    col: dict[str, int] = {}
    for key, names in HEADERS.items():
        for i, h in enumerate(header):
            if h in names and key not in col:
                col[key] = i
    if "org" not in col:
        raise SeedError(f"no organisation column; headers were: {', '.join(header)}")
    plan = Plan()
    for line in lines[1:]:
        cells = _cells(line)
        if all(re.fullmatch(r":?-{3,}:?", c) for c in cells if c):
            continue

        def get(key: str) -> str:
            i = col.get(key)
            return cells[i].strip() if i is not None and i < len(cells) else ""
        org = re.sub(r"[*_`]", "", get("org")).strip()
        if not org:
            plan.skipped.append(line.strip()[:80])
            continue
        email = get("email").lower()
        if email and not EMAIL_RE.match(email):
            email = ""
        plan.rows.append({"org": org, "domain": norm_domain(get("domain")), "contact": get("contact") or None,
                          "email": email or None, "owner": (get("owner") or "").lower() or None,
                          "notes": get("notes") or None, "raw": line.strip()[:500]})
    return plan


def apply_plan(store, plan: Plan, list_name: str, sequence: str, owner_default: str | None, apply: bool) -> dict:
    counts = {"targets_new": 0, "targets_existing": 0, "contacts_new": 0, "orgs_new": 0,
              "no_contact": 0, "rows": len(plan.rows), "skipped_rows": len(plan.skipped), "applied": apply}
    found = store.find_list(list_name)
    if found and not found.get("stages"):
        raise SeedError(f"list '{list_name}' is an event list; pick a new name for the pipeline")
    list_id = found["id"] if found else None
    if apply:
        if list_id is None:
            list_id = store.create_pipeline(list_name, list(STAGES), sequence)
        else:
            store.register_pipeline(list_id, sequence)
    for r in plan.rows:
        org_id = store.find_org(r["domain"], r["org"])
        contact_id = store.find_contact(r["email"], r["contact"]) if (r["email"] or r["contact"]) else None
        if list_id is not None and org_id is not None and store.target_on_list(list_id, org_id, None):
            counts["targets_existing"] += 1
            continue
        counts["targets_new"] += 1
        if not r["email"]:
            counts["no_contact"] += 1
        if org_id is None:
            counts["orgs_new"] += 1
        if contact_id is None and r["contact"]:
            counts["contacts_new"] += 1
        if not apply:
            continue
        if org_id is None:
            org_id = store.add_org(r["org"], r["domain"], f"https://{r['domain']}/" if r["domain"] else None)
        if contact_id is None and r["contact"]:
            contact_id = store.add_contact(r["contact"], r["email"], org_id)
        next_step = "write the brief" if r["email"] else "find the contact"
        store.add_target(list_id, org_id, contact_id, "researching", r["owner"] or owner_default, next_step, r["raw"])
    return counts
