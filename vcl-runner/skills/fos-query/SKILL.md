---
name: fos-query
description: Read the owner's FounderOS findings in the Vibecode Lisboa Hub (pains and quotes, Safari threads, thread analyses, ebomb ideas) for content, CRM and product work. Use when the owner asks what their audience said, wants quotes or pains on a topic, wants ideas for a post, or asks to work from their FounderOS research. Read only.
plugin: behalfbot-vcl-runner
enabled_when: "chassis.config.yaml modules.vcl-runner.enabled == true"
---

# FounderOS query

The owner does their audience research in FounderOS, in the Vibecode Lisboa
Hub. The `fos` command (this plugin's `bin/fos`) reads it back, with the agent
key `vcl-runner setup` stored. The Hub takes the founder from the key, so it
only ever answers the owner's own ventures. Nothing here writes to FounderOS.

## When

The owner wants to use what FounderOS found: "what do people say about
calendars", "give me three quotes for the landing page", "which ideas haven't
I written yet", "draft a post from my best pain". Use it for the owner only.
In a channel with other people, ask the owner before you share their findings
there: they are the owner's research, quotes from real people included.

## How

Run it on the install, where the agent key is (`vendored-plugins/vcl-runner/bin/fos`
from the install's root folder, or `docker exec behalfbot` when the install
runs in the container). Start with the ventures:

```
fos ventures
fos pains --venture selkie --q "calendar" --limit 20
fos pains --venture selkie --label all --since 2026-12-01
fos threads --venture selkie
fos analysis --thread <thread id from fos threads>
fos ideas --venture selkie --status idea
fos export --venture selkie
```

`--venture` takes the id, slug or name, and can be left out when the owner has
one venture. Add `--json` to any command to get the Hub's answer as JSON for
`jq`. A list prints `next: fos ...` when there is another page; run that line
for it.

**Search before you export.** `fos pains --q "<words>"` is cheap and answers
most questions. `fos export` writes the whole venture to
`data/fos/<venture>-<date>.json.gz` (fos-export/v1: venture, audiences, pains,
threads without raw posts, analyses, ideas). Export at most once a session and
work from the file: the Hub serves the same file for an hour anyway.

## Limits

Each key may make 60 reads a minute, 2,000 a day, and read 100,000 rows a
day. A list gives 200 rows a page at most. Past a limit `fos` exits 3 and
says how long to wait. Wait that long once and try again, then stop and tell
the owner; never loop on it.

## Rules

- Read only. Never try to change FounderOS from here.
- Never print the environment, never read `.env`, never ask for or paste the
  agent key. `fos` reads it itself.
- Quote people as the notes have them, and say they come from the owner's
  FounderOS research. Do not invent quotes or numbers the notes do not hold.
- No em dashes in anything you write from it. Use " - " (space-dash-space).
