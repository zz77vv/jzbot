"""Clean-slate SQLite schema for LedgerFlow (append-only journal + contacts + receipts + announcements)."""

from __future__ import annotations

import os
import sqlite3
from pathlib import Path

SCHEMA_VERSION = "ledgerflow-1.1"
SUPPORTED_SCHEMA_VERSIONS = frozenset({"ledgerflow-1.0", "ledgerflow-1.1"})

DDL = """
CREATE TABLE IF NOT EXISTS meta (
    k TEXT PRIMARY KEY,
    v TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS accounts (
    owner_id        INTEGER PRIMARY KEY,
    welcomed        INTEGER NOT NULL DEFAULT 0 CHECK(welcomed IN (0, 1)),
    auto_pin        INTEGER NOT NULL DEFAULT 1 CHECK(auto_pin IN (0, 1)),
    created_at      TEXT NOT NULL,
    updated_at      TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS bus_links (
    link_id         TEXT PRIMARY KEY,
    owner_id        INTEGER NOT NULL,
    enabled         INTEGER NOT NULL CHECK(enabled IN (0, 1)),
    updated_at      TEXT NOT NULL,
    FOREIGN KEY(owner_id) REFERENCES accounts(owner_id) ON DELETE CASCADE
);

CREATE INDEX IF NOT EXISTS idx_bus_links_owner
    ON bus_links(owner_id, enabled DESC, updated_at DESC);

CREATE TABLE IF NOT EXISTS contacts (
    owner_id        INTEGER NOT NULL,
    chat_id         INTEGER NOT NULL,
    alias           TEXT,
    tags            TEXT NOT NULL DEFAULT '',
    tg_username     TEXT,
    tg_first_name   TEXT,
    tg_last_name    TEXT,
    has_ledger      INTEGER NOT NULL DEFAULT 0 CHECK(has_ledger IN (0, 1)),
    balance_tenths  INTEGER NOT NULL DEFAULT 0,
    total_in_tenths INTEGER NOT NULL DEFAULT 0,
    total_out_tenths INTEGER NOT NULL DEFAULT 0,
    tx_count        INTEGER NOT NULL DEFAULT 0,
    archived        INTEGER NOT NULL DEFAULT 0 CHECK(archived IN (0, 1)),
    created_at      TEXT NOT NULL,
    updated_at      TEXT NOT NULL,
    PRIMARY KEY(owner_id, chat_id),
    FOREIGN KEY(owner_id) REFERENCES accounts(owner_id) ON DELETE CASCADE
);

CREATE INDEX IF NOT EXISTS idx_contacts_balance
    ON contacts(owner_id, has_ledger, balance_tenths DESC);

CREATE INDEX IF NOT EXISTS idx_contacts_updated
    ON contacts(owner_id, has_ledger, updated_at DESC);

CREATE TABLE IF NOT EXISTS journal (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    owner_id        INTEGER NOT NULL,
    chat_id         INTEGER NOT NULL,
    kind            TEXT NOT NULL CHECK(kind IN ('in', 'out', 'void', 'settle', 'adjust')),
    delta_tenths    INTEGER NOT NULL,
    amount_tenths   INTEGER NOT NULL,
    balance_before  INTEGER NOT NULL,
    balance_after   INTEGER NOT NULL,
    note            TEXT NOT NULL DEFAULT '',
    ref_entry_id    INTEGER,
    voided_by_id    INTEGER,
    tg_msg_id       INTEGER,
    actor_id        INTEGER NOT NULL,
    created_at      TEXT NOT NULL,
    FOREIGN KEY(owner_id, chat_id) REFERENCES contacts(owner_id, chat_id) ON DELETE CASCADE
);

CREATE UNIQUE INDEX IF NOT EXISTS idx_journal_msg_dedup
    ON journal(owner_id, chat_id, tg_msg_id)
    WHERE tg_msg_id IS NOT NULL;

CREATE INDEX IF NOT EXISTS idx_journal_contact
    ON journal(owner_id, chat_id, id DESC);

CREATE INDEX IF NOT EXISTS idx_journal_owner_time
    ON journal(owner_id, created_at DESC);

CREATE TABLE IF NOT EXISTS handled_msgs (
    owner_id        INTEGER NOT NULL,
    chat_id         INTEGER NOT NULL,
    tg_msg_id       INTEGER NOT NULL,
    intent          TEXT NOT NULL,
    handled_at      TEXT NOT NULL,
    PRIMARY KEY(owner_id, chat_id, tg_msg_id)
);

CREATE TABLE IF NOT EXISTS receipts (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    owner_id        INTEGER NOT NULL,
    chat_id         INTEGER NOT NULL,
    tg_msg_id       INTEGER NOT NULL,
    link_id         TEXT NOT NULL,
    html_text       TEXT NOT NULL,
    reply_msg_id    INTEGER,
    should_pin      INTEGER NOT NULL DEFAULT 1 CHECK(should_pin IN (0, 1)),
    status          TEXT NOT NULL DEFAULT 'pending' CHECK(status IN ('pending', 'sending', 'sent', 'failed', 'uncertain', 'discarded')),
    attempts        INTEGER NOT NULL DEFAULT 0,
    next_try_at     TEXT NOT NULL,
    created_at      TEXT NOT NULL,
    sent_at         TEXT,
    last_error      TEXT,
    journal_id      INTEGER,
    tg_sent_msg_id  INTEGER,
    updated_at      TEXT NOT NULL DEFAULT '',
    UNIQUE(owner_id, chat_id, tg_msg_id),
    FOREIGN KEY(owner_id) REFERENCES accounts(owner_id) ON DELETE CASCADE
);

CREATE INDEX IF NOT EXISTS idx_receipts_due
    ON receipts(status, next_try_at, id);

CREATE TABLE IF NOT EXISTS announcements (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    owner_id        INTEGER NOT NULL,
    target_desc     TEXT NOT NULL,
    body_text       TEXT NOT NULL,
    status          TEXT NOT NULL CHECK(status IN ('running', 'paused', 'done', 'cancelled')),
    created_at      TEXT NOT NULL,
    updated_at      TEXT NOT NULL,
    FOREIGN KEY(owner_id) REFERENCES accounts(owner_id) ON DELETE CASCADE
);

CREATE INDEX IF NOT EXISTS idx_announcements_owner
    ON announcements(owner_id, id DESC);

CREATE TABLE IF NOT EXISTS announcement_deliveries (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    ann_id          INTEGER NOT NULL,
    chat_id         INTEGER NOT NULL,
    status          TEXT NOT NULL CHECK(status IN ('pending', 'sending', 'sent', 'failed', 'uncertain', 'cancelled')),
    attempts        INTEGER NOT NULL DEFAULT 0,
    next_try_at     TEXT NOT NULL,
    tg_sent_msg_id  INTEGER,
    error_text      TEXT,
    updated_at      TEXT NOT NULL,
    UNIQUE(ann_id, chat_id),
    FOREIGN KEY(ann_id) REFERENCES announcements(id) ON DELETE CASCADE
);

CREATE INDEX IF NOT EXISTS idx_ann_deliveries_due
    ON announcement_deliveries(ann_id, status, next_try_at, id);

CREATE TABLE IF NOT EXISTS audit_log (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    owner_id        INTEGER NOT NULL,
    action          TEXT NOT NULL,
    target_chat_id  INTEGER,
    detail          TEXT NOT NULL DEFAULT '',
    created_at      TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS payment_profiles (
    owner_id        INTEGER PRIMARY KEY,
    network         TEXT NOT NULL DEFAULT 'TRC20',
    address         TEXT NOT NULL DEFAULT '',
    photo_file_id   TEXT,
    footer_note     TEXT NOT NULL DEFAULT '',
    updated_at      TEXT NOT NULL,
    FOREIGN KEY(owner_id) REFERENCES accounts(owner_id) ON DELETE CASCADE
);
"""


class _SafeSum:
    """SQLite 任意精度整数求和聚合，返回十进制字符串以彻底规避 INT64 SUM 溢出。"""

    def __init__(self) -> None:
        self.total = 0

    def step(self, value: int | None) -> None:
        if value is not None:
            self.total += int(value)

    def finalize(self) -> str:
        return str(self.total)


def _harden_db_permissions(path: Path) -> None:
    if os.name != "posix":
        return
    for candidate in (path, Path(f"{path}-wal"), Path(f"{path}-shm")):
        if candidate.exists():
            try:
                os.chmod(candidate, 0o600)
            except OSError:
                pass


def _table_columns(conn: sqlite3.Connection, table: str) -> set[str]:
    return {str(r["name"]) for r in conn.execute(f"PRAGMA table_info({table})").fetchall()}


def _migrate_v1_0_to_v1_1(conn: sqlite3.Connection) -> None:
    """无损重建 receipts 表以支持完整状态机（sending/failed/uncertain/discarded）及关联字段。"""
    conn.execute("BEGIN IMMEDIATE")
    try:
        old_count = int(conn.execute("SELECT COUNT(*) FROM receipts").fetchone()[0])
        conn.execute(
            """
            CREATE TABLE receipts_v1_1 (
                id              INTEGER PRIMARY KEY AUTOINCREMENT,
                owner_id        INTEGER NOT NULL,
                chat_id         INTEGER NOT NULL,
                tg_msg_id       INTEGER NOT NULL,
                link_id         TEXT NOT NULL,
                html_text       TEXT NOT NULL,
                reply_msg_id    INTEGER,
                should_pin      INTEGER NOT NULL DEFAULT 1 CHECK(should_pin IN (0, 1)),
                status          TEXT NOT NULL DEFAULT 'pending' CHECK(status IN ('pending', 'sending', 'sent', 'failed', 'uncertain', 'discarded')),
                attempts        INTEGER NOT NULL DEFAULT 0,
                next_try_at     TEXT NOT NULL,
                created_at      TEXT NOT NULL,
                sent_at         TEXT,
                last_error      TEXT,
                journal_id      INTEGER,
                tg_sent_msg_id  INTEGER,
                updated_at      TEXT NOT NULL DEFAULT '',
                UNIQUE(owner_id, chat_id, tg_msg_id),
                FOREIGN KEY(owner_id) REFERENCES accounts(owner_id) ON DELETE CASCADE
            )
            """
        )
        conn.execute(
            """
            INSERT INTO receipts_v1_1(
                id, owner_id, chat_id, tg_msg_id, link_id, html_text,
                reply_msg_id, should_pin, status, attempts, next_try_at,
                created_at, sent_at, last_error, journal_id, tg_sent_msg_id, updated_at
            )
            SELECT
                id, owner_id, chat_id, tg_msg_id, link_id, html_text,
                reply_msg_id, should_pin, status, attempts, next_try_at,
                created_at, sent_at, last_error, NULL, NULL, COALESCE(sent_at, created_at)
            FROM receipts
            """
        )
        new_count = int(conn.execute("SELECT COUNT(*) FROM receipts_v1_1").fetchone()[0])
        if new_count != old_count:
            raise RuntimeError(f"Receipts migration row count mismatch: {new_count} != {old_count}")
        conn.execute("DROP TABLE receipts")
        conn.execute("ALTER TABLE receipts_v1_1 RENAME TO receipts")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_receipts_due ON receipts(status, next_try_at, id)")
        conn.execute(
            "INSERT INTO meta(k, v) VALUES ('schema_version', ?) ON CONFLICT(k) DO UPDATE SET v = excluded.v",
            (SCHEMA_VERSION,),
        )
        conn.execute("COMMIT")
    except BaseException:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise


def _ensure_schema(conn: sqlite3.Connection) -> None:
    has_meta = conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='meta'").fetchone() is not None
    existing_ver: str | None = None
    if has_meta:
        row = conn.execute("SELECT v FROM meta WHERE k = 'schema_version'").fetchone()
        existing_ver = str(row["v"]) if row else None

    if existing_ver is not None and existing_ver not in SUPPORTED_SCHEMA_VERSIONS:
        raise RuntimeError(f"Unsupported database schema_version: {existing_ver!r} (expected {SCHEMA_VERSION!r})")

    conn.executescript(DDL)

    if existing_ver is None:
        # 兼容无版本号的旧库：若 receipts 缺少新字段则按 1.0 升级
        cols = _table_columns(conn, "receipts")
        if "journal_id" not in cols or "updated_at" not in cols:
            _migrate_v1_0_to_v1_1(conn)
        else:
            conn.execute("INSERT OR IGNORE INTO meta(k, v) VALUES ('schema_version', ?)", (SCHEMA_VERSION,))
    elif existing_ver == "ledgerflow-1.0":
        _migrate_v1_0_to_v1_1(conn)
    elif existing_ver == "ledgerflow-1.1":
        cols = _table_columns(conn, "receipts")
        if "journal_id" not in cols or "tg_sent_msg_id" not in cols or "updated_at" not in cols:
            raise RuntimeError("Database reports schema_version ledgerflow-1.1 but receipts table is missing columns")


def open_database(path: Path) -> sqlite3.Connection:
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(path), timeout=30.0, isolation_level=None, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.create_aggregate("safe_sum", 1, _SafeSum)
    try:
        conn.execute("PRAGMA journal_mode = WAL")
        conn.execute("PRAGMA synchronous = FULL")
        conn.execute("PRAGMA foreign_keys = ON")
        conn.execute("PRAGMA busy_timeout = 30000")
        conn.execute("PRAGMA cache_size = -16000")
        conn.execute("PRAGMA temp_store = MEMORY")
        conn.execute("PRAGMA mmap_size = 67108864")
        _ensure_schema(conn)
    except BaseException:
        conn.close()
        raise
    _harden_db_permissions(path)
    return conn
