"""aiogram 3 router for Telegram Business connections and private-chat bookkeeping."""

from __future__ import annotations

import asyncio
import logging
from collections import OrderedDict
from collections.abc import Callable

from aiogram import Bot, F, Router
from aiogram.enums import ChatType, ParseMode
from aiogram.exceptions import TelegramAPIError
from aiogram.types import BusinessConnection, InputRichMessage, Message, ReplyParameters

from ledgerflow.domain import esc, fmt_money, is_excess_decimal_tx, mask_secret, parse_chat_intent
from ledgerflow.emojis import BOLT, CASH, DOWN, INFO, UP, WARN, tg_emoji
from ledgerflow.handlers import send_payment_card
from ledgerflow.repository import LedgerRepository
from ledgerflow.ui import format_tx_line
from ledgerflow.workers import BusinessLinkCache, ReceiptDispatcher

logger = logging.getLogger(__name__)


def render_statement_card(repo: LedgerRepository, owner_id: int, chat_id: int, tz_offset: int = 8) -> str:
    c = repo.get_contact(owner_id, chat_id)
    unit = repo.currency_unit
    if not c or not c.has_ledger:
        return (
            f"<h3>{tg_emoji(CASH)} 客户对账单</h3>"
            f"<blockquote>{tg_emoji(CASH)} <b>当前余额</b><br><mark><b><code>0 {esc(unit)}</code></b></mark></blockquote>"
            "<p><i>暂无记账流水</i></p>"
        )

    txs, total = repo.get_journal(owner_id, chat_id, limit=8, offset=0)
    bal_sign = "+" if c.balance_tenths > 0 else ""
    tag_line = ("  " + " ".join(f"<code>#{esc(t)}</code>" for t in c.tags)) if c.tags else ""
    summary = (
        f"<h3>{tg_emoji(CASH)} {esc(c.label)}{tag_line}</h3>"
        f"<blockquote>{tg_emoji(CASH)} <b>当前余额</b><br><mark><b><code>{bal_sign}{fmt_money(c.balance_tenths, unit)}</code></b></mark></blockquote>"
        "<table bordered striped>"
        '<tr><th>收支汇总</th><th align="right">金额</th></tr>'
        f'<tr><td>{tg_emoji(UP)} <b>累计入账</b></td><td align="right"><code>+{fmt_money(c.total_in_tenths, unit)}</code></td></tr>'
        f'<tr><td>{tg_emoji(DOWN)} <b>累计出账</b></td><td align="right"><code>-{fmt_money(c.total_out_tenths, unit)}</code></td></tr>'
        "</table>"
    )
    if not txs:
        return summary + "<p><i>暂无流水记录</i></p>"

    tx_lines = "<br>".join(format_tx_line(tx, unit, tz_offset, show_id=False) for tx in txs)
    return summary + f"<details><summary>最近 {len(txs)} 笔流水（共 {total} 笔）</summary><p>{tx_lines}</p></details>"


def create_business_router(
    repo: LedgerRepository,
    receipts: ReceiptDispatcher,
    tz_offset: int = 8,
    on_link_change: Callable[[int], None] | None = None,
    link_cache: BusinessLinkCache | None = None,
) -> Router:
    router = Router(name="business")
    profile_cache: dict[tuple[int, int], tuple[str | None, str | None, str | None]] = {}
    shared_links = link_cache or receipts.link_cache
    chat_locks: OrderedDict[tuple[int, int], asyncio.Lock] = OrderedDict()

    def get_chat_lock(key: tuple[int, int]) -> asyncio.Lock:
        lock = chat_locks.get(key)
        if lock is not None:
            chat_locks.move_to_end(key)
            return lock
        while len(chat_locks) >= 2000:
            oldest_key, oldest_lock = next(iter(chat_locks.items()))
            if oldest_lock.locked():
                break
            chat_locks.pop(oldest_key, None)
        lock = asyncio.Lock()
        chat_locks[key] = lock
        return lock

    @router.business_connection()
    async def on_business_connection(event: BusinessConnection, bot: Bot) -> None:
        if not event.user:
            return
        rights = getattr(event, "rights", None)
        can_reply = rights is None or getattr(rights, "can_reply", True) is not False
        enabled = bool(event.is_enabled) and can_reply
        repo.upsert_link(event.id, event.user.id, enabled)
        # 先通知外部失效旧缓存，再写入本次最新连接状态，避免共享缓存刚写入即被清空
        if on_link_change is not None:
            on_link_change(event.user.id)
        shared_links.set_link(event.id, event.user.id, enabled)
        logger.info(
            "Business link %s updated for owner %s (enabled=%s, can_reply=%s)",
            mask_secret(event.id),
            event.user.id,
            event.is_enabled,
            can_reply,
        )
        if enabled and repo.mark_welcomed(event.user.id):
            try:
                await bot.send_message(
                    chat_id=event.user.id,
                    parse_mode=ParseMode.HTML,
                    text=(
                        f"{tg_emoji(BOLT)} <b>木函记账已就绪</b>\n\n"
                        "在任意客户私聊中直接发送：\n"
                        "• <code>+100</code> 或 <code>+100 换U</code> — 入账（支持备注）\n"
                        "• <code>-50.5</code> 或 <code>-50.5 结款</code> — 出账\n"
                        "• <code>撤销</code>（或 <code>撤</code>）— 冲正撤销上一笔\n"
                        "• <code>/</code> 或 <code>账单</code> — 查看对账单\n"
                        "• <code>//</code> 或 <code>清账</code> — 结清归零\n"
                        "• <code>地址</code> — 发送收款卡片（自动带未结金额）\n\n"
                        "私聊本机器人发送 /start 打开财务总控台。"
                    ),
                )
            except TelegramAPIError as exc:
                logger.info("Welcome skipped for owner %s: %s", event.user.id, exc)

    @router.business_message(F.chat.type == ChatType.PRIVATE, F.text)
    async def on_business_message(message: Message, bot: Bot) -> None:
        link_id = message.business_connection_id
        if not link_id:
            return

        link_info = shared_links.get_link(link_id)
        if link_info is None:
            link_info = repo.get_link(link_id)
            if link_info is None:
                try:
                    remote = await bot.get_business_connection(link_id)
                    rights = getattr(remote, "rights", None)
                    can_reply = rights is None or getattr(rights, "can_reply", True) is not False
                    eff_enabled = bool(remote.is_enabled) and can_reply
                    repo.upsert_link(remote.id, remote.user.id, eff_enabled)
                    link_info = (remote.user.id, eff_enabled)
                except TelegramAPIError as exc:
                    logger.warning("Cannot resolve business link %s: %s", mask_secret(link_id), exc)
                    return
            shared_links.set_link(link_id, link_info[0], link_info[1])

        owner_id, enabled = link_info
        if not enabled:
            return

        chat = message.chat
        if chat.id != owner_id:
            key = (owner_id, chat.id)
            prof = (chat.username, chat.first_name, chat.last_name)
            if profile_cache.get(key) != prof:
                if len(profile_cache) >= 2000:
                    profile_cache.clear()
                repo.sync_contact_profile(owner_id, chat.id, *prof)
                profile_cache[key] = prof

        sender = message.from_user
        if not sender or sender.is_bot or sender.id != owner_id:
            return

        # 转发消息不作为记账指令处理，防止转发历史记录或他人聊天触发误记账
        if getattr(message, "forward_origin", None) is not None:
            return

        intent = parse_chat_intent(message.text)
        if intent is None:
            if is_excess_decimal_tx(message.text):
                try:
                    await bot.send_message(
                        chat_id=chat.id,
                        text=f"{tg_emoji(WARN)} 金额最多支持 1 位小数（如 <code>+10.5</code>），本次未记账，请重新输入。",
                        parse_mode=ParseMode.HTML,
                        business_connection_id=link_id,
                        reply_parameters=ReplyParameters(message_id=message.message_id, allow_sending_without_reply=True),
                    )
                except TelegramAPIError:
                    pass
            return

        # 同一客户的记账/撤销/清账/查账严格串行化，防止并发乱序
        async with get_chat_lock((owner_id, chat.id)):
            if intent.kind == "query":
                card = render_statement_card(repo, owner_id, chat.id, tz_offset)
                try:
                    await bot.send_rich_message(
                        chat_id=chat.id,
                        rich_message=InputRichMessage(html=card),
                        business_connection_id=link_id,
                        reply_parameters=ReplyParameters(message_id=message.message_id, allow_sending_without_reply=True),
                    )
                except TelegramAPIError as exc:
                    logger.warning("Failed sending statement card to %s: %s", chat.id, exc)
                return

            if intent.kind in ("in", "out"):
                try:
                    res = repo.post_entry(
                        owner_id=owner_id,
                        chat_id=chat.id,
                        tg_msg_id=message.message_id,
                        link_id=link_id,
                        kind=intent.kind,
                        amount_tenths=intent.amount_tenths,
                        note=intent.note,
                        username=chat.username,
                        first_name=chat.first_name,
                        last_name=chat.last_name,
                    )
                except OverflowError:
                    logger.warning("Ignored overflow amount for owner %s chat %s", owner_id, chat.id)
                    return
                if res.applied:
                    receipts.wake()
                return

            if intent.kind == "undo":
                res = repo.void_last_entry(
                    owner_id=owner_id,
                    chat_id=chat.id,
                    actor_id=owner_id,
                    tg_msg_id=message.message_id,
                    link_id=link_id,
                )
                if res.applied:
                    receipts.wake()
                elif res.reason == "nothing_to_void":
                    try:
                        await bot.send_message(
                            chat_id=chat.id,
                            text=f"{tg_emoji(INFO)} 暂无可撤销的有效入账/出账流水。",
                            parse_mode=ParseMode.HTML,
                            business_connection_id=link_id,
                            reply_parameters=ReplyParameters(message_id=message.message_id, allow_sending_without_reply=True),
                        )
                    except TelegramAPIError:
                        pass
                return

            if intent.kind == "settle":
                res = repo.settle_balance(
                    owner_id=owner_id,
                    chat_id=chat.id,
                    actor_id=owner_id,
                    tg_msg_id=message.message_id,
                    link_id=link_id,
                )
                if res.applied:
                    receipts.wake()
                return

            if intent.kind == "pay":
                profile = repo.get_payment_profile(owner_id)
                if not profile or not profile.address.strip():
                    try:
                        await bot.send_message(
                            chat_id=owner_id,
                            text=f"{tg_emoji(WARN)} 尚未配置收款地址，请发送 /start →「收款设置」完成配置。",
                            parse_mode=ParseMode.HTML,
                        )
                    except TelegramAPIError:
                        pass
                    return

                if intent.amount_tenths > 0:
                    due_tenths = intent.amount_tenths
                    due_label = "本次应收"
                else:
                    c = repo.get_contact(owner_id, chat.id)
                    due_tenths = -c.balance_tenths if (c and c.has_ledger and c.balance_tenths < 0) else 0
                    due_label = "本次待结"

                try:
                    await send_payment_card(
                        bot,
                        chat_id=chat.id,
                        profile=profile,
                        unit=repo.currency_unit,
                        due_tenths=due_tenths,
                        due_label=due_label,
                        business_connection_id=link_id,
                    )
                except TelegramAPIError as exc:
                    logger.warning("Failed sending payment card to %s: %s", chat.id, exc)

    return router
