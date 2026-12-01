"""fake_hub.py - a scripted stand-in for the Hub's agent job routes.

A real HTTP server on 127.0.0.1, so the runner's sockets, status handling and
headers are exercised for real. `jobs` is the queue GET jobs/next serves, one
packet per call, then 204. `result_status` maps a job id to the status its
result POST gets (200 by default). `files` maps a path to the bytes a GET on it
serves, for tablet_send downloads; `redirects` maps a path to a 302 Location.
A POST under /api/founder-os/agent/tablet-pulls/ is a tablet_pull upload: its
raw bytes go to `uploads`, and `upload_status` maps a path prefix to the status
it gets (200 with {"status": "imported"} by default). `check_docs` is what GET
agent/tablet-check answers ({"docs": [...]}); None, the default, answers 404 as a
Hub from before the check does. `scan_folders`, when set, goes in that answer too,
as a Hub with the PDF import on names its audience folders. A POST to it gets `check_reply` and calls
`on_check` with the body, which can queue the pulls the check asked for. Every
request is recorded with its Authorization header and parsed body.
"""
from __future__ import annotations

import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

NEXT = "/api/founder-os/agent/jobs/next"
RESULT_PREFIX = "/api/founder-os/agent/jobs/"
UPLOAD_PREFIX = "/api/founder-os/agent/tablet-pulls/"
CHECK = "/api/founder-os/agent/tablet-check"


class FakeHub:
    def __init__(self, jobs=None, *, key="", result_status=None, next_status=None, files=None,
                 redirects=None, upload_status=None, result_delay=None, check_docs=None,
                 check_reply=None, on_check=None, scan_folders=None):
        self.jobs = list(jobs or [])
        self.files = dict(files or {})
        self.redirects = dict(redirects or {})
        self.key = key
        self.result_status = dict(result_status or {})
        self.next_status = next_status
        self.upload_status = dict(upload_status or {})
        # job id -> seconds to hold each result post before answering, one
        # entry per post (a slow Hub result route); posts past the list answer at once.
        self.result_delay = {k: list(v) for k, v in (result_delay or {}).items()}
        # Job ids whose result was saved, whether or not the runner heard back.
        self.taken: set[str] = set()
        self.check_docs = check_docs
        self.scan_folders = scan_folders
        self.check_reply = check_reply if check_reply is not None else {"seen": 0, "queued": 0}
        self.on_check = on_check
        self.uploads: list[dict] = []
        self.requests: list[dict] = []
        fake = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def _send(self, status, body=None):
                raw = b"" if body is None else json.dumps(body).encode("utf-8")
                self.send_response(status)
                if raw:
                    self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def _record(self, body=None):
                fake.requests.append({"method": self.command, "path": self.path, "body": body,
                                      "_auth": self.headers.get("Authorization"),
                                      "_ua": self.headers.get("User-Agent")})

            def _authorised(self):
                return not fake.key or self.headers.get("Authorization") == f"Bearer {fake.key}"

            def do_GET(self):
                self._record()
                if self.path in fake.files:
                    if not self._authorised():
                        return self._send(401, {"error": "bad key"})
                    raw = fake.files[self.path]
                    self.send_response(200)
                    self.send_header("Content-Type", "application/pdf")
                    self.send_header("Content-Length", str(len(raw)))
                    self.end_headers()
                    self.wfile.write(raw)
                    return
                if self.path in fake.redirects:
                    self.send_response(302)
                    self.send_header("Location", fake.redirects[self.path])
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                if self.path == CHECK and fake.check_docs is not None:
                    if not self._authorised():
                        return self._send(401, {"error": "bad key"})
                    body = {"docs": fake.check_docs}
                    if fake.scan_folders is not None:
                        body["scan_folders"] = fake.scan_folders
                    return self._send(200, body)
                if self.path != NEXT:
                    return self._send(404, {"error": "not found"})
                if not self._authorised():
                    return self._send(401, {"error": "bad key"})
                if fake.next_status:
                    return self._send(fake.next_status, {"error": "scripted"})
                if not fake.jobs:
                    return self._send(204)
                return self._send(200, fake.jobs.pop(0))

            def do_POST(self):
                length = int(self.headers.get("Content-Length") or 0)
                raw = self.rfile.read(length)
                if self.path.startswith(UPLOAD_PREFIX):
                    self._record()
                    fake.uploads.append({"path": self.path, "type": self.headers.get("Content-Type"),
                                         "data": raw, "_auth": self.headers.get("Authorization")})
                    if not self._authorised():
                        return self._send(401, {"error": "bad key"})
                    status = next((v for k, v in fake.upload_status.items() if self.path.startswith(k)), 200)
                    return self._send(status, {"status": "imported"} if status == 200 else {"error": "scripted"})
                body = json.loads(raw or b"null")
                self._record(body)
                if self.path == CHECK and fake.check_docs is not None:
                    if not self._authorised():
                        return self._send(401, {"error": "bad key"})
                    if fake.on_check:
                        fake.on_check(body)
                    return self._send(200, fake.check_reply)
                if not (self.path.startswith(RESULT_PREFIX) and self.path.endswith("/result")):
                    return self._send(404, {"error": "not found"})
                if not self._authorised():
                    return self._send(401, {"error": "bad key"})
                job_id = self.path[len(RESULT_PREFIX):-len("/result")]
                status = fake.result_status.get(job_id, 200)
                if status != 200:
                    return self._send(status, {"error": "scripted"})
                answer = {"status": "failed" if "error" in body else "done"}
                if job_id in fake.taken:
                    answer["replay"] = True
                fake.taken.add(job_id)
                delays = fake.result_delay.get(job_id)
                if delays:
                    time.sleep(delays.pop(0))
                try:
                    return self._send(200, answer)
                except (BrokenPipeError, ConnectionResetError):
                    return None

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"
        self._thread = threading.Thread(target=self.server.serve_forever, daemon=True)

    def check_posts(self) -> list[dict]:
        return [r for r in self.requests if r["method"] == "POST" and r["path"] == CHECK]

    def next_calls(self) -> int:
        return sum(1 for r in self.requests if r["method"] == "GET" and r["path"] == NEXT)

    def results(self) -> list[dict]:
        return [r for r in self.requests if r["method"] == "POST" and r["path"].endswith("/result")]

    def __enter__(self):
        self._thread.start()
        return self

    def __exit__(self, *exc):
        self.server.shutdown()
        self.server.server_close()
