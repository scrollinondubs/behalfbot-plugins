"""The install's halt flag, read the way the chassis dispatcher reads it
(chassis/scripts/_control-flags.sh): scheduled-tasks/halt.json with
{"enabled": bool, "auto_lift_after": "%Y-%m-%dT%H:%M:%SZ" | null, ...}.

Missing file: off. Present and enabled: on, until auto_lift_after has passed.
Unreadable, not JSON, or an expiry that does not parse: on. A stop control
that cannot be read must never count as permission to act.
"""
from __future__ import annotations

import json
import pathlib
from datetime import datetime, timezone

from .config import customer_home


def flag_path(name: str = "halt.json", home: pathlib.Path | None = None) -> pathlib.Path:
    return (home or customer_home()) / "scheduled-tasks" / name


def flag_on(path: pathlib.Path, now: datetime | None = None) -> bool:
    try:
        if not path.exists():
            return False
        doc = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return True
    if not isinstance(doc, dict):
        return True
    if doc.get("enabled") is not True:
        return False
    lift = doc.get("auto_lift_after")
    if not lift:
        return True
    try:
        lift_at = datetime.strptime(str(lift), "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
    except ValueError:
        return True
    return (now or datetime.now(timezone.utc)) < lift_at


def halted(home: pathlib.Path | None = None, now: datetime | None = None) -> bool:
    return flag_on(flag_path("halt.json", home), now)
