# vcl-runner

Runs a student's queued Vibecode Lisboa Hub jobs on their own install, on
their own Claude plan, through Claude Code on their own machine. The Hub never
sees a Claude credential, and this plugin ships no course content: the Hub
builds every prompt, sends it with the job, and checks every answer.

By default the Hub runs these jobs on the student's Anthropic API key. When
the student picks My BehalfBot as the runner in the Hub settings, the Hub
queues the job instead. A heartbeat on the install claims it
(`GET /api/founder-os/agent/jobs/next`), runs every step through the local
`claude -p` with the job's skill as the system prompt, and posts the raw
answers back (`POST /api/founder-os/agent/jobs/:id/result`). Up to three jobs
per tick. Nothing queued costs two HTTP requests (the tablet check and the claim) and zero tokens.

The model gets no tools. Every call is:

```
claude -p --output-format json --tools "" --strict-mcp-config --setting-sources "" \
  --disable-slash-commands --no-session-persistence \
  --append-system-prompt <skill> [--model <model>]      # prompt on stdin
```

`--tools ""` removes every built-in tool and `--strict-mcp-config` with no
config loads no MCP server. `--setting-sources ""` tells it not to load the
student's user or project settings files. It runs in an empty temporary
directory, so no `CLAUDE.md` from the install gets pulled in, and with
`ANTHROPIC_API_KEY` removed from its environment, so Claude Code uses the login
and not an API key. The runner never reads `~/.claude` or the keychain.

## Setup

1. In the Hub settings, choose My BehalfBot as the runner and copy the agent
   key. It is shown once.
2. On the install, run this and paste the key when asked (input is hidden):

   ```
   bin/vcl-runner setup
   ```

   It writes `FOUNDER_OS_AGENT_KEY` to `$CUSTOMER_HOME/.env` (mode 0600). If
   `.env.baked` exists it goes there too, since the dispatcher reads that one
   first. The key never goes on the command line and is never printed. In a
   shell where `CUSTOMER_HOME` is not set, add `--env-file <install root>/.env`.
   `--base-url http://localhost:3000` points it at a local Hub for testing.
   No restart needed: the heartbeat gate reads the key from those files when
   it is not already in its environment.
3. Make sure `claude` is installed and logged in on the account that runs the
   heartbeat: run `claude` once.
4. Add the heartbeat to `$CUSTOMER_HOME/HEARTBEATS.md`, under a
   `## vcl-runner` heading:

   ```yaml
   schedule: every 2m
   gather: ${VCL_RUNNER_GATHER_SCRIPT}
   condition: threshold count > 0
   prompt: <plugin dir>/scheduled-tasks/vcl-runner-prompt.md
   model: haiku
   budget: 0.05
   criticality: normal
   max_fires_per_day: 2
   realert_after: 24h
   ```

   Render the prompt from `scheduled-tasks/vcl-runner-prompt.md.template`
   like any other plugin prompt. It fires only when the student has to act:
   the Hub rejected the key, or `claude` is missing.

Moving from the old `founder-os` plugin: the key stays where it is
(`FOUNDER_OS_AGENT_KEY`, same name). Point the heartbeat's `gather:` at
`vendored-plugins/vcl-runner/scripts/gather-vcl-runner.sh` and its `prompt:` at
a copy of this plugin's template.

**The dispatcher tick is the floor on cadence.** It ticks every 900 seconds by
default, so `every 2m` means every 15 minutes unless the install sets
`DISPATCHER_INTERVAL_SECONDS=120`. The Hub shows when the runner last checked
in, so the student can see a slow tick.

## Run it now ("run fos")

Work queued in the Hub waits for the next heartbeat tick, up to 15 minutes on
the default dispatcher interval. The owner can start it at once by sending
their BehalfBot `run fos` (or `check the fos runner`). It runs the same tick
once, on their own install, with their own agent key, and replies with one
line: what ran, "Nothing queued in the Hub", or what they have to fix.

Two ways in, one handler (`triggers/run-fos.sh`):

- **The `run-fos` skill** (`skills/run-fos/SKILL.md`). The chassis links
  plugin skills into `.claude/skills/` on bootstrap and on every container
  start, so the owner's chat session picks it up with no setup. The skill
  carries the owner-only rule.
- **The `run-fos` trigger** in `contracts.triggers`, for installs that run
  the chassis trigger dispatcher (`merge-plugin-triggers.sh`, then
  `dispatch-trigger.sh`). The dispatcher passes no sender, so the trigger is
  limited to `DISCORD_PRIMARY_CHANNEL_ID`. With that unset it matches no
  channel and never fires.

The handler finds its install the way the chassis does: `CUSTOMER_HOME`, then
its own place under `<install>/vendored-plugins/vcl-runner/`, then
`~/.behalfbot`, then `/app/customer`. A chat session on the host often has no
`CUSTOMER_HOME`, and the halt flags and the agent key must still be the
install's own. With no install found it does not run. Run it where the
heartbeat runs: when that is the container and the session is on the host,
through `docker exec` (the skill has the line).

The handler does nothing while `scheduled-tasks/halt.json` or
`conservation-mode.json` is on, and says so: queued jobs are meant to wait
those out. A flag file it cannot read counts as on. A tick running alongside
the heartbeat is safe, because the Hub leases each job to one claimer.

```
bash triggers/run-fos.sh        # prints one line, exits 0
```

A tick stops claiming new jobs after `FOUNDER_OS_RUNNER_TICK_BUDGET` seconds
(600), so other heartbeats are not kept waiting, and each claude call times out
after `FOUNDER_OS_RUNNER_STEP_TIMEOUT` seconds (300). A step that fails with a
transient error (rate limit, overloaded, a 5xx, or no readable answer) is
retried once after 25 seconds (`FOUNDER_OS_RUNNER_RETRY_BACKOFF`), inside the
same step timeout and lease margin; an auth error, a missing CLI or a step that
timed out is not retried. A step that still fails posts an error, which the Hub
shows with a Retry. A step that would start within a minute of the 20-minute
lease ending posts an error instead of racing it. A 409 (the lease moved on)
is dropped quietly.

A result post waits up to 90 seconds (`FOUNDER_OS_RUNNER_RESULT_TIMEOUT`),
past the Hub's 60-second function limit, because the Hub may answer late
after it has already saved the work. With no answer the runner posts the same
result once more after the retry backoff: the Hub answers a phase it already
took with 200 and `replay: true` (409 once it has moved on), so the repeat
never lands the work twice. If that post goes unanswered too, the tick stops
and reports `count: 1` with `undelivered: 1`: the work ran here but the Hub
never took it, so the job shows as in progress until its lease runs out.

Each output the runner posts carries a `usage` object with what Claude Code
reported for that step: input, output, cache-read and cache-write tokens summed
over every model it ran, the model names, and its `total_cost_usd`. The Hub
prices the tokens at API list prices and shows the student what the job would
have cost on their API key.

## reMarkable (tablet_send jobs)

When the student turns on reMarkable in the Hub, "Send unread to my tablet"
queues a `tablet_send` job. It has no model steps and never starts `claude`.
The runner downloads the reading file the Hub built (a PDF, `tablet.file_url`, with
the agent key, and only from the Hub's own origin), then uploads it with
[rmapi](https://github.com/ddvk/rmapi):

```
rmapi -ni mkdir <folder>          # each missing level; an existing folder is fine
rmapi -ni put <file> <folder>
```

A packet may also carry `tablet.rename_to`, the name the audience's folder
should have now (the founder renamed the audience). The runner renames the
folder first, so one audience keeps one folder:

```
rmapi -ni stat <rename_to>        # taken already: upload into <folder> as it is
rmapi -ni stat <folder>           # gone: upload into <rename_to>
rmapi -ni mv <folder> <rename_to> # otherwise, then upload into <rename_to>
```

The Hub reads which folder it used from `doc_path` and moves the paths of the
documents already in the old folder along. A runner without this ignores
`rename_to` and uploads into `folder`, which is still the audience's folder.

It posts `{"ok": true, "doc_path": "/Safari/Safari reading 2026-10-25"}`
(the folder plus the document name rmapi gives it: the file name without its
extension), or `{"error": "..."}` with one of `rmapi not found`,
`rmapi not paired`, `upload failed: ...` or `download failed: ...`. The Hub
shows the error on the thread. The reMarkable token stays in rmapi's own
config; the Hub never sees it.

Pairing is one time, on the install, as the account that runs the heartbeat:

1. Install rmapi and put it on that account's PATH, or set `RMAPI_BIN` to its
   full path in the install's `.env`.
2. Open https://my.remarkable.com/device/desktop/connect while logged in to
   your reMarkable account and copy the one-time code.
3. Run `rmapi` in a terminal and paste the code when it asks. Then `ls` should
   list your tablet's folders; `exit` to leave.

rmapi saves its token to `~/.rmapi`, or `rmapi/rmapi.conf` under the user
config directory (`RMAPI_CONFIG` overrides the path). The runner always passes
`-ni`, so an unpaired rmapi fails at once with `rmapi not paired` instead of
waiting for a code. If the tablet is unlinked in the reMarkable account, pair
again the same way. A file whose name is already in the folder fails with
`upload failed: put: entry already exists`.

## Reading annotations back (tablet_pull jobs)

The Hub can ask for the student's marks on a document it sent: "Pull my
annotations" on a reMarkable send, and on its own every six hours for sends of
the last 30 days. That is a `tablet_pull` job. It has no model steps either:
the runner never starts `claude` for it, and the Hub reads the handwriting.

```
rmapi -ni stat <doc_path>        # when the tablet last changed the document
rmapi -ni get <doc_path>         # only when it changed since the last pull
```

`stat` gives the document's `ModifiedClient`. When it equals the version the
Hub last pulled (`tablet.since`), the runner posts
`{"ok": true, "unchanged": true, "doc_version": ...}` and downloads nothing.
Otherwise it downloads the document into a temporary directory and reads every
page with [rmscene](https://github.com/ricklupton/rmscene):

- **highlights**: reMarkable snaps a PDF highlight to the text and stores the
  text itself, so these go to the Hub as text with their PDF page.
- **handwriting**: every pen, pencil, marker and highlighter stroke. A page
  that has any is drawn as a PNG of the ink alone on a transparent page, 1404
  x 1872 (the tablet's own page units), and posted to `tablet.pages_url` with
  its page number. Before the first page, the PDF inside the document goes to
  `tablet.document_url`, so the Hub can lay the ink over the printed page. A
  page whose image the Hub already has (`tablet.known_pages`, a hash per page)
  is not sent again.

Pages the student added on the tablet carry the PDF page before them and an
`inserted` count; deleted pages are left out. Then it posts
`{"ok": true, "doc_version": ..., "highlights": [...], "pages": [...]}`, or
`{"error": "..."}` with `rmapi not found`, `rmapi not paired`,
`pull failed: ...` (the document is gone, or rmscene is missing). Uploads go
only to the Hub's own origin, with the agent key; each is at most 4 MB.

### Spotting new annotations (the tablet check)

Before it claims any job, each tick asks the Hub which documents it sent
(`GET /api/founder-os/agent/tablet-check`: the student's reMarkable sends of
the last 30 days still on the tablet). When there are any, it runs

```
rmapi -ni ls /                   # one listing: rmapi syncs the tablet's tree
```

once, reads when each of those documents last changed from rmapi's tree cache
(`tree.cache` in the user cache directory, or `RMAPI_TREE_CACHE`), and posts
the times back. The Hub queues a `tablet_pull` for each document written on
since its last pull, and the claim loop takes them in the same tick.

The same cache holds each document's tags. A document the student tagged
`read` on the tablet (any case: read, Read, READ) goes with `"read": true`, and
the Hub marks the notes of its threads assimilated, as if the student had
clicked Mark assimilated on each. The Hub does that once per document: taking
the tag off later changes nothing, and an Undo on the Hub sticks. A Hub from
before the tag ignores the field.

Only the documents the Hub named leave the install, and of their tags only
`read`; a document in the trash, marked deleted or not found is left out. A Hub without the route answers 404 and the
tick goes on as before. When rmapi fails, or the cache is missing, older than
the listing or not the shape rmapi writes, the check is skipped for this tick
and the jobs still run. A check the Hub never hears about falls back to its
six-hourly ask per document.

rmscene is in the BehalfBot image (`rmscene>=0.6,<1`). On an install without
it, run `pip install 'rmscene>=0.6,<1'` for the account that runs the
heartbeat; until then every pull posts `pull failed: rmscene not installed`
and every other job is unaffected. The PNG is drawn with the standard library.

## PDFs the student puts on the tablet (tablet_import jobs)

When the student turns on "Bring in PDFs I mark up on my reMarkable" in the
Hub, the tablet check also names their audience folders (`scan_folders`, each
`/FounderOS/<venture>/<audience>`). The runner takes only folders of exactly
that shape, whatever the Hub sends. From the same one listing it reports every
PDF directly in one of them that the Hub did not send (`found`: its document
id, path, change time and `read` tag). Notebooks, EPUBs, subfolders and
everything outside those folders never leave the install. With the switch off
the Hub names no folder and nothing changes.

The Hub queues a `tablet_import` for a document the first time it sees it and
whenever the tablet changed it since. That is a `tablet_pull` with three more
packet fields: `digest_url`, `chapters_url` and `known_chapters`. The runner
reads the marks as for a pull. A document with no marks posts only its
version, so nothing of it leaves the install and it is not read again until it
changes. One with marks posts, in this order:

1. `digest_url`: the chapter map as JSON. That is the `digest.json` the
   Readwise digest embeds (title, url, author and page range of each story),
   or one chapter, the whole file, for a plain PDF.
2. `chapters_url?index=N`: the pages of each chapter with a mark that is not
   in `known_chapters`, cut out as a PDF of their own. A cut over 4 MB goes as
   an empty body with `too_large=1`. The Hub makes each chapter a Threads item
   before any mark on it arrives, so the runner stops at the first chapter the
   Hub refuses.
3. The handwritten pages and the result with the highlights, as a pull. The
   whole file is never posted.

Reading the PDF needs [pypdf](https://github.com/py-pdf/pypdf) (BSD-3-Clause):
run `pip install 'pypdf==6.21.4'` for the account that runs the heartbeat.
Without it an import with marks posts `import failed: pypdf not installed`;
every other job is unaffected.

## Reading FounderOS back (`fos`)

The pipe above goes one way: the Hub sends work, the runner sends answers. The
`fos` command goes the other way, read only: the owner's BehalfBot reads what
FounderOS found, to use it for content, CRM and product work. It uses the same
agent key, and the Hub takes the founder from the key, so it can only read the
owner's own ventures. The fos-query skill tells the agent when to use it.

```
fos ventures
fos pains    --venture selkie --q "calendar" --limit 20     # PAIN notes; --label all for every label
fos threads  --venture selkie                               # without the raw posts
fos analysis --thread <id>                                  # the latest finished analysis
fos ideas    --venture selkie --status idea
fos export   --venture selkie     # data/fos/selkie-<date>.json.gz, fos-export/v1
```

`--venture` takes an id, slug or name and can be left out when the owner has
one. Every command takes `--json`. Lists give 200 rows a page at most and print
the command for the next page.

The Hub routes are `GET /api/founder-os/agent/read/ventures`,
`/ventures/:id/pains`, `/ventures/:id/threads`, `/ventures/:id/ideas`,
`/ventures/:id/export` and `/threads/:id/analysis`. The export is one gzipped
fos-export/v1 JSON file (venture, audiences, pains, threads without raw posts,
analyses, ideas), and the Hub serves the same file for an hour.

Each key may make 60 reads a minute, 2,000 a day, and read 100,000 rows a day.
Past a limit the Hub answers 429 with Retry-After, and `fos` exits 3 with the
wait and the day's usage in the message. It never retries by itself.

`fos` reads `FOUNDER_OS_AGENT_KEY` from its environment, else from the
install's `.env.baked` or `.env` (the files the dispatcher sources), and only
those two names. It sends the key only to the configured Hub, follows no
redirects, and never prints it.

## Layout

```
bin/vcl-runner                    CLI: setup, tick
bin/fos                           CLI: read the owner's FounderOS findings (read only)
vcl_runner/fos.py                 the fos command: key lookup, Hub read client, output
vcl_runner/                       claim Hub jobs, run them through claude -p (or rmapi), post results
vcl_runner/annotations.py         read highlights and handwriting off a reMarkable document (tablet_pull), and an import's chapters
scripts/gather-vcl-runner.sh      the heartbeat gate (JSON on stdout, work done here)
triggers/run-fos.sh               "run fos": the same tick now, one line for the owner
skills/run-fos/SKILL.md           tells the owner's session when and how to run it
skills/fos-query/SKILL.md         tells the agent when and how to read FounderOS with fos
scheduled-tasks/                  the heartbeat's prompt template
tests/test_vcl_runner.py          offline suite: fake Hub on 127.0.0.1, fake claude and rmapi
tests/rm_fixtures.py              a synthetic .rmdoc written with rmscene's own writer
tests/test_fos.py                 offline suite for fos: fake read routes on 127.0.0.1
```

Run the tests with `python3 vcl-runner/tests/test_vcl_runner.py`. The tests
that read a real .rm document skip when rmscene is not installed, and the import
tests that cut a PDF skip without pypdf (CI has no pip step); run them where
both are, for example inside the BehalfBot container.
