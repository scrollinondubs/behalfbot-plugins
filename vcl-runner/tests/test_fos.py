#!/usr/bin/env python3
"""test_fos.py - offline suite for the `fos` read command.

Stdlib only, no network beyond 127.0.0.1. The Hub's read routes are a real
HTTP server here, answering in the shapes of the Hub's
/api/founder-os/agent/read routes (fos-export/v1 for the export). `fos` runs
as a subprocess, the way an agent runs it, so its exit codes, stdout and
stderr are what is tested.

Run:
    python3 vcl-runner/tests/test_fos.py
"""
from __future__ import annotations

import gzip
import json
import os
import pathlib
import subprocess
import sys
import tempfile
import threading
import unittest
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

TESTS = pathlib.Path(__file__).resolve().parent
FOS = TESTS.parent / "bin" / "fos"
READ = "/api/founder-os/agent/read"

# Distinctive, so a leak anywhere is unambiguous.
KEY = "vcl_fos_TESTKEY0123456789abcdefLEAKCANARY"

VENTURES = [
    {"id": "proj_kite", "name": "Kite School", "slug": "kite-school", "stage": 2,
     "createdAt": "2026-11-01T09:00:00.000Z"},
    {"id": "proj_surf", "name": "Surf Camp", "slug": "surf-camp", "stage": 0,
     "createdAt": "2026-11-02T09:00:00.000Z"},
]
PAINS = [
    {"id": "n1", "quote": "I bought a bigger board and still lose ground", "tags": [], "labels": ["PAIN"],
     "emotion": "Frustration", "threadId": "t1", "createdAt": "2026-12-09T10:00:00.000Z"},
    {"id": "n2", "quote": "maybe I am just not built for this upwind thing", "tags": [],
     "labels": ["PAIN"], "createdAt": "2026-12-08T10:00:00.000Z"},
]
EXPORT = {
    "format": "fos-export/v1", "exportedAt": "2026-12-13T15:00:00.000Z", "venture": VENTURES[0],
    "audiences": [], "pains": PAINS, "threads": [{"id": "t1", "url": "https://x.test/t1",
                                                  "addedAt": "2026-12-01T00:00:00.000Z"}],
    "analyses": [], "ideas": [],
}


class ReadHub:
    """The read routes, scripted. `limited` answers every read 429."""

    def __init__(self, *, limited=False, redirect_to=None):
        self.requests: list[dict] = []
        self.limited = limited
        self.redirect_to = redirect_to
        hub = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def _send(self, status, body=None, headers=None, raw=None):
                if raw is None:
                    raw = b"" if body is None else json.dumps(body).encode("utf-8")
                self.send_response(status)
                for k, v in (headers or {"Content-Type": "application/json"}).items():
                    self.send_header(k, v)
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def do_GET(self):
                url = urllib.parse.urlsplit(self.path)
                hub.requests.append({"path": url.path, "query": dict(urllib.parse.parse_qsl(url.query)),
                                     "auth": self.headers.get("Authorization"),
                                     "ua": self.headers.get("User-Agent")})
                if hub.redirect_to:
                    return self._send(302, headers={"Location": hub.redirect_to + self.path})
                if self.headers.get("Authorization") != f"Bearer {KEY}":
                    return self._send(401, {"error": "unauthorized", "message": "That key is not recognised."})
                if hub.limited:
                    return self._send(429, {
                        "error": "rate_limited", "message": "FounderOS limit: 60 reads a minute.",
                        "limit": "per_minute", "retryAfter": 14,
                        "usage": {"readsToday": 1948, "rowsToday": 41200,
                                  "limits": {"perMinute": 60, "perDay": 2000, "rowsPerDay": 100000}},
                    }, headers={"Content-Type": "application/json", "Retry-After": "14"})
                p = url.path[len(READ):] if url.path.startswith(READ) else None
                if p == "/ventures":
                    return self._send(200, {"items": VENTURES, "next": None})
                if p == "/ventures/proj_kite/pains":
                    return self._send(200, {"items": PAINS, "next": "CURSOR2"})
                if p == "/ventures/proj_kite/threads":
                    return self._send(200, {"items": EXPORT["threads"], "next": None})
                if p == "/ventures/proj_kite/ideas":
                    return self._send(200, {"items": [], "next": None})
                if p == "/threads/t1/analysis":
                    return self._send(200, {"item": {"threadId": "t1", "version": 2, "synthesis": "{}"}})
                if p == "/ventures/proj_kite/export":
                    return self._send(200, raw=gzip.compress(json.dumps(EXPORT).encode()), headers={
                        "Content-Type": "application/gzip",
                        "X-Fos-Export-Created-At": "2026-12-13T15:00:00.000Z",
                        "X-Fos-Export-Expires-At": "2026-12-13T16:00:00.000Z",
                        "X-Fos-Export-Cached": "false"})
                return self._send(404, {"error": "not_found", "message": "That venture was not found."})

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def close(self):
        self.server.shutdown()
        self.server.server_close()


class FosTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.home = pathlib.Path(self.tmp.name)
        self.hub = ReadHub()
        self.addCleanup(self.hub.close)
        self.addCleanup(self.tmp.cleanup)

    def fos(self, *args, key=KEY, base=None, extra_env=None):
        env = {k: v for k, v in os.environ.items()
               if k not in ("FOUNDER_OS_AGENT_KEY", "FOUNDER_OS_AGENT_BASE_URL", "CHASSIS_HOME")}
        env["CUSTOMER_HOME"] = str(self.home)
        env["FOUNDER_OS_AGENT_BASE_URL"] = base or self.hub.url
        if key:
            env["FOUNDER_OS_AGENT_KEY"] = key
        env.update(extra_env or {})
        proc = subprocess.run([sys.executable, str(FOS), *args], env=env, capture_output=True,
                              text=True, timeout=30)
        self.assertNotIn(KEY, proc.stdout)
        self.assertNotIn(KEY, proc.stderr)
        return proc

    def test_ventures_sends_the_key_as_bearer_only(self):
        proc = self.fos("ventures")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("kite-school  Kite School", proc.stdout)
        (req,) = self.hub.requests
        self.assertEqual(req["path"], READ + "/ventures")
        self.assertEqual(req["auth"], f"Bearer {KEY}")
        self.assertEqual(req["ua"], "behalfbot-fos/1")

    def test_pains_resolves_the_venture_by_slug_and_passes_the_filters(self):
        proc = self.fos("pains", "--venture", "kite-school", "--q", "board", "--limit", "2")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual([r["path"] for r in self.hub.requests],
                         [READ + "/ventures", READ + "/ventures/proj_kite/pains"])
        self.assertEqual(self.hub.requests[1]["query"], {"q": "board", "limit": "2"})
        self.assertIn('1. "I bought a bigger board and still lose ground"', proc.stdout)
        self.assertIn("next: fos pains --venture kite-school --q board --limit 2 --cursor CURSOR2",
                      proc.stdout)

    def test_a_second_page_sends_the_cursor(self):
        proc = self.fos("pains", "--venture", "Kite School", "--cursor", "CURSOR2", "--json")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(self.hub.requests[1]["query"], {"cursor": "CURSOR2"})
        self.assertEqual(json.loads(proc.stdout)["items"], PAINS)

    def test_with_two_ventures_one_must_be_named(self):
        proc = self.fos("ideas")
        self.assertEqual(proc.returncode, 2)
        self.assertIn("Pick a venture with --venture (yours: kite-school, surf-camp)", proc.stderr)
        proc = self.fos("ideas", "--venture", "nope")
        self.assertEqual(proc.returncode, 2)
        self.assertIn("No venture called 'nope'", proc.stderr)

    def test_analysis_and_threads(self):
        proc = self.fos("analysis", "--thread", "t1", "--json")
        self.assertEqual(json.loads(proc.stdout)["item"]["version"], 2)
        proc = self.fos("threads", "--venture", "proj_kite")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("https://x.test/t1 - id t1", proc.stdout)

    def test_a_venture_that_is_not_the_owners_is_not_found(self):
        proc = self.fos("analysis", "--thread", "someone-elses")
        self.assertEqual(proc.returncode, 1)
        self.assertIn("not found", proc.stderr)

    def test_429_exits_3_with_the_wait_and_does_not_retry(self):
        self.hub.limited = True
        proc = self.fos("ventures")
        self.assertEqual(proc.returncode, 3)
        self.assertIn("FounderOS limit: 60 reads a minute. Try again in 14 s.", proc.stderr)
        self.assertIn("today: 1,948 of 2,000 reads, 41,200 of 100,000 rows", proc.stderr)
        self.assertEqual(len(self.hub.requests), 1)

    def test_export_writes_the_file_under_the_install(self):
        proc = self.fos("export", "--venture", "kite-school")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        path = self.home / "data" / "fos" / "kite-school-2026-12-13.json.gz"
        self.assertTrue(path.is_file(), proc.stdout)
        self.assertEqual(json.loads(gzip.decompress(path.read_bytes()))["format"], "fos-export/v1")
        self.assertIn("Kite School - 2 notes, 1 threads, 0 ideas", proc.stdout)
        self.assertIn("until 2026-12-13T16:00:00.000Z", proc.stdout)
        out = self.home / "elsewhere.json.gz"
        proc = self.fos("export", "--venture", "kite-school", "--out", str(out), "--json")
        self.assertEqual(json.loads(proc.stdout)["counts"]["pains"], 2)
        self.assertTrue(out.is_file())

    def test_the_key_comes_from_the_install_env_files(self):
        (self.home / ".env").write_text(f"OTHER=x\nFOUNDER_OS_AGENT_KEY=vcl_fos_stale0123456789abc\n")
        (self.home / ".env.baked").write_text(f"export FOUNDER_OS_AGENT_KEY=\"{KEY}\"\n")
        proc = self.fos("ventures", key=None)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(self.hub.requests[0]["auth"], f"Bearer {KEY}")

    def test_no_key_makes_no_request(self):
        proc = self.fos("ventures", key=None)
        self.assertEqual(proc.returncode, 1)
        self.assertIn("vcl-runner setup", proc.stderr)
        self.assertEqual(self.hub.requests, [])

    def test_a_redirect_is_not_followed_with_the_key(self):
        other = ReadHub()
        self.addCleanup(other.close)
        self.hub.redirect_to = other.url
        proc = self.fos("ventures")
        self.assertNotEqual(proc.returncode, 0)
        self.assertEqual(other.requests, [])

    def test_plain_http_off_localhost_is_refused(self):
        proc = self.fos("ventures", base="http://example.com")
        self.assertEqual(proc.returncode, 1)
        self.assertIn("must be https", proc.stderr)
        self.assertEqual(self.hub.requests, [])

    def test_limit_over_200_is_bad_usage(self):
        proc = self.fos("pains", "--venture", "kite-school", "--limit", "500")
        self.assertEqual(proc.returncode, 2)
        self.assertEqual(self.hub.requests, [])


if __name__ == "__main__":
    unittest.main()
