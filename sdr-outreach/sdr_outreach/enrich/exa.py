"""Exa search (exa.ai): people and pages for a target, off until EXA_API_KEY is set.

Units are millidollars (a thousandth of a US dollar). Exa returns costDollars
on every /search response, and that figure settles the ledger; the estimate
($7 per 1,000 auto searches for up to 10 results, plus $1 per 1,000 pages of
text) is what the cap reserves first.

Exa does not find or verify email addresses, so find_email and verify_email
stay with Firecrawl. Websets is left out: a webset runs asynchronously and its
create call takes no cost ceiling, so the per-provider cap could only be
checked after the money was spent.
"""
from __future__ import annotations

import math

from .base import Adapter, Outcome, ProviderError

SEARCH = "https://api.exa.ai/search"
MAX_RESULTS = 10
TEXT_CHARS = 1500


class Exa(Adapter):
    name = "exa"
    unit = "millidollars"
    key_env = "EXA_API_KEY"
    estimates = {"find_people": 7 + MAX_RESULTS, "search_web": 7 + MAX_RESULTS}

    def _search(self, body: dict) -> tuple[list[dict], int | None]:
        payload = self._http(SEARCH, body, {"x-api-key": self.key()})
        if not isinstance(payload, dict) or not isinstance(payload.get("results"), list):
            raise ProviderError("the search returned no results list")
        cost = (payload.get("costDollars") or {}).get("total")
        used = math.ceil(float(cost) * 1000) if isinstance(cost, (int, float)) and not isinstance(cost, bool) else None
        return [r for r in payload["results"] if isinstance(r, dict)], used

    def call(self, op: str, **kw) -> Outcome:
        if op == "find_people":
            role = kw.get("role") or "partnerships, community or events lead"
            results, used = self._search({
                "query": f"{role} at {kw['org_name']}", "category": "people", "numResults": MAX_RESULTS,
                "type": "auto", "contents": {"text": {"maxCharacters": TEXT_CHARS}}})
            return Outcome({"people": [{"name": r.get("author") or r.get("title"), "title": r.get("title"),
                                        "email": None, "url": r.get("url"), "text": r.get("text")}
                                       for r in results]}, used)
        body = {"query": kw["query"], "numResults": MAX_RESULTS, "type": "auto",
                "contents": {"text": {"maxCharacters": TEXT_CHARS}}}
        if kw.get("domain"):
            body["includeDomains"] = [kw["domain"]]
        results, used = self._search(body)
        return Outcome({"results": [{"url": r.get("url"), "title": r.get("title"), "text": r.get("text")}
                                    for r in results]}, used)
