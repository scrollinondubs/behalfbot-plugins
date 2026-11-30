"""Outreach tab: the rails, every SDR pipeline by stage, and replies owed. Read only.

Loaded by the chassis dashboard from contracts.dashboard in openclaw.plugin.json.
Changes go through the `sdr` CLI (and the CRM tab for stage, owner and next
step), so this page has no forms and no POST routes. A missing DSN, driver or
table renders the page with the error, never a 500.
"""
from __future__ import annotations

import pathlib
import sys

from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse

PLUGIN_DIR = pathlib.Path(__file__).resolve().parent.parent
if str(PLUGIN_DIR) not in sys.path:
    sys.path.append(str(PLUGIN_DIR))

from sdr_outreach import config as config_mod  # noqa: E402
from sdr_outreach.machine import STAGES  # noqa: E402
from sdr_outreach.status import status as get_status  # noqa: E402

router = APIRouter()


def page_context() -> dict:
    ctx: dict = {"active_section": "/sdr", "stages": STAGES, "error": None, "pipelines": [], "owed": [],
                 "status": None}
    try:
        cfg = config_mod.load()
    except config_mod.ConfigError as e:
        ctx["error"] = f"config: {e}"
        return ctx
    try:
        from sdr_outreach.store import PgStore
        store = PgStore()
        ctx["status"] = get_status(store, cfg)
        if ctx["status"].get("error"):
            ctx["error"] = ctx["status"]["error"]
            return ctx
        for p in store.pipelines():
            targets = store.targets(list_id=p["list_id"])
            ctx["pipelines"].append({**p, "targets": targets,
                                     "counts": {s: sum(1 for t in targets if t["stage"] == s) for s in STAGES}})
        ctx["owed"] = store.owed()
    except Exception as e:  # noqa: BLE001 - the page says what is wrong instead of failing
        ctx["error"] = f"{type(e).__name__}: {e}"[:300]
    return ctx


@router.get("/", response_class=HTMLResponse)
def outreach(request: Request):
    return request.app.state.templates.TemplateResponse(request, "sdr_outreach.html", page_context())
