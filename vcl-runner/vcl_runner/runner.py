"""One heartbeat tick of the VCL runner.

Claims jobs from GET /api/founder-os/agent/jobs/next until it answers 204 or
three jobs are done, runs every step through `claude -p`, and posts the outputs
(or one error) to POST /api/founder-os/agent/jobs/:id/result. The HTTP contract
is section B of the agent-runner plan; the Hub owns parsing and checking. Each
output also carries the tokens and models Claude Code reported for that step,
so the Hub can show what the job would have cost on the student's API key.

The claude call is the whole of the model access. This module never reads
~/.claude, the keychain or any OAuth credential: it starts the CLI the student
already logged into and reads its stdout. ANTHROPIC_API_KEY is removed from the
child's environment so the work bills the student's Claude plan, the same
unset the chassis dispatcher does before its own `claude -p` calls, and the
agent key is removed too because the model has no use for it.

A tablet_send job has no model steps: the runner downloads the reading file the
Hub built (from the Hub's own origin, with the agent key) and uploads it to the
student's reMarkable with `rmapi`, then posts {"ok": true, "doc_path": ...} or
{"error": ...}.

A tablet_pull job has none either: the runner reads the student's marks back
off that document (`rmapi stat`, then `rmapi get` when it changed), sends the
Hub one PNG per page with handwriting and the PDF it sits on, and posts the
highlighted text with the result. annotations.py does the reading.

Before claiming, each tick checks the tablet: the Hub names the documents it
sent (GET agent/tablet-check), one `rmapi ls /` refreshes rmapi's copy of the
tablet's tree, and the runner posts when each named document last changed and
whether the student tagged it "read". The Hub queues a tablet_pull for each
written on since its last pull, marks the notes of a "read" one assimilated,
and the claim loop below takes the pulls in the same tick.

When the student turned on the PDF import in the Hub, the check also names
their audience folders (scan_folders, each /FounderOS/<venture>/<audience>).
The same listing reports every PDF directly in one of those folders that the
Hub did not send: its document id, path, change time and read tag, nothing
else. A tablet_import job is a pull of one of them: when the document has
marks, the runner posts its chapter map (the digest.json a Readwise digest
embeds, or one chapter for a plain PDF), then the pages of each chapter that
has marks, cut out of the file, then the marks as a tablet_pull does. A
document with no marks sends nothing but its version. A Hub without the route (404) or with
nothing sent costs one request and no rmapi call; a failed check never stops
the jobs.

stdout is reserved for the one-line JSON summary the heartbeat gate prints;
every log line goes to stderr and names only the base URL, job id, kind, phase
and status codes.
"""
from __future__ import annotations

import datetime as dt
import json
import os
import posixpath
import re
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Callable

from . import annotations

ENV_KEY = "FOUNDER_OS_AGENT_KEY"
ENV_BASE_URL = "FOUNDER_OS_AGENT_BASE_URL"
ENV_CLAUDE = "FOUNDER_OS_RUNNER_CLAUDE"
ENV_STEP_TIMEOUT = "FOUNDER_OS_RUNNER_STEP_TIMEOUT"
ENV_TICK_BUDGET = "FOUNDER_OS_RUNNER_TICK_BUDGET"
ENV_RETRY_BACKOFF = "FOUNDER_OS_RUNNER_RETRY_BACKOFF"
ENV_RESULT_TIMEOUT = "FOUNDER_OS_RUNNER_RESULT_TIMEOUT"
DEFAULT_BASE_URL = "https://vibecodelisboa.com"
KEY_PREFIX = "vcl_fos_"
NEXT_PATH = "/api/founder-os/agent/jobs/next"
RESULT_PATH = "/api/founder-os/agent/jobs/{id}/result"
CHECK_PATH = "/api/founder-os/agent/tablet-check"
MAX_JOBS = 3
DEFAULT_STEP_TIMEOUT = 300
DEFAULT_TICK_BUDGET = 600
# Stop starting steps this close to the lease deadline: the post has to land
# before the Hub hands the job to a later claim.
LEASE_MARGIN = 60
# One retry per step, after this pause, for a failure that looks transient.
RETRY_BACKOFF = 25
# A retry with less time than this left is not worth starting.
MIN_RETRY_TIMEOUT = 30
HTTP_TIMEOUT = 30
# The Hub's result route may run for its whole 60s function limit before it
# answers, after it has already saved the work. Waiting less than that reads
# a saved result as a lost one.
RESULT_TIMEOUT = 90
MAX_ERROR_CHARS = 300
LOOPBACK = {"localhost", "127.0.0.1", "::1"}
# urllib's default User-Agent is refused by Cloudflare.
USER_AGENT = "behalfbot-vcl-runner/1"
CHILD_ENV_DROP = ("ANTHROPIC_API_KEY", ENV_KEY)
# Lines Claude Code writes to stderr on every run with a full model id, success
# included (CLI 2.1.280). Left in, they hide the real cause of a failure.
STDERR_NOISE = ("[claude-code:unrecognized_model]", "Warning: Advisor disabled")
ENV_RMAPI = "RMAPI_BIN"
TABLET_KIND = "tablet_send"
TABLET_TARGET = "remarkable"
TABLET_EXTENSIONS = (".pdf", ".epub")
MAX_DOWNLOAD_BYTES = 100 * 1024 * 1024
RMAPI_TIMEOUT = 120
PULL_KIND = "tablet_pull"
IMPORT_KIND = "tablet_import"
# The only part of the tablet the import ever looks in: audience folders, two levels below it.
SCAN_ROOT = "/FounderOS"
MAX_SCAN_FOLDERS = 200
# Where rmapi keeps its copy of the tablet's tree; overrides the platform default.
ENV_TREE_CACHE = "RMAPI_TREE_CACHE"
MAX_CHECK_DOCS = 500
# rmapi rewrites its tree cache on every run. One older than the run started
# this much before is not from this run.
CACHE_FRESH_SLACK = 5
MAX_TREE_DEPTH = 64
# The tablet tag that marks a document's threads assimilated on the Hub. Tags are
# case-sensitive on the tablet; read, Read and READ all count.
READ_TAG = "read"
# Vercel takes about 4.5 MB of request body.
MAX_UPLOAD_BYTES = 4 * 1024 * 1024
MAX_PULL_PAGES = 40
MAX_PULL_HIGHLIGHTS = 500
# The Hub reads each handwritten page with a vision model before it answers.
UPLOAD_TIMEOUT = 150
# What rmapi -ni prints when it has no token to use.
RMAPI_UNPAIRED = ("missing token", "one-time code", "device token", "user token")
RMAPI_LOG_PREFIX = re.compile(r"^(?:(?:ERROR|WARNING|INFO|TRACE): \d{4}/\d\d/\d\d \d\d:\d\d:\d\d \S+: )?(?:Error:\s+)?")
TRANSIENT_STATUS = {408, 429}
TRANSIENT_WORDS = ("rate limit", "rate_limit", "overloaded", "timed out", "timeout", "econnreset",
                   "socket hang up", "network error", "internal server error", "service unavailable",
                   "bad gateway", "api error: 5")
PERMANENT_WORDS = ("not logged in", "/login", "authentication", "invalid api key", "unauthorized",
                   "oauth token", "credit balance")


class HubUnreachable(Exception):
    """Network failure or a 5xx: try again next tick."""


class AuthRejected(Exception):
    """401 or 403: the key is wrong, revoked or has the wrong scope."""


class StepFailed(Exception):
    """A claude call that produced no usable text. transient marks a failure
    worth one retry: rate limit, overload, a 5xx, or no parseable answer."""

    def __init__(self, message: str, transient: bool = False):
        super().__init__(message)
        self.transient = transient
        self.usage: dict | None = None


class ClaudeMissing(StepFailed):
    """The claude binary is not on PATH."""


class TabletFailed(Exception):
    """A tablet_send that cannot finish. The message is the error posted."""


def log(msg: str) -> None:
    print(f"[vcl-runner] {msg}", file=sys.stderr, flush=True)


def _int_env(name: str, default: int) -> int:
    try:
        return max(1, int(os.environ.get(name, "") or default))
    except ValueError:
        return default


def _origin(url: str) -> tuple:
    parts = urllib.parse.urlsplit(url)
    return parts.scheme, parts.hostname, parts.port


class _KeepKeyOnHub(urllib.request.HTTPRedirectHandler):
    """urllib re-sends Authorization on every redirect. A redirect off the
    Hub's origin is followed without it."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        new = super().redirect_request(req, fp, code, msg, headers, newurl)
        if new is not None and _origin(newurl) != _origin(req.full_url):
            new.remove_header("Authorization")
        return new


class HubClient:
    def __init__(self, base_url: str, key: str, timeout: float = HTTP_TIMEOUT):
        parts = urllib.parse.urlsplit(base_url)
        if parts.scheme != "https" and not (parts.scheme == "http" and parts.hostname in LOOPBACK):
            raise ValueError("the Hub base URL must be https (plain http only to localhost)")
        self.base_url = base_url.rstrip("/")
        self._key = key
        self.timeout = timeout

    def _request(self, method: str, path: str, body: dict | None = None,
                 timeout: float | None = None) -> tuple[int, dict | None]:
        data = None if body is None else json.dumps(body).encode("utf-8")
        headers = {"Authorization": f"Bearer {self._key}", "User-Agent": USER_AGENT,
                   "Accept": "application/json"}
        if data is not None:
            headers["Content-Type"] = "application/json"
        req = urllib.request.Request(self.base_url + path, data=data, method=method, headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=timeout or self.timeout) as resp:
                status, raw = resp.status, resp.read()
        except urllib.error.HTTPError as exc:
            status, raw = exc.code, exc.read() or b""
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            reason = getattr(exc, "reason", exc)
            raise HubUnreachable(f"{method} {path}: {type(reason).__name__}") from None
        if status in (401, 403):
            raise AuthRejected(f"{method} {path}: HTTP {status}")
        if status >= 500:
            raise HubUnreachable(f"{method} {path}: HTTP {status}")
        try:
            parsed = json.loads(raw) if raw else None
        except ValueError:
            parsed = None
        return status, parsed if isinstance(parsed, dict) else None

    def download(self, url: str, limit: int = MAX_DOWNLOAD_BYTES) -> bytes:
        """GET a file the Hub built. Only from the Hub's own origin, because
        the agent key goes with the request."""
        url = urllib.parse.urljoin(self.base_url + "/", url)
        if _origin(url) != _origin(self.base_url):
            raise TabletFailed("file_url is not on the Hub")
        req = urllib.request.Request(url, method="GET", headers={
            "Authorization": f"Bearer {self._key}", "User-Agent": USER_AGENT, "Accept": "*/*"})
        try:
            with urllib.request.build_opener(_KeepKeyOnHub).open(req, timeout=self.timeout) as resp:
                data = resp.read(limit + 1)
        except urllib.error.HTTPError as exc:
            raise TabletFailed(f"download failed: HTTP {exc.code}") from None
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            reason = getattr(exc, "reason", exc)
            raise TabletFailed(f"download failed: {type(reason).__name__}") from None
        if len(data) > limit:
            raise TabletFailed("download failed: file too large")
        if not data:
            raise TabletFailed("download failed: empty file")
        return data

    def upload(self, url: str, data: bytes, content_type: str,
               timeout: float = UPLOAD_TIMEOUT) -> tuple[int, dict | None]:
        """POST a file to the Hub (a page image or the PDF of a tablet_pull).
        Only to the Hub's own origin, because the agent key goes with it. A
        401 or 403 raises AuthRejected; anything else is the caller's."""
        url = urllib.parse.urljoin(self.base_url + "/", url)
        if _origin(url) != _origin(self.base_url):
            raise TabletFailed("upload url is not on the Hub")
        req = urllib.request.Request(url, data=data, method="POST", headers={
            "Authorization": f"Bearer {self._key}", "User-Agent": USER_AGENT,
            "Content-Type": content_type, "Accept": "application/json"})
        try:
            with urllib.request.build_opener(_KeepKeyOnHub).open(req, timeout=timeout) as resp:
                status, raw = resp.status, resp.read()
        except urllib.error.HTTPError as exc:
            status, raw = exc.code, exc.read() or b""
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            reason = getattr(exc, "reason", exc)
            raise TabletFailed(f"upload failed: {type(reason).__name__}") from None
        if status in (401, 403):
            raise AuthRejected(f"POST upload: HTTP {status}")
        try:
            parsed = json.loads(raw) if raw else None
        except ValueError:
            parsed = None
        return status, parsed if isinstance(parsed, dict) else None

    def next_job(self) -> dict | None:
        status, packet = self._request("GET", NEXT_PATH)
        if status == 204:
            return None
        if status != 200 or packet is None:
            raise HubUnreachable(f"GET {NEXT_PATH}: unexpected HTTP {status}")
        return packet

    def post_result(self, job_id: str, body: dict) -> tuple[int, dict | None]:
        path = RESULT_PATH.format(id=urllib.parse.quote(job_id, safe=""))
        return self._request("POST", path, body, timeout=_int_env(ENV_RESULT_TIMEOUT, RESULT_TIMEOUT))

    def check_docs(self) -> tuple[list[dict], list[str]] | None:
        """The documents to look up on the tablet and the folders to look in
        for PDFs to import, or None when the Hub has no tablet check (an older
        Hub answers 404). A Hub from before the import names no folders."""
        status, body = self._request("GET", CHECK_PATH)
        if status != 200 or body is None or not isinstance(body.get("docs"), list):
            return None
        docs = [d for d in body["docs"][:MAX_CHECK_DOCS]
                if isinstance(d, dict) and isinstance(d.get("send_id"), str) and d["send_id"]
                and isinstance(d.get("doc_path"), str) and d["doc_path"].startswith("/")]
        folders = body.get("scan_folders")
        folders = [f.rstrip("/") for f in folders[:MAX_SCAN_FOLDERS] if _scan_folder_ok(f)] \
            if isinstance(folders, list) else []
        return docs, folders

    def post_check(self, docs: list[dict], found: list[dict] | None = None) -> tuple[int, dict | None]:
        body = {"docs": docs}
        if found is not None:
            body["found"] = found
        return self._request("POST", CHECK_PATH, body)

    def post_json(self, url: str, body: dict) -> tuple[int, dict | None]:
        """POST JSON to an upload URL of a tablet job: only on the Hub's own origin."""
        return self.upload(url, json.dumps(body).encode("utf-8"), "application/json")


def _scan_folder_ok(folder) -> bool:
    """An audience folder the Hub may name: /FounderOS/<venture>/<audience>, no
    deeper and no shallower, no "..". The runner refuses any other, whatever the
    Hub says, so the import can never reach the rest of the tablet."""
    if not isinstance(folder, str):
        return False
    parts = folder.rstrip("/").split("/")
    return (len(parts) == 4 and parts[0] == "" and "/" + parts[1] == SCAN_ROOT
            and all(p.strip() and p not in (".", "..") for p in parts[2:]))


def claude_argv(claude_bin: str, system: str, model: str | None) -> list[str]:
    """The exact claude invocation. --tools "" leaves the model no built-in
    tool, --strict-mcp-config with no --mcp-config loads no MCP server,
    --setting-sources "" skips user and project settings (their hooks,
    permissions and extra tools), --disable-slash-commands drops skills, and
    --no-session-persistence keeps the student's session list clean. Not
    --bare: it never reads the OAuth login, so it would need an API key."""
    argv = [claude_bin, "-p", "--output-format", "json",
            "--tools", "", "--strict-mcp-config", "--setting-sources", "",
            "--disable-slash-commands", "--no-session-persistence",
            "--append-system-prompt", system]
    if model:
        argv += ["--model", model]
    return argv


def _short(text: str) -> str:
    text = " ".join((text or "").split())
    return text[:MAX_ERROR_CHARS]


def _strip_noise(stderr: str) -> str:
    return "\n".join(line for line in (stderr or "").splitlines()
                     if not any(line.strip().startswith(n) for n in STDERR_NOISE))


def _json_object(stdout: str) -> dict | None:
    try:
        out = json.loads(stdout or "")
    except ValueError:
        return None
    return out if isinstance(out, dict) else None


def _json_detail(out: dict) -> str:
    """The error claude put in its JSON result. subtype reads "success" even
    when is_error is set, so it is named only when it says something else."""
    parts = []
    status = out.get("api_error_status")
    if status is not None:
        parts.append(f"API error {status}")
    sub = out.get("subtype")
    if sub and sub != "success":
        parts.append(str(sub))
    head = " ".join(parts)
    text = _short(str(out.get("result") or ""))
    return f"{head}: {text}" if head and text else head or text


def _is_transient(status, text: str) -> bool:
    low = text.lower()
    if status in (401, 403) or any(w in low for w in PERMANENT_WORDS):
        return False
    if isinstance(status, int) and (status in TRANSIENT_STATUS or status >= 500):
        return True
    return any(w in low for w in TRANSIENT_WORDS)


def _json_failure(out: dict, prefix: str) -> StepFailed:
    detail = _json_detail(out)
    return StepFailed(prefix + (f": {detail}" if detail else ""),
                      transient=_is_transient(out.get("api_error_status"), detail))


def _int(value) -> int:
    return value if isinstance(value, int) and not isinstance(value, bool) and value > 0 else 0


def claude_usage(out: dict) -> dict | None:
    """What one claude -p call used, from its JSON: token totals over every
    model it ran (modelUsage, else the usage block), the models, and
    total_cost_usd. The Hub prices the tokens itself; cost_usd is what Claude
    Code says the call would cost at API prices. None when the JSON has none
    of these."""
    per_model = out.get("modelUsage")
    totals = {"input_tokens": 0, "output_tokens": 0, "cache_read_tokens": 0, "cache_creation_tokens": 0}
    models: list[str] = []
    if isinstance(per_model, dict) and per_model:
        for name, u in per_model.items():
            if not isinstance(u, dict):
                continue
            models.append(str(name))
            totals["input_tokens"] += _int(u.get("inputTokens"))
            totals["output_tokens"] += _int(u.get("outputTokens"))
            totals["cache_read_tokens"] += _int(u.get("cacheReadInputTokens"))
            totals["cache_creation_tokens"] += _int(u.get("cacheCreationInputTokens"))
    elif isinstance(out.get("usage"), dict):
        u = out["usage"]
        totals["input_tokens"] = _int(u.get("input_tokens"))
        totals["output_tokens"] = _int(u.get("output_tokens"))
        totals["cache_read_tokens"] = _int(u.get("cache_read_input_tokens"))
        totals["cache_creation_tokens"] = _int(u.get("cache_creation_input_tokens"))
    cost = out.get("total_cost_usd")
    cost = float(cost) if isinstance(cost, (int, float)) and not isinstance(cost, bool) and cost >= 0 else None
    if not models and cost is None and not any(totals.values()):
        return None
    return {**totals, "cost_usd": cost, "models": sorted(models)}


def add_usage(a: dict | None, b: dict | None) -> dict | None:
    """Two calls' usage as one: a retried step reports both attempts."""
    if a is None or b is None:
        return a or b
    costs = [c for c in (a.get("cost_usd"), b.get("cost_usd")) if c is not None]
    merged = {k: a.get(k, 0) + b.get(k, 0)
              for k in ("input_tokens", "output_tokens", "cache_read_tokens", "cache_creation_tokens")}
    return {**merged, "cost_usd": round(sum(costs), 6) if costs else None,
            "models": sorted(set(a.get("models", [])) | set(b.get("models", [])))}


def run_claude(system: str, prompt: str, model: str | None, timeout: float, claude_bin: str) -> dict:
    """One claude -p call. Returns {"text", "usage"}; usage is None when the
    JSON carried none. A failure raises StepFailed with whatever usage the
    failed call reported on it."""
    env = {k: v for k, v in os.environ.items() if k not in CHILD_ENV_DROP}
    # An empty directory, so no CLAUDE.md from the install root rides along
    # into the student's job.
    with tempfile.TemporaryDirectory(prefix="vcl-runner-") as cwd:
        try:
            proc = subprocess.run(claude_argv(claude_bin, system, model), input=prompt, capture_output=True,
                                  text=True, timeout=timeout, cwd=cwd, env=env)
        except FileNotFoundError:
            raise ClaudeMissing(f"claude CLI not found ({claude_bin}); install Claude Code and log in") from None
        except subprocess.TimeoutExpired:
            # Not retried: it already spent the whole step timeout.
            raise StepFailed(f"claude timed out after {int(timeout)}s") from None
    out = _json_object(proc.stdout)
    if proc.returncode != 0:
        prefix = f"claude exited {proc.returncode}"
        if out is not None and (out.get("is_error") or out.get("result")):
            raise _with_usage(_json_failure(out, prefix), out)
        detail = _short(_strip_noise(proc.stderr)) or _short(proc.stdout)
        transient = not detail or _is_transient(None, detail)
        raise StepFailed(prefix + (f": {detail}" if detail else ""), transient=transient)
    if out is None:
        raise StepFailed("claude printed something other than JSON", transient=True)
    if out.get("is_error") or out.get("subtype", "success") != "success":
        sub = out.get("subtype")
        label = sub if sub and sub != "success" else "is_error"
        raise _with_usage(_json_failure(out, f"claude reported an error ({label})"), out)
    result = out.get("result")
    if not isinstance(result, str):
        raise _with_usage(StepFailed("claude returned no result text"), out)
    return {"text": result, "usage": claude_usage(out)}


def _with_usage(exc: StepFailed, out: dict) -> StepFailed:
    exc.usage = claude_usage(out)
    return exc


def _backoff() -> float:
    try:
        return max(0, int(os.environ.get(ENV_RETRY_BACKOFF, "") or RETRY_BACKOFF))
    except ValueError:
        return RETRY_BACKOFF


def _deadline(packet: dict) -> float | None:
    raw = packet.get("lease_expires_at")
    if not isinstance(raw, str) or not raw:
        return None
    try:
        when = dt.datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        return None
    if when.tzinfo is None:
        when = when.replace(tzinfo=dt.timezone.utc)
    return when.timestamp()


def _packet_problem(packet: dict) -> str | None:
    if not isinstance(packet.get("id"), str) or not packet["id"]:
        return "no id"
    if not isinstance(packet.get("phase"), str):
        return "no phase"
    if not isinstance(packet.get("system"), str):
        return "no system prompt"
    steps = packet.get("steps")
    if not isinstance(steps, list) or not steps:
        return "no steps"
    for step in steps:
        if not (isinstance(step, dict) and isinstance(step.get("key"), str) and isinstance(step.get("prompt"), str)):
            return "a step without key and prompt"
    if packet.get("model") is not None and not isinstance(packet.get("model"), str):
        return "model is not a string"
    return None


def run_job(packet: dict, *, step_timeout: float, claude_bin: str,
            clock: Callable[[], float], sleep: Callable[[float], None] = time.sleep) -> tuple[dict, bool]:
    """Run every step. Returns (result body, stop_tick). stop_tick is set when
    the lease deadline cut the job short or claude is missing.

    A transient failure is retried once after the backoff, inside the same
    budget: the step's two attempts and the pause together stay within
    step_timeout and clear of the lease margin."""
    phase = packet["phase"]
    deadline = _deadline(packet)
    outputs = []
    for step in packet["steps"]:
        timeout = step_timeout
        if deadline is not None:
            left = deadline - clock() - LEASE_MARGIN
            if left <= 0:
                return {"phase": phase, "error": f"lease deadline reached before step {step['key']}"}, True
            timeout = min(timeout, left)
        step_end = clock() + timeout
        spent = None
        try:
            try:
                done = run_claude(packet["system"], step["prompt"], packet.get("model"), timeout, claude_bin)
            except ClaudeMissing:
                raise
            except StepFailed as exc:
                backoff = _backoff()
                left = step_end - clock() - backoff
                if not exc.transient or left < MIN_RETRY_TIMEOUT:
                    raise
                spent = exc.usage
                log(f"job {packet['id']}: step {step['key']} failed, retrying once in {backoff}s")
                sleep(backoff)
                done = run_claude(packet["system"], step["prompt"], packet.get("model"), left, claude_bin)
        except ClaudeMissing as exc:
            return {"phase": phase, "error": str(exc)}, True
        except StepFailed as exc:
            return {"phase": phase, "error": f"step {step['key']}: {exc}"}, False
        output = {"key": step["key"], "text": done["text"]}
        usage = add_usage(spent, done["usage"])
        if usage is not None:
            output["usage"] = usage
        outputs.append(output)
    return {"phase": phase, "outputs": outputs}, False


def _tablet_problem(packet: dict) -> str | None:
    if not isinstance(packet.get("id"), str) or not packet["id"]:
        return "no id"
    tablet = packet.get("tablet")
    if not isinstance(tablet, dict):
        return "no tablet"
    if tablet.get("target") != TABLET_TARGET:
        return f"unsupported tablet target {str(tablet.get('target'))[:32]!r}"
    for field in ("file_url", "filename", "folder"):
        if not isinstance(tablet.get(field), str) or (field != "folder" and not tablet[field]):
            return f"no tablet.{field}"
    name = posixpath.basename(tablet["filename"].replace("\\", "/")).strip()
    if name in ("", ".", "..") or not name.lower().endswith(TABLET_EXTENSIONS):
        return "tablet.filename must be a .pdf or .epub name"
    if ".." in tablet["folder"].split("/"):
        return "tablet.folder must not contain .."
    rename_to = tablet.get("rename_to")
    if rename_to is not None and (not isinstance(rename_to, str) or not rename_to.startswith("/")
                                  or ".." in rename_to.split("/") or not rename_to.strip("/")):
        return "tablet.rename_to must be an absolute folder path without .."
    if rename_to is not None and rename_to.rstrip("/").startswith(tablet["folder"].rstrip("/") + "/"):
        return "tablet.rename_to must not be inside tablet.folder"
    return None


def _folder_chain(folder: str) -> list[str]:
    """Every folder from the top down, so a missing parent is made first:
    /A/B -> [/A, /A/B]. The root is never made."""
    parts = [p for p in folder.split("/") if p]
    return ["/" + "/".join(parts[:i + 1]) for i in range(len(parts))]


def _rmapi_detail(text: str) -> str:
    lines = [RMAPI_LOG_PREFIX.sub("", line).strip() for line in (text or "").splitlines()]
    return _short(" ".join(line for line in lines if line))


# rmapi reads the source of mv as a glob pattern (stat and the destination are literal).
# What rmapi stat says when nothing is at the path.
DOC_MISSING = re.compile(r"doesn't exist|does not exist", re.I)
_GLOB = re.compile(r"([\\*?\[\]])")


def _literal(path: str) -> str:
    return _GLOB.sub(r"\\\1", path)


def run_rmapi(rmapi_bin: str, args: list[str], timeout: float, *, cwd: str | None = None,
              failure: str = "upload failed") -> str:
    """One rmapi call; returns its stdout. -ni makes an unpaired rmapi exit
    instead of waiting forever for a one-time code; stdin is closed as a
    second guard. `get` writes into cwd."""
    env = {k: v for k, v in os.environ.items() if k not in CHILD_ENV_DROP}
    try:
        proc = subprocess.run([rmapi_bin, "-ni", *args], stdin=subprocess.DEVNULL, capture_output=True,
                              text=True, timeout=timeout, env=env, cwd=cwd)
    except (FileNotFoundError, PermissionError):
        raise TabletFailed("rmapi not found") from None
    except subprocess.TimeoutExpired:
        raise TabletFailed(f"{failure}: rmapi {args[0]} timed out after {int(timeout)}s") from None
    if proc.returncode == 0:
        return proc.stdout
    text = f"{proc.stderr}\n{proc.stdout}"
    if any(marker in text.lower() for marker in RMAPI_UNPAIRED):
        raise TabletFailed("rmapi not paired")
    detail = _rmapi_detail(proc.stderr) or _rmapi_detail(proc.stdout) or f"rmapi exited {proc.returncode}"
    raise TabletFailed(f"{failure}: {args[0]}: {detail}")


def _exists(rmapi_bin: str, path: str, timeout: float) -> bool:
    try:
        run_rmapi(rmapi_bin, ["stat", path], timeout)
    except TabletFailed as exc:
        if DOC_MISSING.search(str(exc)):
            return False
        raise
    return True


def _send_folder(rmapi_bin: str, tablet: dict, timeout: float) -> str:
    """The folder to upload into. With rename_to (the Hub renamed the
    audience), the old folder is renamed first, so one audience keeps one
    folder: when rename_to is taken already the file goes in the old folder,
    and when the old one is gone it goes in rename_to. The Hub reads which
    from doc_path."""
    folder = tablet["folder"]
    rename_to = tablet.get("rename_to")
    if not rename_to or rename_to.rstrip("/") == folder.rstrip("/"):
        return folder
    if _exists(rmapi_bin, rename_to, timeout):
        return rename_to if not _exists(rmapi_bin, folder, timeout) else folder
    if not _exists(rmapi_bin, folder, timeout):
        return rename_to
    for parent in _folder_chain(posixpath.dirname(rename_to.rstrip("/"))):
        run_rmapi(rmapi_bin, ["mkdir", parent], timeout)
    run_rmapi(rmapi_bin, ["mv", _literal(folder), rename_to], timeout)
    log(f"tablet folder renamed: {folder} -> {rename_to}")
    return rename_to


def run_tablet(client: HubClient, packet: dict, *, rmapi_bin: str,
               clock: Callable[[], float]) -> tuple[dict, bool]:
    """Download the file the Hub built and put it on the reMarkable. Returns
    (result body, stop_tick); stop_tick is set only when the lease is too
    close to start."""
    tablet = packet["tablet"]
    timeout = RMAPI_TIMEOUT
    deadline = _deadline(packet)
    if deadline is not None:
        left = deadline - clock() - LEASE_MARGIN
        if left <= 0:
            return {"error": "lease deadline reached before upload"}, True
        timeout = min(timeout, left)
    name = posixpath.basename(tablet["filename"].replace("\\", "/")).strip()
    try:
        data = client.download(tablet["file_url"])
        with tempfile.TemporaryDirectory(prefix="vcl-runner-tablet-") as tmp:
            path = os.path.join(tmp, name)
            with open(path, "wb") as fh:
                fh.write(data)
            folder = _send_folder(rmapi_bin, tablet, timeout)
            folders = _folder_chain(folder)
            # mkdir on a folder that exists prints "entry already exists" and exits 0.
            for each in folders:
                run_rmapi(rmapi_bin, ["mkdir", each], timeout)
            target = folders[-1] if folders else "/"
            run_rmapi(rmapi_bin, ["put", path, target], timeout)
    except TabletFailed as exc:
        return {"error": str(exc)}, False
    except OSError as exc:
        return {"error": f"upload failed: could not write the file ({type(exc).__name__})"}, False
    # rmapi names the document after the file, without its extension.
    return {"ok": True, "doc_path": posixpath.join(target, os.path.splitext(name)[0])}, False


def _pull_problem(packet: dict) -> str | None:
    if not isinstance(packet.get("id"), str) or not packet["id"]:
        return "no id"
    tablet = packet.get("tablet")
    if not isinstance(tablet, dict):
        return "no tablet"
    if tablet.get("target") != TABLET_TARGET:
        return f"unsupported tablet target {str(tablet.get('target'))[:32]!r}"
    for name in ("doc_path", "pages_url", "document_url"):
        if not isinstance(tablet.get(name), str) or not tablet[name]:
            return f"no tablet.{name}"
    if not tablet["doc_path"].startswith("/") or ".." in tablet["doc_path"].split("/"):
        return "tablet.doc_path must be an absolute path without .."
    if tablet.get("since") is not None and not isinstance(tablet.get("since"), str):
        return "tablet.since is not a string"
    known = tablet.get("known_pages")
    if known is not None and not (isinstance(known, dict) and all(isinstance(v, str) for v in known.values())):
        return "tablet.known_pages is not a map of page to hash"
    if packet.get("kind") == IMPORT_KIND:
        for name in ("digest_url", "chapters_url"):
            if not isinstance(tablet.get(name), str) or not tablet[name]:
                return f"no tablet.{name}"
        chapters = tablet.get("known_chapters")
        if chapters is not None and not (isinstance(chapters, list)
                                         and all(isinstance(c, int) and not isinstance(c, bool) for c in chapters)):
            return "tablet.known_chapters is not a list of chapter numbers"
    return None


def doc_version(stat_stdout: str) -> str | None:
    """ModifiedClient from `rmapi stat`: when the tablet last changed the
    document. Any mark the student makes moves it."""
    try:
        meta = json.loads(stat_stdout)
    except ValueError:
        return None
    value = meta.get("ModifiedClient") if isinstance(meta, dict) else None
    return value if isinstance(value, str) and value else None


def _with_query(url: str, **params) -> str:
    sep = "&" if "?" in url else "?"
    return url + sep + urllib.parse.urlencode(params)


def run_pull(client: HubClient, packet: dict, *, rmapi_bin: str,
             clock: Callable[[], float]) -> tuple[dict, bool]:
    """Read the student's marks off the document the Hub sent. Returns
    (result body, stop_tick).

    `rmapi stat` first: when the document has not changed since `since`
    (the version the Hub last pulled) the result says so and nothing is
    downloaded. Otherwise `rmapi get`, then each page with handwriting is
    rendered and posted to pages_url, the PDF first to document_url, except
    pages whose image the Hub already has (known_pages). The highlights go
    in the result. A page the Hub refuses is reported, not retried.

    A tablet_import sends no whole file: when the document has marks, its
    chapter map goes to digest_url and the pages of each chapter with marks
    to chapters_url (send_chapters) before any page, so each chapter is a
    Threads item on the Hub before its marks arrive."""
    tablet = packet["tablet"]
    importing = packet.get("kind") == IMPORT_KIND
    doc_path = tablet["doc_path"]
    known = tablet.get("known_pages") or {}
    timeout = RMAPI_TIMEOUT
    deadline = _deadline(packet)

    def time_left() -> float | None:
        return None if deadline is None else deadline - clock() - LEASE_MARGIN

    left = time_left()
    if left is not None:
        if left <= 0:
            return {"error": "lease deadline reached before the pull"}, True
        timeout = min(timeout, left)
    try:
        version = doc_version(run_rmapi(rmapi_bin, ["stat", doc_path], timeout, failure="pull failed"))
        if version and tablet.get("since") and version == tablet["since"]:
            return {"ok": True, "unchanged": True, "doc_version": version}, False
        with tempfile.TemporaryDirectory(prefix="vcl-runner-pull-") as tmp:
            run_rmapi(rmapi_bin, ["get", doc_path], timeout, cwd=tmp, failure="pull failed")
            doc = annotations.read_document(annotations.find_download(tmp))
        if importing and doc.pages:
            problem = send_chapters(client, tablet, doc)
            if problem:
                return {"error": problem}, False
    except TabletFailed as exc:
        return {"error": str(exc)}, False
    except annotations.AnnotationsUnavailable as exc:
        return {"error": f"{'import' if importing else 'pull'} failed: {exc}"}, False

    highlights = [{"page": p.page, "inserted": p.inserted, **h}
                  for p in doc.pages for h in p.highlights][:MAX_PULL_HIGHLIGHTS]
    inked = [p for p in doc.pages if p.strokes][:MAX_PULL_PAGES]
    pages = []
    document_sent = False
    for p in inked:
        png = annotations.render_page(p.strokes)
        digest = annotations.page_hash(png)
        entry = {"page": p.page, "inserted": p.inserted, "hash": digest}
        pages.append(entry)
        if known.get(p.key) == digest:
            entry["status"] = "known"
            continue
        left = time_left()
        if left is not None and left <= 0:
            return {"error": "lease deadline reached while sending pages"}, True
        if len(png) > MAX_UPLOAD_BYTES:
            entry["status"] = "too large"
            continue
        try:
            if not document_sent:
                document_sent = True
                if not importing and doc.pdf and len(doc.pdf) <= MAX_UPLOAD_BYTES:
                    status, _ = client.upload(tablet["document_url"], doc.pdf, "application/pdf")
                    if status in (404, 409):
                        return {"error": f"the Hub refused the document (HTTP {status})"}, False
            status, reply = client.upload(_with_query(tablet["pages_url"], page=p.page, inserted=p.inserted),
                                          png, "image/png")
        except TabletFailed as exc:
            entry["status"] = str(exc)
            continue
        if status in (404, 409):
            return {"error": f"the Hub refused page {p.key} (HTTP {status})"}, False
        entry["status"] = str((reply or {}).get("status") or "sent")[:40] if status == 200 else f"HTTP {status}"
    body = {"ok": True, "doc_version": version, "highlights": highlights, "pages": pages}
    return body, False


def send_chapters(client: HubClient, tablet: dict, doc: annotations.DocumentMarks) -> str | None:
    """An import with marks: post the chapter map, then each chapter with a
    mark that the Hub has no Threads item for yet (known_chapters), cut out
    of the file. A cut over the upload limit goes as an empty body with
    too_large=1, so its item still comes with no text. Returns the error to
    post when the Hub refused either, so no mark lands before its chapter."""
    if not doc.pdf:
        return "import failed: only PDFs can be imported"
    name = posixpath.basename(tablet["doc_path"])
    pages, chapters, digest = annotations.read_chapters(doc.pdf, name)
    status, _ = client.post_json(tablet["digest_url"], {"pages": pages, "digest": digest,
                                                       "chapters": chapters})
    if status != 200:
        return f"the Hub refused the chapter map (HTTP {status})"
    known = set(tablet.get("known_chapters") or [])
    marked = {p.page for p in doc.pages}
    for i, c in enumerate(chapters):
        if i in known or not any(c["start"] <= page <= c["end"] for page in marked):
            continue
        cut = annotations.cut_pages(doc.pdf, c["start"], c["end"])
        too_large = len(cut) > MAX_UPLOAD_BYTES
        url = _with_query(tablet["chapters_url"], index=i, **({"too_large": 1} if too_large else {}))
        status, _ = client.upload(url, b"" if too_large else cut, "application/pdf")
        if status != 200:
            return f"the Hub refused chapter {i + 1} (HTTP {status})"
    return None


def deliver(client: HubClient, job_id: str, body: dict,
            sleep: Callable[[float], None] = time.sleep) -> tuple[int, dict | None]:
    """Post a finished job's result, and post it again once if the Hub did not
    answer. The Hub may have saved the first post anyway; it answers a repeat
    of a phase it already took with 200 and replay set, and a 409 when it moved
    on, so the second post never lands the work twice. HubUnreachable when
    both posts went unanswered."""
    try:
        return client.post_result(job_id, body)
    except HubUnreachable as exc:
        log(f"job {job_id}: no answer to the result ({exc}), posting it again")
    sleep(_backoff())
    return client.post_result(job_id, body)


def tree_cache_path() -> str:
    """rmapi's tree cache: os.UserCacheDir()/rmapi/tree.cache, as rmapi itself resolves it."""
    override = os.environ.get(ENV_TREE_CACHE, "").strip()
    if override:
        return override
    if sys.platform == "darwin":
        base = os.path.expanduser("~/Library/Caches")
    else:
        base = os.environ.get("XDG_CACHE_HOME", "").strip() or os.path.expanduser("~/.cache")
    return os.path.join(base, "rmapi", "tree.cache")


def _read_tagged(content) -> bool:
    """Is "read" (any case) among a document's tags? rmapi keeps them in the
    cached .content as [{"name": ..., "timestamp": ...}]. No content or no tags
    is simply untagged."""
    tags = content.get("tags") if isinstance(content, dict) else None
    if not isinstance(tags, list):
        return False
    for tag in tags:
        name = tag.get("name") if isinstance(tag, dict) else tag
        if isinstance(name, str) and name.strip().casefold() == READ_TAG:
            return True
    return False


def tablet_times(cache_path: str, wanted: set[str]) -> dict[str, int] | None:
    """When the tablet last changed each document in `wanted`: tablet_docs
    without the tags."""
    docs = tablet_docs(cache_path, wanted)
    return None if docs is None else {path: ms for path, (ms, _) in docs.items()}


def _tree_docs(cache_path: str):
    """Every live document in rmapi's tree cache as (id, path, epoch ms, its
    cached .content), or None when the cache is missing or not the shape
    rmapi 0.0.3x writes. A document in the trash or marked deleted is left out.
    Callers keep only what the Hub asked about."""
    try:
        with open(cache_path, "r", encoding="utf-8") as fh:
            tree = json.load(fh)
    except (OSError, ValueError):
        return None
    entries = tree.get("Docs") if isinstance(tree, dict) else None
    if not isinstance(entries, list):
        return None
    meta = {}
    content = {}
    for e in entries:
        if isinstance(e, dict) and isinstance(e.get("DocumentID"), str) and isinstance(e.get("Metadata"), dict):
            meta[e["DocumentID"]] = e["Metadata"]
            content[e["DocumentID"]] = e.get("Content")
    if entries and not meta:
        return None

    def path_of(doc_id: str) -> str | None:
        names = []
        cur = doc_id
        for _ in range(MAX_TREE_DEPTH):
            m = meta.get(cur)
            if m is None or m.get("deleted") is True or not isinstance(m.get("visibleName"), str):
                return None
            names.append(m["visibleName"])
            parent = m.get("parent")
            if parent == "trash":
                return None
            if not parent:
                return "/" + "/".join(reversed(names))
            cur = parent
        return None

    out = []
    for doc_id, m in meta.items():
        if m.get("type") != "DocumentType":
            continue
        path = path_of(doc_id)
        if path is None:
            continue
        try:
            ms = int(m.get("lastModified"))
        except (TypeError, ValueError):
            continue
        if ms > 0:
            out.append((doc_id, path, ms, content[doc_id]))
    return out


def tablet_docs(cache_path: str, wanted: set[str]) -> dict[str, tuple[int, bool]] | None:
    """When the tablet last changed each document in `wanted` (path, as rmapi
    names it: /Folder/Name), in epoch ms, and whether it is tagged "read", from
    rmapi's tree cache. A document in the trash or marked deleted is left out,
    as is one not found. None when the cache is missing or not the shape rmapi
    0.0.3x writes. Only paths in `wanted` are returned: nothing else on the
    tablet, its tags included, leaves this function."""
    tree = _tree_docs(cache_path)
    if tree is None:
        return None
    docs: dict[str, tuple[int, bool]] = {}
    for _, path, ms, content in tree:
        if path not in wanted:
            continue
        seen_ms, seen_read = docs.get(path, (0, False))
        docs[path] = (max(seen_ms, ms), seen_read or _read_tagged(content))
    return docs


def scan_docs(cache_path: str, folders: set[str], skip: set[str]) -> list[dict] | None:
    """The PDFs directly in one of `folders` (audience folders the Hub named
    for the import) whose path is not in `skip` (the Hub's own sends), as
    {doc_id, doc_path, modified, read?}, at most MAX_CHECK_DOCS. Notebooks,
    EPUBs, subfolders and everything outside those folders stay here."""
    tree = _tree_docs(cache_path)
    if tree is None:
        return None
    out = []
    for doc_id, path, ms, content in sorted(tree, key=lambda d: d[1]):
        if posixpath.dirname(path) not in folders or path in skip:
            continue
        if not isinstance(content, dict) or content.get("fileType") != "pdf":
            continue
        entry = {"doc_id": doc_id, "doc_path": path, "modified": _iso_ms(ms)}
        if _read_tagged(content):
            entry["read"] = True
        out.append(entry)
    return out[:MAX_CHECK_DOCS]


def _iso_ms(ms: int) -> str:
    return dt.datetime.fromtimestamp(ms / 1000, tz=dt.timezone.utc).isoformat(timespec="milliseconds") \
        .replace("+00:00", "Z")


def check_tablet(client: HubClient, *, rmapi_bin: str) -> dict:
    """One tablet check: at most one rmapi call. Returns what goes in the tick
    summary. Never raises for rmapi, the cache or the Hub being briefly down,
    so the jobs that follow still run; a rejected key still raises."""
    try:
        listed = client.check_docs()
    except HubUnreachable as exc:
        log(f"tablet check skipped: {exc}")
        return {}
    docs, folders = listed or ([], [])
    if not docs and not folders:
        return {}
    # The file's mtime is wall-clock time, so this is too.
    started = time.time()
    try:
        run_rmapi(rmapi_bin, ["ls", "/"], RMAPI_TIMEOUT, failure="check failed")
    except TabletFailed as exc:
        log(f"tablet check skipped: {exc}")
        return {"tablet_check": "rmapi failed"}
    cache = tree_cache_path()
    try:
        fresh = os.path.getmtime(cache) >= started - CACHE_FRESH_SLACK
    except OSError:
        fresh = False
    found = tablet_docs(cache, {d["doc_path"] for d in docs}) if fresh else None
    new = scan_docs(cache, set(folders), {d["doc_path"] for d in docs}) if fresh and folders else []
    if found is None or new is None:
        log("tablet check skipped: rmapi's tree cache is missing, stale or unreadable")
        return {"tablet_check": "cache unreadable"}
    report = []
    for d in docs:
        if d["doc_path"] not in found:
            continue
        ms, read = found[d["doc_path"]]
        entry = {"send_id": d["send_id"], "modified": _iso_ms(ms)}
        if read:
            entry["read"] = True
        report.append(entry)
    log(f"tablet check: {len(report)} of {len(docs)} document(s) found on the tablet")
    if folders:
        log(f"tablet check: {len(new)} PDF(s) in {len(folders)} import folder(s)")
    if not report and not new:
        return {"tablet_check": "none found", "auto_pulls": 0}
    try:
        status, reply = client.post_check(report, new if folders else None)
    except HubUnreachable as exc:
        log(f"tablet check not posted: {exc}")
        return {"tablet_check": "not posted"}
    if status != 200:
        log(f"tablet check: unexpected HTTP {status}")
        return {"tablet_check": f"HTTP {status}"}
    counts = {}
    for name in ("queued", "assimilated"):
        n = (reply or {}).get(name)
        counts[name] = n if isinstance(n, int) and not isinstance(n, bool) else 0
    if counts["queued"]:
        log(f"tablet check: {counts['queued']} automatic pull(s) queued")
    if counts["assimilated"]:
        log(f"tablet check: {counts['assimilated']} thread(s) marked assimilated from the read tag")
    return {"tablet_check": "done", "auto_pulls": counts["queued"], "assimilated": counts["assimilated"]}


def tick(client: HubClient | None = None, *, max_jobs: int = MAX_JOBS,
         clock: Callable[[], float] = time.time,
         sleep: Callable[[float], None] = time.sleep) -> dict:
    """One heartbeat. Always returns the gate summary, never raises.

    count is the number of things someone has to act on: a rejected key, a
    missing claude CLI, or work that ran here and whose result the Hub never
    took (undelivered), which leaves the job showing as in progress until its
    lease runs out. Everything else (nothing queued, a lost lease, a failed
    step the Hub already shows on the thread, the Hub being briefly
    unreachable before any work ran) is count 0."""
    summary = {"count": 0, "jobs": 0, "posted": 0, "dropped": 0, "failed_steps": 0, "undelivered": 0,
               "reason": ""}
    if client is None:
        key = os.environ.get(ENV_KEY, "").strip()
        if not key:
            summary["reason"] = "agent key not configured; run: vcl-runner setup"
            return summary
        base = os.environ.get(ENV_BASE_URL, "").strip() or DEFAULT_BASE_URL
        try:
            client = HubClient(base, key)
        except ValueError as exc:
            summary.update(count=1, error=True, reason=str(exc))
            return summary
    step_timeout = _int_env(ENV_STEP_TIMEOUT, DEFAULT_STEP_TIMEOUT)
    budget = _int_env(ENV_TICK_BUDGET, DEFAULT_TICK_BUDGET)
    claude_bin = os.environ.get(ENV_CLAUDE, "").strip() or "claude"
    rmapi_bin = os.environ.get(ENV_RMAPI, "").strip() or "rmapi"
    started = clock()
    try:
        summary.update(check_tablet(client, rmapi_bin=rmapi_bin))
        while summary["jobs"] < max_jobs:
            if clock() - started >= budget:
                summary["reason"] = f"tick budget of {budget}s spent; the rest waits for the next tick"
                break
            packet = client.next_job()
            if packet is None:
                break
            summary["jobs"] += 1
            if packet.get("kind") in (PULL_KIND, IMPORT_KIND):
                problem = _pull_problem(packet)
                if problem:
                    log(f"job {packet.get('id')!s:.64}: malformed tablet packet ({problem})")
                    if not (isinstance(packet.get("id"), str) and packet["id"]):
                        summary["reason"] = f"malformed task packet ({problem})"
                        break
                    body, stop = {"error": f"malformed task packet: {problem}"}, False
                else:
                    log(f"job {packet['id']}: {packet['kind']} from {TABLET_TARGET}, base {client.base_url}")
                    body, stop = run_pull(client, packet, rmapi_bin=rmapi_bin, clock=clock)
                    if "error" in body:
                        log(f"job {packet['id']}: {body['error']}")
            elif packet.get("kind") == TABLET_KIND:
                problem = _tablet_problem(packet)
                if problem:
                    log(f"job {packet.get('id')!s:.64}: malformed tablet packet ({problem})")
                    if not (isinstance(packet.get("id"), str) and packet["id"]):
                        summary["reason"] = f"malformed task packet ({problem})"
                        break
                    body, stop = {"error": f"malformed task packet: {problem}"}, False
                else:
                    log(f"job {packet['id']}: {TABLET_KIND} to {TABLET_TARGET}, base {client.base_url}")
                    body, stop = run_tablet(client, packet, rmapi_bin=rmapi_bin, clock=clock)
                    if "error" in body:
                        log(f"job {packet['id']}: {body['error']}")
            elif problem := _packet_problem(packet):
                log(f"job {packet.get('id')!s:.64}: malformed task packet ({problem})")
                if isinstance(packet.get("id"), str) and packet["id"] and isinstance(packet.get("phase"), str):
                    body, stop = {"phase": packet["phase"], "error": f"malformed task packet: {problem}"}, False
                else:
                    summary["reason"] = f"malformed task packet ({problem})"
                    break
            else:
                log(f"job {packet['id']}: {packet.get('kind')} phase {packet['phase']}, "
                    f"{len(packet['steps'])} step(s), base {client.base_url}")
                body, stop = run_job(packet, step_timeout=step_timeout, claude_bin=claude_bin, clock=clock)
            if "error" in body:
                summary["failed_steps"] += 1
                log(f"job {packet['id']}: posting error")
            try:
                status, reply = deliver(client, packet["id"], body, sleep)
            except HubUnreachable as exc:
                summary["undelivered"] += 1
                summary.update(count=1, error=True,
                               reason=f"the Hub did not take a finished job's result twice ({exc}); "
                                      "the job shows as in progress until its lease runs out, then runs again")
                break
            if status == 200:
                summary["posted"] += 1
                replay = " (already taken)" if (reply or {}).get("replay") else ""
                log(f"job {packet['id']}: HTTP 200 {(reply or {}).get('status', '')}{replay}")
            elif status in (404, 409):
                summary["dropped"] += 1
                log(f"job {packet['id']}: HTTP {status}, dropped (lease lost, phase moved, or not this founder's job)")
            else:
                log(f"job {packet['id']}: unexpected HTTP {status} on result")
            if stop:
                if "claude CLI not found" in body.get("error", ""):
                    summary.update(count=1, error=True, reason=body["error"])
                else:
                    summary["reason"] = "lease deadline near; stopped this tick"
                break
        else:
            summary["reason"] = summary["reason"] or f"claimed the {max_jobs}-job maximum for one tick"
    except AuthRejected as exc:
        summary.update(count=1, error=True, reason=f"the Hub rejected the agent key ({exc}); "
                                                  "create a new one in the Hub settings and run: vcl-runner setup")
    except HubUnreachable as exc:
        summary.update(error=True, reason=f"Hub unreachable, will retry next tick ({exc})")
    if not summary["reason"]:
        summary["reason"] = "nothing queued" if summary["jobs"] == 0 else "queue drained"
    return summary
