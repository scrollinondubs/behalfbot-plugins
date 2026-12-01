# SDR outreach

A lightweight bizdev pipeline you run yourself, on the chassis CRM. For each
target organisation it keeps a sourced brief, writes every email (first touch
and follow-ups) as a Gmail draft in the assistant's own mailbox, and runs a
follow-up clock that any reply stops. The principal reviews each draft and
sends it from Gmail. **Nothing in this plugin sends mail.**

B2B only. High-volume B2C outreach (burn domains, inbox rotation, warm-up,
consent) is a separate, later spec; `mode` accepts only `b2b`.

## What it needs

- Chassis with `chassis/db/migrations/004_crm_pipeline.sql` and
  `005_crm_deal_contacts.sql` applied (organisations, pipeline stages on CRM
  lists, `crm_suppressions`, and several contacts per deal with a role each).
- This plugin's tables: `db/migrations/001_sdr.sql`.
- The chassis gmail-monitor OAuth client (`GMAIL_MONITOR_*`), the assistant's
  mailbox. No new Google grant.
- `psycopg` (v3) for the python that runs `sdr`. Already in the BehalfBot image.
- Optional: `FIRECRAWL_API_KEY` for paid enrichment, `EXA_API_KEY` for Exa.

## Setup

1. Apply the chassis migration (from the chassis checkout):
   `python3 -m chassis.db.migrate`
2. Apply the plugin tables once. The chassis migrator does not run plugin
   migrations:
   `psql "$CHASSIS_PG_DSN" -v ON_ERROR_STOP=1 -f db/migrations/001_sdr.sql`
3. Copy `config.example.json` to `$CUSTOMER_HOME/config/sdr-outreach.json`, set
   `enabled: true`, the `signature` every draft must end with, `from_name`,
   `principal_name`, `drafter_owner` (the assistant's owner name), and the
   window's `window_tz`. A missing file means off; a value out of range
   refuses every draft and paid call.
4. Enable the module in `chassis.config.yaml`:
   ```yaml
   modules:
     sdr-outreach:
       enabled: true
   ```
5. Add the heartbeat to `$CUSTOMER_HOME/HEARTBEATS.md`, under a `## sdr-sweep`
   heading, and render `scheduled-tasks/sdr-sweep-prompt.md.template` like any
   other plugin prompt:
   ```yaml
   schedule: daily 09:30 Europe/Lisbon
   gather: ${SDR_SWEEP_GATHER_SCRIPT}
   condition: threshold count > 0
   prompt: <plugin dir>/scheduled-tasks/sdr-sweep-prompt.md
   model: sonnet
   budget: 0.50
   criticality: normal
   max_fires_per_day: 1
   ```
   The gate does the clock work itself with no model, every day. Due email
   steps are listed only inside the drafting window, so on other days the
   prompt runs only for a reply or a due manual step.
6. Optional: add `sdr owed` to the morning briefing's gather for the
   "reply owed" section.
7. Running `sdr` on the host (not in the container): set `CHASSIS_DIR` to the
   chassis checkout (for the second brain) and `SDR_GMAIL_MONITOR` to its
   `chassis/scripts/gmail-monitor-mcp.py`. In the container both are found.

## Using it

```
sdr seed --list "Bizdev 2026" targets.md            # dry run: what would be added
sdr seed --list "Bizdev 2026" targets.md --apply
sdr pipelines                                        # member ids, stages, next steps
sdr research 42 --web                                # free sources, then the org's home page
sdr brief 42 --facts facts.json                      # the sourced brief
sdr enrich 42 find_email --full-name "Ana Silva"     # only for a gap, capped
sdr contacts 42                                      # the deal's contacts and their roles
sdr contacts 42 add --name "Rui Costa" --email rui@example.org --role gatekeeper
sdr contacts 42 role 7 decision_maker                # change a role (contact id 7)
sdr contacts 42 primary 7                            # who drafts go to by default
sdr contacts 42 remove 7                             # off the deal, still in the CRM
sdr draft 42 --subject "..." --body body.txt         # one gated Gmail draft (fresh session)
sdr draft 42 --to-role technical --subject "..." --body body.txt   # or --contact 7
sdr ratify "Bizdev 2026"                             # after approving the first draft's style
sdr status                                           # the rails right now
sdr owed                                             # replies waiting on the principal
```

`skills/sdr-outreach/SKILL.md` is the agent-facing version.

## Several people on one deal

A target is a deal with one organisation, and closing it can take several
people: the gatekeeper, the department head, IT, the accountant. Each contact
on a deal has a role in that deal (`champion`, `decision_maker`,
`budget_owner`, `technical`, `gatekeeper`, `finance`, `legal`, `user`,
`other`) and notes, kept in the chassis `crm_deal_contacts`. One is the
primary. `research` and `brief` list them all; `sdr pipelines` shows the
primary and the count; the CRM tab's deal page and `sdr contacts` edit them.

`sdr draft` writes to the primary unless given `--to-role` (exactly one
contact must hold that role) or `--contact`. A follow-up goes to whoever got
the earlier touch, in the same thread; a touch to someone new starts its own
thread. Every rail runs against the address actually used, so a suppressed
gatekeeper holds only drafts to the gatekeeper. A reply from anyone written to
on the deal stops the clock, and an opt-out suppresses the sender and the
address that thread went to.

## The target state machine

```
researching -brief->  drafted     first touch drafted from the brief
drafted     -sent->   sent        the principal sent it (draft gone, SENT in the thread)
sent        -due->    drafted     next email step due and drafted
sent        -reply->  replied     anyone at the org wrote back: the clock stops
replied     -book->   meeting     -yes-> won   -no-> lost
replied     -no->     lost        a no, or an opt-out (added to crm_suppressions)
replied     -hold->   paused      out of office: resume by hand, never on the clock
sent        -quiet->  paused      no reply after the last step
drafted     -skip->   paused      skipped, or the draft was deleted in Gmail
paused      -resume-> researching
```

## Rails

All of these hold a draft; any of them that cannot be read also holds it.

| Rail | Where |
|---|---|
| Plugin switch and b2b-only mode | `config/sdr-outreach.json` |
| Kill switch: `scheduled-tasks/halt.json` (`enabled`, `auto_lift_after`), read like the dispatcher; unreadable counts as on | `sdr_outreach/flags.py` |
| Do-not-contact: address or whole domain | chassis `crm_suppressions` |
| First touches per day, touches per org per 7 days, drafting window | `caps` |
| Recipient must be one of the deal's contacts in the CRM; an address enrichment marked unverified or guessed is held | `gate.py`, `draft.py` |
| Targets owned by anyone but `drafter_owner` get no draft | `gate.py` |
| One proof-of-concept draft per pipeline until `sdr ratify` | `sdr_pipelines.style_ratified` |
| A session that read a reply, a web page or enrichment results cannot draft | `taint.py` |
| Every number and proper name in the body must appear in the brief | `gate.py` |
| No send: the Gmail client allows `POST drafts` and reads, nothing else | `mailbox.py` `ALLOWED` |

## Enrichment

Paid lookups run only after `sdr research --web` has run every free source for
the target, and only for a real gap. Each provider has its own monthly cap in
its own unit, reserved in `sdr_enrichment_ledger` before the call under a
per-provider lock and settled with the provider's reported cost after.

| Provider | Operations | Unit | Default cap | Default |
|---|---|---|---|---|
| Firecrawl (Alexandria: Hunter) | `find_email`, `verify_email`, `find_people` | credits | 3000 / month | on when `FIRECRAWL_API_KEY` is set |
| Exa | `find_people`, `search_web` | millidollars | 5000 ($5) / month | off; set `enrichment.providers.exa.enabled` and `EXA_API_KEY` |

An adapter is a class in `sdr_outreach/enrich/` with `name`, `unit`,
`key_env`, `estimates` per operation and `call()`. The budget code does all
the accounting. Exa Websets is not wired: a webset runs asynchronously with no
per-call cost ceiling, so the cap could only be checked after the spend.

## Tests

```
python3 tests/test_sdr_outreach.py          # stdlib only: machine, clock, rails, gate, draft path, budgets, inbound
SDR_TEST_PG_DSN=postgresql://...  SDR_TEST_CHASSIS_DIR=<behalfbot checkout> \
  python3 tests/test_pg_store.py            # the real SQL, against a throwaway Postgres
```

## Layout

```
openclaw.plugin.json                 manifest
bin/sdr                              the CLI
sdr_outreach/                        the package (see its __init__.py)
sequences/bizdev-default.json        day 0 email, day 3 manual, day 7 and 14 emails
db/migrations/001_sdr.sql            sdr_pipelines, sdr_briefs, sdr_touches, sdr_inbound, sdr_enrichment_ledger
dashboard/                           the read-only Outreach tab at /sdr
scripts/gather-sdr-sweep.sh          the heartbeat gate
scheduled-tasks/                     the heartbeat prompt template
skills/sdr-outreach/SKILL.md         the agent-facing skill
config.example.json                  every setting with its default
tests/                               offline suite, fakes, and the optional Postgres suite
```
