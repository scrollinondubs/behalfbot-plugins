"""One target on one pipeline list, as the plan's state machine.

    researching -brief->  drafted     a brief exists and the first touch is drafted
    drafted     -sent->   sent        the draft left Gmail with the SENT label
    sent        -due->    drafted     the next email step is due and drafted
    sent        -reply->  replied     anyone at the org wrote back: the clock stops
    replied     -book->   meeting     a call is booked
    replied     -no->     lost        a no, or an opt-out
    meeting     -yes->    won
    meeting     -no->     lost
    sent        -quiet->  paused      the last step had no reply
    drafted     -skip->   paused      the principal skipped the draft or deleted it
    replied     -hold->   paused      an out-of-office: resume by hand, never on a clock
    paused      -resume-> researching

Every other move is refused. `reply` is also accepted from drafted (a reply to
an earlier touch arrived while the next one waited in Gmail), because a reply
must stop the clock from any live stage.
"""
from __future__ import annotations

STAGES = ("researching", "drafted", "sent", "replied", "meeting", "won", "lost", "paused")
FINAL = ("won", "lost")
CLOCK_STAGES = ("drafted", "sent")

TRANSITIONS: dict[tuple[str, str], str] = {
    ("researching", "brief"): "drafted",
    ("drafted", "sent"): "sent",
    ("sent", "due"): "drafted",
    ("sent", "reply"): "replied",
    ("drafted", "reply"): "replied",
    ("replied", "book"): "meeting",
    ("replied", "no"): "lost",
    ("meeting", "yes"): "won",
    ("meeting", "no"): "lost",
    ("sent", "quiet"): "paused",
    ("drafted", "skip"): "paused",
    ("replied", "hold"): "paused",
    ("paused", "resume"): "researching",
}


class IllegalMove(ValueError):
    pass


def move(stage: str | None, event: str) -> str:
    to = TRANSITIONS.get((stage or "", event))
    if to is None:
        raise IllegalMove(f"a target at '{stage}' cannot take '{event}'")
    return to


def can(stage: str | None, event: str) -> bool:
    return (stage or "", event) in TRANSITIONS
