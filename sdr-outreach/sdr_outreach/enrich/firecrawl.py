"""Firecrawl's Alexandria data providers, through the scrape endpoint with an
`alexandria` body (the same request the chassis TripWires make in _stays.py).

Hunter's capabilities back the three people operations. Units are Firecrawl
credits. companies/emails is documented at 10 credits per 10 addresses
(limit 10 here). The other two estimates are conservative guesses: the
library does not state their price. When the response reports creditsUsed,
that figure settles the ledger instead.
"""
from __future__ import annotations

from .base import Adapter, Outcome, ProviderError

ENDPOINT = "https://api.firecrawl.dev/v2/scrape"
CAPABILITIES = {
    "find_email": ("hunter", "people/email-find"),
    "verify_email": ("hunter", "people/email-verify"),
    "find_people": ("hunter", "companies/emails"),
}


class Firecrawl(Adapter):
    name = "firecrawl"
    unit = "credits"
    key_env = "FIRECRAWL_API_KEY"
    estimates = {"find_email": 10, "verify_email": 10, "find_people": 20}

    def _alexandria(self, provider: str, capability: str, options: dict) -> tuple[dict, int | None]:
        payload = self._http(ENDPOINT, {"alexandria": {"provider": provider, "capability": capability,
                                                       "options": options}},
                             {"Authorization": f"Bearer {self.key()}"})
        if not isinstance(payload, dict) or payload.get("success") is False:
            raise ProviderError("the provider reported a failure")
        data = payload.get("data") if isinstance(payload.get("data"), dict) else {}
        entry = data.get("alexandria")
        if isinstance(entry, list):
            entry = entry[0] if entry else None
        if not isinstance(entry, dict) or entry.get("error"):
            raise ProviderError("the provider reported a failure")
        used = payload.get("creditsUsed")
        if used is None:
            used = (data.get("metadata") or {}).get("creditsUsed")
        return (entry.get("data") if isinstance(entry.get("data"), dict) else {}), \
            (int(used) if isinstance(used, (int, float)) and not isinstance(used, bool) else None)

    def call(self, op: str, **kw) -> Outcome:
        provider, capability = CAPABILITIES[op]
        if op == "find_email":
            data, used = self._alexandria(provider, capability, {"domain": kw["domain"], "full_name": kw["full_name"]})
            return Outcome({"email": data.get("email"), "confidence": data.get("score"),
                            "status": (data.get("verification") or {}).get("status")}, used)
        if op == "verify_email":
            data, used = self._alexandria(provider, capability, {"email": kw["email"]})
            return Outcome({"status": data.get("status")}, used)
        data, used = self._alexandria(provider, capability, {"domain": kw["domain"], "limit": 10, "type": "personal"})
        people = [{"name": " ".join(x for x in (p.get("first_name"), p.get("last_name")) if x) or None,
                   "title": p.get("position"), "email": p.get("value") or p.get("email"),
                   "url": p.get("linkedin")} for p in (data.get("emails") or data.get("items") or [])
                  if isinstance(p, dict)]
        return Outcome({"people": people[:20]}, used)
