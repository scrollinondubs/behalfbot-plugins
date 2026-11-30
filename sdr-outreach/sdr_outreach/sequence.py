"""A sequence is a list of steps with day offsets from the first touch.

Step 0 is the first email. A manual step (a LinkedIn note, a call) is never
drafted: when it comes due the sweep records it for the owner and moves on.
After the last step the target waits quiet_days_after_last, then pauses.
"""
from __future__ import annotations

import json
import pathlib
from dataclasses import dataclass
from datetime import date, timedelta

SEQUENCES_DIR = pathlib.Path(__file__).resolve().parent.parent / "sequences"
KINDS = ("email", "manual")


class SequenceError(ValueError):
    pass


@dataclass(frozen=True)
class Step:
    index: int
    day: int
    kind: str
    intent: str


@dataclass(frozen=True)
class Sequence:
    name: str
    steps: tuple[Step, ...]
    quiet_days_after_last: int = 7

    def step(self, index: int) -> Step | None:
        return self.steps[index] if 0 <= index < len(self.steps) else None

    def due_on(self, first_sent: date, index: int) -> date:
        return first_sent + timedelta(days=self.steps[index].day)

    def after(self, index: int) -> Step | None:
        return self.step(index + 1)


def parse(raw: dict) -> Sequence:
    try:
        steps = raw["steps"]
        name = str(raw["name"])
    except (KeyError, TypeError):
        raise SequenceError("a sequence needs a name and steps") from None
    if not isinstance(steps, list) or not steps:
        raise SequenceError("a sequence needs at least one step")
    out: list[Step] = []
    last_day = -1
    for i, s in enumerate(steps):
        day, kind = s.get("day"), s.get("kind")
        if isinstance(day, bool) or not isinstance(day, int) or day <= last_day:
            raise SequenceError(f"step {i}: day must be a whole number after the step before")
        if kind not in KINDS:
            raise SequenceError(f"step {i}: kind must be one of {', '.join(KINDS)}")
        if i == 0 and (day != 0 or kind != "email"):
            raise SequenceError("step 0 must be an email on day 0")
        out.append(Step(i, day, kind, str(s.get("intent") or "")))
        last_day = day
    quiet = raw.get("quiet_days_after_last", 7)
    if isinstance(quiet, bool) or not isinstance(quiet, int) or quiet < 1:
        raise SequenceError("quiet_days_after_last must be at least 1")
    return Sequence(name, tuple(out), quiet)


def load(name: str, directory: pathlib.Path | None = None) -> Sequence:
    if not name.replace("-", "").replace("_", "").isalnum():
        raise SequenceError(f"sequence name '{name}' is not a plain name")
    path = (directory or SEQUENCES_DIR) / f"{name}.json"
    try:
        return parse(json.loads(path.read_text(encoding="utf-8")))
    except (OSError, ValueError) as e:
        if isinstance(e, SequenceError):
            raise
        raise SequenceError(f"sequence {name} could not be read: {e}") from None
