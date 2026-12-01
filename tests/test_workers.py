"""Tests for aiogram 3 ReceiptDispatcher and AnnouncementDispatcher."""

from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from aiogram.exceptions import TelegramBadRequest, TelegramForbiddenError, TelegramNetworkError, TelegramRetryAfter
from aiogram.methods import SendMessage

from ledgerflow.repository import LedgerRepository
from ledgerflow.workers import AnnouncementDispatcher, ReceiptDispatcher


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
        repo.post_entry(owner_id=1, chat_id=10, tg_msg_id=1, link_id="L1", kind="in", amount_tenths=100)
        err = TelegramBadRequest(method=SendMessage(chat_id=10, text="x"), message="Bad Request: chat not found")
        bot = SimpleNamespace(send_message=AsyncMock(side_effect=err), pin_chat_message=AsyncMock())
        disp = ReceiptDispatcher(repo, bot)
        assert await disp.flush_due_once() == 0
        pending, cnt = repo.list_pending_receipts(1)
        assert cnt == 0 and pending == []
    finally:
        repo.close()
