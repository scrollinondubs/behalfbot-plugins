-- 001_sdr.sql - the SDR outreach plugin's own tables.
--
-- Needs chassis 004_crm_pipeline.sql first (crm_lists.stages, crm_orgs,
-- crm_memberships.org_id, crm_suppressions). The chassis migrator does not run
-- plugin migrations; apply this once with psql:
--
--   psql "$CHASSIS_PG_DSN" -v ON_ERROR_STOP=1 -f db/migrations/001_sdr.sql
--
-- Safe to run twice.

-- A CRM list the plugin works. style_ratified stays false until the
-- principal approves the first proof-of-concept draft on this pipeline.
CREATE TABLE IF NOT EXISTS sdr_pipelines (
    list_id         BIGINT      PRIMARY KEY REFERENCES crm_lists (id) ON DELETE CASCADE,
    sequence        TEXT        NOT NULL DEFAULT 'bizdev-default',
    style_ratified  BOOLEAN     NOT NULL DEFAULT FALSE,
    created_at      TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

-- One brief per target. facts: [{kind, text, source, taint, email_status?}].
-- sources_checked is written by `sdr research` itself, so paid enrichment can
-- prove the free sources ran first.
CREATE TABLE IF NOT EXISTS sdr_briefs (
    membership_id   BIGINT      PRIMARY KEY REFERENCES crm_memberships (id) ON DELETE CASCADE,
    facts           JSONB       NOT NULL DEFAULT '[]'::jsonb,
    warm_path       JSONB,
    sources_checked TEXT[]      NOT NULL DEFAULT '{}',
    updated_at      TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE TABLE IF NOT EXISTS sdr_touches (
    id              BIGSERIAL   PRIMARY KEY,
    membership_id   BIGINT      NOT NULL REFERENCES crm_memberships (id) ON DELETE CASCADE,
    sequence        TEXT        NOT NULL,
    step            INTEGER     NOT NULL CHECK (step >= 0),
    kind            TEXT        NOT NULL CHECK (kind IN ('email', 'manual')),
    to_address      TEXT,
    draft_id        TEXT,
    thread_id       TEXT,
    rfc822_id       TEXT,
    digest          TEXT,
    state           TEXT        NOT NULL CHECK (state IN ('drafted', 'sent', 'skipped', 'held')),
    hold_reason     TEXT,
    sent_at         TIMESTAMPTZ,
    created_at      TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    UNIQUE (membership_id, sequence, step)
);

CREATE INDEX IF NOT EXISTS ix_sdr_touches_created ON sdr_touches (created_at);

-- Mail from the target after a touch went out. Only metadata is kept; the
-- text stays in Gmail and is shown fenced by `sdr reply`. intent is set by
-- `sdr triage` and is one of a fixed list.
CREATE TABLE IF NOT EXISTS sdr_inbound (
    id              BIGSERIAL   PRIMARY KEY,
    membership_id   BIGINT      NOT NULL REFERENCES crm_memberships (id) ON DELETE CASCADE,
    message_id      TEXT        NOT NULL UNIQUE,
    thread_id       TEXT,
    from_address    TEXT,
    received_at     TIMESTAMPTZ NOT NULL,
    intent          TEXT        CHECK (intent IS NULL OR intent IN
                        ('interested', 'question', 'referral', 'meeting', 'not_now', 'opt_out', 'auto_reply')),
    summary         TEXT,
    triaged_at      TIMESTAMPTZ
);

-- Paid enrichment, one row per call, reserved before the call is made.
-- units is in the provider's own unit (Firecrawl credits, Exa millidollars).
CREATE TABLE IF NOT EXISTS sdr_enrichment_ledger (
    id              BIGSERIAL   PRIMARY KEY,
    provider        TEXT        NOT NULL,
    operation       TEXT        NOT NULL,
    membership_id   BIGINT      REFERENCES crm_memberships (id) ON DELETE SET NULL,
    units_reserved  INTEGER     NOT NULL CHECK (units_reserved >= 0),
    units_used      INTEGER     CHECK (units_used IS NULL OR units_used >= 0),
    outcome         TEXT,
    created_at      TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS ix_sdr_ledger_month ON sdr_enrichment_ledger (provider, created_at);
