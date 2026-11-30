"""The adapter interface every paid enrichment provider implements.

An adapter knows its own unit (Firecrawl credits, Exa millidollars), what each
operation is likely to cost before the call (estimate) and what it did cost
after (Outcome.units_used, from the provider's own response when it says).
The budget in enrich/__init__.py reserves the estimate before the call and
settles the real figure after, per provider, against that provider's monthly
cap. Adapters do no accounting of their own.

Operations, shared vocabulary across providers:

    find_email    full_name, domain   -> {"email", "confidence", "status"}
    verify_email  email               -> {"status"}
    find_people   domain, org_name, role -> {"people": [{"name", "title", "email", "url"}]}
    search_web    query, domain       -> {"results": [{"url", "title", "text"}]}
"""
from __future__ import annotations

import json
import os
import urllib.error
import urllib.request
from dataclasses import dataclass
from typing import Callable, Mapping

OPERATIONS = ("find_email", "verify_email", "find_people", "search_web")
TIMEOUT_S = 45
MAX_BYTES = 2_000_000
USER_AGENT = "behalfbot-sdr-outreach/0.1"


class ProviderError(RuntimeError):
    pass


@dataclass
class Outcome:
    data: dict
    units_used: int | None = None


def post_json(url: str, body: dict, headers: dict) -> dict:
    req = urllib.request.Request(url, data=json.dumps(body).encode(), method="POST",
                                 headers={"Content-Type": "application/json", "User-Agent": USER_AGENT, **headers})
    try:
        with urllib.request.urlopen(req, timeout=TIMEOUT_S) as resp:
            raw = resp.read(MAX_BYTES)
    except urllib.error.HTTPError as e:
        e.close()
        raise ProviderError(f"HTTP {e.code}") from None
    except (urllib.error.URLError, TimeoutError, OSError) as e:
        raise ProviderError(f"unreachable ({type(e).__name__})") from None
    try:
        return json.loads(raw.decode("utf8", "replace"))
    except ValueError:
        raise ProviderError("the response was not JSON") from None


class Adapter:
    name = ""
    unit = ""
    key_env = ""
    estimates: Mapping[str, int] = {}

    def __init__(self, http: Callable[[str, dict, dict], dict] | None = None,
                 env: Mapping[str, str] | None = None) -> None:
        self._http = http or post_json
        self._env = os.environ if env is None else env

    def key(self) -> str:
        return (self._env.get(self.key_env) or "").strip()

    def available(self) -> bool:
        return bool(self.key())

    def supports(self, op: str) -> bool:
        return op in self.estimates

    def estimate(self, op: str, **kw) -> int:
        return int(self.estimates[op])

    def call(self, op: str, **kw) -> Outcome:
        raise NotImplementedError
