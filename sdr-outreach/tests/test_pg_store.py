#!/usr/bin/env python3
"""PgStore against a real Postgres: the plugin migration on top of the chassis
CRM migrations, then one target end to end through the real SQL (seed,
research, brief, draft, sent, reply, opt-out) with the Gmail mailbox faked.

Skipped unless SDR_TEST_PG_DSN points at a throwaway server, SDR_TEST_CHASSIS_DIR
at a behalfbot checkout with chassis/db/migrations/005_crm_deal_contacts.sql, and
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

READY = bool(DSN) and HAVE_PG and (CHASSIS / "005_crm_deal_contacts.sql").is_file()


@unittest.skipUnless(READY, "set SDR_TEST_PG_DSN and SDR_TEST_CHASSIS_DIR, with psycopg installed")
class PgEndToEnd(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.name = f"sdr_test_{secrets.token_hex(4)}"
        with psycopg.connect(DSN, autocommit=True) as admin:
            admin.execute(f"CREATE DATABASE {cls.name}")
        cls.dsn = f"{DSN.rsplit('/', 1)[0]}/{cls.name}"
        with psycopg.connect(cls.dsn) as conn:
            for f in sorted(CHASSIS.glob("00[1-5]_*.sql")):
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

    def test_roles_on_a_deal_through_the_real_sql(self) -> None:
        from _fakes import FakeMailbox
        from test_sdr_outreach import BODY, FACTS, cfg
        from sdr_outreach import cli, research, seed
        from sdr_outreach.contacts import ContactError
        from sdr_outreach.draft import make_draft

        table = ("| Organisation | Website | Contact | Email |\n|---|---|---|---|\n"
                 "| Roles Org | https://roles.example/ | Ana Silva | ana@roles.example |\n")
        seed.apply_plan(self.store, seed.parse(table), "Bizdev roles", "bizdev-default", "jax", apply=True)
        t = next(t for t in self.store.targets() if t["org_name"] == "Roles Org")
        mid, ana = t["member_id"], t["contact_id"]
        self.assertEqual([(c["contact_id"], c["role"], c["is_primary"]) for c in self.store.deal_contacts(mid)],
                         [(ana, "other", True)], "the chassis trigger links the seeded contact as primary")
        rui = self.store.add_contact("Rui Costa", "rui@roles.example", t["org_id"])
        self.assertTrue(self.store.add_deal_contact(mid, rui, "gatekeeper", "front desk"))
        self.assertFalse(self.store.add_deal_contact(mid, rui, "legal", None))
        self.assertTrue(self.store.set_deal_role(mid, ana, "champion"))
        self.assertEqual(self.store.deal_contact_counts(t["list_id"]), {mid: 2})

        research.save_brief(self.store, mid, FACTS)
        c = cfg(caps={"window_days": "Mon-Sun", "window_hours": "00:00-23:59", "window_tz": "UTC"})
        mail = FakeMailbox()
        r = make_draft(self.store, mail, c, mid, "Build nights", BODY.replace("Hi Ana", "Hi Rui"),
                       home=self.home, to_role="gatekeeper")
        self.assertEqual((r.status, r.to), ("drafted", "rui@roles.example"), r.problems)

        self.assertTrue(self.store.set_primary(mid, rui))
        self.assertEqual(self.store.target(mid)["contact_email"], "rui@roles.example")
        self.assertEqual([c["contact_id"] for c in self.store.deal_contacts(mid) if c["is_primary"]], [rui])
        self.assertTrue(self.store.remove_deal_contact(mid, rui))
        self.assertEqual(self.store.target(mid)["contact_id"], ana)
        self.assertFalse(self.store.set_primary(mid, rui))
        with self.assertRaises(Exception):  # the role CHECK in the chassis table
            self.store.set_deal_role(mid, ana, "ceo")
        rc = cli.main(["contacts", str(mid), "add", "--name", "Marta Lopes", "--email", "marta@roles.example",
                       "--role", "technical"], ctx=cli.Ctx(self.store, mail, c))
        self.assertEqual(rc, 0)
        self.assertEqual({x["name"]: x["role"] for x in self.store.deal_contacts(mid)},
                         {"Ana Silva": "champion", "Marta Lopes": "technical"})

        solo = self.store.add_target(t["list_id"], None, self.store.add_contact("Solo", None, None), "researching",
                                     "jax", None, None)
        with self.assertRaises(ContactError):
            self.store.remove_deal_contact(solo, self.store.target(solo)["contact_id"])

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
