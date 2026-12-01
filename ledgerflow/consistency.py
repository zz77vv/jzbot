"""Read-only ledger consistency audit and SQLite backup verification helpers."""

from __future__ import annotations

import sqlite3
from collections import defaultdict
from pathlib import Path

from ledgerflow.database import SUPPORTED_SCHEMA_VERSIONS


def audit_ledger_consistency(conn: sqlite3.Connection) -> list[str]:
    """全量只读核验客户余额、累计收支、流水前后余额链、冲正双向关联与笔数一致性。

    发现任何异常仅返回问题描述列表，绝不静默修改任何财务数据。
    """
    issues: list[str] = []

    contacts = {
        (int(r["owner_id"]), int(r["chat_id"])): r
        for r in conn.execute(
            "SELECT owner_id, chat_id, has_ledger, balance_tenths, total_in_tenths, total_out_tenths, tx_count FROM contacts"
        ).fetchall()
    }

    rows_by_contact: dict[tuple[int, int], list[sqlite3.Row]] = defaultdict(list)
    all_entries: dict[int, sqlite3.Row] = {}
    for r in conn.execute("SELECT * FROM journal ORDER BY id ASC").fetchall():
        key = (int(r["owner_id"]), int(r["chat_id"]))
        rows_by_contact[key].append(r)
        all_entries[int(r["id"])] = r
        if key not in contacts:
            issues.append(f"journal #{r['id']} 缺少对应客户记录 ({key[0]}, {key[1]})")

    for key, c in contacts.items():
        entries = rows_by_contact.get(key, [])
        has_ledger = bool(c["has_ledger"])
        c_bal = int(c["balance_tenths"])
        c_in = int(c["total_in_tenths"])
        c_out = int(c["total_out_tenths"])
        c_cnt = int(c["tx_count"])

        if not has_ledger:
            if entries or c_bal != 0 or c_in != 0 or c_out != 0 or c_cnt != 0:
                issues.append(
                    f"客户 {key} has_ledger=0 但存在非零汇总或流水 (bal={c_bal}, in={c_in}, out={c_out}, cnt={c_cnt}, rows={len(entries)})"
                )
            continue

        running_bal = 0
        calc_in = 0
        calc_out = 0

        for idx, e in enumerate(entries):
            eid = int(e["id"])
            kind = str(e["kind"])
            delta = int(e["delta_tenths"])
            amt = int(e["amount_tenths"])
            before = int(e["balance_before"])
            after = int(e["balance_after"])
            ref_id = int(e["ref_entry_id"]) if e["ref_entry_id"] is not None else None
            voided_by = int(e["voided_by_id"]) if e["voided_by_id"] is not None else None

            if before != running_bal:
                issues.append(f"客户 {key} 流水 #{eid} 期初余额断裂: before={before}, expected={running_bal}")
            if before + delta != after:
                issues.append(f"客户 {key} 流水 #{eid} 余额计算不符: {before} + ({delta}) != {after}")
            if amt < 0:
                issues.append(f"客户 {key} 流水 #{eid} amount_tenths 为负数: {amt}")

            if kind == "in":
                if delta != amt or amt <= 0:
                    issues.append(f"客户 {key} 流水 #{eid} 入账金额异常: delta={delta}, amt={amt}")
                if voided_by is None:
                    calc_in += amt
            elif kind == "out":
                if delta != -amt or amt <= 0:
                    issues.append(f"客户 {key} 流水 #{eid} 出账金额异常: delta={delta}, amt={amt}")
                if voided_by is None:
                    calc_out += amt
            elif kind == "adjust":
                if abs(delta) != amt or amt <= 0:
                    issues.append(f"客户 {key} 流水 #{eid} 调账金额异常: delta={delta}, amt={amt}")
                if voided_by is None:
                    if delta > 0:
                        calc_in += delta
                    elif delta < 0:
                        calc_out += -delta
            elif kind == "settle":
                if after != 0 or delta != -before or amt != abs(before):
                    issues.append(f"客户 {key} 流水 #{eid} 清账数据异常: before={before}, delta={delta}, after={after}")
            elif kind == "void":
                if ref_id is None or ref_id not in all_entries:
                    issues.append(f"客户 {key} 冲正流水 #{eid} 缺少有效原流水 ref_entry_id={ref_id}")
                else:
                    ref = all_entries[ref_id]
                    ref_key = (int(ref["owner_id"]), int(ref["chat_id"]))
                    if ref_key != key:
                        issues.append(f"客户 {key} 冲正流水 #{eid} 跨客户引用 #{ref_id}")
                    if ref["voided_by_id"] != eid:
                        issues.append(f"客户 {key} 冲正流水 #{eid} 与原流水 #{ref_id} 反向引用不一致")
                    if delta != -int(ref["delta_tenths"]):
                        issues.append(f"客户 {key} 冲正流水 #{eid} 冲正金额与原流水 #{ref_id} 不对等")

            if voided_by is not None:
                v_entry = all_entries.get(voided_by)
                if v_entry is None or str(v_entry["kind"]) != "void" or v_entry["ref_entry_id"] != eid:
                    issues.append(f"客户 {key} 流水 #{eid} voided_by_id={voided_by} 无对应冲正记录")

            running_bal = after

        if running_bal != c_bal:
            issues.append(f"客户 {key} 余额不一致: contact={c_bal}, replay={running_bal}")
        if calc_in != c_in:
            issues.append(f"客户 {key} 累计入账不一致: contact={c_in}, replay={calc_in}")
        if calc_out != c_out:
            issues.append(f"客户 {key} 累计出账不一致: contact={c_out}, replay={calc_out}")
        if len(entries) != c_cnt:
            issues.append(f"客户 {key} 流水笔数不一致: contact={c_cnt}, replay={len(entries)}")

    return issues


def verify_sqlite_backup(backup_path: Path) -> tuple[bool, int, list[str]]:
    """以只读方式校验 SQLite 备份文件：quick_check、外键、schema 版本与账务一致性。"""
    p = backup_path.expanduser().resolve()
    if not p.is_file() or p.stat().st_size == 0:
        return (False, 0, ["备份文件不存在或为空"])
    conn = sqlite3.connect(f"file:{p.as_posix()}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    try:
        qc = conn.execute("PRAGMA quick_check").fetchone()[0]
        fk = len(conn.execute("PRAGMA foreign_key_check").fetchall())
        ver_row = conn.execute("SELECT v FROM meta WHERE k = 'schema_version'").fetchone()
        ver = str(ver_row["v"]) if ver_row else None
        issues: list[str] = []
        if ver not in SUPPORTED_SCHEMA_VERSIONS:
            issues.append(f"备份 schema_version 异常: {ver!r}")
        issues.extend(audit_ledger_consistency(conn))
        return (qc == "ok", fk, issues)
    except Exception as exc:
        return (False, 0, [f"校验备份异常: {exc}"])
    finally:
        conn.close()
