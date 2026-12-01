"""Tests for LedgerRepository: memos, undo/void, alias/tags, reports, backup."""

from pathlib import Path
import sqlite3

import pytest

from ledgerflow.consistency import verify_sqlite_backup
from ledgerflow.database import open_database
from ledgerflow.repository import LedgerRepository


def test_post_memo_void_and_dedup(tmp_path: Path):
    repo = LedgerRepository(tmp_path / "lf.db")
    try:
        repo.upsert_link("L1", 10, True)
        r1 = repo.post_entry(owner_id=10, chat_id=200, tg_msg_id=1, link_id="L1", kind="in", amount_tenths=1000, note="货款", first_name="Alice")
        assert r1.applied and r1.balance_after == 1000

        # Dedup same tg_msg_id
        dup = repo.post_entry(owner_id=10, chat_id=200, tg_msg_id=1, link_id="L1", kind="in", amount_tenths=1000)
        assert not dup.applied and dup.duplicate

        # Out -250
        r2 = repo.post_entry(owner_id=10, chat_id=200, tg_msg_id=2, link_id="L1", kind="out", amount_tenths=250, note="返点")
        assert r2.applied and r2.balance_after == 750

        # Void last entry (-250) -> balance back to 1000!
        u1 = repo.void_last_entry(owner_id=10, chat_id=200, actor_id=10, tg_msg_id=3, link_id="L1")
        assert u1.applied and u1.balance_after == 1000
        c = repo.get_contact(10, 200)
        assert c.balance_tenths == 1000
        assert c.total_in_tenths == 1000
        assert c.total_out_tenths == 0

        # Void again -> voids +1000 -> balance 0
        u2 = repo.void_last_entry(owner_id=10, chat_id=200, actor_id=10)
        assert u2.applied and u2.balance_after == 0

        # Nothing left to void
        u3 = repo.void_last_entry(owner_id=10, chat_id=200, actor_id=10)
        assert not u3.applied and u3.reason == "nothing_to_void"
    finally:
        repo.close()


def test_crm_alias_tags_reports_and_csv_export(tmp_path: Path):
    repo = LedgerRepository(tmp_path / "lf.db")
    try:
        repo.upsert_link("L1", 1, True)
        repo.post_entry(owner_id=1, chat_id=101, tg_msg_id=1, link_id="L1", kind="in", amount_tenths=5000, note="首单", first_name="Bob")
        repo.post_entry(owner_id=1, chat_id=102, tg_msg_id=1, link_id="L1", kind="out", amount_tenths=1200, first_name="Carol")

        assert repo.set_alias(1, 101, "大客户老王")
        assert repo.set_tags(1, 101, ["VIP_1", "北京"])
        assert repo.set_tags(1, 102, ["VIP11"])
        assert repo.list_owner_tags(1) == ["VIP11", "VIP_1", "北京"]

        # Tag filter & list_contacts aggregation (underscore must not act as SQL LIKE wildcard)
        tagged, tcnt, tsum = repo.list_contacts(1, "tag:VIP_1")
        assert tcnt == 1 and tagged[0].chat_id == 101 and tsum == 5000
        assert len(repo.select_announcement_targets(1, "tag:VIP_1")) == 1

        # Admin direct adjustment & void adjust restores total_out_tenths
        adj = repo.admin_adjust(owner_id=1, chat_id=101, delta_tenths=-500, note="手动调减")
        assert adj.applied and adj.balance_after == 4500
        assert repo.get_contact(1, 101).total_out_tenths == 500
        u_adj = repo.void_last_entry(owner_id=1, chat_id=101, actor_id=1)
        assert u_adj.applied and u_adj.balance_after == 5000
        assert repo.get_contact(1, 101).total_out_tenths == 0

        # Re-apply adjustment for report/backup assertions
        adj2 = repo.admin_adjust(owner_id=1, chat_id=101, delta_tenths=-500, note="手动调减")
        assert adj2.applied and adj2.balance_after == 4500

        all_items, all_cnt, all_sum = repo.list_contacts(1, "all")
        assert all_cnt == 2 and all_sum == 3300 and len(all_items) == 2
        assert len(repo.select_announcement_targets(1, "all")) == 2
        assert repo.has_running_announcement() is False
        ann_id = repo.create_announcement(1, "all", "测试通知", [101])
        assert repo.has_running_announcement() is True
        assert repo.set_announcement_status(ann_id, 1, "cancelled") is True
        assert repo.has_running_announcement() is False

        # Discard pending receipt
        p_res = repo.post_entry(owner_id=1, chat_id=101, tg_msg_id=99, link_id="L1", kind="in", amount_tenths=100)
        assert p_res.receipt_id is not None
        assert repo.discard_receipt(1, p_res.receipt_id) is True
        assert repo.discard_receipt(1, p_res.receipt_id) is False
        # Void that +100 so report totals stay 5000 / 1700
        repo.void_last_entry(owner_id=1, chat_id=101, actor_id=1)

        # Financial report (tx_count excludes void/settle entries)
        rep = repo.get_financial_report(1, "today")
        assert rep.total_in == 5000
        assert rep.total_out == 1700
        assert rep.net_flow == 3300
        assert rep.tx_count == 3
        assert rep.active_contacts == 2
        assert repo.get_dashboard(1).today_tx_count == 3

        # Hot backup
        bak = repo.hot_backup(tmp_path / "bak" / "lf-hot.db")
        b_repo = LedgerRepository(bak)
        try:
            assert b_repo.health_check() == (True, 0)
            assert b_repo.get_contact(1, 101).balance_tenths == 4500
        finally:
            b_repo.close()

        # Payment profile partial upserts & photo clearing
        assert repo.get_payment_profile(1) is None
        p1 = repo.upsert_payment_profile(1, address="TJE9CusUhfhKdPrCa5z1HfVJRWegG38LQd")
        assert p1.address == "TJE9CusUhfhKdPrCa5z1HfVJRWegG38LQd" and p1.photo_file_id is None
        p2 = repo.upsert_payment_profile(1, photo_file_id="PHOTO_123", footer_note="另也支持 @okpay 收款")
        assert p2.address == "TJE9CusUhfhKdPrCa5z1HfVJRWegG38LQd" and p2.photo_file_id == "PHOTO_123"
        p3 = repo.upsert_payment_profile(1, photo_file_id=None)
        assert p3.photo_file_id is None and p3.footer_note == "另也支持 @okpay 收款"
    finally:
        repo.close()


def test_settle_blocks_prior_void_and_tag_utf8_limit(tmp_path: Path):
    repo = LedgerRepository(tmp_path / "lf.db")
    try:
        repo.upsert_link("L1", 1, True)
        repo.post_entry(owner_id=1, chat_id=300, tg_msg_id=1, link_id="L1", kind="in", amount_tenths=1000)
        s = repo.settle_balance(owner_id=1, chat_id=300, actor_id=1, tg_msg_id=2, link_id="L1")
        assert s.applied and s.balance_after == 0

        # 清账后不能穿透 settle 边界撤销清账前的流水
        u_blocked = repo.void_last_entry(owner_id=1, chat_id=300, actor_id=1, tg_msg_id=3, link_id="L1")
        assert not u_blocked.applied and u_blocked.reason == "nothing_to_void"
        assert repo.get_contact(1, 300).balance_tenths == 0

        # 清账后新记一笔再撤销可正常冲正
        repo.post_entry(owner_id=1, chat_id=300, tg_msg_id=4, link_id="L1", kind="in", amount_tenths=500)
        u_after = repo.void_last_entry(owner_id=1, chat_id=300, actor_id=1, tg_msg_id=5, link_id="L1")
        assert u_after.applied and u_after.balance_after == 0

        # 长中文与含冒号标签安全截断，保证 callback_data <= 64 字节
        long_tag = "一二三四五六七八九十甲乙丙丁戊己庚辛壬癸:测试"
        repo.set_tags(1, 300, [long_tag])
        saved = repo.get_contact(1, 300).tags
        assert len(saved) == 1
        assert ":" not in saved[0]
        assert len(saved[0].encode("utf-8")) <= 40
        assert len(f"ann:pick:tag:{saved[0]}".encode("utf-8")) <= 64
        assert len(f"lst:tag:{saved[0]}:0".encode("utf-8")) <= 64
    finally:
        repo.close()


def test_zero_balance_settle_blocks_prior_void(tmp_path: Path):
    """P0-1：余额为 0 时执行清账仍应写入封账边界，防止后续撤销穿透并凭空恢复历史余额。"""
    repo = LedgerRepository(tmp_path / "lf.db")
    try:
        repo.upsert_link("L1", 1, True)
        repo.post_entry(owner_id=1, chat_id=400, tg_msg_id=1, link_id="L1", kind="in", amount_tenths=1000)
        repo.post_entry(owner_id=1, chat_id=400, tg_msg_id=2, link_id="L1", kind="out", amount_tenths=1000)
        assert repo.get_contact(1, 400).balance_tenths == 0

        # 余额为 0 但存在未封账流水，清账必须写入 0 额 settle 边界
        s = repo.settle_balance(owner_id=1, chat_id=400, actor_id=1, tg_msg_id=3, link_id="L1")
        assert s.applied and s.journal_id is not None and s.balance_after == 0

        # 随后撤销不得穿透封账边界
        u = repo.void_last_entry(owner_id=1, chat_id=400, actor_id=1, tg_msg_id=4, link_id="L1")
        assert not u.applied and u.reason == "nothing_to_void"
        assert repo.get_contact(1, 400).balance_tenths == 0

        # 已封账且余额为 0 时再次后台清账为 noop（不无限刷零额流水）
        s2 = repo.settle_balance(owner_id=1, chat_id=400, actor_id=1)
        assert not s2.applied and s2.reason == "noop"

        # 账务一致性体检完全通过
        assert repo.health_check_detailed() == (True, 0, [])
    finally:
        repo.close()


def test_payment_address_change_clears_photo_and_audits(tmp_path: Path):
    """P0-2：修改收款地址时自动清除旧截图并写入审计日志。"""
    repo = LedgerRepository(tmp_path / "lf.db")
    try:
        repo.upsert_payment_profile(1, address="TJE9CusUhfhKdPrCa5z1HfVJRWegG38LQd")
        p_with_photo = repo.upsert_payment_profile(1, photo_file_id="OLD_QR_FILE")
        assert p_with_photo.photo_file_id == "OLD_QR_FILE"

        # 更换地址后旧截图自动清除
        p_new = repo.upsert_payment_profile(1, address="TR7NHqjeKQxGTCi8q8ZY4pL8otSzgjLj6t")
        assert p_new.address == "TR7NHqjeKQxGTCi8q8ZY4pL8otSzgjLj6t"
        assert p_new.photo_file_id is None

        logs = repo._conn.execute("SELECT action, detail FROM audit_log WHERE owner_id = 1 ORDER BY id ASC").fetchall()
        addr_logs = [r["detail"] for r in logs if r["action"] == "payment_address"]
        assert len(addr_logs) == 2
        assert "photo_cleared=True" in addr_logs[-1]
    finally:
        repo.close()


def test_health_check_detailed_detects_tampering_without_mutating(tmp_path: Path):
    """P1-8：体检检出余额与流水不一致，且绝不静默修改财务数据。"""
    repo = LedgerRepository(tmp_path / "lf.db")
    try:
        repo.upsert_link("L1", 1, True)
        repo.post_entry(owner_id=1, chat_id=501, tg_msg_id=1, link_id="L1", kind="in", amount_tenths=500)
        assert repo.health_check_detailed() == (True, 0, [])

        # 人为篡改客户余额制造账务不一致
        repo._conn.execute("UPDATE contacts SET balance_tenths = 999 WHERE owner_id = 1 AND chat_id = 501")
        ok, fk, issues = repo.health_check_detailed()
        assert ok and fk == 0
        assert any("余额不一致" in msg for msg in issues)
        # 确认体检未静默改回原值
        assert repo.get_contact(1, 501).balance_tenths == 999
    finally:
        repo.close()


def test_cross_period_void_report_consistency(tmp_path: Path):
    """P1-10：跨周期撤销不篡改历史周期报表，且历史周期净流 + 当期净流 == 全部历史净流。"""
    repo = LedgerRepository(tmp_path / "lf.db")
    try:
        repo.upsert_link("L1", 1, True)
        r1 = repo.post_entry(owner_id=1, chat_id=601, tg_msg_id=1, link_id="L1", kind="in", amount_tenths=1000)
        # 将原入账时间调整为昨日
        repo._conn.execute("UPDATE journal SET created_at = '2026-11-30T10:00:00.000000Z' WHERE id = ?", (r1.journal_id,))

        # 今日撤销昨日那笔入账
        u1 = repo.void_last_entry(owner_id=1, chat_id=601, actor_id=1, tg_msg_id=2, link_id="L1")
        repo._conn.execute("UPDATE journal SET created_at = '2026-12-01T10:00:00.000000Z' WHERE id = ?", (u1.journal_id,))

        day1 = repo.get_financial_report(
            1, "all", since_utc="2026-11-30T00:00:00.000000Z", until_utc="2026-12-01T00:00:00.000000Z"
        )
        day2 = repo.get_financial_report(
            1, "all", since_utc="2026-12-01T00:00:00.000000Z", until_utc="2026-12-02T00:00:00.000000Z"
        )
        all_rep = repo.get_financial_report(1, "all")

        # 昨日报表保持原貌不被篡改
        assert day1.total_in == 1000 and day1.net_flow == 1000 and day1.cross_period_void_net == 0
        # 今日报表准确体现跨期冲正 -1000
        assert day2.total_in == 0 and day2.cross_period_void_net == -1000 and day2.net_flow == -1000 and day2.active_contacts == 1
        # 全部历史与分期求和守恒
        assert all_rep.net_flow == 0
        assert day1.net_flow + day2.net_flow == all_rep.net_flow
    finally:
        repo.close()


def test_multi_customer_sum_no_sqlite_overflow(tmp_path: Path):
    """P1-11：多客户大额汇总超过 SQLite INT64 上限时通过 safe_sum 精确返回不溢出。"""
    repo = LedgerRepository(tmp_path / "lf.db")
    try:
        repo.upsert_link("L1", 1, True)
        big = 6_000_000_000_000_000_000  # 单客户安全，2 个客户合计 1.2e19 > INT64_MAX (9.22e18)
        repo.post_entry(owner_id=1, chat_id=701, tg_msg_id=1, link_id="L1", kind="in", amount_tenths=big)
        repo.post_entry(owner_id=1, chat_id=702, tg_msg_id=1, link_id="L1", kind="in", amount_tenths=big)

        dash = repo.get_dashboard(1)
        assert dash.positive_sum == big * 2
        assert dash.today_in == big * 2

        rep = repo.get_financial_report(1, "all")
        assert rep.total_in == big * 2
        assert rep.net_flow == big * 2

        _, cnt, sum_bal = repo.list_contacts(1, "all")
        assert cnt == 2 and sum_bal == big * 2
    finally:
        repo.close()


def test_schema_v1_0_auto_upgrade_and_future_version_rejected(tmp_path: Path):
    """P2-17：旧版 ledgerflow-1.0 自动无损升级至 1.1，未知高版本拒绝打开。"""
    legacy_db = tmp_path / "legacy_1_0.db"
    conn = sqlite3.connect(legacy_db)
    ts = "2026-11-25T10:00:00.000000Z"
    conn.executescript(
        """
        CREATE TABLE meta (k TEXT PRIMARY KEY, v TEXT NOT NULL);
        CREATE TABLE accounts (owner_id INTEGER PRIMARY KEY, welcomed INTEGER NOT NULL DEFAULT 0, auto_pin INTEGER NOT NULL DEFAULT 1, created_at TEXT NOT NULL, updated_at TEXT NOT NULL);
        CREATE TABLE receipts (
            id INTEGER PRIMARY KEY AUTOINCREMENT, owner_id INTEGER NOT NULL, chat_id INTEGER NOT NULL,
            tg_msg_id INTEGER NOT NULL, link_id TEXT NOT NULL, html_text TEXT NOT NULL,
            reply_msg_id INTEGER, should_pin INTEGER NOT NULL DEFAULT 1,
            status TEXT NOT NULL DEFAULT 'pending' CHECK(status IN ('pending', 'sent')),
            attempts INTEGER NOT NULL DEFAULT 0, next_try_at TEXT NOT NULL, created_at TEXT NOT NULL,
            sent_at TEXT, last_error TEXT, UNIQUE(owner_id, chat_id, tg_msg_id),
            FOREIGN KEY(owner_id) REFERENCES accounts(owner_id) ON DELETE CASCADE
        );
        """
    )
    conn.execute("INSERT INTO meta VALUES ('schema_version', 'ledgerflow-1.0')")
    conn.execute("INSERT INTO accounts VALUES (1, 1, 1, ?, ?)", (ts, ts))
    conn.execute(
        "INSERT INTO receipts(owner_id, chat_id, tg_msg_id, link_id, html_text, reply_msg_id, should_pin, status, attempts, next_try_at, created_at) "
        "VALUES (1, 10, 1, 'L1', '<b>ok</b>', 1, 1, 'pending', 0, ?, ?)",
        (ts, ts),
    )
    conn.commit()
    conn.close()

    # 打开旧库自动升级至 ledgerflow-1.1 且保留原有回执并支持新状态
    repo = LedgerRepository(legacy_db)
    try:
        ver = repo._conn.execute("SELECT v FROM meta WHERE k = 'schema_version'").fetchone()[0]
        assert ver == "ledgerflow-1.1"
        item = repo.get_receipt(1)
        assert item is not None and item.status == "pending"
        repo.mark_receipt_failed(1, 1, "test_new_status")
        assert repo.get_receipt(1).status == "failed"
    finally:
        repo.close()

    # 构造未来不兼容版本号，打开时主动拒绝
    future_db = tmp_path / "future.db"
    c2 = sqlite3.connect(future_db)
    c2.execute("CREATE TABLE meta (k TEXT PRIMARY KEY, v TEXT NOT NULL)")
    c2.execute("INSERT INTO meta VALUES ('schema_version', 'ledgerflow-9.9')")
    c2.commit()
    c2.close()
    with pytest.raises(RuntimeError, match="Unsupported database schema_version"):
        open_database(future_db)


def test_hot_backup_verify_and_mirror(tmp_path: Path):
    """P2-18：原子热备份、校验完整性及异地镜像目录同步。"""
    repo = LedgerRepository(tmp_path / "lf.db")
    try:
        repo.upsert_link("L1", 1, True)
        repo.post_entry(owner_id=1, chat_id=801, tg_msg_id=1, link_id="L1", kind="in", amount_tenths=300)
        mirror = tmp_path / "mirror"
        bak = repo.hot_backup(tmp_path / "bak" / "jzbot-hot-test.db", mirror_dir=mirror, verify=True)
        assert bak.is_file()
        assert (mirror / bak.name).is_file()
        assert verify_sqlite_backup(bak) == (True, 0, [])
        assert verify_sqlite_backup(mirror / bak.name) == (True, 0, [])
    finally:
        repo.close()
