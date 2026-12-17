"""Additive schema for campaign coordination in the shared state database."""

import sqlite3


def ensure_campaign_schema(conn: sqlite3.Connection) -> None:
    conn.execute("""
        CREATE TABLE IF NOT EXISTS campaigns (
            campaign_id TEXT PRIMARY KEY,
            owner TEXT NOT NULL,
            profile TEXT NOT NULL,
            fence INTEGER NOT NULL CHECK (fence > 0),
            charter_version INTEGER NOT NULL CHECK (charter_version > 0),
            lease_seconds INTEGER NOT NULL CHECK (lease_seconds > 0),
            expires_at INTEGER NOT NULL,
            offer_sequence INTEGER
        )
    """)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS campaign_holders (
            campaign_id TEXT NOT NULL REFERENCES campaigns(campaign_id),
            bound_fence INTEGER NOT NULL CHECK (bound_fence > 0),
            proof_digest BLOB NOT NULL CHECK (typeof(proof_digest) = 'blob' AND length(proof_digest) = 32),
            PRIMARY KEY (campaign_id, bound_fence),
            UNIQUE (campaign_id, proof_digest)
        )
    """)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS campaign_charters (
            campaign_id TEXT NOT NULL REFERENCES campaigns(campaign_id),
            version INTEGER NOT NULL,
            charter_json TEXT NOT NULL,
            sha256 TEXT NOT NULL,
            PRIMARY KEY (campaign_id, version)
        )
    """)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS campaign_projects (
            campaign_id TEXT NOT NULL REFERENCES campaigns(campaign_id),
            project_id TEXT NOT NULL REFERENCES projects(project_id),
            canonical_path TEXT NOT NULL,
            directory_identity TEXT NOT NULL,
            PRIMARY KEY (campaign_id, project_id)
        )
    """)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS campaign_tasks (
            campaign_id TEXT NOT NULL,
            project_id TEXT NOT NULL,
            task_id TEXT NOT NULL REFERENCES tasks(task_id),
            PRIMARY KEY (campaign_id, task_id),
            FOREIGN KEY (campaign_id, project_id) REFERENCES campaign_projects(campaign_id, project_id)
        )
    """)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS campaign_journal (
            sequence INTEGER PRIMARY KEY,
            campaign_id TEXT NOT NULL,
            charter_version INTEGER NOT NULL,
            fence INTEGER NOT NULL,
            owner TEXT NOT NULL,
            kind TEXT NOT NULL,
            payload_json TEXT NOT NULL,
            created_at TEXT NOT NULL,
            FOREIGN KEY (campaign_id, charter_version) REFERENCES campaign_charters(campaign_id, version)
        )
    """)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS campaign_offer_bindings (
            sequence INTEGER PRIMARY KEY REFERENCES campaign_journal(sequence),
            proof_digest BLOB NOT NULL CHECK (typeof(proof_digest) = 'blob' AND length(proof_digest) = 32)
        )
    """)
    conn.execute("""
        CREATE TRIGGER IF NOT EXISTS campaign_charter_no_update BEFORE UPDATE ON campaign_charters
        BEGIN SELECT RAISE(ABORT, 'Campaign charter versions are immutable'); END
    """)
    conn.execute("""
        CREATE TRIGGER IF NOT EXISTS campaign_charter_no_delete BEFORE DELETE ON campaign_charters
        BEGIN SELECT RAISE(ABORT, 'Campaign charter versions are immutable'); END
    """)
    conn.execute("""
        CREATE TRIGGER IF NOT EXISTS campaign_charter_no_replace BEFORE INSERT ON campaign_charters
        WHEN EXISTS (SELECT 1 FROM campaign_charters WHERE campaign_id = NEW.campaign_id AND version = NEW.version)
        BEGIN SELECT RAISE(ABORT, 'Campaign charter versions are immutable'); END
    """)
    conn.execute("""
        CREATE INDEX IF NOT EXISTS idx_campaign_journal_sequence ON campaign_journal(campaign_id, sequence)
    """)


def has_campaign_schema(conn: sqlite3.Connection) -> bool:
    return has_campaign_holders(conn) and has_campaign_offer_bindings(conn)


def has_campaign_holders(conn: sqlite3.Connection) -> bool:
    return has_campaign_ledger(conn) and conn.execute(
        "SELECT 1 FROM sqlite_schema WHERE type = 'table' AND name = 'campaign_holders'"
    ).fetchone() is not None


def has_campaign_offer_bindings(conn: sqlite3.Connection) -> bool:
    return conn.execute(
        "SELECT 1 FROM sqlite_schema WHERE type = 'table' AND name = 'campaign_offer_bindings'"
    ).fetchone() is not None


def has_campaign_ledger(conn: sqlite3.Connection) -> bool:
    return conn.execute(
        "SELECT 1 FROM sqlite_schema WHERE type = 'index' AND name = 'idx_campaign_journal_sequence'"
    ).fetchone() is not None
