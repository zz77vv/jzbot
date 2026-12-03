"""Smoke test verifying aiogram 3 Dispatcher + Business/Admin router wiring."""

from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from aiogram import Bot, Dispatcher
from aiogram.exceptions import TelegramBadRequest
from aiogram.methods import SendPhoto
from aiogram.types import Update

from ledgerflow.handlers.admin import create_admin_router
from ledgerflow.handlers.business import create_business_router, render_statement_card
from ledgerflow.repository import LedgerRepository
from ledgerflow.ui import (
    render_contact_detail_view,
    render_contact_list_view,
    render_home_view,
    render_settings_view,
    strip_button_icons,
)
from ledgerflow.workers import AnnouncementDispatcher, ReceiptDispatcher


def test_routers_wire_into_dispatcher_and_render_statement(tmp_path: Path):
    repo = LedgerRepository(tmp_path / "lf.db")
    try:
        bot = SimpleNamespace()
        receipts = ReceiptDispatcher(repo, bot)
        announcer = AnnouncementDispatcher(repo, bot)
        dp = Dispatcher()
        dp.include_router(create_business_router(repo, receipts))
        dp.include_router(create_admin_router(repo, receipts, announcer, tmp_path / "bak"))
        assert len(dp.sub_routers) == 2

        repo.upsert_link("L1", 1, True)
        repo.post_entry(owner_id=1, chat_id=20, tg_msg_id=1, link_id="L1", kind="in", amount_tenths=500, note="测试单")
        card = render_statement_card(repo, 1, 20)
        assert "50 USDT" in card
        assert "测试单" in card
        assert "<table bordered striped>" in card
        assert "<blockquote>" in card and "<mark>" in card
        assert "<details>" in card
        assert '<tg-emoji emoji-id="' in card
        assert "#1" not in card

        home_txt, home_kb = render_home_view(repo.get_dashboard(1))
        assert "木函记账" in home_txt
        assert "<table bordered striped>" in home_txt
        assert "<blockquote>" in home_txt and "<mark>" in home_txt
        assert "<th>财务指标</th>" in home_txt
        assert "客户预存" in home_txt
        assert "客户未结" in home_txt
        assert "账面净额" in home_txt
        assert '<tg-emoji emoji-id="' in home_txt
        assert home_kb.inline_keyboard[0][0].style == "success"
        assert home_kb.inline_keyboard[0][0].icon_custom_emoji_id == "5416081784641168838"
        assert home_kb.inline_keyboard[0][1].style == "danger"
        assert home_kb.inline_keyboard[1][0].style == "primary"
        assert home_kb.inline_keyboard[1][0].icon_custom_emoji_id == "5447410659077661506"
        assert any("收款设置" in b.text and b.icon_custom_emoji_id == "5402186569006210455" for row in home_kb.inline_keyboard for b in row)
        assert all("导出" not in b.text and "搜索" not in b.text for row in home_kb.inline_keyboard for b in row)

        repo.post_entry(owner_id=1, chat_id=21, tg_msg_id=2, link_id="L1", kind="out", amount_tenths=300)
        items, total, sum_bal = repo.list_contacts(1, "all", limit=10, offset=0)
        lst_txt, lst_kb = render_contact_list_view(items, total, "all", 0, 10, sum_balance=sum_bal)
        assert '<tg-emoji emoji-id="5447410659077661506">' in lst_txt
        assert any(b.icon_custom_emoji_id == "5416081784641168838" for row in lst_kb.inline_keyboard[:-1] for b in row)
        assert any(b.icon_custom_emoji_id == "5411225014148014586" for row in lst_kb.inline_keyboard[:-1] for b in row)

        stripped = strip_button_icons(home_kb)
        assert all(b.icon_custom_emoji_id is None for row in stripped.inline_keyboard for b in row)

        c = repo.get_contact(1, 20)
        txs, _ = repo.get_journal(1, 20, limit=3)
        dt_txt, dt_kb = render_contact_detail_view(c, txs, "lst:all:0")
        assert "<table bordered striped>" in dt_txt
        assert "<blockquote>" in dt_txt and "<mark>" in dt_txt
        assert "<details>" in dt_txt
        assert "#1" in dt_txt
        assert any("发收款卡" in b.text for row in dt_kb.inline_keyboard for b in row)
        assert all("撤销" not in b.text and "导出" not in b.text and "归档" not in b.text for row in dt_kb.inline_keyboard for b in row)
        assert any(b.copy_text and b.copy_text.text == "20" and b.icon_custom_emoji_id == "5271604874419647061" for row in dt_kb.inline_keyboard for b in row)

        _, cfg_kb = render_settings_view(repo.get_dashboard(1))
        assert all("归档" not in b.text for row in cfg_kb.inline_keyboard for b in row)
    finally:
        repo.close()


@pytest.mark.asyncio
async def test_admin_text_input_prompts(tmp_path: Path):
    repo = LedgerRepository(tmp_path / "lf.db")
    bot = Bot(token="123456:AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA")
    bot.session.make_request = AsyncMock(return_value=True)
    try:
        repo.upsert_link("L1", 1, True)
        repo.post_entry(owner_id=1, chat_id=20, tg_msg_id=1, link_id="L1", kind="in", amount_tenths=500)

        receipts = ReceiptDispatcher(repo, bot)
        announcer = AnnouncementDispatcher(repo, bot)
        dp = Dispatcher()
        dp.include_router(create_admin_router(repo, receipts, announcer, tmp_path / "bak"))

        def make_msg_update(uid: int, text: str, mid: int) -> Update:
            return Update.model_validate(
                {
                    "update_id": uid,
                    "message": {
                        "message_id": mid,
                        "date": 1700000000,
                        "chat": {"id": 1, "type": "private"},
                        "from": {"id": 1, "is_bot": False, "first_name": "Owner"},
                        "text": text,
                    },
                }
            )

        def make_cb_update(uid: int, data: str, mid: int) -> Update:
            return Update.model_validate(
                {
                    "update_id": uid,
                    "callback_query": {
                        "id": f"cb_{uid}",
                        "from": {"id": 1, "is_bot": False, "first_name": "Owner"},
                        "chat_instance": "ci",
                        "data": data,
                        "message": {
                            "message_id": mid,
                            "date": 1700000000,
                            "chat": {"id": 1, "type": "private"},
                            "text": "card",
                        },
                    },
                }
            )

        # Idle private text without prompt should be ignored cleanly (no NameError)
        await dp.feed_update(bot, make_msg_update(1, "你好", 10))

        # Trigger alias prompt -> set alias
        await dp.feed_update(bot, make_cb_update(2, "alias:20", 11))
        await dp.feed_update(bot, make_msg_update(3, "老客户A", 12))
        assert repo.get_contact(1, 20).alias == "老客户A"

        # Trigger tags prompt -> set tags
        await dp.feed_update(bot, make_cb_update(4, "tagset:20", 13))
        await dp.feed_update(bot, make_msg_update(5, "VIP 重点", 14))
        assert repo.get_contact(1, 20).tags == ["VIP", "重点"]

        # Trigger adjust prompt -> invalid text ignored, valid adjustment applied
        await dp.feed_update(bot, make_cb_update(6, "adj:20", 15))
        await dp.feed_update(bot, make_msg_update(7, "not_a_number", 16))
        assert repo.get_contact(1, 20).balance_tenths == 500
        await dp.feed_update(bot, make_msg_update(8, "+25.5 补差", 17))
        assert repo.get_contact(1, 20).balance_tenths == 755

        # Overflow guard in admin_adjust
        with pytest.raises(OverflowError):
            repo.admin_adjust(owner_id=1, chat_id=20, delta_tenths=9_000_000_000_000_000_000, note="overflow")
    finally:
        await bot.session.close()
        repo.close()


@pytest.mark.asyncio
async def test_payment_card_admin_and_business_triggers(tmp_path: Path):
    repo = LedgerRepository(tmp_path / "lf.db")
    bot = Bot(token="123456:AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA")
    bot.session.make_request = AsyncMock(return_value=SimpleNamespace(message_id=99))
    try:
        repo.upsert_link("L1", 1, True)
        # Customer 20 owes 64 USDT (-640 tenths)
        repo.post_entry(owner_id=1, chat_id=20, tg_msg_id=1, link_id="L1", kind="out", amount_tenths=640)

        receipts = ReceiptDispatcher(repo, bot)
        announcer = AnnouncementDispatcher(repo, bot)
        announcer.pick_live_link = AsyncMock(return_value="L1")
        dp = Dispatcher()
        dp.include_router(create_business_router(repo, receipts))
        dp.include_router(create_admin_router(repo, receipts, announcer, tmp_path / "bak"))

        def cb(uid: int, data: str, mid: int) -> Update:
            return Update.model_validate(
                {
                    "update_id": uid,
                    "callback_query": {
                        "id": f"cb_{uid}",
                        "from": {"id": 1, "is_bot": False, "first_name": "Owner"},
                        "chat_instance": "ci",
                        "data": data,
                        "message": {"message_id": mid, "date": 1700000000, "chat": {"id": 1, "type": "private"}, "text": "x"},
                    },
                }
            )

        def priv_msg(uid: int, mid: int, **extra) -> Update:
            return Update.model_validate(
                {
                    "update_id": uid,
                    "message": {
                        "message_id": mid,
                        "date": 1700000000,
                        "chat": {"id": 1, "type": "private"},
                        "from": {"id": 1, "is_bot": False, "first_name": "Owner"},
                        **extra,
                    },
                }
            )

        # Configure address (with checksum validation + two-step confirm), note, and photo in admin
        await dp.feed_update(bot, cb(1, "pay:addr", 10))
        # Invalid checksum address must be rejected before confirmation
        await dp.feed_update(bot, priv_msg(101, 101, text="TJE9CusUhfhKdPrCa5z1HfVJRWegG38LQe"))
        assert repo.get_payment_profile(1) is None

        # Valid TRC20 address generates confirmation card with pay:addr_ok:<tok>
        bot.session.make_request.reset_mock()
        await dp.feed_update(bot, priv_msg(2, 11, text="TJE9CusUhfhKdPrCa5z1HfVJRWegG38LQd"))
        assert repo.get_payment_profile(1) is None  # 未点击确认前不落库
        confirm_reqs = [c.args[1] for c in bot.session.make_request.call_args_list if type(c.args[1]).__name__ == "SendRichMessage"]
        confirm_cb = confirm_reqs[-1].reply_markup.inline_keyboard[0][0].callback_data
        assert confirm_cb.startswith("pay:addr_ok:")
        await dp.feed_update(bot, cb(102, confirm_cb, 102))

        await dp.feed_update(bot, cb(3, "pay:note", 12))
        await dp.feed_update(bot, priv_msg(4, 13, text="另也支持 @okpay 收款"))
        await dp.feed_update(bot, cb(5, "pay:photo", 14))
        await dp.feed_update(
            bot,
            priv_msg(6, 15, photo=[{"file_id": "FILE_PHOTO_1", "file_unique_id": "u1", "width": 100, "height": 100}]),
        )
        prof = repo.get_payment_profile(1)
        assert prof and prof.address == "TJE9CusUhfhKdPrCa5z1HfVJRWegG38LQd" and prof.photo_file_id == "FILE_PHOTO_1"

        # One-tap send from contact detail sends photo with due 64 USDT
        bot.session.make_request.reset_mock()
        await dp.feed_update(bot, cb(7, "pay:send:20", 16))
        send_calls = [c.args[1] for c in bot.session.make_request.call_args_list if type(c.args[1]).__name__ == "SendPhoto"]
        assert len(send_calls) == 1
        assert send_calls[0].chat_id == 20
        assert send_calls[0].photo == "FILE_PHOTO_1"
        assert "64 USDT" in send_calls[0].caption

        # Customer sending "地址" in business chat MUST NOT trigger
        bot.session.make_request.reset_mock()
        await dp.feed_update(
            bot,
            Update.model_validate(
                {
                    "update_id": 8,
                    "business_message": {
                        "business_connection_id": "L1",
                        "message_id": 201,
                        "date": 1700000000,
                        "chat": {"id": 20, "type": "private"},
                        "from": {"id": 20, "is_bot": False, "first_name": "Cust"},
                        "text": "地址",
                    },
                }
            ),
        )
        assert not [c for c in bot.session.make_request.call_args_list if type(c.args[1]).__name__ in ("SendPhoto", "SendMessage")]

        # Owner sending "地址" in business chat DOES trigger
        await dp.feed_update(
            bot,
            Update.model_validate(
                {
                    "update_id": 9,
                    "business_message": {
                        "business_connection_id": "L1",
                        "message_id": 202,
                        "date": 1700000000,
                        "chat": {"id": 20, "type": "private"},
                        "from": {"id": 1, "is_bot": False, "first_name": "Owner"},
                        "text": "地址",
                    },
                }
            ),
        )
        biz_calls = [c.args[1] for c in bot.session.make_request.call_args_list if type(c.args[1]).__name__ == "SendPhoto"]
        assert len(biz_calls) == 1
        assert biz_calls[0].business_connection_id == "L1"
        assert "64 USDT" in biz_calls[0].caption

        # Switching to another menu clears pending pay:addr prompt
        await dp.feed_update(bot, cb(10, "pay:addr", 17))
        await dp.feed_update(bot, cb(11, "rep:today", 18))
        await dp.feed_update(bot, priv_msg(12, 19, text="TNEW11111111111111111111111111111"))
        assert repo.get_payment_profile(1).address == "TJE9CusUhfhKdPrCa5z1HfVJRWegG38LQd"

        # Photo TelegramBadRequest falls back to SendMessage text payment card
        bot.session.make_request.reset_mock()
        bad_photo = TelegramBadRequest(method=SendPhoto(chat_id=20, photo="FILE_PHOTO_1"), message="Bad Request: wrong file identifier")
        bot.session.make_request.side_effect = [bad_photo, SimpleNamespace(message_id=101), True]
        await dp.feed_update(bot, cb(13, "pay:send:20", 20))
        fallback_calls = [c.args[1] for c in bot.session.make_request.call_args_list if type(c.args[1]).__name__ == "SendMessage"]
        assert len(fallback_calls) == 1
        assert fallback_calls[0].chat_id == 20
        assert "TJE9CusUhfhKdPrCa5z1HfVJRWegG38LQd" in fallback_calls[0].text

        # Expired prompt does not overwrite contact alias
        bot.session.make_request.side_effect = None
        bot.session.make_request.return_value = SimpleNamespace(message_id=99)
        await dp.feed_update(bot, cb(14, "alias:20", 21))
        import ledgerflow.handlers.admin as admin_mod
        old_ttl = admin_mod.PROMPT_TTL
        admin_mod.PROMPT_TTL = -1.0
        try:
            await dp.feed_update(bot, priv_msg(15, 22, text="误改别名"))
            assert repo.get_contact(1, 20).alias is None
        finally:
            admin_mod.PROMPT_TTL = old_ttl

        # Excess decimal input in business chat replies with warning and does not post entry
        bot.session.make_request.reset_mock()
        bot.session.make_request.side_effect = None
        await dp.feed_update(
            bot,
            Update.model_validate(
                {
                    "update_id": 16,
                    "business_message": {
                        "business_connection_id": "L1",
                        "message_id": 203,
                        "date": 1700000000,
                        "chat": {"id": 20, "type": "private"},
                        "from": {"id": 1, "is_bot": False, "first_name": "Owner"},
                        "text": "+10.25 货款",
                    },
                }
            ),
        )
        assert repo.get_contact(1, 20).balance_tenths == -640
        warn_calls = [c.args[1] for c in bot.session.make_request.call_args_list if type(c.args[1]).__name__ == "SendMessage"]
        assert len(warn_calls) == 1 and "1 位小数" in warn_calls[0].text
    finally:
        await bot.session.close()
        repo.close()


@pytest.mark.asyncio
async def test_admin_guards_invalid_callback_and_link_cache(tmp_path: Path):
    repo = LedgerRepository(tmp_path / "lf.db")
    bot = Bot(token="123456:AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA")
    bot.session.make_request = AsyncMock(return_value=SimpleNamespace(message_id=99))
    try:
        repo.upsert_link("L1", 1, True)
        repo.upsert_link("L2", 2, True)
        receipts = ReceiptDispatcher(repo, bot)
        announcer = AnnouncementDispatcher(repo, bot)
        dp = Dispatcher()
        dp.include_router(create_business_router(repo, receipts, on_link_change=announcer.invalidate_link))
        dp.include_router(create_admin_router(repo, receipts, announcer, tmp_path / "bak", admin_ids=frozenset({1})))

        def cb_as(uid: int, user_id: int, data: str, mid: int) -> Update:
            return Update.model_validate(
                {
                    "update_id": uid,
                    "callback_query": {
                        "id": f"cb_{uid}",
                        "from": {"id": user_id, "is_bot": False, "first_name": "U"},
                        "chat_instance": "ci",
                        "data": data,
                        "message": {"message_id": mid, "date": 1700000000, "chat": {"id": user_id, "type": "private"}, "text": "x"},
                    },
                }
            )

        # Non-admin does not see backup/health buttons and cannot invoke cfg:backup
        await dp.feed_update(bot, cb_as(1, 2, "cfg:menu", 10))
        edit_calls = [c.args[1] for c in bot.session.make_request.call_args_list if type(c.args[1]).__name__ == "EditMessageText"]
        assert edit_calls and "cfg:backup" not in str(edit_calls[-1].reply_markup)

        bot.session.make_request.reset_mock()
        await dp.feed_update(bot, cb_as(2, 2, "cfg:backup", 11))
        ans_calls = [c.args[1] for c in bot.session.make_request.call_args_list if type(c.args[1]).__name__ == "AnswerCallbackQuery"]
        assert ans_calls and "无权" in (ans_calls[-1].text or "")

        # Admin backup succeeds, second immediate call hits cooldown
        bot.session.make_request.reset_mock()
        await dp.feed_update(bot, cb_as(3, 1, "cfg:backup", 12))
        await dp.feed_update(bot, cb_as(4, 1, "cfg:backup", 13))
        ans_calls = [c.args[1] for c in bot.session.make_request.call_args_list if type(c.args[1]).__name__ == "AnswerCallbackQuery"]
        assert "热备份完成" in (ans_calls[0].text or "")
        assert "冷却中" in (ans_calls[1].text or "")

        # Malformed callback argument returns alert cleanly instead of crashing
        bot.session.make_request.reset_mock()
        await dp.feed_update(bot, cb_as(5, 1, "ct:notanint", 14))
        ans_calls = [c.args[1] for c in bot.session.make_request.call_args_list if type(c.args[1]).__name__ == "AnswerCallbackQuery"]
        assert ans_calls and "参数无效" in (ans_calls[-1].text or "")

        # Business link_cache avoids duplicate DB queries for repeat messages on same link_id
        orig_get_link = repo.get_link
        calls = 0

        def tracked_get_link(lid: str):
            nonlocal calls
            calls += 1
            return orig_get_link(lid)

        repo.get_link = tracked_get_link  # type: ignore[method-assign]
        for uid, mid in [(6, 101), (7, 102)]:
            await dp.feed_update(
                bot,
                Update.model_validate(
                    {
                        "update_id": uid,
                        "business_message": {
                            "business_connection_id": "L1",
                            "message_id": mid,
                            "date": 1700000000,
                            "chat": {"id": 20, "type": "private"},
                            "from": {"id": 20, "is_bot": False, "first_name": "Cust"},
                            "text": "hi",
                        },
                    }
                ),
            )
        assert calls == 1

        # Business connection update invalidates announcer._link_cache immediately
        announcer._link_cache[1] = ("L1", 9999999999.0)
        await dp.feed_update(
            bot,
            Update.model_validate(
                {
                    "update_id": 8,
                    "business_connection": {
                        "id": "L1_NEW",
                        "user": {"id": 1, "is_bot": False, "first_name": "Owner"},
                        "user_chat_id": 1,
                        "date": 1700000000,
                        "is_enabled": True,
                    },
                }
            ),
        )
        assert 1 not in announcer._link_cache

        # Long announcement with special HTML chars truncates preview safely
        repo.post_entry(owner_id=1, chat_id=20, tg_msg_id=99, link_id="L1", kind="in", amount_tenths=100)
        bot.session.make_request.reset_mock()
        await dp.feed_update(bot, cb_as(9, 1, "ann:pick:all", 15))
        long_body = "<&>" * 600  # 1800 chars, escaped would exceed 4096 if not truncated
        await dp.feed_update(
            bot,
            Update.model_validate(
                {
                    "update_id": 10,
                    "message": {
                        "message_id": 103,
                        "date": 1700000000,
                        "chat": {"id": 1, "type": "private"},
                        "from": {"id": 1, "is_bot": False, "first_name": "Owner"},
                        "text": long_body,
                    },
                }
            ),
        )
        sent_msgs = [c.args[1] for c in bot.session.make_request.call_args_list if type(c.args[1]).__name__ == "SendRichMessage"]
        assert sent_msgs and "预览已截断" in sent_msgs[-1].rich_message.html and len(sent_msgs[-1].rich_message.html) <= 4096
    finally:
        await bot.session.close()
        repo.close()


@pytest.mark.asyncio
async def test_default_empty_admin_ids_denies_system_maintenance(tmp_path: Path):
    """P1-12：admin_ids 为空时默认拒绝系统维护（fail-closed）。"""
    repo = LedgerRepository(tmp_path / "lf.db")
    bot = Bot(token="123456:AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA")
    bot.session.make_request = AsyncMock(return_value=SimpleNamespace(message_id=99))
    try:
        repo.upsert_link("L1", 1, True)
        receipts = ReceiptDispatcher(repo, bot)
        announcer = AnnouncementDispatcher(repo, bot)
        dp = Dispatcher()
        dp.include_router(create_admin_router(repo, receipts, announcer, tmp_path / "bak"))

        def cb_as(uid: int, data: str, mid: int) -> Update:
            return Update.model_validate(
                {
                    "update_id": uid,
                    "callback_query": {
                        "id": f"cb_{uid}",
                        "from": {"id": 1, "is_bot": False, "first_name": "Owner"},
                        "chat_instance": "ci",
                        "data": data,
                        "message": {"message_id": mid, "date": 1700000000, "chat": {"id": 1, "type": "private"}, "text": "x"},
                    },
                }
            )

        await dp.feed_update(bot, cb_as(1, "cfg:menu", 10))
        edits = [c.args[1] for c in bot.session.make_request.call_args_list if type(c.args[1]).__name__ == "EditMessageText"]
        assert edits and "cfg:backup" not in str(edits[-1].reply_markup) and "cfg:health" not in str(edits[-1].reply_markup)

        bot.session.make_request.reset_mock()
        await dp.feed_update(bot, cb_as(2, "cfg:health", 11))
        ans = [c.args[1] for c in bot.session.make_request.call_args_list if type(c.args[1]).__name__ == "AnswerCallbackQuery"]
        assert ans and "无权" in (ans[-1].text or "")
    finally:
        await bot.session.close()
        repo.close()


@pytest.mark.asyncio
async def test_forwarded_message_ignored_and_quick_adjust_double_click_idempotent(tmp_path: Path):
    """P1-13 & P1-14：转发消息不误记账；后台快捷调账双击与重复回调严格幂等。"""
    repo = LedgerRepository(tmp_path / "lf.db")
    bot = Bot(token="123456:AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA")
    bot.session.make_request = AsyncMock(return_value=SimpleNamespace(message_id=99))
    try:
        repo.upsert_link("L1", 1, True)
        receipts = ReceiptDispatcher(repo, bot)
        announcer = AnnouncementDispatcher(repo, bot)
        dp = Dispatcher()
        dp.include_router(create_business_router(repo, receipts))
        dp.include_router(create_admin_router(repo, receipts, announcer, tmp_path / "bak"))

        # 转发消息 "+100" 不得触发记账
        await dp.feed_update(
            bot,
            Update.model_validate(
                {
                    "update_id": 1,
                    "business_message": {
                        "business_connection_id": "L1",
                        "message_id": 501,
                        "date": 1700000000,
                        "chat": {"id": 20, "type": "private"},
                        "from": {"id": 1, "is_bot": False, "first_name": "Owner"},
                        "forward_origin": {"type": "hidden_user", "date": 1699999900, "sender_user_name": "Someone"},
                        "text": "+100",
                    },
                }
            ),
        )
        c = repo.get_contact(1, 20)
        assert c is None or not c.has_ledger

        # 正常记账 +50（重复投递相同 message_id 仅记一次）
        normal_upd = Update.model_validate(
            {
                "update_id": 2,
                "business_message": {
                    "business_connection_id": "L1",
                    "message_id": 502,
                    "date": 1700000000,
                    "chat": {"id": 20, "type": "private"},
                    "from": {"id": 1, "is_bot": False, "first_name": "Owner"},
                    "text": "+50",
                },
            }
        )
        await dp.feed_update(bot, normal_upd)
        await dp.feed_update(bot, normal_upd)
        assert repo.get_contact(1, 20).balance_tenths == 500

        # 打开后台调账面板，连续两次点击同一个 +10 快捷按钮，仅生效一次
        bot.session.make_request.reset_mock()
        await dp.feed_update(
            bot,
            Update.model_validate(
                {
                    "update_id": 3,
                    "callback_query": {
                        "id": "cb_adj_open",
                        "from": {"id": 1, "is_bot": False, "first_name": "Owner"},
                        "chat_instance": "ci",
                        "data": "adj:20",
                        "message": {"message_id": 10, "date": 1700000000, "chat": {"id": 1, "type": "private"}, "text": "x"},
                    },
                }
            ),
        )
        edits = [c.args[1] for c in bot.session.make_request.call_args_list if type(c.args[1]).__name__ == "EditMessageText"]
        qadj_cb = edits[-1].reply_markup.inline_keyboard[0][0].callback_data
        assert qadj_cb.startswith("qadj:")

        for idx in (4, 5):
            await dp.feed_update(
                bot,
                Update.model_validate(
                    {
                        "update_id": idx,
                        "callback_query": {
                            "id": f"cb_qadj_{idx}",
                            "from": {"id": 1, "is_bot": False, "first_name": "Owner"},
                            "chat_instance": "ci",
                            "data": qadj_cb,
                            "message": {"message_id": 10, "date": 1700000000, "chat": {"id": 1, "type": "private"}, "text": "x"},
                        },
                    }
                ),
            )
        # 500 + 100 = 600，绝不是 700
        assert repo.get_contact(1, 20).balance_tenths == 600

        # 文本调账完成后，旧调账卡片上的快捷按钮令牌必须同步作废，防止误触重复调账
        bot.session.make_request.reset_mock()
        await dp.feed_update(
            bot,
            Update.model_validate(
                {
                    "update_id": 6,
                    "callback_query": {
                        "id": "cb_adj_open_2",
                        "from": {"id": 1, "is_bot": False, "first_name": "Owner"},
                        "chat_instance": "ci",
                        "data": "adj:20",
                        "message": {"message_id": 11, "date": 1700000000, "chat": {"id": 1, "type": "private"}, "text": "x"},
                    },
                }
            ),
        )
        edits2 = [c.args[1] for c in bot.session.make_request.call_args_list if type(c.args[1]).__name__ == "EditMessageText"]
        stale_qadj_cb = edits2[-1].reply_markup.inline_keyboard[0][0].callback_data
        await dp.feed_update(
            bot,
            Update.model_validate(
                {
                    "update_id": 7,
                    "message": {
                        "message_id": 503,
                        "date": 1700000000,
                        "chat": {"id": 1, "type": "private"},
                        "from": {"id": 1, "is_bot": False, "first_name": "Owner"},
                        "text": "+25 文本调账",
                    },
                }
            ),
        )
        assert repo.get_contact(1, 20).balance_tenths == 850
        await dp.feed_update(
            bot,
            Update.model_validate(
                {
                    "update_id": 8,
                    "callback_query": {
                        "id": "cb_stale_qadj",
                        "from": {"id": 1, "is_bot": False, "first_name": "Owner"},
                        "chat_instance": "ci",
                        "data": stale_qadj_cb,
                        "message": {"message_id": 11, "date": 1700000000, "chat": {"id": 1, "type": "private"}, "text": "x"},
                    },
                }
            ),
        )
        assert repo.get_contact(1, 20).balance_tenths == 850

        # 收款地址修改端到端：已有截图 -> 更换新 TRC20 地址 -> 二次确认自动清除旧截图并弹窗提醒；过期令牌被拒
        repo.upsert_payment_profile(1, address="TJE9CusUhfhKdPrCa5z1HfVJRWegG38LQd", photo_file_id="OLD_QR")
        bot.session.make_request.reset_mock()
        await dp.feed_update(
            bot,
            Update.model_validate(
                {
                    "update_id": 9,
                    "callback_query": {
                        "id": "cb_pay_addr_chg",
                        "from": {"id": 1, "is_bot": False, "first_name": "Owner"},
                        "chat_instance": "ci",
                        "data": "pay:addr",
                        "message": {"message_id": 12, "date": 1700000000, "chat": {"id": 1, "type": "private"}, "text": "x"},
                    },
                }
            ),
        )
        await dp.feed_update(
            bot,
            Update.model_validate(
                {
                    "update_id": 10,
                    "message": {
                        "message_id": 504,
                        "date": 1700000000,
                        "chat": {"id": 1, "type": "private"},
                        "from": {"id": 1, "is_bot": False, "first_name": "Owner"},
                        "text": "TR7NHqjeKQxGTCi8q8ZY4pL8otSzgjLj6t",
                    },
                }
            ),
        )
        confirm_sends = [c.args[1] for c in bot.session.make_request.call_args_list if type(c.args[1]).__name__ == "SendRichMessage"]
        assert "自动清除旧截图" in confirm_sends[-1].rich_message.html
        ok_cb = confirm_sends[-1].reply_markup.inline_keyboard[0][0].callback_data
        bot.session.make_request.reset_mock()
        await dp.feed_update(
            bot,
            Update.model_validate(
                {
                    "update_id": 11,
                    "callback_query": {
                        "id": "cb_pay_addr_ok",
                        "from": {"id": 1, "is_bot": False, "first_name": "Owner"},
                        "chat_instance": "ci",
                        "data": ok_cb,
                        "message": {"message_id": 13, "date": 1700000000, "chat": {"id": 1, "type": "private"}, "text": "x"},
                    },
                }
            ),
        )
        prof_after = repo.get_payment_profile(1)
        assert prof_after and prof_after.address == "TR7NHqjeKQxGTCi8q8ZY4pL8otSzgjLj6t" and prof_after.photo_file_id is None
        ans_calls = [c.args[1] for c in bot.session.make_request.call_args_list if type(c.args[1]).__name__ == "AnswerCallbackQuery"]
        assert ans_calls and "自动清除原截图" in (ans_calls[-1].text or "") and ans_calls[-1].show_alert is True

        # 过期令牌再次提交必须被拒
        bot.session.make_request.reset_mock()
        await dp.feed_update(
            bot,
            Update.model_validate(
                {
                    "update_id": 12,
                    "callback_query": {
                        "id": "cb_pay_addr_expired",
                        "from": {"id": 1, "is_bot": False, "first_name": "Owner"},
                        "chat_instance": "ci",
                        "data": "pay:addr_ok:expiredtok",
                        "message": {"message_id": 13, "date": 1700000000, "chat": {"id": 1, "type": "private"}, "text": "x"},
                    },
                }
            ),
        )
        ans_exp = [c.args[1] for c in bot.session.make_request.call_args_list if type(c.args[1]).__name__ == "AnswerCallbackQuery"]
        assert ans_exp and "过期或无效" in (ans_exp[-1].text or "")

        # 共享缓存验证：business_connection 更新后保留新连接缓存，同时失效 owner_live
        from ledgerflow.workers import BusinessLinkCache

        shared_cache = BusinessLinkCache()
        shared_cache.set_live_link(1, "L1")
        r2 = ReceiptDispatcher(repo, bot, link_cache=shared_cache)
        dp2 = Dispatcher()
        dp2.include_router(create_business_router(repo, r2, on_link_change=shared_cache.invalidate_owner, link_cache=shared_cache))
        await dp2.feed_update(
            bot,
            Update.model_validate(
                {
                    "update_id": 13,
                    "business_connection": {
                        "id": "L_FRESH",
                        "user": {"id": 1, "is_bot": False, "first_name": "Owner"},
                        "user_chat_id": 1,
                        "date": 1700000000,
                        "is_enabled": True,
                    },
                }
            ),
        )
        assert shared_cache.get_link("L_FRESH") == (1, True)
        assert shared_cache.get_live_link(1) is None
    finally:
        await bot.session.close()
        repo.close()
