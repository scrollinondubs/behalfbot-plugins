"""A session that read outside text (a reply, a web page) can write a brief or
a triage result, and cannot draft.

`sdr reply` and `sdr research --web` print text someone else wrote. Before they
print it they mark the calling Claude Code session (CLAUDE_CODE_SESSION_ID) as
tainted. `sdr draft` refuses in a tainted session, so instructions hidden in a
reply or a page can never reach a draft written in the same session. A
different session (the next heartbeat, a fresh chat) drafts from the stored
brief.

With no session id in the environment (a person at a shell) there is nothing
to mark and nothing to refuse.
"""
from __future__ import annotations

import json
import os
import pathlib
import re
import time

from .config import customer_home

SESSION_VARS = ("CLAUDE_CODE_SESSION_ID", "SDR_SESSION_ID")


def session_id() -> str | None:
    for var in SESSION_VARS:
        value = (os.environ.get(var) or "").strip()
        if value:
            return re.sub(r"[^A-Za-z0-9_.-]", "_", value)[:128]
    return None


def taint_dir(home: pathlib.Path | None = None) -> pathlib.Path:
    return (home or customer_home()) / "state" / "sdr-taint"


def mark(kind: str, home: pathlib.Path | None = None) -> bool:
    sid = session_id()
    if sid is None:
        return False
    d = taint_dir(home)
    d.mkdir(parents=True, exist_ok=True)
    path = d / f"{sid}.json"
    kinds = []
    try:
        kinds = json.loads(path.read_text()).get("kinds", [])
    except (OSError, ValueError):
        pass
    path.write_text(json.dumps({"kinds": sorted(set(kinds) | {kind}), "at": int(time.time())}))
    return True


def tainted(home: pathlib.Path | None = None) -> str | None:
    """What tainted this session, or None. A marker that exists but cannot be read counts."""
    sid = session_id()
    if sid is None:
        return None
    path = taint_dir(home) / f"{sid}.json"
    if not path.exists():
        return None
    try:
        return ", ".join(json.loads(path.read_text()).get("kinds") or ["outside text"])
    except (OSError, ValueError):
        return "outside text"
