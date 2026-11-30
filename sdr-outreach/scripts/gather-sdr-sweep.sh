#!/usr/bin/env bash
# gather-sdr-sweep.sh
# Heartbeat gate for SDR outreach.
#
# The clock work happens here, with no model: `sdr sweep` marks drafts the
# principal sent, stops the clock on any reply, records due manual steps for
# the owner, and pauses targets that went quiet. The dispatcher's model fires
# only when count > 0: an email step is due and needs writing, a reply came
# in, a manual step is due, or a target errored.
#
# The halt flag and the plugin switch are checked inside `sdr sweep`, which
# returns count 0 with "halted" or "disabled" and reads nothing else.
#
# stdout contract: JSON only, {"count": N, ...}. Every exit path echoes valid
# JSON. The summary carries CRM names and counts only, never text from an
# inbound message.

set -uo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PLUGIN_ROOT="$(dirname "$SCRIPT_DIR")"

ERR_FILE="$(mktemp)"
OUTPUT="$(python3 "$PLUGIN_ROOT/bin/sdr" sweep 2>"$ERR_FILE")"
RC=$?
# Only characters that cannot break the JSON line below.
ERR="$(tr '\n' ' ' < "$ERR_FILE" | tr -cd '[:alnum:] .,:;_/()=-' | cut -c1-200)"
rm -f "$ERR_FILE"

if [ "$RC" -ne 0 ] || [ -z "$OUTPUT" ]; then
  printf '{"count": 1, "error": true, "reason": "sdr sweep failed (exit %s): %s"}\n' "$RC" "$ERR"
  exit 0
fi

printf '%s\n' "$OUTPUT"
