#!/usr/bin/env python3
"""PgStore against a real Postgres: the plugin migration on top of the chassis
CRM migrations, then one target end to end through the real SQL (seed,
research, brief, draft, sent, reply, opt-out) with the Gmail mailbox faked.

Skipped unless SDR_TEST_PG_DSN points at a throwaway server, SDR_TEST_CHASSIS_DIR
at a behalfbot checkout with chassis/db/migrations/004_crm_pipeline.sql, and
psycopg is installed. Each run makes its own database and removes it.

    SDR_TEST_PG_DSN=postgresql://postgres:pw@127.0.0.1:55439/postgres \
    SDR_TEST_CHASSIS_DIR=../behalfbot python3 sdr-outreach/tests/test_pg_store.py
"""
from __future__ import annotations

import os
import pathlib
import secrets
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from unittest import mock

PLUGIN = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PLUGIN))
sys.path.insert(0, str(PLUGIN / "tests"))

DSN = os.environ.get("SDR_TEST_PG_DSN", "").strip()
CHASSIS = pathlib.Path(os.environ.get("SDR_TEST_CHASSIS_DIR", "/nonexistent")) / "chassis" / "db" / "migrations"
try:
    import psycopg
    from psycopg.rows import dict_row
    HAVE_PG = True
except ImportError:
    HAVE_PG = False

READY = bool(DSN) and HAVE_PG and (CHASSIS / "004_crm_pipeline.sql").is_file()


@unittest.skipUnless(READY, "set SDR_TEST_PG_DSN and SDR_TEST_CHASSIS_DIR, with psycopg installed")
class PgEndToEnd(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.name = f"sdr_test_{secrets.token_hex(4)}"
        with psycopg.connect(DSN, autocommit=True) as admin:
            admin.execute(f"CREATE DATABASE {cls.name}")
        cls.dsn = f"{DSN.rsplit('/', 1)[0]}/{cls.name}"
        with psycopg.connect(cls.dsn) as conn:
            for f in sorted(CHASSIS.glob("00[1-4]_*.sql")):
                conn.execute(f.read_text())
            sdr = (PLUGIN / "db" / "migrations" / "001_sdr.sql").read_text()
            conn.execute(sdr)
            conn.execute(sdr)
            conn.commit()

    @classmethod
    def tearDownClass(cls) -> None:
        with psycopg.connect(DSN, autocommit=True) as admin:
            admin.execute(f"DROP DATABASE IF EXISTS {cls.name} WITH (FORCE)")

    def setUp(self) -> None:
        from sdr_outreach.store import PgStore
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = pathlib.Path(tmp.name)
        p = mock.patch.dict(os.environ, {"CUSTOMER_HOME": str(self.home)})
        p.start()
        self.addCleanup(p.stop)
        for var in ("CLAUDE_CODE_SESSION_ID", "SDR_SESSION_ID"):
            os.environ.pop(var, None)
        self.store = PgStore(lambda: psycopg.connect(self.dsn, row_factory=dict_row))

    def test_end_to_end_through_the_real_sql(self) -> None:
        from _fakes import FakeMailbox
        from test_sdr_outreach import BODY, FACTS, cfg
        from sdr_outreach import research, seed, triage
        from sdr_outreach.draft import make_draft
        from sdr_outreach.sweep import sweep

        table = ("| Organisation | Website | Contact | Email |\n|---|---|---|---|\n"
                 "| Example Org | https://www.example.org/ | Ana Silva | ana@example.org |\n"
                 "| Example Hub | example-hub.example | | |\n")
        counts = seed.apply_plan(self.store, seed.parse(table), "Bizdev PG", "bizdev-default", "jax", apply=True)
        self.assertEqual((counts["targets_new"], counts["no_contact"]), (2, 1))
        again = seed.apply_plan(self.store, seed.parse(table), "Bizdev PG", "bizdev-default", "jax", apply=True)
        self.assertEqual(again["targets_existing"], 2)
        targets = {t["org_name"]: t for t in self.store.targets()}
        mid = targets["Example Org"]["member_id"]
        self.assertEqual((targets["Example Org"]["stage"], targets["Example Org"]["contact_email"]),
                         ("researching", "ana@example.org"))
        self.assertIsNone(targets["Example Hub"]["contact_id"])

        mail = FakeMailbox()
        out = research.research(self.store, mail, mid, web=True, search_notes=lambda q: [],
                                fetch_home=lambda d: "Example Org runs monthly events.", home=self.home)
        self.assertEqual(sorted(self.store.brief(mid)["sources_checked"]), ["crm", "mailbox", "second_brain", "web"])
        self.assertEqual(out["crm"]["warm_paths"][0]["name"], "Ana Silva")
        research.save_brief(self.store, mid, FACTS)

        c = cfg()
        now = datetime.now(timezone.utc)
        c.window = None
        r = make_draft(self.store, mail, c, mid, "Build nights", BODY, now=now, home=self.home)
        self.assertIn("outside the drafting window", r.problems)
        c = cfg(caps={"window_days": "Mon-Sun", "window_hours": "00:00-23:59", "window_tz": "UTC"})
        r = make_draft(self.store, mail, c, mid, "Build nights", BODY, now=now, home=self.home)
        self.assertEqual(r.status, "drafted", r.problems)
        self.assertEqual(self.store.target(mid)["stage"], "drafted")
        self.assertEqual(self.store.first_touches_since(now - timedelta(hours=1)), 1)
        self.assertEqual(self.store.org_touches_since(targets["Example Org"]["org_id"], now - timedelta(days=7)), 1)
        self.assertEqual(self.store.drafts_made(targets["Example Org"]["list_id"]), 1)

        mail.send_draft(r.draft_id, now + timedelta(seconds=5))
        sweep(self.store, mail, c, now=now + timedelta(minutes=1), home=self.home)
        t = self.store.target(mid)
        self.assertEqual(t["stage"], "sent")
        self.assertEqual(t["next_step_on"], (now + timedelta(days=3)).date())

        tid = self.store.touches(mid)[0]["thread_id"]
        mail.receive(tid, "ana@example.org", now + timedelta(minutes=2), text="Please take me off your list.")
        out = sweep(self.store, mail, c, now=now + timedelta(minutes=3), home=self.home)
        self.assertEqual(out["replies"][0]["member_id"], mid)
        self.assertEqual(self.store.owed()[0]["member_id"], mid)
        inbound = self.store.inbound(mid)
        got = triage.apply(self.store, inbound[0]["id"], "opt_out", "asked to be removed", now.date())
        self.assertEqual((got["stage"], got["suppressed"]), ("lost", True))
        self.assertEqual(self.store.suppressed("ana@example.org")["reason"], "opt_out")
        self.assertEqual(self.store.suppression_counts(), {"addresses": 1, "domains": 0})

    def test_ledger_cap_holds_under_the_lock(self) -> None:
        since = datetime.now(timezone.utc).replace(day=1, hour=0, minute=0, second=0, microsecond=0)
        first = self.store.reserve("firecrawl", "find_email", None, 8, 10, since)
        self.assertIsNotNone(first)
        self.assertIsNone(self.store.reserve("firecrawl", "find_email", None, 8, 10, since))
        self.store.settle(first, 2, "ok")
        self.assertIsNotNone(self.store.reserve("firecrawl", "find_email", None, 8, 10, since))
        self.assertEqual(self.store.ledger_spent("firecrawl", since), 10)
        self.assertEqual(self.store.ledger_spent("exa", since), 0)


if __name__ == "__main__":
    unittest.main()
