"""The install's SDR settings: $CUSTOMER_HOME/config/sdr-outreach.json (or SDR_CONFIG).

A missing file means the plugin is off. A file that cannot be read, or a value
that does not validate, raises ConfigError: every command that would draft or
spend refuses rather than guessing a default for a broken setting.
"""
from __future__ import annotations

import json
import os
import pathlib
import re
from dataclasses import dataclass, field
from datetime import time
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

MODES = ("b2b",)
DAYS = ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")
DEFAULT_CAPS = {
    "first_touches_per_day": 10,
    "touches_per_org_per_7_days": 3,
    "window_days": "Mon-Thu",
    "window_hours": "09:00-16:00",
    "window_tz": "UTC",
}
DEFAULT_PROVIDERS = {
    "firecrawl": {"enabled": True, "monthly_cap": 3000},
    "exa": {"enabled": False, "monthly_cap": 5000},
}


class ConfigError(ValueError):
    """The settings file is unreadable or a value is out of range."""


def customer_home() -> pathlib.Path:
    for var in ("CUSTOMER_HOME", "CHASSIS_HOME"):
        if os.environ.get(var):
            return pathlib.Path(os.environ[var]).expanduser()
    home = pathlib.Path.home() / ".behalfbot"
    return home if home.is_dir() else pathlib.Path("/app/customer")


def config_path() -> pathlib.Path:
    if os.environ.get("SDR_CONFIG"):
        return pathlib.Path(os.environ["SDR_CONFIG"]).expanduser()
    return customer_home() / "config" / "sdr-outreach.json"


@dataclass
class Window:
    days: tuple[int, ...]
    start: time
    end: time
    tz: ZoneInfo

    def open_at(self, when) -> bool:
        local = when.astimezone(self.tz)
        return local.weekday() in self.days and self.start <= local.time() < self.end


@dataclass
class Config:
    enabled: bool = False
    mode: str = "b2b"
    signature: str = ""
    from_name: str = ""
    principal_name: str = ""
    drafter_owner: str = "jax"
    sequence: str = "bizdev-default"
    allowed_link_domains: tuple[str, ...] = ()
    never_phrases: tuple[str, ...] = ()
    first_touches_per_day: int = 10
    touches_per_org_per_7_days: int = 3
    window: Window | None = None
    providers: dict = field(default_factory=dict)
    provider_order: tuple[str, ...] = ("firecrawl", "exa")


def _int(value, label: str, low: int = 0, high: int = 100_000_000) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or not low <= value <= high:
        raise ConfigError(f"{label} must be a whole number from {low} to {high}")
    return value


def parse_days(spec: str) -> tuple[int, ...]:
    out: list[int] = []
    for part in str(spec).split(","):
        part = part.strip()
        m = re.fullmatch(r"([A-Za-z]{3})(?:\s*-\s*([A-Za-z]{3}))?", part)
        if not m:
            raise ConfigError(f"window_days '{spec}' must look like Mon-Thu or Mon,Wed")
        try:
            a = DAYS.index(m.group(1).title())
            b = DAYS.index((m.group(2) or m.group(1)).title())
        except ValueError:
            raise ConfigError(f"window_days '{spec}' names an unknown day") from None
        if b < a:
            raise ConfigError(f"window_days '{spec}' runs backwards")
        out.extend(range(a, b + 1))
    return tuple(sorted(set(out)))


def parse_hours(spec: str) -> tuple[time, time]:
    m = re.fullmatch(r"\s*(\d{1,2}):(\d{2})\s*-\s*(\d{1,2}):(\d{2})\s*", str(spec))
    if not m:
        raise ConfigError(f"window_hours '{spec}' must look like 09:00-16:00")
    try:
        start, end = time(int(m.group(1)), int(m.group(2))), time(int(m.group(3)), int(m.group(4)))
    except ValueError:
        raise ConfigError(f"window_hours '{spec}' is not a real time") from None
    if end <= start:
        raise ConfigError(f"window_hours '{spec}' must end after it starts")
    return start, end


def from_dict(raw: dict) -> Config:
    if not isinstance(raw, dict):
        raise ConfigError("the settings file must hold one JSON object")
    mode = raw.get("mode", "b2b")
    if mode not in MODES:
        raise ConfigError(f"mode '{mode}' is not available. Only b2b ships; b2c is locked until its own spec.")
    caps = {**DEFAULT_CAPS, **(raw.get("caps") or {})}
    try:
        tz = ZoneInfo(str(caps["window_tz"]))
    except (ZoneInfoNotFoundError, ValueError):
        raise ConfigError(f"window_tz '{caps['window_tz']}' is not a time zone name") from None
    start, end = parse_hours(caps["window_hours"])
    enrichment = raw.get("enrichment") or {}
    providers: dict = {}
    for name, defaults in DEFAULT_PROVIDERS.items():
        given = (enrichment.get("providers") or {}).get(name) or {}
        merged = {**defaults, **given}
        merged["enabled"] = bool(merged.get("enabled"))
        merged["monthly_cap"] = _int(merged.get("monthly_cap"), f"enrichment.providers.{name}.monthly_cap")
        providers[name] = merged
    order = tuple(enrichment.get("order") or ("firecrawl", "exa"))
    unknown = [p for p in order if p not in providers]
    if unknown:
        raise ConfigError(f"enrichment.order names unknown providers: {', '.join(unknown)}")
    signature = str(raw.get("signature") or "").replace("\r\n", "\n").strip()
    return Config(
        enabled=raw.get("enabled") is True,
        mode=mode,
        signature=signature,
        from_name=str(raw.get("from_name") or "").strip(),
        principal_name=str(raw.get("principal_name") or "").strip(),
        drafter_owner=str(raw.get("drafter_owner") or "jax").strip().lower(),
        sequence=str(raw.get("sequence") or "bizdev-default"),
        allowed_link_domains=tuple(str(d).lower().strip() for d in raw.get("allowed_link_domains") or ()),
        never_phrases=tuple(str(p).lower() for p in raw.get("never_phrases") or () if str(p).strip()),
        first_touches_per_day=_int(caps["first_touches_per_day"], "caps.first_touches_per_day", 0, 500),
        touches_per_org_per_7_days=_int(caps["touches_per_org_per_7_days"], "caps.touches_per_org_per_7_days", 0, 50),
        window=Window(parse_days(caps["window_days"]), start, end, tz),
        providers=providers,
        provider_order=order,
    )


def load(path: pathlib.Path | None = None) -> Config:
    path = path or config_path()
    if not path.exists():
        return from_dict({"enabled": False})
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as e:
        raise ConfigError(f"{path} could not be read: {e}") from None
    return from_dict(raw)
