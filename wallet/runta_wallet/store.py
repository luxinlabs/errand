"""SQLite persistence for the trusted gateway.

All authority lives here, outside every agent runtime. Agent checkpoints never
contain this database, so restoring an agent cannot restore revoked authority.
"""

from __future__ import annotations

import sqlite3
import threading
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator

SCHEMA = """
CREATE TABLE IF NOT EXISTS agents (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    address TEXT NOT NULL UNIQUE,
    owner_id TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'active',          -- active | suspended
    policy_version INTEGER NOT NULL DEFAULT 0,
    runta_agent_id TEXT UNIQUE,                     -- Runta Cloud Agent this identity acts for (Errand)
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS credentials (
    id TEXT PRIMARY KEY,
    agent_id TEXT NOT NULL REFERENCES agents(id),
    token_sha256 TEXT NOT NULL UNIQUE,
    label TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'active',          -- active | revoked
    created_at TEXT NOT NULL,
    revoked_at TEXT
);
CREATE TABLE IF NOT EXISTS capabilities (
    id TEXT PRIMARY KEY,
    issuer TEXT NOT NULL,                           -- owner id or parent agent id
    subject TEXT NOT NULL REFERENCES agents(id),
    task_id TEXT NOT NULL,
    action TEXT NOT NULL,
    constraints TEXT NOT NULL,                      -- canonical JSON
    max_uses INTEGER,                               -- NULL = unlimited
    uses INTEGER NOT NULL DEFAULT 0,
    expires_at TEXT,                                -- NULL = no expiry
    delegatable INTEGER NOT NULL DEFAULT 0,
    parent_id TEXT REFERENCES capabilities(id),
    status TEXT NOT NULL DEFAULT 'active',          -- active | revoked
    policy_version INTEGER NOT NULL,
    created_at TEXT NOT NULL,
    revoked_at TEXT
);
CREATE TABLE IF NOT EXISTS approvals (
    id TEXT PRIMARY KEY,
    agent_id TEXT NOT NULL REFERENCES agents(id),
    task_id TEXT NOT NULL,
    action TEXT NOT NULL,
    action_digest TEXT NOT NULL,
    summary TEXT NOT NULL,                          -- JSON shown to the owner
    reason TEXT NOT NULL,
    capability_id TEXT REFERENCES capabilities(id), -- grant the request arose under, if any
    status TEXT NOT NULL,                           -- pending | approved | denied | consumed | revoked
    created_at TEXT NOT NULL,
    decided_at TEXT,
    expires_at TEXT,
    consumed_at TEXT,
    note TEXT
);
CREATE TABLE IF NOT EXISTS messages (
    id TEXT PRIMARY KEY,
    sender_id TEXT NOT NULL REFERENCES agents(id),
    recipient_id TEXT NOT NULL REFERENCES agents(id),
    subject TEXT NOT NULL,
    body TEXT NOT NULL,
    attachments TEXT NOT NULL,                      -- JSON [{name, sha256, size}]
    action_digest TEXT NOT NULL,
    audit_id TEXT NOT NULL,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS attachments (
    sha256 TEXT PRIMARY KEY,
    content BLOB NOT NULL
);
CREATE TABLE IF NOT EXISTS audit (
    seq INTEGER PRIMARY KEY AUTOINCREMENT,
    id TEXT NOT NULL UNIQUE,
    at TEXT NOT NULL,
    actor_type TEXT NOT NULL,                       -- agent | owner | system
    actor_id TEXT NOT NULL,
    event TEXT NOT NULL,                            -- action.decision | grant.created | ...
    agent_id TEXT,
    credential_id TEXT,
    claimed_runtime_id TEXT,                        -- self-reported by caller; untrusted
    task_id TEXT,
    action TEXT,
    action_digest TEXT,
    decision TEXT,                                  -- allow | deny | approval_required
    reason TEXT,
    capability_id TEXT,
    approval_id TEXT,
    policy_version INTEGER,
    message_id TEXT,
    detail TEXT                                     -- JSON, no message bodies
);
CREATE INDEX IF NOT EXISTS idx_caps_subject ON capabilities(subject, action, status);
CREATE INDEX IF NOT EXISTS idx_messages_recipient ON messages(recipient_id);
CREATE INDEX IF NOT EXISTS idx_audit_agent ON audit(agent_id, seq);
"""


class Store:
    """Thin wrapper that hands out short-lived connections and serialised writes."""

    def __init__(self, path: str | Path) -> None:
        self.path = str(path)
        self._write_lock = threading.Lock()
        with self._connect() as conn:
            conn.executescript(SCHEMA)
            self._migrate(conn)

    @staticmethod
    def _migrate(conn: sqlite3.Connection) -> None:
        """Add columns introduced after a database was first created."""
        def columns(table: str) -> set[str]:
            return {row["name"] for row in conn.execute(f"PRAGMA table_info({table})")}
        if "runta_agent_id" not in columns("agents"):
            conn.execute("ALTER TABLE agents ADD COLUMN runta_agent_id TEXT")
            conn.execute("CREATE UNIQUE INDEX IF NOT EXISTS idx_agents_runta ON agents(runta_agent_id)")
        if "capability_id" not in columns("approvals"):
            conn.execute("ALTER TABLE approvals ADD COLUMN capability_id TEXT")

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.path, timeout=30, isolation_level=None, check_same_thread=False)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON")
        conn.execute("PRAGMA journal_mode = WAL")
        conn.execute("PRAGMA busy_timeout = 30000")
        return conn

    @contextmanager
    def read(self) -> Iterator[sqlite3.Connection]:
        conn = self._connect()
        try:
            yield conn
        finally:
            conn.close()

    @contextmanager
    def transaction(self) -> Iterator[sqlite3.Connection]:
        """An IMMEDIATE transaction: the authorization check, grant consumption,
        and message delivery all commit together or not at all. The process lock
        plus SQLite's reserved lock serialise concurrent spends of one grant."""
        with self._write_lock:
            conn = self._connect()
            try:
                conn.execute("BEGIN IMMEDIATE")
                try:
                    yield conn
                except BaseException:
                    conn.execute("ROLLBACK")
                    raise
                conn.execute("COMMIT")
            finally:
                conn.close()
