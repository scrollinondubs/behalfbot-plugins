"""Paid enrichment, only for a gap the free sources left, inside a monthly cap per provider.

run() refuses unless:
  - the plugin is on, b2b, and the install is not halted;
  - `sdr research` ran every free source for this target (sources_checked);
  - the gap is real: find_email only when the contact has no address,
    verify_email only for an address the brief does not already mark verified;
  - a provider that supports the operation is enabled and has its key.

It then reserves the provider's estimate in sdr_enrichment_ledger under that
provider's cap, inside one locked transaction, before any request is made. A
ledger that cannot be read refuses the call. After the call the real cost
settles the row; a failed call is charged the estimate, since the provider may
have billed it. A provider over its cap is skipped for the next in order.

Results are outside text: the calling session is marked tainted.
"""
from __future__ import annotations

from datetime import datetime, timezone

from .. import flags, taint
from ..config import Config
from .base import OPERATIONS, Adapter, ProviderError
from .exa import Exa
from .firecrawl import Firecrawl

FREE_SOURCES = ("crm", "second_brain", "mailbox", "web")
ADAPTERS = {"firecrawl": Firecrawl, "exa": Exa}


class EnrichRefused(RuntimeError):
    pass


def month_start(now: datetime) -> datetime:
    return now.astimezone(timezone.utc).replace(day=1, hour=0, minute=0, second=0, microsecond=0)


def adapters(cfg: Config, env=None, http=None) -> list[Adapter]:
    out = []
    for name in cfg.provider_order:
        if cfg.providers.get(name, {}).get("enabled"):
            out.append(ADAPTERS[name](http=http, env=env))
    return out


def budget(store, cfg: Config, now: datetime | None = None) -> dict:
    now = now or datetime.now(timezone.utc)
    out = {}
    for name, p in cfg.providers.items():
        spent = store.ledger_spent(name, month_start(now))
        out[name] = {"enabled": p["enabled"], "spent": spent, "cap": p["monthly_cap"], "unit": ADAPTERS[name].unit}
    return out


def _gap(op: str, target: dict, brief: dict | None, kw: dict) -> None:
    email = (target.get("contact_email") or "").lower()
    if op == "find_email":
        if email:
            raise EnrichRefused("the contact already has an address; nothing to find")
        if not kw.get("full_name") or not (kw.get("domain") or target.get("org_domain")):
            raise EnrichRefused("find_email needs a person's full name and the org's domain")
    elif op == "verify_email":
        address = (kw.get("email") or "").lower()
        if not address:
            raise EnrichRefused("verify_email needs an address")
        for f in (brief or {}).get("facts") or []:
            if str(f.get("email", "")).lower() == address and f.get("email_status") == "verified":
                raise EnrichRefused("that address is already verified in the brief")
    elif op == "find_people":
        if target.get("contact_id") and email:
            raise EnrichRefused("the target already has a contact with an address")


def run(store, cfg: Config, op: str, member_id: int, now: datetime | None = None, home=None,
        available: list[Adapter] | None = None, **kw) -> dict:
    now = now or datetime.now(timezone.utc)
    if op not in OPERATIONS:
        raise EnrichRefused(f"operation must be one of {', '.join(OPERATIONS)}")
    if not cfg.enabled or cfg.mode != "b2b":
        raise EnrichRefused("the plugin is off")
    if flags.halted(home, now):
        raise EnrichRefused("halted: scheduled-tasks/halt.json is on (or unreadable)")
    target = store.target(member_id)
    if target is None:
        raise EnrichRefused("no such target on an SDR pipeline")
    brief = store.brief(member_id)
    missing = [s for s in FREE_SOURCES if s not in ((brief or {}).get("sources_checked") or [])]
    if missing:
        raise EnrichRefused(f"free sources first: run `sdr research {member_id} --web` (not yet: {', '.join(missing)})")
    _gap(op, target, brief, kw)
    kw.setdefault("domain", target.get("org_domain"))
    kw.setdefault("org_name", target.get("org_name"))

    candidates = [a for a in (available if available is not None else adapters(cfg)) if a.supports(op)]
    if not candidates:
        raise EnrichRefused(f"no enabled provider does {op}")
    reasons = []
    for adapter in candidates:
        if not adapter.available():
            reasons.append(f"{adapter.name}: {adapter.key_env} is not set")
            continue
        cap = cfg.providers[adapter.name]["monthly_cap"]
        estimate = adapter.estimate(op, **kw)
        try:
            ledger_id = store.reserve(adapter.name, op, member_id, estimate, cap, month_start(now))
        except Exception as e:  # noqa: BLE001 - an unreadable ledger never means "spend"
            raise EnrichRefused(f"the spend ledger could not be read ({type(e).__name__}); not calling") from None
        if ledger_id is None:
            reasons.append(f"{adapter.name}: over its monthly cap of {cap} {adapter.unit}")
            continue
        taint.mark("enrichment", home)
        try:
            outcome = adapter.call(op, **kw)
        except (ProviderError, KeyError) as e:
            store.settle(ledger_id, estimate, f"error: {e}")
            reasons.append(f"{adapter.name}: {e}")
            continue
        used = estimate if outcome.units_used is None else outcome.units_used
        store.settle(ledger_id, used, "ok")
        return {"provider": adapter.name, "operation": op, "units": used, "unit": adapter.unit,
                "data": outcome.data, "source": f"enrich:{adapter.name}"}
    raise EnrichRefused("; ".join(reasons) or "no provider could run")
