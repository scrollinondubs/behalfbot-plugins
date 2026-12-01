"""The free-source waterfall for one target, and the brief it feeds.

research() reads, in order, and records which sources it ran:
  crm           the target, the deal's contacts and their roles, contacts at
                the org, earlier touches, warm paths
  second_brain  the install's notes, searched for the org name
  mailbox       how many earlier threads exist with the org's domain (counts only)
  web           the org's own home page, fenced; only with web=True

A source counts as checked only when it was read. A second brain that is not
configured on this install counts (there is nothing to read); one that is
configured but failed does not, nor does a mailbox or web read that failed.
Paid enrichment (enrich/) refuses until all four count for the target.
Web text is outside text: it is printed fenced and marks the session tainted,
so that session can write the brief but not a draft.

save_brief() keeps only facts that name a source (an "unknown" needs none),
caps their length, and marks web-sourced facts with taint "web".
"""
from __future__ import annotations

import html
import importlib
import os
import pathlib
import re
import sys
import urllib.error
import urllib.request

from . import taint
from .triage import fence

FACT_KINDS = ("why_now", "warm_path", "person", "ask", "fact", "unknown")
SOURCE_RE = re.compile(r"^(crm:|siyuan:|second_brain:|gmail:|mailbox:|web:https://|enrich:[a-z]+|call:|note:)", re.I)
EMAIL_STATUSES = ("verified", "unverified", "guessed", "invalid", "risky", "unknown", "accept_all", "webmail",
                  "disposable", "crm")
MAX_FACT = 300
MAX_FACTS = 40
WEB_MAX_BYTES = 500_000
WEB_TEXT = 6000


class BriefError(ValueError):
    pass


def chassis_root() -> str:
    """The directory holding the chassis/ package: CHASSIS_DIR, else the first
    of CUSTOMER_HOME, CHASSIS_HOME, /app/customer, /app that has it."""
    candidates = [os.environ.get(v) for v in ("CHASSIS_DIR", "CUSTOMER_HOME", "CHASSIS_HOME")]
    for c in [*candidates, "/app/customer", "/app"]:
        if c and (pathlib.Path(c) / "chassis" / "second_brain" / "factory.py").is_file():
            return c
    raise RuntimeError("chassis checkout not found; set CHASSIS_DIR")


def _second_brain_search(query: str, limit: int = 5) -> list[dict]:
    root = chassis_root()
    if root not in sys.path:
        sys.path.append(root)
    factory = importlib.import_module("chassis.second_brain.factory")
    hits = factory.get_adapter().notes.search(query, limit=limit)
    return [{"title": h.title, "snippet": h.snippet[:300], "source": f"second_brain:{h.id}"} for h in hits]


def _fetch_home(domain: str) -> str:
    req = urllib.request.Request(f"https://{domain}/", headers={"User-Agent": "behalfbot-sdr-outreach/0.1"})
    with urllib.request.urlopen(req, timeout=20) as resp:
        raw = resp.read(WEB_MAX_BYTES).decode("utf8", "replace")
    raw = re.sub(r"(?is)<(script|style|noscript)[^>]*>.*?</\1>", " ", raw)
    text = html.unescape(re.sub(r"<[^>]+>", " ", raw))
    return re.sub(r"\s+", " ", text).strip()[:WEB_TEXT]


def research(store, mailbox, member_id: int, web: bool = False, search_notes=_second_brain_search,
             fetch_home=_fetch_home, home=None) -> dict:
    target = store.target(member_id)
    if target is None:
        raise BriefError("no such target on an SDR pipeline")
    org = target.get("org_name") or ""
    domain = target.get("org_domain")
    out: dict = {"target": {k: target.get(k) for k in ("member_id", "list_name", "stage", "owner", "org_name",
                                                        "org_domain", "contact_name", "contact_email")}}
    checked = []

    out["crm"] = {
        "deal_contacts": [{k: c.get(k) for k in ("contact_id", "name", "email", "role", "is_primary", "notes")}
                          for c in store.deal_contacts(member_id)],
        "contacts_at_org": store.contacts_at_org(target["org_id"]) if target.get("org_id") else [],
        "warm_paths": store.warm_paths(target.get("org_id"), org) if org else [],
        "touches": [{k: t.get(k) for k in ("step", "kind", "state", "sent_at")} for t in store.touches(member_id)],
    }
    checked.append("crm")

    try:
        out["second_brain"] = search_notes(org or target.get("contact_name") or "") if (org or target.get("contact_name")) else []
        checked.append("second_brain")
    except FileNotFoundError:  # no chassis.config.yaml: this install has no second brain
        out["second_brain"] = {"not_configured": True}
        checked.append("second_brain")
    except Exception as e:  # noqa: BLE001 - recorded, and not counted as checked
        out["second_brain"] = {"error": type(e).__name__}

    who = f"@{domain}" if domain else (target.get("contact_email") or "")
    if who:
        try:
            out["mailbox"] = {"threads": len(mailbox.search_threads(f"from:{who} OR to:{who}", 50))}
            checked.append("mailbox")
        except Exception as e:  # noqa: BLE001 - recorded, and not counted as checked
            out["mailbox"] = {"error": type(e).__name__}
    else:
        out["mailbox"] = {"skipped": "no domain and no contact address to search for"}
        checked.append("mailbox")

    if web:
        if domain:
            taint.mark("web", home)
            try:
                out["web"] = fence(fetch_home(domain), f"web page https://{domain}/")
                checked.append("web")
            except (urllib.error.URLError, TimeoutError, OSError, ValueError) as e:
                out["web"] = {"error": type(e).__name__}
        else:
            out["web"] = {"skipped": "the org has no domain"}
            checked.append("web")

    store.mark_checked(member_id, checked)
    out["sources_checked"] = checked
    return out


def clean_facts(facts) -> list[dict]:
    if not isinstance(facts, list):
        raise BriefError("facts must be a JSON list")
    if len(facts) > MAX_FACTS:
        raise BriefError(f"at most {MAX_FACTS} facts")
    out = []
    for i, f in enumerate(facts):
        if not isinstance(f, dict):
            raise BriefError(f"fact {i} is not an object")
        kind = f.get("kind")
        if kind not in FACT_KINDS:
            raise BriefError(f"fact {i}: kind must be one of {', '.join(FACT_KINDS)}")
        text = re.sub(r"\s+", " ", str(f.get("text") or "")).strip()
        if not text:
            raise BriefError(f"fact {i} has no text")
        if len(text) > MAX_FACT:
            raise BriefError(f"fact {i} is longer than {MAX_FACT} characters")
        fact = {"kind": kind, "text": text}
        source = str(f.get("source") or "").strip()
        if kind != "unknown":
            if not SOURCE_RE.match(source):
                raise BriefError(f"fact {i} has no source it can be checked against (crm:, siyuan:, gmail:, "
                                 "web:https://, enrich:<provider>, call:, note:)")
            fact["source"] = source
            fact["taint"] = "web" if source.lower().startswith(("web:", "enrich:")) else "internal"
        if f.get("email"):
            fact["email"] = str(f["email"]).strip().lower()
            status = str(f.get("email_status") or "unverified").lower()
            if status not in EMAIL_STATUSES:
                raise BriefError(f"fact {i}: email_status must be one of {', '.join(EMAIL_STATUSES)}")
            fact["email_status"] = status
        out.append(fact)
    return out


def save_brief(store, member_id: int, facts, warm_path=None) -> list[dict]:
    if store.target(member_id) is None:
        raise BriefError("no such target on an SDR pipeline")
    clean = clean_facts(facts)
    store.save_facts(member_id, clean, warm_path if isinstance(warm_path, list) else None)
    return clean


def load_json_file(path: str):
    import json
    try:
        return json.loads(pathlib.Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError) as e:
        raise BriefError(f"{path} could not be read as JSON: {e}") from None
