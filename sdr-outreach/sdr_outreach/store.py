"""Postgres access for the plugin: the chassis crm_* tables (004_crm_pipeline.sql,
005_crm_deal_contacts.sql) and this plugin's sdr_* tables (db/migrations/001_sdr.sql).

PgStore is the only class here that talks SQL. Everything else takes a store
argument, so the tests drive the same logic through an in-memory store with
the same methods. psycopg (v3) is imported only when a connection opens.

DSN: CHASSIS_PG_DSN, then BEHALFBOT_PG_DSN, then JAX_PG_DSN, the order the
chassis reads them in.
"""
from __future__ import annotations

import json
import os
from datetime import date, datetime
from typing import Any, Callable

DSN_ENV_VARS = ("CHASSIS_PG_DSN", "BEHALFBOT_PG_DSN", "JAX_PG_DSN")
TARGET_COLS = (
    "m.id AS member_id, m.list_id, l.name AS list_name, m.stage, m.owner, m.next_step, m.next_step_on, "
    "m.org_id, o.name AS org_name, o.domain AS org_domain, o.website AS org_website, "
    "m.contact_id, c.name AS contact_name, c.email AS contact_email, p.sequence, p.style_ratified"
)
TARGET_FROM = (
    "FROM crm_memberships m JOIN sdr_pipelines p ON p.list_id = m.list_id "
    "JOIN crm_lists l ON l.id = m.list_id "
    "LEFT JOIN crm_orgs o ON o.id = m.org_id LEFT JOIN crm_contacts c ON c.id = m.contact_id"
)
TOUCH_FIELDS = ("to_address", "draft_id", "thread_id", "rfc822_id", "digest", "state", "hold_reason", "sent_at")


class StoreUnavailable(RuntimeError):
    pass


def dsn() -> str:
    for var in DSN_ENV_VARS:
        value = (os.environ.get(var) or "").strip()
        if value:
            return value
    raise StoreUnavailable(f"no Postgres DSN: set {' or '.join(DSN_ENV_VARS)}")


def default_connect():
    try:
        import psycopg
        from psycopg.rows import dict_row
    except ImportError:
        raise StoreUnavailable("psycopg is not installed for this python: pip install 'psycopg[binary]'") from None
    return psycopg.connect(dsn(), row_factory=dict_row)


class PgStore:
    def __init__(self, connect: Callable[[], Any] | None = None) -> None:
        self._connect = connect or default_connect

    def _run(self, fn: Callable[[Any], Any]) -> Any:
        conn = self._connect()
        try:
            with conn.cursor() as cur:
                result = fn(cur)
            conn.commit()
            return result
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    def _one(self, sql: str, params: tuple = ()) -> dict | None:
        def go(cur):
            cur.execute(sql, params)
            return cur.fetchone()
        return self._run(go)

    def _all(self, sql: str, params: tuple = ()) -> list[dict]:
        def go(cur):
            cur.execute(sql, params)
            return cur.fetchall()
        return self._run(go)

    def _exec(self, sql: str, params: tuple = ()) -> int:
        def go(cur):
            cur.execute(sql, params)
            return cur.rowcount
        return self._run(go)

    # pipelines

    def find_list(self, name: str) -> dict | None:
        return self._one("SELECT id, name, stages FROM crm_lists WHERE lower(name) = lower(%s) ORDER BY id LIMIT 1",
                         (name,))

    def create_pipeline(self, name: str, stages: list[str], sequence: str) -> int:
        def go(cur):
            cur.execute("INSERT INTO crm_lists (name, stages) VALUES (%s, %s) RETURNING id", (name, stages))
            lid = int(cur.fetchone()["id"])
            cur.execute("INSERT INTO sdr_pipelines (list_id, sequence) VALUES (%s, %s)", (lid, sequence))
            return lid
        return self._run(go)

    def register_pipeline(self, list_id: int, sequence: str) -> None:
        self._exec("INSERT INTO sdr_pipelines (list_id, sequence) VALUES (%s, %s) ON CONFLICT DO NOTHING",
                   (list_id, sequence))

    def pipeline(self, list_id: int) -> dict | None:
        return self._one("SELECT p.list_id, l.name, l.stages, p.sequence, p.style_ratified FROM sdr_pipelines p "
                         "JOIN crm_lists l ON l.id = p.list_id WHERE p.list_id = %s", (list_id,))

    def pipelines(self) -> list[dict]:
        return self._all("SELECT p.list_id, l.name, l.stages, p.sequence, p.style_ratified FROM sdr_pipelines p "
                         "JOIN crm_lists l ON l.id = p.list_id ORDER BY l.id")

    def ratify(self, list_id: int) -> bool:
        return self._exec("UPDATE sdr_pipelines SET style_ratified = TRUE WHERE list_id = %s", (list_id,)) > 0

    def drafts_made(self, list_id: int) -> int:
        row = self._one("SELECT count(*) AS n FROM sdr_touches t JOIN crm_memberships m ON m.id = t.membership_id "
                        "WHERE m.list_id = %s AND t.kind = 'email' AND t.state IN ('drafted', 'sent')", (list_id,))
        return int(row["n"])

    # orgs, contacts, targets

    def find_org(self, domain: str | None, name: str) -> int | None:
        if domain:
            row = self._one("SELECT id FROM crm_orgs WHERE domain = %s", (domain,))
        else:
            row = self._one("SELECT id FROM crm_orgs WHERE domain IS NULL AND lower(name) = lower(%s) "
                            "ORDER BY id LIMIT 1", (name,))
        return int(row["id"]) if row else None

    def add_org(self, name: str, domain: str | None, website: str | None = None) -> int:
        row = self._one("INSERT INTO crm_orgs (name, domain, website) VALUES (%s, %s, %s) RETURNING id",
                        (name, domain, website))
        return int(row["id"])

    def find_contact(self, email: str | None, name: str) -> int | None:
        if email:
            row = self._one("SELECT id FROM crm_contacts WHERE lower(email) = lower(%s) ORDER BY id LIMIT 1", (email,))
        else:
            row = self._one("SELECT id FROM crm_contacts WHERE lower(name) = lower(%s) AND email IS NULL "
                            "ORDER BY id LIMIT 1", (name,))
        return int(row["id"]) if row else None

    def add_contact(self, name: str, email: str | None, org_id: int | None) -> int:
        row = self._one("INSERT INTO crm_contacts (name, email, org_id) VALUES (%s, %s, %s) RETURNING id",
                        (name, email, org_id))
        return int(row["id"])

    def target_on_list(self, list_id: int, org_id: int | None, contact_id: int | None) -> int | None:
        row = self._one("SELECT id FROM crm_memberships WHERE list_id = %s AND "
                        "((%s::bigint IS NOT NULL AND org_id = %s) OR (%s::bigint IS NOT NULL AND contact_id = %s)) "
                        "LIMIT 1", (list_id, org_id, org_id, contact_id, contact_id))
        return int(row["id"]) if row else None

    def add_target(self, list_id: int, org_id: int | None, contact_id: int | None, stage: str,
                   owner: str | None, next_step: str | None, raw_source: str | None) -> int | None:
        row = self._one("INSERT INTO crm_memberships (list_id, org_id, contact_id, stage, owner, next_step, raw_source) "
                        "VALUES (%s, %s, %s, %s, %s, %s, %s) ON CONFLICT DO NOTHING RETURNING id",
                        (list_id, org_id, contact_id, stage, owner, next_step, raw_source))
        return int(row["id"]) if row else None

    def target(self, member_id: int) -> dict | None:
        return self._one(f"SELECT {TARGET_COLS} {TARGET_FROM} WHERE m.id = %s", (member_id,))

    def targets(self, stages: tuple[str, ...] | None = None, list_id: int | None = None) -> list[dict]:
        where, params = ["TRUE"], []
        if stages:
            where.append("m.stage = ANY(%s)")
            params.append(list(stages))
        if list_id:
            where.append("m.list_id = %s")
            params.append(list_id)
        return self._all(f"SELECT {TARGET_COLS} {TARGET_FROM} WHERE {' AND '.join(where)} "
                         "ORDER BY m.next_step_on NULLS LAST, m.id", tuple(params))

    def set_stage(self, member_id: int, stage: str, next_step: str | None, next_step_on: date | None) -> bool:
        return self._exec("UPDATE crm_memberships SET stage = %s, next_step = %s, next_step_on = %s, "
                          "updated_at = NOW() WHERE id = %s", (stage, next_step, next_step_on, member_id)) > 0

    # contacts on a deal (chassis crm_deal_contacts). crm_memberships.contact_id
    # mirrors the primary; a chassis trigger moves the flag when it changes.

    def deal_contacts(self, member_id: int) -> list[dict]:
        return self._all("SELECT d.contact_id, c.name, c.email, d.role, d.is_primary, d.notes FROM crm_deal_contacts d "
                         "JOIN crm_contacts c ON c.id = d.contact_id WHERE d.membership_id = %s "
                         "ORDER BY d.is_primary DESC, d.created_at, d.contact_id", (member_id,))

    def deal_contact_counts(self, list_id: int) -> dict[int, int]:
        rows = self._all("SELECT d.membership_id, count(*) AS n FROM crm_deal_contacts d "
                         "JOIN crm_memberships m ON m.id = d.membership_id WHERE m.list_id = %s "
                         "GROUP BY d.membership_id", (list_id,))
        return {int(r["membership_id"]): int(r["n"]) for r in rows}

    def contact(self, contact_id: int) -> dict | None:
        return self._one("SELECT id, name, email, org_id FROM crm_contacts WHERE id = %s", (contact_id,))

    def add_deal_contact(self, member_id: int, contact_id: int, role: str, notes: str | None) -> bool:
        """False when the contact is already on the deal. The first contact on a
        deal with no primary becomes its primary."""
        def go(cur):
            cur.execute("INSERT INTO crm_deal_contacts (membership_id, contact_id, role, notes) VALUES (%s, %s, %s, %s) "
                        "ON CONFLICT (membership_id, contact_id) DO NOTHING", (member_id, contact_id, role, notes))
            if cur.rowcount == 0:
                return False
            cur.execute("UPDATE crm_memberships m SET contact_id = %s, updated_at = NOW() WHERE m.id = %s "
                        "AND m.contact_id IS NULL AND NOT EXISTS (SELECT 1 FROM crm_memberships x "
                        "WHERE x.list_id = m.list_id AND x.contact_id = %s)", (contact_id, member_id, contact_id))
            return True
        return self._run(go)

    def set_deal_role(self, member_id: int, contact_id: int, role: str, notes: str | None = None) -> bool:
        if notes is None:
            return self._exec("UPDATE crm_deal_contacts SET role = %s WHERE membership_id = %s AND contact_id = %s",
                              (role, member_id, contact_id)) > 0
        return self._exec("UPDATE crm_deal_contacts SET role = %s, notes = %s WHERE membership_id = %s "
                          "AND contact_id = %s", (role, notes, member_id, contact_id)) > 0

    def set_primary(self, member_id: int, contact_id: int) -> bool:
        """False when the contact is not on the deal."""
        from .contacts import ContactError

        def go(cur):
            cur.execute("SELECT m.list_id FROM crm_memberships m JOIN crm_deal_contacts d ON d.membership_id = m.id "
                        "AND d.contact_id = %s WHERE m.id = %s", (contact_id, member_id))
            row = cur.fetchone()
            if row is None:
                return False
            cur.execute("SELECT 1 FROM crm_memberships WHERE list_id = %s AND contact_id = %s AND id <> %s",
                        (row["list_id"], contact_id, member_id))
            if cur.fetchone():
                raise ContactError("that contact is already the primary of another deal on this list")
            cur.execute("UPDATE crm_memberships SET contact_id = %s, updated_at = NOW() WHERE id = %s",
                        (contact_id, member_id))
            return True
        return self._run(go)

    def remove_deal_contact(self, member_id: int, contact_id: int) -> bool:
        """Takes the contact off the deal, never out of the CRM. Removing the
        primary hands it to the next contact; a deal with no organisation keeps one."""
        from .contacts import ContactError

        def go(cur):
            cur.execute("SELECT m.org_id, m.contact_id, m.list_id FROM crm_memberships m JOIN crm_deal_contacts d "
                        "ON d.membership_id = m.id AND d.contact_id = %s WHERE m.id = %s", (contact_id, member_id))
            row = cur.fetchone()
            if row is None:
                return False
            if row["contact_id"] == contact_id:
                cur.execute("SELECT d.contact_id FROM crm_deal_contacts d WHERE d.membership_id = %s "
                            "AND d.contact_id <> %s AND NOT EXISTS (SELECT 1 FROM crm_memberships x "
                            "WHERE x.list_id = %s AND x.contact_id = d.contact_id) "
                            "ORDER BY d.created_at, d.contact_id LIMIT 1", (member_id, contact_id, row["list_id"]))
                nxt = cur.fetchone()
                if nxt is None and row["org_id"] is None:
                    raise ContactError("this deal has no organisation, so it needs a contact; add another first")
                cur.execute("UPDATE crm_memberships SET contact_id = %s, updated_at = NOW() WHERE id = %s",
                            (nxt["contact_id"] if nxt else None, member_id))
            cur.execute("DELETE FROM crm_deal_contacts WHERE membership_id = %s AND contact_id = %s",
                        (member_id, contact_id))
            return True
        return self._run(go)

    def contacts_at_org(self, org_id: int) -> list[dict]:
        return self._all("SELECT id, name, email FROM crm_contacts WHERE org_id = %s ORDER BY updated_at DESC LIMIT 20",
                         (org_id,))

    def warm_paths(self, org_id: int | None, org_name: str) -> list[dict]:
        # Contacts linked to the org, or whose imported LinkedIn line reads
        # "role: <title> at <org name>" (chassis crm_import.notes_for).
        return self._all(
            "SELECT c.id AS contact_id, c.name, substring(c.notes FROM 'role: ([^\n]*)') AS role "
            "FROM crm_contacts c WHERE (%s::bigint IS NOT NULL AND c.org_id = %s) "
            "OR c.notes ILIKE %s ORDER BY c.updated_at DESC LIMIT 5",
            (org_id, org_id, f"%role: % at {org_name.replace('%', '').replace('_', ' ')}%"))

    # touches

    def touches(self, member_id: int) -> list[dict]:
        return self._all("SELECT * FROM sdr_touches WHERE membership_id = %s ORDER BY step, id", (member_id,))

    def add_touch(self, member_id: int, sequence: str, step: int, kind: str, state: str, **fields) -> int | None:
        cols = [k for k in TOUCH_FIELDS if k in fields and k != "state"]
        row = self._one(
            f"INSERT INTO sdr_touches (membership_id, sequence, step, kind, state{''.join(', ' + c for c in cols)}) "
            f"VALUES (%s, %s, %s, %s, %s{', %s' * len(cols)}) ON CONFLICT DO NOTHING RETURNING id",
            (member_id, sequence, step, kind, state, *(fields[c] for c in cols)))
        return int(row["id"]) if row else None

    def update_touch(self, touch_id: int, **fields) -> None:
        cols = [k for k in TOUCH_FIELDS if k in fields]
        if cols:
            self._exec(f"UPDATE sdr_touches SET {', '.join(f'{c} = %s' for c in cols)} WHERE id = %s",
                       (*(fields[c] for c in cols), touch_id))

    def first_touches_since(self, since: datetime) -> int:
        row = self._one("SELECT count(*) AS n FROM sdr_touches WHERE step = 0 AND kind = 'email' "
                        "AND state IN ('drafted', 'sent') AND created_at >= %s", (since,))
        return int(row["n"])

    def org_touches_since(self, org_id: int, since: datetime) -> int:
        row = self._one("SELECT count(*) AS n FROM sdr_touches t JOIN crm_memberships m ON m.id = t.membership_id "
                        "WHERE m.org_id = %s AND t.kind = 'email' AND t.state IN ('drafted', 'sent') "
                        "AND t.created_at >= %s", (org_id, since))
        return int(row["n"])

    # briefs

    def brief(self, member_id: int) -> dict | None:
        return self._one("SELECT facts, warm_path, sources_checked, updated_at FROM sdr_briefs WHERE membership_id = %s",
                         (member_id,))

    def save_facts(self, member_id: int, facts: list[dict], warm_path: list[dict] | None) -> None:
        self._exec("INSERT INTO sdr_briefs (membership_id, facts, warm_path) VALUES (%s, %s::jsonb, %s::jsonb) "
                   "ON CONFLICT (membership_id) DO UPDATE SET facts = EXCLUDED.facts, warm_path = EXCLUDED.warm_path, "
                   "updated_at = NOW()", (member_id, json.dumps(facts), json.dumps(warm_path)))

    def mark_checked(self, member_id: int, sources: list[str]) -> None:
        self._exec("INSERT INTO sdr_briefs (membership_id, sources_checked) VALUES (%s, %s) "
                   "ON CONFLICT (membership_id) DO UPDATE SET sources_checked = "
                   "(SELECT array_agg(DISTINCT s) FROM unnest(sdr_briefs.sources_checked || EXCLUDED.sources_checked) s), "
                   "updated_at = NOW()", (member_id, sources))

    # inbound

    def add_inbound(self, member_id: int, message_id: str, thread_id: str | None, from_address: str | None,
                    received_at: datetime) -> bool:
        return self._exec("INSERT INTO sdr_inbound (membership_id, message_id, thread_id, from_address, received_at) "
                          "VALUES (%s, %s, %s, %s, %s) ON CONFLICT (message_id) DO NOTHING",
                          (member_id, message_id, thread_id, from_address, received_at)) > 0

    def inbound(self, member_id: int) -> list[dict]:
        return self._all("SELECT * FROM sdr_inbound WHERE membership_id = %s ORDER BY received_at", (member_id,))

    def inbound_row(self, inbound_id: int) -> dict | None:
        return self._one("SELECT * FROM sdr_inbound WHERE id = %s", (inbound_id,))

    def triage_inbound(self, inbound_id: int, intent: str, summary: str | None) -> bool:
        return self._exec("UPDATE sdr_inbound SET intent = %s, summary = %s, triaged_at = NOW() WHERE id = %s",
                          (intent, summary, inbound_id)) > 0

    def owed(self) -> list[dict]:
        return self._all(
            f"SELECT {TARGET_COLS}, min(i.received_at) AS since, "
            "count(i.id) FILTER (WHERE i.triaged_at IS NULL) AS untriaged, "
            "(array_agg(i.summary ORDER BY i.received_at DESC) FILTER (WHERE i.summary IS NOT NULL))[1] AS summary "
            f"{TARGET_FROM} JOIN sdr_inbound i ON i.membership_id = m.id "
            "WHERE m.stage = 'replied' GROUP BY m.id, l.name, o.id, c.id, p.list_id ORDER BY since")

    # suppression (chassis crm_suppressions)

    def suppressed(self, address: str) -> dict | None:
        domain = address.rsplit("@", 1)[-1]
        return self._one("SELECT id, address, domain, reason FROM crm_suppressions WHERE address = %s OR domain = %s "
                         "ORDER BY id LIMIT 1", (address, domain))

    def suppress(self, reason: str, address: str | None = None, domain: str | None = None,
                 note: str | None = None) -> bool:
        return self._exec("INSERT INTO crm_suppressions (address, domain, reason, note) VALUES (%s, %s, %s, %s) "
                          "ON CONFLICT DO NOTHING", (address, domain, reason, note)) > 0

    def suppression_counts(self) -> dict:
        row = self._one("SELECT count(address) AS addresses, count(domain) AS domains FROM crm_suppressions")
        return {"addresses": int(row["addresses"]), "domains": int(row["domains"])}

    # enrichment ledger

    def ledger_spent(self, provider: str, since: datetime) -> int:
        row = self._one("SELECT coalesce(sum(coalesce(units_used, units_reserved)), 0) AS n FROM sdr_enrichment_ledger "
                        "WHERE provider = %s AND created_at >= %s", (provider, since))
        return int(row["n"])

    def reserve(self, provider: str, operation: str, member_id: int | None, units: int, cap: int,
                since: datetime) -> int | None:
        """Insert a reservation if it fits under the cap, in one transaction under a
        per-provider lock, so two calls at once cannot both squeeze under it."""
        def go(cur):
            cur.execute("SELECT pg_advisory_xact_lock(hashtext(%s))", (f"sdr_ledger:{provider}",))
            cur.execute("SELECT coalesce(sum(coalesce(units_used, units_reserved)), 0) AS n FROM sdr_enrichment_ledger "
                        "WHERE provider = %s AND created_at >= %s", (provider, since))
            if int(cur.fetchone()["n"]) + units > cap:
                return None
            cur.execute("INSERT INTO sdr_enrichment_ledger (provider, operation, membership_id, units_reserved) "
                        "VALUES (%s, %s, %s, %s) RETURNING id", (provider, operation, member_id, units))
            return int(cur.fetchone()["id"])
        return self._run(go)

    def settle(self, ledger_id: int, units_used: int, outcome: str) -> None:
        self._exec("UPDATE sdr_enrichment_ledger SET units_used = %s, outcome = %s WHERE id = %s",
                   (units_used, outcome[:200], ledger_id))
