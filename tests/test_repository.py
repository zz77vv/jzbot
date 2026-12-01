"""Tests for LedgerRepository: memos, undo/void, alias/tags, reports, backup."""

from pathlib import Path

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
