"""`sdr status`: the rails as they stand right now, as data and as text."""
from __future__ import annotations

from datetime import datetime, timezone

from . import flags
from .config import DAYS, Config
from .enrich import budget


def status(store, cfg: Config, now: datetime | None = None, home=None) -> dict:
    now = now or datetime.now(timezone.utc)
    out: dict = {"enabled": cfg.enabled, "mode": cfg.mode, "halted": flags.halted(home, now),
                 "caps": {"first_touches_per_day": cfg.first_touches_per_day,
                          "touches_per_org_per_7_days": cfg.touches_per_org_per_7_days}}
    if cfg.window:
        w = cfg.window
        days = ",".join(DAYS[d] for d in w.days)
        out["window"] = {"text": f"{days} {w.start:%H:%M}-{w.end:%H:%M} {w.tz.key}", "open_now": w.open_at(now)}
    try:
        day_start = now.astimezone(cfg.window.tz).replace(hour=0, minute=0, second=0, microsecond=0) \
            if cfg.window else now.replace(hour=0, minute=0, second=0, microsecond=0)
        out["first_touches_today"] = store.first_touches_since(day_start)
        out["suppressed"] = store.suppression_counts()
        out["enrichment"] = budget(store, cfg, now)
        out["pipelines"] = [{"list_id": p["list_id"], "name": p["name"], "style_ratified": p["style_ratified"]}
                            for p in store.pipelines()]
    except Exception as e:  # noqa: BLE001
        out["error"] = f"database: {type(e).__name__}: {e}"[:300]
    return out


def text(s: dict) -> str:
    lines = [f"mode          {s['mode']}   (b2c: locked, no spec)",
             f"plugin        {'on' if s['enabled'] else 'off'}",
             f"kill switch   {'ON' if s['halted'] else 'off'}   scheduled-tasks/halt.json"]
    if "error" in s:
        lines.append(f"database      {s['error']}")
        return "\n".join(lines)
    sup = s["suppressed"]
    lines += [f"suppressed    {sup['addresses']} addresses, {sup['domains']} domains",
              f"today         {s['first_touches_today']} of {s['caps']['first_touches_per_day']} first touches drafted",
              f"per org       at most {s['caps']['touches_per_org_per_7_days']} touches in 7 days"]
    if "window" in s:
        lines.append(f"window        {s['window']['text']}   ({'open' if s['window']['open_now'] else 'closed'} now)")
    for name, b in s["enrichment"].items():
        lines.append(f"enrichment    {name}: {b['spent']} of {b['cap']} {b['unit']} this month"
                     f"{'' if b['enabled'] else '   (off)'}")
    for p in s["pipelines"]:
        lines.append(f"pipeline      {p['list_id']} {p['name']}   style {'ratified' if p['style_ratified'] else 'NOT ratified'}")
    return "\n".join(lines)
