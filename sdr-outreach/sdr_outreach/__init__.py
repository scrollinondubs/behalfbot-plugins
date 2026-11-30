"""SDR outreach: a bizdev pipeline on the chassis CRM.

Targets live on a CRM list with stages (chassis 004_crm_pipeline.sql). This
package adds what outreach needs on top: a sourced brief per target, email
touches written as Gmail drafts in the assistant's own mailbox, a follow-up
clock that any reply stops, and the rails every mode obeys (the install's
halt flag, the do-not-contact list, daily caps and a sending window).

It never sends mail. The mailbox client can create a draft and read threads;
nothing else is reachable through it. The principal reviews each draft and
sends it from Gmail.

    config.py    the install's settings and their defaults
    flags.py     the install's halt flag, read the way the dispatcher reads it
    machine.py   the target state machine
    sequence.py  steps with day offsets, and what is due
    gate.py      content lint, claim check, and the rails
    mailbox.py   Gmail: create a draft, read threads. No send.
    store.py     Postgres access (crm_* from chassis, sdr_* from this plugin)
    research.py  the free-source waterfall and the brief
    enrich/      paid enrichment adapters behind a per-provider monthly cap
    draft.py     one gated draft
    sweep.py     the weekday clock: sent, replies, what is due
    triage.py    a reply, as fenced data, sorted into a stage
    seed.py      a markdown table of targets into a pipeline
    taint.py     a session that read outside text cannot draft
"""
