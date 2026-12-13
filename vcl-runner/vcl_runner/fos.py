"""fos - read the owner's FounderOS findings from the Vibecode Lisboa Hub.

Read only. Uses the agent key the runner already has (FOUNDER_OS_AGENT_KEY);
the Hub takes the founder from the key, so this can only ever read the
owner's own ventures. Six reads, one per subcommand:

    ventures                     the owner's ventures (id, slug, name)
    pains    --venture V         notes, newest first; --q, --tag, --label, --since
    threads  --venture V         Safari threads, without their raw posts
    analysis --thread T          the latest finished analysis of one thread
    ideas    --venture V         ebomb ideas; --status idea|hidden|used|all
    export   --venture V         the whole venture as one fos-export/v1 .json.gz

The Hub limits each key: 60 reads a minute, 2,000 a day, 100,000 rows a day.
Past a limit it answers 429 with Retry-After, and this exits 3 with the wait
in the message. Lists give 200 rows a page at most; the next page's cursor is
printed (and is `next` in --json).

The key is read from the environment, else from the install's .env.baked or
.env (the files the heartbeat dispatcher sources). It is never printed, never
logged and never sent anywhere but the configured Hub.
"""
from __future__ import annotations

import datetime as dt
import gzip
import json
import os
import pathlib
import sys
import urllib.error
import urllib.parse
import urllib.request

from .runner import DEFAULT_BASE_URL, ENV_BASE_URL, ENV_KEY, KEY_PREFIX, LOOPBACK

READ_PREFIX = "/api/founder-os/agent/read"
USER_AGENT = "behalfbot-fos/1"
HTTP_TIMEOUT = 60
MAX_EXPORT_BYTES = 8 * 1024 * 1024

EXIT_OK, EXIT_ERROR, EXIT_USAGE, EXIT_LIMITED = 0, 1, 2, 3


class FosError(Exception):
    def __init__(self, message: str, code: int = EXIT_ERROR):
        super().__init__(message)
        self.code = code


def install_root(plugin_dir: pathlib.Path | None = None) -> pathlib.Path | None:
    """The install this plugin belongs to, resolved as triggers/run-fos.sh does."""
    for var in ("CUSTOMER_HOME", "CHASSIS_HOME"):
        home = os.environ.get(var, "").strip()
        if home:
            return pathlib.Path(home)
    plugin_dir = plugin_dir or pathlib.Path(__file__).resolve().parent.parent
    if plugin_dir.parent.name == "vendored-plugins":
        return plugin_dir.parent.parent
    for p in (pathlib.Path.home() / ".behalfbot", pathlib.Path("/app/customer")):
        if p.is_dir():
            return p
    return None


def _env_file_value(home: pathlib.Path, name: str) -> str | None:
    """The last assignment of `name` in .env.baked, else .env. Other lines are not kept."""
    for f in (home / ".env.baked", home / ".env"):
        try:
            lines = f.read_text(encoding="utf-8").splitlines()
        except OSError:
            continue
        value = None
        for line in lines:
            left, sep, right = line.partition("=")
            left = left.strip()
            if left.startswith("export "):
                left = left[len("export "):].strip()
            if sep and left == name:
                value = right.strip().strip('"').strip("'")
        if value:
            return value
    return None


def load_config() -> tuple[str, str]:
    """(base_url, key). Raises FosError when there is no key."""
    home = install_root()
    key = os.environ.get(ENV_KEY, "").strip() or (home and _env_file_value(home, ENV_KEY)) or ""
    base = (os.environ.get(ENV_BASE_URL, "").strip()
            or (home and _env_file_value(home, ENV_BASE_URL)) or DEFAULT_BASE_URL)
    if not key.startswith(KEY_PREFIX):
        raise FosError("No FounderOS agent key on this install. Run `vcl-runner setup` with the key "
                       "from Hub settings (runner: My BehalfBot).")
    return base, key


class FosClient:
    def __init__(self, base_url: str, key: str, timeout: float = HTTP_TIMEOUT):
        parts = urllib.parse.urlsplit(base_url)
        if parts.scheme != "https" and not (parts.scheme == "http" and parts.hostname in LOOPBACK):
            raise FosError("the Hub base URL must be https (plain http only to localhost)")
        self.base_url = base_url.rstrip("/")
        self._key = key
        self.timeout = timeout

    def _get(self, path: str, params: dict | None = None) -> tuple[bytes, dict]:
        query = urllib.parse.urlencode({k: v for k, v in (params or {}).items() if v not in (None, "")})
        url = self.base_url + READ_PREFIX + path + (f"?{query}" if query else "")
        req = urllib.request.Request(url, method="GET", headers={
            "Authorization": f"Bearer {self._key}", "User-Agent": USER_AGENT, "Accept": "*/*"})
        # No redirects are followed: urllib would re-send the key to wherever they point.
        opener = urllib.request.build_opener(_NoRedirect)
        try:
            with opener.open(req, timeout=self.timeout) as resp:
                return resp.read(MAX_EXPORT_BYTES + 1), dict(resp.headers.items())
        except urllib.error.HTTPError as exc:
            raw = exc.read() or b""
            raise _http_error(exc.code, raw, dict(exc.headers.items())) from None
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            reason = getattr(exc, "reason", exc)
            raise FosError(f"FounderOS did not answer ({type(reason).__name__}). Try again later.") from None

    def get_json(self, path: str, params: dict | None = None) -> dict:
        raw, _ = self._get(path, params)
        try:
            body = json.loads(raw)
        except ValueError:
            raise FosError("FounderOS gave an answer that is not JSON.") from None
        if not isinstance(body, dict):
            raise FosError("FounderOS gave an answer that is not an object.")
        return body

    def get_file(self, path: str) -> tuple[bytes, dict]:
        raw, headers = self._get(path)
        if len(raw) > MAX_EXPORT_BYTES:
            raise FosError("The export is larger than this command accepts.")
        return raw, {k.lower(): v for k, v in headers.items()}


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _num(n) -> str:
    try:
        return f"{int(n):,}"
    except (TypeError, ValueError):
        return "?"


def _http_error(status: int, raw: bytes, headers: dict) -> FosError:
    try:
        body = json.loads(raw) if raw else {}
    except ValueError:
        body = {}
    body = body if isinstance(body, dict) else {}
    message = str(body.get("message") or "").strip()
    if status == 429:
        wait = headers.get("Retry-After") or headers.get("retry-after") or body.get("retryAfter")
        line = message or "FounderOS read limit reached."
        if wait:
            line += f" Try again in {_num(wait)} s."
        usage = body.get("usage")
        if isinstance(usage, dict) and isinstance(usage.get("limits"), dict):
            lim = usage["limits"]
            line += (f"\n  today: {_num(usage.get('readsToday'))} of {_num(lim.get('perDay'))} reads, "
                     f"{_num(usage.get('rowsToday'))} of {_num(lim.get('rowsPerDay'))} rows")
        return FosError(line, EXIT_LIMITED)
    if status in (401, 403):
        return FosError(message or f"FounderOS refused the agent key (HTTP {status}).")
    if status == 402:
        return FosError(message or "Reading FounderOS from a BehalfBot needs Gold.")
    if status == 404:
        return FosError(message or "Not found.")
    if status >= 500:
        return FosError(f"FounderOS had a problem (HTTP {status}). Try again later.")
    return FosError(message or f"FounderOS answered HTTP {status}.")


def _q(segment: str) -> str:
    return urllib.parse.quote(segment, safe="")


def resolve_venture(client: FosClient, wanted: str | None) -> dict:
    """The venture named by id, slug or name (any case). With none named, the only one."""
    items = client.get_json("/ventures").get("items") or []
    if not wanted:
        if len(items) == 1:
            return items[0]
        names = ", ".join(v.get("slug", "?") for v in items) or "none"
        raise FosError(f"Pick a venture with --venture (yours: {names}).", EXIT_USAGE)
    w = wanted.strip().lower()
    for key in ("id", "slug", "name"):
        hits = [v for v in items if str(v.get(key, "")).lower() == w]
        if len(hits) == 1:
            return hits[0]
    names = ", ".join(v.get("slug", "?") for v in items) or "none"
    raise FosError(f"No venture called {wanted!r} (yours: {names}).", EXIT_USAGE)


def _short(text: str, n: int = 100) -> str:
    text = " ".join(str(text or "").split())
    return text if len(text) <= n else text[: n - 3] + "..."


def _next_hint(argv: list[str], cursor: str | None) -> str:
    if not cursor:
        return ""
    kept, skip = [], False
    for a in argv:
        if skip:
            skip = False
            continue
        if a == "--cursor":
            skip = True
            continue
        if a.startswith("--cursor="):
            continue
        kept.append(a)
    return "next: fos " + " ".join(kept + ["--cursor", cursor])


def run(args, argv: list[str], client: FosClient | None = None, out=None) -> int:
    out = out or sys.stdout
    if client is None:
        base, key = load_config()
        client = FosClient(base, key)
    cmd = args.command

    if cmd == "ventures":
        body = client.get_json("/ventures")
        if args.json:
            print(json.dumps(body), file=out)
            return EXIT_OK
        items = body.get("items") or []
        if not items:
            print("No ventures in FounderOS yet.", file=out)
        for v in items:
            print(f"{v.get('slug')}  {v.get('name')}  (stage {v.get('stage')}, id {v.get('id')})", file=out)
        return EXIT_OK

    if cmd == "analysis":
        body = client.get_json(f"/threads/{_q(args.thread)}/analysis")
        if args.json:
            print(json.dumps(body), file=out)
            return EXIT_OK
        item = body.get("item")
        if not item:
            print("That thread has no finished analysis yet.", file=out)
            return EXIT_OK
        print(f"analysis v{item.get('version')} of thread {item.get('threadId')}", file=out)
        if item.get("edited"):
            print("\nThe founder's own version:\n" + str(item["edited"]), file=out)
        if item.get("synthesis"):
            print("\nSynthesis (JSON):\n" + str(item["synthesis"]), file=out)
        return EXIT_OK

    venture = resolve_venture(client, args.venture)
    vpath = f"/ventures/{_q(venture['id'])}"

    if cmd == "export":
        raw, headers = client.get_file(vpath + "/export")
        try:
            doc = json.loads(gzip.decompress(raw))
        except (OSError, ValueError):
            raise FosError("The export file FounderOS sent could not be read.") from None
        if doc.get("format") != "fos-export/v1":
            raise FosError(f"Unknown export format {doc.get('format')!r}; update the vcl-runner plugin.")
        if args.out:
            path = pathlib.Path(args.out).expanduser()
        else:
            home = install_root() or pathlib.Path.cwd()
            day = (headers.get("x-fos-export-created-at") or dt.date.today().isoformat())[:10]
            path = home / "data" / "fos" / f"{venture.get('slug') or venture['id']}-{day}.json.gz"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(raw)
        if args.json:
            print(json.dumps({"path": str(path), "format": doc["format"], "venture": doc.get("venture"),
                              "counts": {k: len(doc.get(k) or []) for k in
                                         ("audiences", "pains", "threads", "analyses", "ideas")},
                              "cached": headers.get("x-fos-export-cached") == "true",
                              "expiresAt": headers.get("x-fos-export-expires-at")}), file=out)
            return EXIT_OK
        print(f"fos-export/v1 - {doc.get('venture', {}).get('name')} - "
              f"{_num(len(doc.get('pains') or []))} notes, {_num(len(doc.get('threads') or []))} threads, "
              f"{_num(len(doc.get('ideas') or []))} ideas", file=out)
        print(f"  saved {path} ({_num(len(raw) // 1024 or 1)} KB)", file=out)
        if headers.get("x-fos-export-expires-at"):
            print(f"  the same file until {headers['x-fos-export-expires-at']}, a fresh export after that",
                  file=out)
        return EXIT_OK

    page = {"limit": args.limit, "cursor": args.cursor}
    if cmd == "pains":
        body = client.get_json(vpath + "/pains", {**page, "q": args.q, "tag": args.tag,
                                                  "label": args.label, "since": args.since})
    elif cmd == "threads":
        body = client.get_json(vpath + "/threads", {**page, "since": args.since})
    elif cmd == "ideas":
        body = client.get_json(vpath + "/ideas", {**page, "status": args.status})
    else:
        raise FosError(f"unknown command {cmd}", EXIT_USAGE)

    if args.json:
        print(json.dumps(body), file=out)
        return EXIT_OK
    items = body.get("items") or []
    print(f"{len(items)} {cmd} in {venture.get('name')}", file=out)
    for i, it in enumerate(items, 1):
        if cmd == "pains":
            print(f'{i}. "{_short(it.get("quote") or it.get("statement"))}"', file=out)
            meta = [", ".join(it.get("labels") or []), it.get("emotion"), (it.get("createdAt") or "")[:10],
                    it.get("sourceUrl")]
            print("   " + " - ".join(str(m) for m in meta if m), file=out)
        elif cmd == "threads":
            print(f"{i}. {_short(it.get('title') or it.get('url'))}", file=out)
            print(f"   {it.get('url')} - id {it.get('id')} - added {(it.get('addedAt') or '')[:10]}", file=out)
        else:
            print(f"{i}. {_short(it.get('headline'))} [{it.get('status')}]", file=out)
            print(f"   {_short(it.get('question'))}", file=out)
    hint = _next_hint(argv, body.get("next"))
    if hint:
        print(hint, file=out)
    return EXIT_OK
