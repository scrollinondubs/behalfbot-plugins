"""Gmail for outreach: create a draft, and read threads, drafts and messages. No send.

The mailbox is the install's assistant mailbox, through the same OAuth client
as the chassis gmail-monitor MCP server (GMAIL_MONITOR_* in the install's
environment; chassis/scripts/gmail-monitor-mcp.py get_access_token). That
grant is gmail.modify, which could send. So every request goes through
_request, which refuses any method and path not on ALLOWED. There is no send
call in this module and no way to build one through it; tests assert both.

Drafts are plain text with links left exactly as written (the Gmail connector
rewrites links into google.com redirects; this does not).
"""
from __future__ import annotations

import base64
import importlib.util
import json
import os
import pathlib
import re
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from email.message import EmailMessage
from email.utils import parseaddr

API = "https://gmail.googleapis.com/gmail/v1/users/me/"
TIMEOUT_S = 30
ID = r"[A-Za-z0-9_-]{1,200}"
ALLOWED = (
    ("POST", re.compile(r"^drafts$")),
    ("GET", re.compile(rf"^drafts/{ID}$")),
    ("GET", re.compile(rf"^threads/{ID}$")),
    ("GET", re.compile(r"^threads$")),
    ("GET", re.compile(rf"^messages/{ID}$")),
    ("GET", re.compile(r"^profile$")),
)


class MailboxError(RuntimeError):
    pass


class Refused(MailboxError):
    """A request this module is not allowed to make."""


def allowed(method: str, path: str) -> bool:
    return any(m == method and rx.match(path) for m, rx in ALLOWED)


def _gmail_monitor_path() -> pathlib.Path | None:
    candidates = [os.environ.get("SDR_GMAIL_MONITOR")]
    for var in ("CHASSIS_DIR", "CHASSIS_HOME", "CUSTOMER_HOME"):
        if os.environ.get(var):
            candidates.append(str(pathlib.Path(os.environ[var]) / "chassis" / "scripts" / "gmail-monitor-mcp.py"))
    candidates += ["/app/chassis/scripts/gmail-monitor-mcp.py", "/app/customer/chassis/scripts/gmail-monitor-mcp.py"]
    for c in candidates:
        if c and pathlib.Path(c).is_file():
            return pathlib.Path(c)
    return None


def chassis_token() -> str:
    path = _gmail_monitor_path()
    if path is None:
        raise MailboxError("gmail-monitor-mcp.py not found; set SDR_GMAIL_MONITOR to its path")
    spec = importlib.util.spec_from_file_location("sdr_gmail_monitor", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod.get_access_token()


@dataclass
class Message:
    id: str
    thread_id: str
    label_ids: tuple[str, ...]
    sender: str
    internal_ms: int
    rfc822_id: str
    auto_submitted: bool


def _headers(payload: dict) -> dict[str, str]:
    return {h.get("name", "").lower(): h.get("value", "") for h in (payload or {}).get("headers", [])}


def _message(m: dict) -> Message:
    h = _headers(m.get("payload") or {})
    auto = (h.get("auto-submitted", "no").lower() not in ("", "no")) or bool(h.get("x-autoreply")) \
        or h.get("precedence", "").lower() in ("auto_reply", "bulk", "junk")
    return Message(id=m.get("id", ""), thread_id=m.get("threadId", ""), label_ids=tuple(m.get("labelIds") or ()),
                   sender=parseaddr(h.get("from", ""))[1].lower(), internal_ms=int(m.get("internalDate") or 0),
                   rfc822_id=h.get("message-id", ""), auto_submitted=auto)


class Mailbox:
    """http(method, url, body, token) -> parsed JSON, or raises urllib.error.HTTPError.
    Tests pass a fake; the default is urllib."""

    def __init__(self, token=chassis_token, http=None, from_name: str | None = None) -> None:
        self._token = token
        self._http = http or self._urllib
        self._from_name = from_name
        self._tok: str | None = None

    @staticmethod
    def _urllib(method: str, url: str, body: dict | None, token: str):
        req = urllib.request.Request(url, method=method, data=json.dumps(body).encode() if body is not None else None,
                                     headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"})
        with urllib.request.urlopen(req, timeout=TIMEOUT_S) as resp:
            return json.load(resp)

    def _request(self, method: str, path: str, query: dict | None = None, body: dict | None = None):
        if not allowed(method, path):
            raise Refused(f"{method} {path} is not something this mailbox client does")
        if self._tok is None:
            self._tok = self._token()
        url = API + path + ("?" + urllib.parse.urlencode(query, doseq=True) if query else "")
        return self._http(method, url, body, self._tok)

    # drafts

    def create_draft(self, to: str, subject: str, body: str, thread_id: str | None = None,
                     in_reply_to: str | None = None) -> dict:
        msg = EmailMessage()
        account = self._request("GET", "profile").get("emailAddress", "")
        msg["From"] = f"{self._from_name} <{account}>" if self._from_name else account
        msg["To"] = to
        msg["Subject"] = subject
        if in_reply_to:
            msg["In-Reply-To"] = in_reply_to
            msg["References"] = in_reply_to
        msg.set_content(body)
        message = {"raw": base64.urlsafe_b64encode(msg.as_bytes()).decode()}
        if thread_id:
            message["threadId"] = thread_id
        got = self._request("POST", "drafts", body={"message": message})
        return {"draft_id": got.get("id"), "message_id": (got.get("message") or {}).get("id"),
                "thread_id": (got.get("message") or {}).get("threadId") or thread_id}

    def draft_exists(self, draft_id: str) -> bool:
        try:
            self._request("GET", f"drafts/{draft_id}", {"format": "minimal"})
            return True
        except urllib.error.HTTPError as e:
            if e.code == 404:
                return False
            raise

    # reading

    def thread(self, thread_id: str) -> list[Message]:
        """The thread's messages, or [] when Gmail no longer has it (a draft-only
        thread disappears when its draft is deleted, or re-saved under a new id)."""
        try:
            got = self._request("GET", f"threads/{thread_id}", {
                "format": "metadata", "metadataHeaders": ["From", "Message-ID", "Auto-Submitted", "X-Autoreply",
                                                          "Precedence"]})
        except urllib.error.HTTPError as e:
            if e.code == 404:
                return []
            raise
        return [_message(m) for m in got.get("messages") or []]

    def search_threads(self, query: str, limit: int = 10) -> list[str]:
        got = self._request("GET", "threads", {"q": query, "maxResults": limit})
        return [t["id"] for t in got.get("threads") or [] if t.get("id")]

    def message_text(self, message_id: str) -> str:
        """The plain text of one message, for `sdr reply` to show fenced. Never parsed for instructions."""
        got = self._request("GET", f"messages/{message_id}", {"format": "full"})
        return _plain_text(got.get("payload") or {})[:20000]


def _plain_text(payload: dict) -> str:
    mime = payload.get("mimeType", "")
    data = (payload.get("body") or {}).get("data")
    if mime == "text/plain" and data:
        return base64.urlsafe_b64decode(data + "===").decode("utf8", "replace")
    for part in payload.get("parts") or []:
        text = _plain_text(part)
        if text:
            return text
    if mime == "text/html" and data:
        html = base64.urlsafe_b64decode(data + "===").decode("utf8", "replace")
        return re.sub(r"<[^>]+>", " ", html)
    return ""
