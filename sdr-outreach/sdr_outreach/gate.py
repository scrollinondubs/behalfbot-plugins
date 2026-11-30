"""What a draft must pass before it reaches Gmail. Code decides; the model writes.

rails()  the stop controls and limits: plugin enabled and b2b, halt flag,
         session taint, recipient pinned to the CRM contact, do-not-contact
         list, unverified addresses, target owner, the proof-of-concept hold,
         the daily and per-org caps, and the window. Any error reading them
         holds the draft: they fail closed.
gate()   the content: dashes, links, signature, word count, the never list,
         and every number or name in the body must come from the brief.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone

from . import flags, taint
from .config import Config

EM_DASH, EN_DASH = "\u2014", "\u2013"
URL = re.compile(r"\b(?:https?://|www\.)\S*[^\s.,;:!?)\]'\"]", re.I)
BARE_DOMAIN_LINK = re.compile(r"\b[a-z0-9-]+\.(?:com|org|net|io|ai|dev|pt|eu|co|bot|app)/\S*", re.I)
NUMBER = re.compile(r"\b\d[\d,.:/%-]*\d\b|\b\d\b")
QUOTED = re.compile(r"\"([^\"]{3,80})\"")
CAPWORD = re.compile(r"\b([A-Z][a-zA-Z'-]{2,})\b")
COMMON_CAPS = {
    "I", "Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday", "January", "February",
    "March", "April", "May", "June", "July", "August", "September", "October", "November", "December",
    "Hi", "Hello", "Thanks", "Thank", "Best", "Cheers", "Regards", "PS", "Also", "And", "But", "The", "If",
    "LinkedIn", "Gmail", "Zoom", "Google", "Meet",
}
UNVERIFIED = ("unverified", "guessed", "invalid", "risky", "unknown", "accept_all", "disposable", "webmail")
MIN_WORDS, MAX_WORDS = 40, 180


@dataclass
class Brief:
    facts: list[dict] = field(default_factory=list)
    first_name: str | None = None
    org_name: str | None = None
    org_domain: str | None = None

    def text(self) -> str:
        return "\n".join(str(f.get("text", "")) for f in self.facts if f.get("kind") != "unknown").lower()

    def known_names(self) -> set[str]:
        names = set()
        for chunk in (self.first_name, self.org_name):
            names |= {w.lower() for w in re.findall(r"[A-Za-z'-]+", chunk or "")}
        return names

    def supports(self, claim: str) -> bool:
        c = claim.lower().strip()
        return c in self.text() or c in self.known_names()

    def email_status(self, address: str) -> str | None:
        for f in self.facts:
            if f.get("kind") == "person" and str(f.get("email", "")).lower() == address.lower():
                return f.get("email_status")
        return None


def _body_without_signature(body: str, signature: str) -> str:
    text = body.rstrip()
    return text[: -len(signature)].rstrip() if signature and text.endswith(signature) else text


def lint(subject: str, body: str, cfg: Config, brief: Brief) -> list[str]:
    problems = []
    for label, text in (("subject", subject), ("body", body)):
        if EM_DASH in text or EN_DASH in text:
            problems.append(f"{label} has an em or en dash")
    if not subject.strip():
        problems.append("no subject")
    links = URL.findall(body) + [u for u in BARE_DOMAIN_LINK.findall(body) if not any(u in x for x in URL.findall(body))]
    allowed_domains = set(cfg.allowed_link_domains) | ({brief.org_domain} if brief.org_domain else set())
    for u in links:
        if not u.lower().startswith("https://"):
            problems.append(f"link is not a full https:// URL: {u[:60]}")
            continue
        host = re.sub(r"^https://", "", u.lower()).split("/", 1)[0].split(":", 1)[0]
        host = host[4:] if host.startswith("www.") else host
        if "google.com/url" in u.lower() or not any(host == d or host.endswith("." + d) for d in allowed_domains):
            problems.append(f"link to {host} is not on the allowed list or the target's own domain")
    if len(links) > 1:
        problems.append(f"{len(links)} links; at most one")
    if not cfg.signature:
        problems.append("no signature configured (config: signature)")
    elif not body.rstrip().endswith(cfg.signature):
        problems.append("body must end with the configured signature")
    if re.search(r"\b(?:I am|I'm) an AI\b|\bAI assistant\b", body, re.I):
        problems.append("never call the assistant an AI in outreach")
    if cfg.principal_name and re.search(rf"^\s*-?\s*{re.escape(cfg.principal_name)}\s*$",
                                        _body_without_signature(body, cfg.signature), re.I | re.M):
        problems.append("signed as the principal")
    words = len(_body_without_signature(body, cfg.signature).split())
    if not MIN_WORDS <= words <= MAX_WORDS:
        problems.append(f"{words} words; keep it between {MIN_WORDS} and {MAX_WORDS}")
    lowered = body.lower()
    for phrase in cfg.never_phrases:
        if phrase in lowered:
            problems.append("hits the install's never list")
            break
    return problems


def extract_claims(body: str, signature: str = "") -> list[str]:
    text = _body_without_signature(body, signature)
    text = URL.sub(" ", text)
    claims = [m.group(0) for m in NUMBER.finditer(text)]
    claims += [m.group(1) for m in QUOTED.finditer(text)]
    for line in text.splitlines():
        for sentence in re.split(r"(?<=[.!?])\s+", line.strip()):
            for m in CAPWORD.finditer(sentence):
                if m.start() == 0 or m.group(1) in COMMON_CAPS:
                    continue
                claims.append(m.group(1))
    seen, out = set(), []
    for c in claims:
        if c.lower() not in seen:
            seen.add(c.lower())
            out.append(c)
    return out


def gate(subject: str, body: str, brief: Brief, cfg: Config) -> list[str]:
    problems = lint(subject, body, cfg, brief)
    if not brief.first_name:
        problems.append("no first name for the contact: hold, never 'Hi there'")
    sig_names = {w.lower() for w in re.findall(r"[A-Za-z'-]+", cfg.signature + " " + cfg.principal_name)}
    for claim in extract_claims(body, cfg.signature):
        if claim.lower() in sig_names:
            continue
        if not brief.supports(claim):
            problems.append(f"claim not in brief: {claim[:60]}")
    return problems


def rails(store, cfg: Config, target: dict, to: str | None, step: int, now: datetime | None = None,
          home=None) -> list[str]:
    """Everything that must hold before any draft for this target. Each check
    that cannot be read is itself a reason to hold."""
    now = now or datetime.now(timezone.utc)
    problems: list[str] = []
    if not cfg.enabled:
        problems.append("the plugin is off (config: enabled)")
    if cfg.mode != "b2b":
        problems.append(f"mode {cfg.mode} is locked")
    if flags.halted(home, now):
        problems.append("halted: scheduled-tasks/halt.json is on (or unreadable)")
    why = taint.tainted(home)
    if why:
        problems.append(f"this session read outside text ({why}); draft from a fresh session")
    contact_email = (target.get("contact_email") or "").strip().lower()
    if not contact_email:
        problems.append("the target has no contact address in the CRM")
    elif to is not None and to.strip().lower() != contact_email:
        problems.append("the recipient must be the target's contact address in the CRM")
    owner = (target.get("owner") or "").lower()
    if owner and owner != cfg.drafter_owner:
        problems.append(f"owned by {owner}: they write this one")
    try:
        if contact_email:
            hit = store.suppressed(contact_email)
            if hit:
                problems.append(f"do-not-contact: {hit.get('reason')}")
        pipeline = store.pipeline(target["list_id"])
        if pipeline is None:
            problems.append("the list is not an SDR pipeline")
        elif not pipeline.get("style_ratified") and store.drafts_made(target["list_id"]) >= 1:
            problems.append("one proof-of-concept draft first; ratify the style for this pipeline to continue")
        day_start = now.astimezone(cfg.window.tz).replace(hour=0, minute=0, second=0, microsecond=0) \
            if cfg.window else now.replace(hour=0, minute=0, second=0, microsecond=0)
        if step == 0 and store.first_touches_since(day_start) >= cfg.first_touches_per_day:
            problems.append(f"daily cap: {cfg.first_touches_per_day} first touches already drafted today")
        if target.get("org_id") and store.org_touches_since(target["org_id"], now - timedelta(days=7)) \
                >= cfg.touches_per_org_per_7_days:
            problems.append(f"per-org cap: {cfg.touches_per_org_per_7_days} touches to this org in 7 days")
    except Exception as e:  # noqa: BLE001 - a rail that cannot be read holds the draft
        problems.append(f"could not check the rails ({type(e).__name__}); holding")
    if cfg.window is None or not cfg.window.open_at(now):
        problems.append("outside the drafting window")
    return problems
