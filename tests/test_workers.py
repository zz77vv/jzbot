"""Tests for aiogram 3 ReceiptDispatcher and AnnouncementDispatcher."""

from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from aiogram.exceptions import TelegramBadRequest, TelegramForbiddenError, TelegramNetworkError, TelegramRetryAfter
from aiogram.methods import SendMessage

from ledgerflow.repository import LedgerRepository
from ledgerflow.workers import (
    MAX_RECEIPT_ATTEMPTS,
    AnnouncementDispatcher,
    BackupScheduler,
    BusinessLinkCache,
    ReceiptDispatcher,
)


@pytest.mark.asyncio
async def test_receipt_dispatcher_deliver_and_pin(tmp_path: Path):
    repo = LedgerRepository(tmp_path / "lf.db")
    try:
        repo.upsert_link("L1", 1, True)
        repo.post_entry(owner_id=1, chat_id=10, tg_msg_id=1, link_id="L1", kind="in", amount_tenths=100)

        bot = SimpleNamespace(
            send_message=AsyncMock(return_value=SimpleNamespace(message_id=77)),
            pin_chat_message=AsyncMock(),
        )
        disp = ReceiptDispatcher(repo, bot)
        assert await disp.flush_due_once() == 1
        bot.send_message.assert_awaited_once()
        bot.pin_chat_message.assert_awaited_once()
        assert repo.get_due_receipts() == []
    finally:
        repo.close()


@pytest.mark.asyncio
async def test_receipt_retry_after(tmp_path: Path):
    repo = LedgerRepository(tmp_path / "lf.db")
    try:
        repo.upsert_link("L1", 1, True)
        repo.post_entry(owner_id=1, chat_id=10, tg_msg_id=1, link_id="L1", kind="in", amount_tenths=100)
        err = TelegramRetryAfter(method=SendMessage(chat_id=10, text="x"), message="flood", retry_after=15)
        bot = SimpleNamespace(send_message=AsyncMock(side_effect=err), pin_chat_message=AsyncMock())
        disp = ReceiptDispatcher(repo, bot)
        assert await disp.flush_due_once() == 0
        pending, cnt = repo.list_pending_receipts(1)
        assert cnt == 1 and pending[0].attempts == 1
    finally:
        repo.close()


@pytest.mark.asyncio
async def test_announcement_dispatcher_sent_and_uncertain(tmp_path: Path):
    repo = LedgerRepository(tmp_path / "lf.db")
    try:
        repo.upsert_link("L1", 1, True)
        ann_id = repo.create_announcement(1, "tag:VIP", "Important update", [10, 11])
        link_info = SimpleNamespace(user=SimpleNamespace(id=1), is_enabled=True, rights=SimpleNamespace(can_reply=True))
        net_err = TelegramNetworkError(method=SendMessage(chat_id=11, text="x"), message="timeout")
        bot = SimpleNamespace(
            get_business_connection=AsyncMock(return_value=link_info),
            send_message=AsyncMock(side_effect=[SimpleNamespace(message_id=901), net_err]),
        )
        disp = AnnouncementDispatcher(repo, bot)
        assert await disp.step_once() is True
        assert await disp.step_once() is True
        assert await disp.step_once() is False
        counts = repo.get_announcement_counts(ann_id)
        assert counts["sent"] == 1 and counts["uncertain"] == 1
    finally:
        repo.close()


@pytest.mark.asyncio
async def test_receipt_forbidden_drops_permanently(tmp_path: Path):
    repo = LedgerRepository(tmp_path / "lf.db")
    try:
        repo.upsert_link("L1", 1, True)
        repo.post_entry(owner_id=1, chat_id=10, tg_msg_id=1, link_id="L1", kind="in", amount_tenths=100)
        err = TelegramForbiddenError(method=SendMessage(chat_id=10, text="x"), message="Forbidden: bot was blocked by the user")
        bot = SimpleNamespace(send_message=AsyncMock(side_effect=err), pin_chat_message=AsyncMock())
        disp = ReceiptDispatcher(repo, bot)
        assert await disp.flush_due_once() == 0
        pending, cnt = repo.list_pending_receipts(1)
        assert cnt == 0 and pending == []
        assert repo.get_due_receipts() == []
    finally:
        repo.close()


@pytest.mark.asyncio
async def test_announcement_recover_on_startup(tmp_path: Path):
    repo = LedgerRepository(tmp_path / "lf.db")
    try:
        repo.upsert_link("L1", 1, True)
        ann_id = repo.create_announcement(1, "all", "Notice", [10])
        claimed = repo.claim_next_delivery()
        assert claimed is not None

        repo.recover_announcements_on_startup()
        latest = repo.get_latest_announcement(1)
        assert latest and latest.status == "paused"
        counts = repo.get_announcement_counts(ann_id)
        assert counts["uncertain"] == 1

        bot = SimpleNamespace(get_business_connection=AsyncMock(), send_message=AsyncMock())
        disp = AnnouncementDispatcher(repo, bot)
        assert await disp.step_once() is False
        bot.send_message.assert_not_awaited()
    finally:
        repo.close()


@pytest.mark.asyncio
async def test_announcement_retry_after_exhausted_and_bad_request_keeps_link(tmp_path: Path):
    repo = LedgerRepository(tmp_path / "lf.db")
    try:
        repo.upsert_link("L1", 1, True)
        ann_id = repo.create_announcement(1, "all", "Notice", [10])
        link_info = SimpleNamespace(user=SimpleNamespace(id=1), is_enabled=True, rights=SimpleNamespace(can_reply=True))
        retry_err = TelegramRetryAfter(method=SendMessage(chat_id=10, text="x"), message="flood", retry_after=1)
        chat_err = TelegramBadRequest(method=SendMessage(chat_id=11, text="x"), message="Bad Request: chat not found")
        conn_err = TelegramBadRequest(method=SendMessage(chat_id=12, text="x"), message="Bad Request: business connection invalid")
        bot = SimpleNamespace(
            get_business_connection=AsyncMock(return_value=link_info),
            send_message=AsyncMock(side_effect=[retry_err, retry_err, retry_err, chat_err, conn_err]),
        )
        disp = AnnouncementDispatcher(repo, bot)

        # Exhaust MAX_RETRY_AFTER (3) -> failed on 3rd attempt
        for _ in range(3):
            repo._conn.execute("UPDATE announcement_deliveries SET next_try_at = '2000-01-01T00:00:00Z'")
            assert await disp.step_once() is True
        assert 1 in disp._link_cache
        assert repo.get_announcement_counts(ann_id)["failed"] == 1

        # Second announcement for BadRequest link-invalidation checks
        assert await disp.step_once() is False
        ann2 = repo.create_announcement(1, "all", "Notice2", [11, 12])

        # Chat-level BadRequest keeps cached link
        assert await disp.step_once() is True
        assert 1 in disp._link_cache

        # Business connection BadRequest invalidates cached link
        assert await disp.step_once() is True
        assert 1 not in disp._link_cache

        assert repo.get_announcement_counts(ann2)["failed"] == 2
    finally:
        repo.close()


@pytest.mark.asyncio
async def test_receipt_permanent_bad_request_drops_permanently(tmp_path: Path):
    repo = LedgerRepository(tmp_path / "lf.db")
    try:
        repo.upsert_link("L1", 1, True)
        res = repo.post_entry(owner_id=1, chat_id=10, tg_msg_id=1, link_id="L1", kind="in", amount_tenths=100)
        err = TelegramBadRequest(method=SendMessage(chat_id=10, text="x"), message="Bad Request: chat not found")
        bot = SimpleNamespace(send_message=AsyncMock(side_effect=err), pin_chat_message=AsyncMock())
        disp = ReceiptDispatcher(repo, bot)
        assert await disp.flush_due_once() == 0
        pending, cnt = repo.list_pending_receipts(1)
        assert cnt == 0 and pending == []
        # P1-6：失败回执必须保留在数据库而非物理删除，包含状态、原因、次数及关联流水
        rec = repo.get_receipt(res.receipt_id)
        assert rec is not None and rec.status == "failed" and rec.attempts == 1
        assert rec.journal_id == res.journal_id and "chat not found" in (rec.last_error or "")
    finally:
        repo.close()


@pytest.mark.asyncio
async def test_receipt_crash_recovery_and_network_timeout_uncertain(tmp_path: Path):
    """P1-3：进程发送中途崩溃恢复与网络超时均标为 uncertain，绝不静默重复发送。"""
    repo = LedgerRepository(tmp_path / "lf.db")
    try:
        repo.upsert_link("L1", 1, True)
        r1 = repo.post_entry(owner_id=1, chat_id=10, tg_msg_id=1, link_id="L1", kind="in", amount_tenths=100)
        r2 = repo.post_entry(owner_id=1, chat_id=11, tg_msg_id=2, link_id="L1", kind="in", amount_tenths=200)

        # 模拟 r1 刚认领进入 sending 状态后进程崩溃
        claimed = repo.claim_due_receipt()
        assert claimed and claimed.id == r1.receipt_id and claimed.status == "sending"
        recovered = repo.recover_receipts_on_startup()
        assert recovered == 1
        assert repo.get_receipt(r1.receipt_id).status == "uncertain"

        # 重启后仅发送 r2，不自动重发 uncertain 的 r1；若 r2 遇网络超时也标为 uncertain
        net_err = TelegramNetworkError(method=SendMessage(chat_id=11, text="x"), message="read timeout")
        bot = SimpleNamespace(send_message=AsyncMock(side_effect=net_err), pin_chat_message=AsyncMock())
        disp = ReceiptDispatcher(repo, bot)
        assert await disp.flush_due_once() == 0
        assert bot.send_message.await_count == 1
        assert repo.get_receipt(r2.receipt_id).status == "uncertain"

        # 再次 flush 不会重复发送 uncertain 回执
        assert await disp.flush_due_once() == 0
        assert bot.send_message.await_count == 1
    finally:
        repo.close()


@pytest.mark.asyncio
async def test_receipt_out_of_order_does_not_pin_stale_balance(tmp_path: Path):
    """P1-4：旧回执失败后晚于新回执送达时，绝不置顶旧回执覆盖最新余额。"""
    repo = LedgerRepository(tmp_path / "lf.db")
    try:
        repo.upsert_link("L1", 1, True)
        r1 = repo.post_entry(owner_id=1, chat_id=10, tg_msg_id=1, link_id="L1", kind="in", amount_tenths=100)
        r2 = repo.post_entry(owner_id=1, chat_id=10, tg_msg_id=2, link_id="L1", kind="in", amount_tenths=200)

        # 模拟 r1 先限流退避，r2 先发出并置顶
        retry_err = TelegramRetryAfter(method=SendMessage(chat_id=10, text="x"), message="flood", retry_after=10)
        bot = SimpleNamespace(
            send_message=AsyncMock(side_effect=[retry_err, SimpleNamespace(message_id=202), SimpleNamespace(message_id=201)]),
            pin_chat_message=AsyncMock(),
        )
        disp = ReceiptDispatcher(repo, bot)
        assert await disp.flush_due_once() == 1
        assert bot.pin_chat_message.await_count == 1
        assert bot.pin_chat_message.await_args.kwargs["message_id"] == 202

        # 现在强制 r1 到期重试并发送成功，因已有更新的 r2，r1 不得再触发 pin_chat_message
        repo._conn.execute("UPDATE receipts SET next_try_at = '2000-01-01T00:00:00Z' WHERE id = ?", (r1.receipt_id,))
        assert await disp.flush_due_once() == 1
        assert repo.get_receipt(r1.receipt_id).status == "sent"
        assert bot.pin_chat_message.await_count == 1
    finally:
        repo.close()


@pytest.mark.asyncio
async def test_receipt_max_attempts_enforced_across_all_errors(tmp_path: Path):
    """P1-5 & P1-6：RetryAfter、连接报错及通用异常均严格遵守 MAX_RECEIPT_ATTEMPTS 上限并保留 failed 记录。"""
    repo = LedgerRepository(tmp_path / "lf.db")
    try:
        repo.upsert_link("L1", 1, True)
        r_retry = repo.post_entry(owner_id=1, chat_id=10, tg_msg_id=1, link_id="L1", kind="in", amount_tenths=100)
        r_conn = repo.post_entry(owner_id=1, chat_id=11, tg_msg_id=2, link_id="L1", kind="in", amount_tenths=100)
        r_gen = repo.post_entry(owner_id=1, chat_id=12, tg_msg_id=3, link_id="L1", kind="in", amount_tenths=100)

        # 将 3 条回执预设为已尝试 MAX_RECEIPT_ATTEMPTS - 1 次，下一次失败即达上限
        repo._conn.execute("UPDATE receipts SET attempts = ?", (MAX_RECEIPT_ATTEMPTS - 1,))

        bot = SimpleNamespace(
            send_message=AsyncMock(
                side_effect=[
                    TelegramRetryAfter(method=SendMessage(chat_id=10, text="x"), message="flood", retry_after=5),
                    TelegramBadRequest(method=SendMessage(chat_id=11, text="x"), message="Bad Request: business connection invalid"),
                    RuntimeError("unexpected crash"),
                ]
            ),
            pin_chat_message=AsyncMock(),
        )
        disp = ReceiptDispatcher(repo, bot)
        assert await disp.flush_due_once() == 0
        for rid in (r_retry.receipt_id, r_conn.receipt_id, r_gen.receipt_id):
            rec = repo.get_receipt(rid)
            assert rec is not None and rec.status == "failed" and rec.attempts == MAX_RECEIPT_ATTEMPTS
    finally:
        repo.close()


@pytest.mark.asyncio
async def test_receipt_link_switch_no_pingpong_and_shared_cache(tmp_path: Path):
    """P1-7：多条失效连接不发生乒乓切换，且失效状态同步写入共享缓存。"""
    repo = LedgerRepository(tmp_path / "lf.db")
    try:
        repo.upsert_link("L1", 1, True)
        repo.upsert_link("L2", 1, True)
        res = repo.post_entry(owner_id=1, chat_id=10, tg_msg_id=1, link_id="L1", kind="in", amount_tenths=100)

        cache = BusinessLinkCache()
        cache.set_link("L1", 1, True)
        cache.set_link("L2", 1, True)

        conn_err = TelegramBadRequest(method=SendMessage(chat_id=10, text="x"), message="Bad Request: business connection invalid")
        dead_info = SimpleNamespace(user=SimpleNamespace(id=1), is_enabled=False, rights=SimpleNamespace(can_reply=False))
        bot = SimpleNamespace(
            send_message=AsyncMock(side_effect=[conn_err, conn_err]),
            get_business_connection=AsyncMock(return_value=dead_info),
            pin_chat_message=AsyncMock(),
        )
        disp = ReceiptDispatcher(repo, bot, link_cache=cache)

        # 第 1 次用 L1 失败 -> 禁用 L1 并切换到 L2
        assert await disp.flush_due_once() == 0
        assert repo.get_receipt(res.receipt_id).link_id == "L2"
        assert cache.get_link("L1") == (1, False)

        # 第 2 次用 L2 失败 -> 禁用 L2，且不再乒乓切回 L1
        repo._conn.execute("UPDATE receipts SET next_try_at = '2000-01-01T00:00:00Z'")
        assert await disp.flush_due_once() == 0
        assert repo.get_receipt(res.receipt_id).link_id == "L2"
        assert cache.get_link("L2") == (1, False)
    finally:
        repo.close()


@pytest.mark.asyncio
async def test_backup_scheduler_run_once_and_prune(tmp_path: Path):
    """P2-18：定时热备份验证、镜像同步及保留份数裁剪。"""
    repo = LedgerRepository(tmp_path / "lf.db")
    try:
        bak_dir = tmp_path / "backups"
        mirror_dir = tmp_path / "mirror"
        bak_dir.mkdir()
        # 预置 2 份历史旧文件
        (bak_dir / "jzbot-auto-20260101T000000Z.db").write_bytes(b"old1")
        (bak_dir / "jzbot-auto-20260102T000000Z.db").write_bytes(b"old2")

        sched = BackupScheduler(repo, bak_dir, interval_hours=24, keep_count=2, mirror_dir=mirror_dir)
        new_bak = await sched.run_once()
        assert new_bak.is_file()
        assert len(list(bak_dir.glob("jzbot-auto-*.db"))) == 2
        assert (mirror_dir / new_bak.name).is_file()
    finally:
        repo.close()
