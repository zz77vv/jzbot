"""Lossless read-only migrator: V4 jzbot.db -> LedgerFlow ledgerflow.db.

Usage:
    python tools/migrate.py /path/to/source.db /path/to/ledgerflow.db
"""

from __future__ import annotations

import argparse
import sqlite3
import sys
from dataclasses import dataclass
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from ledgerflow.consistency import audit_ledger_consistency
from ledgerflow.database import open_database

# 显式白名单映射旧版 V4 交易类型，未知类型直接报错拒绝静默归类
_V4_KIND_MAP: dict[str, tuple[str, str]] = {
    "deposit": ("in", ""),
    "withdraw": ("out", ""),
    "clear": ("settle", "清账"),
    "admin_clear": ("settle", "后台归零"),
    "reset": ("settle", "后台归零"),
}

_V4_RECEIPT_STATUS_MAP: dict[str, str] = {
    "delivered": "sent",
    "sent": "sent",
    "pending": "pending",
    "retry": "pending",
    "failed": "failed",
    "dead": "failed",
    "uncertain": "uncertain",
    "discarded": "discarded",
}


@dataclass(frozen=True)
class MigrateSummary:
    source_format: str
    accounts: int
    links: int
    contacts: int
    ledgers: int
    journal_entries: int
    handled_msgs: int
    receipts: int
    net_balance_tenths: int


def _has_table(conn: sqlite3.Connection, name: str) -> bool:
    return conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)).fetchone() is not None


def migrate_to_ledgerflow(src_path: Path, dst_path: Path) -> MigrateSummary:
    src_path = src_path.expanduser().resolve()
    dst_path = dst_path.expanduser().resolve()
    if not src_path.is_file():
        raise FileNotFoundError(f"Source DB not found: {src_path}")
    if dst_path.exists():
        raise FileExistsError(f"Target DB already exists: {dst_path}")

    src = sqlite3.connect(f"file:{src_path.as_posix()}?mode=ro", uri=True)
    src.row_factory = sqlite3.Row
    dst = open_database(dst_path)

    try:
        if _has_table(src, "owners") and _has_table(src, "transactions") and _has_table(src, "customers"):
            summary = _migrate_from_v4(src, dst)
        else:
            raise RuntimeError("Unrecognized source database schema")

        qc = dst.execute("PRAGMA quick_check").fetchone()[0]
        fk = dst.execute("PRAGMA foreign_key_check").fetchall()
        if qc != "ok" or fk:
            raise RuntimeError(f"Target integrity failed: quick_check={qc}, fk_errors={len(fk)}")
        return summary
    except Exception:
        if dst.in_transaction:
            dst.execute("ROLLBACK")
        dst.close()
        for p in (dst_path, Path(f"{dst_path}-wal"), Path(f"{dst_path}-shm")):
            p.unlink(missing_ok=True)
        raise
    finally:
        src.close()
        try:
            dst.close()
        except Exception:
            pass


def _migrate_from_v4(src: sqlite3.Connection, dst: sqlite3.Connection) -> MigrateSummary:
    dst.execute("BEGIN IMMEDIATE")

    owners = src.execute("SELECT owner_id, welcome_sent, created_at, updated_at FROM owners").fetchall()
    dst.executemany(
        "INSERT INTO accounts(owner_id, welcomed, auto_pin, created_at, updated_at) VALUES (?, ?, 1, ?, ?)",
        [(int(r["owner_id"]), int(r["welcome_sent"]), str(r["created_at"]), str(r["updated_at"])) for r in owners],
    )

    links = src.execute("SELECT connection_id, owner_id, is_enabled, updated_at FROM connections").fetchall()
    dst.executemany(
        "INSERT INTO bus_links(link_id, owner_id, enabled, updated_at) VALUES (?, ?, ?, ?)",
        [(str(r["connection_id"]), int(r["owner_id"]), int(r["is_enabled"]), str(r["updated_at"])) for r in links],
    )

    customers = src.execute("SELECT * FROM customers").fetchall()
    expected_stats: dict[tuple[int, int], tuple[int, int, int, int]] = {}
    for r in customers:
        oid, cid = int(r["owner_id"]), int(r["chat_id"])
        has_w = int(r["has_wallet"])
        bal = int(r["balance_tenths"])
        dep = int(r["deposit_total_tenths"])
        wd = int(r["withdraw_total_tenths"])
        ecnt = int(r["entry_count"])
        if has_w:
            expected_stats[(oid, cid)] = (bal, dep, wd, ecnt)
        dst.execute(
            """
            INSERT INTO contacts(
                owner_id, chat_id, alias, tags, tg_username, tg_first_name, tg_last_name,
                has_ledger, balance_tenths, total_in_tenths, total_out_tenths, tx_count,
                archived, created_at, updated_at
            )
            VALUES (?, ?, NULL, '', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                oid,
                cid,
                r["username"],
                r["first_name"],
                r["last_name"],
                has_w,
                bal,
                dep,
                wd,
                ecnt,
                int(r["is_disabled"]),
                str(r["created_at"]),
                str(r["updated_at"]),
            ),
        )

    txs = src.execute("SELECT * FROM transactions ORDER BY id ASC").fetchall()
    for r in txs:
        old_kind = str(r["kind"])
        mapped = _V4_KIND_MAP.get(old_kind)
        if mapped is None:
            raise RuntimeError(f"Unknown legacy V4 transaction kind: {old_kind!r} (tx id={r['id']})")
        kind, note = mapped
        amt = int(r["amount_tenths"])
        before = int(r["balance_before"])
        after = int(r["balance_after"])
        delta = after - before
        dst.execute(
            """
            INSERT INTO journal(
                owner_id, chat_id, kind, delta_tenths, amount_tenths,
                balance_before, balance_after, note, tg_msg_id, actor_id, created_at
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                int(r["owner_id"]),
                int(r["chat_id"]),
                kind,
                delta,
                amt,
                before,
                after,
                note,
                int(r["source_message_id"]) if r["source_message_id"] is not None else None,
                int(r["operator_id"]),
                str(r["created_at"]),
            ),
        )

    pms = src.execute("SELECT * FROM processed_messages").fetchall()
    dst.executemany(
        "INSERT INTO handled_msgs(owner_id, chat_id, tg_msg_id, intent, handled_at) VALUES (?, ?, ?, ?, ?)",
        [(int(r["owner_id"]), int(r["chat_id"]), int(r["source_message_id"]), str(r["command_type"]), str(r["processed_at"])) for r in pms],
    )

    rcpts = src.execute("SELECT * FROM receipt_outbox ORDER BY id ASC").fetchall()
    rcpt_rows = []
    for r in rcpts:
        old_status = str(r["status"])
        new_status = _V4_RECEIPT_STATUS_MAP.get(old_status)
        if new_status is None:
            raise RuntimeError(f"Unknown legacy V4 receipt status: {old_status!r} (receipt id={r['id']})")
        updated_at = str(r["delivered_at"] or r["created_at"])
        rcpt_rows.append(
            (
                int(r["owner_id"]),
                int(r["chat_id"]),
                int(r["source_message_id"]),
                str(r["connection_id"]),
                str(r["receipt_text"]),
                int(r["reply_to_message_id"]) if r["reply_to_message_id"] is not None else None,
                int(r["should_pin"]),
                new_status,
                int(r["attempt_count"]),
                str(r["next_attempt_at"]),
                str(r["created_at"]),
                r["delivered_at"],
                r["last_error"],
                updated_at,
            )
        )
    dst.executemany(
        """
        INSERT OR IGNORE INTO receipts(
            owner_id, chat_id, tg_msg_id, link_id, html_text,
            reply_msg_id, should_pin, status, attempts, next_try_at,
            created_at, sent_at, last_error, updated_at
        )
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        rcpt_rows,
    )

    dst.execute("COMMIT")

    # 严格逐客户核验：既核对源库客户汇总，也独立重放全部目标流水验证账务一致性
    actual_stats = {
        (int(r["owner_id"]), int(r["chat_id"])): (
            int(r["balance_tenths"]),
            int(r["total_in_tenths"]),
            int(r["total_out_tenths"]),
            int(r["tx_count"]),
        )
        for r in dst.execute(
            "SELECT owner_id, chat_id, balance_tenths, total_in_tenths, total_out_tenths, tx_count FROM contacts WHERE has_ledger = 1"
        ).fetchall()
    }
    if actual_stats != expected_stats:
        raise RuntimeError("Reconciliation mismatch on contact balances/totals/counts!")
    j_cnt = int(dst.execute("SELECT COUNT(*) FROM journal").fetchone()[0])
    if j_cnt != len(txs):
        raise RuntimeError(f"Journal count mismatch: {j_cnt} != {len(txs)}")
    issues = audit_ledger_consistency(dst)
    if issues:
        raise RuntimeError(f"Independent journal replay reconciliation failed ({len(issues)} issues): {issues[0]}")

    return MigrateSummary(
        source_format="v4",
        accounts=len(owners),
        links=len(links),
        contacts=len(customers),
        ledgers=len(actual_stats),
        journal_entries=j_cnt,
        handled_msgs=len(pms),
        receipts=int(dst.execute("SELECT COUNT(*) FROM receipts").fetchone()[0]),
        net_balance_tenths=sum(v[0] for v in actual_stats.values()),
    )


def main() -> None:
    parser = argparse.ArgumentParser(description="Migrate legacy jzbot DB into LedgerFlow DB")
    parser.add_argument("source_db", type=Path)
    parser.add_argument("target_db", type=Path)
    args = parser.parse_args()
    s = migrate_to_ledgerflow(args.source_db, args.target_db)
    print(f"Migration ({s.source_format} -> ledgerflow) PASSED:")
    print(f"  Accounts:        {s.accounts}")
    print(f"  Business links:  {s.links}")
    print(f"  Contacts:        {s.contacts} (ledgers: {s.ledgers})")
    print(f"  Journal entries: {s.journal_entries}")
    print(f"  Handled msgs:    {s.handled_msgs}")
    print(f"  Receipts:        {s.receipts}")
    print(f"  Net tenths:      {s.net_balance_tenths}")


if __name__ == "__main__":
    main()
