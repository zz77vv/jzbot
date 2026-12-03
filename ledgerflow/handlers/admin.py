"""aiogram 3 private-chat admin console powered by the LedgerFlow private-bank UI."""

from __future__ import annotations

import asyncio
import logging
import secrets
import time
from collections import OrderedDict
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path

from aiogram import Bot, F, Router
from aiogram.enums import ChatType, ParseMode
from aiogram.exceptions import TelegramAPIError, TelegramBadRequest, TelegramForbiddenError
from aiogram.filters import CommandStart
from aiogram.types import CallbackQuery, InlineKeyboardMarkup, InputRichMessage, Message

from ledgerflow.domain import address_checksum_parts, esc, fmt_money, parse_chat_intent, validate_payment_address
from ledgerflow.emojis import ANNOUNCE, CHAT, CLIP, EDIT, HOME, NO, OK, PAY, TAG, TRASH, WARN, tg_emoji
from ledgerflow.handlers import send_payment_card
from ledgerflow.repository import LedgerRepository
from ledgerflow.ui import (
    btn,
    btn_danger,
    btn_success,
    render_announce_picker_view,
    render_announce_status_view,
    render_contact_detail_view,
    render_contact_list_view,
    render_history_view,
    render_home_view,
    render_payment_settings_view,
    render_receipts_view,
    render_report_view,
    render_settings_view,
    strip_button_icons,
)
from ledgerflow.workers import AnnouncementDispatcher, ReceiptDispatcher, prune_backup_files

logger = logging.getLogger(__name__)

PAGE_SIZE = 10
CONFIRM_TTL = 300.0
PROMPT_TTL = 300.0
MAX_TOKENS = 256
MAX_TOKENS_PER_OWNER = 4
MAX_STATE_ENTRIES = 1000
BACKUP_COOLDOWN = 60.0
MAX_ANNOUNCE_UTF16 = 2000
MAX_ANNOUNCE_TARGETS = 1000


@dataclass(frozen=True)
class SettleToken:
    owner_id: int
    chat_id: int
    expected_balance: int
    expected_tx_count: int
    created_at: float


@dataclass(frozen=True)
class PayAddrToken:
    owner_id: int
    network: str
    new_address: str
    old_address: str
    had_photo: bool
    created_at: float


@dataclass(frozen=True)
class AdjustToken:
    owner_id: int
    chat_id: int
    created_at: float


@dataclass
class PendingPrompt:
    kind: str  # "alias" | "tags" | "adjust" | "announce_body" | "pay_addr" | "pay_photo" | "pay_note"
    target_chat_id: int = 0
    extra: str = ""
    created_at: float = field(default_factory=time.monotonic)


@dataclass
class AnnounceDraft:
    target_key: str
    target_label: str
    body_text: str
    chat_ids: list[int]
    created_at: float


def _utf16_len(s: str) -> int:
    return len(s.encode("utf-16-le")) // 2


def _format_target_desc(target_key: str) -> str:
    labels = {
        "all": "全部有账本客户",
        "positive": "预存客户（余额 > 0）",
        "non_negative": "非负余额客户（含零）",
        "debt": "未结客户（余额 < 0）",
    }
    if target_key in labels:
        return labels[target_key]
    if target_key.startswith("tag:"):
        return f"标签 #{target_key[4:]}"
    return target_key


def create_admin_router(
    repo: LedgerRepository,
    receipts: ReceiptDispatcher,
    announcer: AnnouncementDispatcher,
    backup_dir: Path,
    tz_offset: int = 8,
    admin_ids: frozenset[int] = frozenset(),
    backup_mirror_dir: Path | None = None,
    backup_keep: int = 10,
) -> Router:
    router = Router(name="admin")
    prompts: OrderedDict[int, PendingPrompt] = OrderedDict()
    last_list_cb: OrderedDict[int, str] = OrderedDict()
    settle_tokens: OrderedDict[str, SettleToken] = OrderedDict()
    pay_addr_tokens: OrderedDict[str, PayAddrToken] = OrderedDict()
    adjust_tokens: OrderedDict[str, AdjustToken] = OrderedDict()
    ann_drafts: OrderedDict[int, AnnounceDraft] = OrderedDict()
    owner_locks: OrderedDict[int, asyncio.Lock] = OrderedDict()
    seen_cb_ids: OrderedDict[str, float] = OrderedDict()
    last_backup_at = 0.0

    def is_sys_admin(owner_id: int) -> bool:
        # 严格最小权限：仅显式配置在 LEDGERFLOW_ADMIN_IDS 中的系统管理员允许执行全局维护操作
        return owner_id in admin_ids

    def get_owner_lock(owner_id: int) -> asyncio.Lock:
        lock = owner_locks.get(owner_id)
        if lock is not None:
            owner_locks.move_to_end(owner_id)
            return lock
        while len(owner_locks) >= MAX_STATE_ENTRIES:
            oldest_k, oldest_lock = next(iter(owner_locks.items()))
            if oldest_lock.locked():
                break
            owner_locks.pop(oldest_k, None)
        lock = asyncio.Lock()
        owner_locks[owner_id] = lock
        return lock

    def _prune_token_dict(store: OrderedDict[str, object], owner_id: int | None = None) -> None:
        now = time.monotonic()
        for k in [k for k, v in store.items() if now - getattr(v, "created_at", 0.0) > CONFIRM_TTL]:
            store.pop(k, None)
        if owner_id is not None:
            owner_keys = [k for k, v in store.items() if getattr(v, "owner_id", None) == owner_id]
            for k in owner_keys[: max(0, len(owner_keys) - (MAX_TOKENS_PER_OWNER - 1))]:
                store.pop(k, None)
        while len(store) > MAX_TOKENS:
            store.popitem(last=False)

    def prune_state() -> None:
        now = time.monotonic()
        for k in [k for k, v in prompts.items() if now - v.created_at > PROMPT_TTL]:
            prompts.pop(k, None)
        for k in [k for k, v in ann_drafts.items() if now - v.created_at > CONFIRM_TTL]:
            ann_drafts.pop(k, None)
        for k in [k for k, ts in seen_cb_ids.items() if now - ts > CONFIRM_TTL]:
            seen_cb_ids.pop(k, None)
        for d in (prompts, last_list_cb, ann_drafts, seen_cb_ids):
            while len(d) > MAX_STATE_ENTRIES:
                d.popitem(last=False)

    def prune_tokens(owner_id: int | None = None) -> None:
        _prune_token_dict(settle_tokens, owner_id)
        _prune_token_dict(pay_addr_tokens, owner_id)
        _prune_token_dict(adjust_tokens, owner_id)

    def get_active_prompt(owner_id: int) -> PendingPrompt | None:
        prompt = prompts.get(owner_id)
        if prompt is None:
            return None
        if time.monotonic() - prompt.created_at > PROMPT_TTL:
            prompts.pop(owner_id, None)
            return None
        return prompt

    async def render_home(owner_id: int) -> tuple[str, InlineKeyboardMarkup]:
        stats = await asyncio.to_thread(repo.get_dashboard, owner_id, tz_offset)
        return render_home_view(stats, repo.currency_unit)

    async def render_settings(owner_id: int) -> tuple[str, InlineKeyboardMarkup]:
        stats = await asyncio.to_thread(repo.get_dashboard, owner_id, tz_offset)
        return render_settings_view(stats, is_admin=is_sys_admin(owner_id))

    def render_contact_card(owner_id: int, chat_id: int) -> tuple[str, InlineKeyboardMarkup]:
        c = repo.get_contact(owner_id, chat_id)
        if not c:
            return (f"{tg_emoji(WARN)} <b>客户不存在</b>", InlineKeyboardMarkup(inline_keyboard=[[btn("返回首页", "home", icon=HOME)]]))
        recent, _ = repo.get_journal(owner_id, chat_id, limit=3, offset=0)
        back_cb = last_list_cb.get(owner_id, "lst:all:0")
        return render_contact_detail_view(c, recent, back_cb, repo.currency_unit, tz_offset)

    def _is_icon_rejected(exc: TelegramBadRequest) -> bool:
        msg = str(exc).lower()
        return any(k in msg for k in ("icon", "emoji", "premium", "forbidden"))

    async def send_html(message: Message, text: str, kb: InlineKeyboardMarkup) -> None:
        rich = InputRichMessage(html=text)
        try:
            await message.bot.send_rich_message(chat_id=message.chat.id, rich_message=rich, reply_markup=kb)
        except TelegramBadRequest as exc:
            if _is_icon_rejected(exc):
                logger.warning("Button custom emoji rejected on send, falling back: %s", exc)
                await message.bot.send_rich_message(chat_id=message.chat.id, rich_message=rich, reply_markup=strip_button_icons(kb))
            else:
                raise

    async def safe_edit(cb: CallbackQuery, text: str, kb: InlineKeyboardMarkup, *, answer: bool = True) -> None:
        if answer:
            await cb.answer()
        if cb.message:
            rich = InputRichMessage(html=text)
            try:
                await cb.message.edit_text(rich_message=rich, reply_markup=kb)
            except TelegramBadRequest as exc:
                low = str(exc).lower()
                if "message is not modified" in low:
                    return
                if _is_icon_rejected(exc):
                    logger.warning("Button custom emoji rejected on edit, falling back: %s", exc)
                    try:
                        await cb.message.edit_text(rich_message=rich, reply_markup=strip_button_icons(kb))
                    except TelegramBadRequest as exc2:
                        if "message is not modified" not in str(exc2).lower():
                            raise
                    return
                raise

    async def locate_contact(bot: Bot, owner_id: int, chat_id: int) -> tuple[bool, str]:
        link_id = await announcer.pick_live_link(owner_id)
        if not link_id:
            return (False, "未找到可用的 Business 连接")
        try:
            await bot.send_message(chat_id=chat_id, text=".", business_connection_id=link_id, disable_notification=True)
            return (True, "已发送静默定位点号")
        except (TelegramBadRequest, TelegramForbiddenError) as exc:
            low = str(exc).lower()
            if "business" in low or "connection" in low:
                announcer.invalidate_link(owner_id)
            return (False, f"定位失败：{exc}")
        except TelegramAPIError as exc:
            return (False, f"定位失败：{exc}")

    # ------------------------------------------------------------------
    # Handlers
    # ------------------------------------------------------------------

    @router.message(CommandStart(), F.chat.type == ChatType.PRIVATE)
    async def on_start(message: Message) -> None:
        if not message.from_user or not repo.is_owner(message.from_user.id):
            await message.answer("请先在 Telegram Business 设置中连接本机器人，再发送 /start 进入财务总控台。")
            return
        prompts.pop(message.from_user.id, None)
        text, kb = await render_home(message.from_user.id)
        await send_html(message, text, kb)

    @router.message(F.chat.type == ChatType.PRIVATE, F.photo)
    async def on_photo_input(message: Message) -> None:
        if not message.from_user or not message.photo:
            return
        owner_id = message.from_user.id
        if not repo.is_owner(owner_id):
            return
        async with get_owner_lock(owner_id):
            prompt = get_active_prompt(owner_id)
            if not prompt or prompt.kind != "pay_photo":
                return
            prompts.pop(owner_id, None)
            file_id = message.photo[-1].file_id
            profile = repo.upsert_payment_profile(owner_id, photo_file_id=file_id)
            text, kb = render_payment_settings_view(profile)
            await send_html(message, f"<p><i>已保存收款截图</i></p>{text}", kb)

    @router.message(F.chat.type == ChatType.PRIVATE, F.text)
    async def on_text_input(message: Message) -> None:
        if not message.from_user or not message.text:
            return
        owner_id = message.from_user.id
        if not repo.is_owner(owner_id):
            return
        raw = message.text.strip()
        async with get_owner_lock(owner_id):
            prompt = get_active_prompt(owner_id)
            if prompt is None:
                return

            if prompt.kind == "alias":
                prompts.pop(owner_id, None)
                val = None if raw in ("清除", "删除", "-") else raw
                repo.set_alias(owner_id, prompt.target_chat_id, val)
                text, kb = render_contact_card(owner_id, prompt.target_chat_id)
                await send_html(message, text, kb)
                return

            if prompt.kind == "tags":
                prompts.pop(owner_id, None)
                tags = [] if raw in ("清除", "清空", "-") else [t for t in raw.replace("，", ",").replace(" ", ",").split(",") if t.strip()]
                repo.set_tags(owner_id, prompt.target_chat_id, tags)
                text, kb = render_contact_card(owner_id, prompt.target_chat_id)
                await send_html(message, text, kb)
                return

            if prompt.kind == "adjust":
                intent = parse_chat_intent(raw)
                if not intent or intent.kind not in ("in", "out"):
                    await message.answer("格式错误，请输入如 <code>+50 补差</code> 或 <code>-20 扣费</code>：", parse_mode=ParseMode.HTML)
                    return
                prompts.pop(owner_id, None)
                # 文本调账生效时作废同客户未使用的快捷调账按钮令牌，防止误触旧消息按钮重复调账
                for tok_k in [
                    k for k, v in adjust_tokens.items() if v.owner_id == owner_id and v.chat_id == prompt.target_chat_id
                ]:
                    adjust_tokens.pop(tok_k, None)
                delta = intent.amount_tenths if intent.kind == "in" else -intent.amount_tenths
                try:
                    repo.admin_adjust(owner_id=owner_id, chat_id=prompt.target_chat_id, delta_tenths=delta, note=intent.note or "后台调账")
                except OverflowError:
                    await message.answer("金额超出安全范围，请重新输入。")
                    return
                text, kb = render_contact_card(owner_id, prompt.target_chat_id)
                await send_html(message, f"<p><i>已记录后台调账</i></p>{text}", kb)
                return

            if prompt.kind == "announce_body":
                if not message.text.strip() or _utf16_len(message.text) > MAX_ANNOUNCE_UTF16:
                    await message.answer("通知正文不能为空，且不能超过 2000 字符，请重新输入。")
                    return
                prompts.pop(owner_id, None)
                targets = await asyncio.to_thread(repo.select_announcement_targets, owner_id, prompt.extra)
                if not targets:
                    await message.answer("该范围内没有可发送的客户。")
                    return
                if len(targets) > MAX_ANNOUNCE_TARGETS:
                    await message.answer(f"目标人数超过上限（最多 {MAX_ANNOUNCE_TARGETS} 人）。")
                    return
                draft = AnnounceDraft(
                    target_key=prompt.extra,
                    target_label=_format_target_desc(prompt.extra),
                    body_text=message.text,
                    chat_ids=[c.chat_id for c in targets],
                    created_at=time.monotonic(),
                )
                prune_state()
                ann_drafts[owner_id] = draft
                top5 = "、".join(esc(c.label) for c in targets[:5])
                preview_body = message.text[:600] + ("…（预览已截断）" if len(message.text) > 600 else "")
                preview = (
                    f"<h3>{tg_emoji(ANNOUNCE)} 定向通知预览 · 5 分钟内有效</h3>"
                    f"<table><tr><td><b>目标人数</b></td><td><b><code>{len(targets)}</code></b> 人</td></tr>"
                    f"<tr><td><b>前 5 位</b></td><td>{top5}</td></tr></table>"
                    f"<p><b>正文内容</b><br>{esc(preview_body)}</p>"
                )
                kb = InlineKeyboardMarkup(
                    inline_keyboard=[[btn_success("确认发送", "ann:confirm", icon=OK), btn_danger("取消", "home", icon=NO)]]
                )
                await send_html(message, preview, kb)
                return

            if prompt.kind == "pay_addr":
                cur_prof = repo.get_payment_profile(owner_id)
                network = cur_prof.network if cur_prof else "TRC20"
                valid, err_msg = validate_payment_address(raw, network)
                if not valid:
                    await message.answer(f"收款地址校验失败：{err_msg}，请重新发送：")
                    return
                prompts.pop(owner_id, None)
                old_addr = cur_prof.address.strip() if cur_prof else ""
                had_photo = bool(cur_prof and cur_prof.photo_file_id)
                prune_tokens(owner_id)
                tok = secrets.token_hex(6)
                pay_addr_tokens[tok] = PayAddrToken(
                    owner_id=owner_id,
                    network=network,
                    new_address=raw,
                    old_address=old_addr,
                    had_photo=had_photo,
                    created_at=time.monotonic(),
                )
                head, mid, tail = address_checksum_parts(raw)
                rows_html = (
                    f"<tr><td><b>网络</b></td><td><code>{esc(network)}</code></td></tr>"
                    f"<tr><td><b>原地址</b></td><td>{f'<code>{esc(old_addr)}</code>' if old_addr else '<i>未设置</i>'}</td></tr>"
                    f"<tr><td><b>新地址</b></td><td><u><b><code>{esc(raw)}</code></b></u></td></tr>"
                    f"<tr><td><b>核对码</b></td><td><code>{esc(head)}</code> / <code>{esc(mid)}</code> / <code>{esc(tail)}</code></td></tr>"
                )
                warn_photo = (
                    "<p><b>⚠️ 检测到已上传旧收款截图</b>：确认修改地址后将自动清除旧截图，避免旧二维码与新地址不一致，请随后重新上传对应截图。</p>"
                    if (had_photo and old_addr != raw)
                    else ""
                )
                confirm_text = (
                    f"<h3>{tg_emoji(WARN)} 确认更新收款地址 · 5 分钟内有效</h3>"
                    f"<table>{rows_html}</table>{warn_photo}"
                )
                kb = InlineKeyboardMarkup(
                    inline_keyboard=[[btn_danger("确认更新地址", f"pay:addr_ok:{tok}", icon=OK), btn("取消", "pay:menu", icon=NO)]]
                )
                await send_html(message, confirm_text, kb)
                return

            if prompt.kind == "pay_note":
                prompts.pop(owner_id, None)
                val = "" if raw in ("清除", "清空", "-") else raw[:200]
                profile = repo.upsert_payment_profile(owner_id, footer_note=val)
                text, kb = render_payment_settings_view(profile)
                await send_html(message, f"<p><i>已更新底部说明</i></p>{text}", kb)
                return

            if prompt.kind == "pay_photo":
                await message.answer("请直接发送一张钱包截图图片（不要以文件形式发送），或点击取消。")

    async def handle_contact_cb(cb: CallbackQuery, bot: Bot, owner_id: int, act: str, parts: list[str]) -> bool:
        if act == "lst" and len(parts) >= 3:
            page = max(0, int(parts[-1]))
            mode = ":".join(parts[1:-1])
            prune_state()
            last_list_cb[owner_id] = f"lst:{mode}:{page}"
            items, total, sum_bal = await asyncio.to_thread(
                repo.list_contacts, owner_id, mode, PAGE_SIZE, page * PAGE_SIZE, tz_offset
            )
            text, kb = render_contact_list_view(items, total, mode, page, PAGE_SIZE, repo.currency_unit, sum_bal)
            await safe_edit(cb, text, kb)
            return True

        if act == "tags":
            tags = [t for t in repo.list_owner_tags(owner_id) if len(f"lst:tag:{t}:0".encode("utf-8")) <= 64]
            if not tags:
                await cb.answer("尚未设置任何客户标签，请先进入客户详情页添加。", show_alert=True)
                return True
            rows = []
            for i in range(0, len(tags), 2):
                rows.append([btn(f"#{t}", f"lst:tag:{t}:0", icon=TAG) for t in tags[i : i + 2]])
            rows.append([btn("返回首页", "home", icon=HOME)])
            await safe_edit(cb, f"{tg_emoji(TAG)} <b>按标签筛选客户</b>\n\n<blockquote>选择一个标签查看对应分组：</blockquote>", InlineKeyboardMarkup(inline_keyboard=rows))
            return True

        if act == "ct" and len(parts) == 2:
            text, kb = render_contact_card(owner_id, int(parts[1]))
            await safe_edit(cb, text, kb)
            return True

        if act == "hist" and len(parts) == 3:
            cid = int(parts[1])
            page = max(0, int(parts[2]))
            c = repo.get_contact(owner_id, cid)
            txs, total = repo.get_journal(owner_id, cid, limit=PAGE_SIZE, offset=page * PAGE_SIZE)
            text, kb = render_history_view(c, cid, txs, total, page, PAGE_SIZE, repo.currency_unit, tz_offset)
            await safe_edit(cb, text, kb)
            return True

        if act == "alias" and len(parts) == 2:
            cid = int(parts[1])
            prune_state()
            prompts[owner_id] = PendingPrompt(kind="alias", target_chat_id=cid)
            await safe_edit(
                cb,
                f"{tg_emoji(EDIT)} <b>设置客户别名</b>\n\n<blockquote>请直接发送自定义别名（发送 <code>清除</code> 可恢复原名）：</blockquote>",
                InlineKeyboardMarkup(inline_keyboard=[[btn("取消", f"ct:{cid}", icon=NO)]]),
            )
            return True

        if act == "tagset" and len(parts) == 2:
            cid = int(parts[1])
            prune_state()
            prompts[owner_id] = PendingPrompt(kind="tags", target_chat_id=cid)
            await safe_edit(
                cb,
                f"{tg_emoji(TAG)} <b>设置客户标签</b>\n\n<blockquote>发送标签名，多个标签用空格或逗号分隔（如 <code>VIP 重点</code>；发送 <code>清空</code> 移除）：</blockquote>",
                InlineKeyboardMarkup(inline_keyboard=[[btn("取消", f"ct:{cid}", icon=NO)]]),
            )
            return True

        if act == "adj" and len(parts) == 2:
            cid = int(parts[1])
            prune_state()
            prune_tokens(owner_id)
            prompts[owner_id] = PendingPrompt(kind="adjust", target_chat_id=cid)
            adj_tok = secrets.token_hex(6)
            adjust_tokens[adj_tok] = AdjustToken(owner_id=owner_id, chat_id=cid, created_at=time.monotonic())
            await safe_edit(
                cb,
                f"{tg_emoji(EDIT)} <b>后台调账</b>\n\n<blockquote>点击下方快捷金额，或直接发送调账金额与备注（如 <code>+50 补差</code> / <code>-20 扣费</code>；仅内部记账不发客户回执）：</blockquote>",
                InlineKeyboardMarkup(
                    inline_keyboard=[
                        [
                            btn_success("+10", f"qadj:{adj_tok}:100"),
                            btn_success("+50", f"qadj:{adj_tok}:500"),
                            btn_success("+100", f"qadj:{adj_tok}:1000"),
                        ],
                        [
                            btn_danger("-10", f"qadj:{adj_tok}:-100"),
                            btn_danger("-50", f"qadj:{adj_tok}:-500"),
                            btn_danger("-100", f"qadj:{adj_tok}:-1000"),
                        ],
                        [btn("取消", f"ct:{cid}", icon=NO)],
                    ]
                ),
            )
            return True

        if act == "qadj" and len(parts) == 3:
            prune_tokens()
            tok_item = adjust_tokens.pop(parts[1], None)
            if not tok_item or tok_item.owner_id != owner_id:
                await cb.answer("快捷调账按钮已使用或过期，请重新进入", show_alert=True)
                return True
            cid = tok_item.chat_id
            delta = int(parts[2])
            if delta == 0:
                await cb.answer("无效金额", show_alert=True)
                return True
            try:
                res = repo.admin_adjust(owner_id=owner_id, chat_id=cid, delta_tenths=delta, note="后台快捷调账")
            except OverflowError:
                await cb.answer("金额超出安全范围", show_alert=True)
                return True
            if not res.applied:
                await cb.answer("客户不存在", show_alert=True)
                return True
            await cb.answer(f"已调账 {'+' if delta > 0 else ''}{fmt_money(delta, repo.currency_unit)}")
            text, kb = render_contact_card(owner_id, cid)
            await safe_edit(cb, text, kb, answer=False)
            return True

        if act == "loc" and len(parts) == 2:
            ok, msg = await locate_contact(bot, owner_id, int(parts[1]))
            await cb.answer(msg, show_alert=not ok)
            return True

        if act == "stl_ask" and len(parts) == 2:
            cid = int(parts[1])
            c = repo.get_contact(owner_id, cid)
            if not c or not c.has_ledger:
                await cb.answer("账本不存在", show_alert=True)
                return True
            if c.balance_tenths == 0:
                await cb.answer("当前余额已为 0", show_alert=True)
                return True
            prune_tokens(owner_id)
            tok = secrets.token_hex(6)
            settle_tokens[tok] = SettleToken(owner_id, cid, c.balance_tenths, c.tx_count, time.monotonic())
            bal_sign = "+" if c.balance_tenths > 0 else ""
            await safe_edit(
                cb,
                (
                    f"{tg_emoji(WARN)} <b>确认结清归零</b>\n\n"
                    f"<blockquote>客户　<b>{esc(c.label)}</b>\n"
                    f"当前余额　<b><code>{bal_sign}{fmt_money(c.balance_tenths, repo.currency_unit)}</code></b>\n"
                    "<i>仅后台结清留审计记录，不向客户发送回执（5 分钟有效）。</i></blockquote>"
                ),
                InlineKeyboardMarkup(
                    inline_keyboard=[[btn_danger("确认归零", f"stl_do:{tok}", icon=TRASH), btn("取消", f"ct:{cid}", icon=NO)]]
                ),
            )
            return True

        if act == "stl_do" and len(parts) == 2:
            prune_tokens()
            item = settle_tokens.pop(parts[1], None)
            if not item or item.owner_id != owner_id:
                await cb.answer("确认已过期或无效", show_alert=True)
                return True
            res = repo.settle_balance(
                owner_id=owner_id,
                chat_id=item.chat_id,
                actor_id=owner_id,
                expected_balance=item.expected_balance,
                expected_tx_count=item.expected_tx_count,
            )
            if res.applied:
                await cb.answer("已结清归零")
            elif res.reason == "stale":
                await cb.answer("期间账本有新变动，请重新确认", show_alert=True)
            else:
                await cb.answer("余额已为 0", show_alert=True)
            text, kb = render_contact_card(owner_id, item.chat_id)
            await safe_edit(cb, text, kb, answer=False)
            return True

        return False

    async def handle_settings_cb(cb: CallbackQuery, owner_id: int, act: str, parts: list[str]) -> bool:
        nonlocal last_backup_at
        if act == "rep" and len(parts) == 2 and parts[1] in ("today", "week", "month", "all"):
            rep = await asyncio.to_thread(repo.get_financial_report, owner_id, parts[1], tz_offset)  # type: ignore[arg-type]
            text, kb = render_report_view(rep, repo.currency_unit)
            await safe_edit(cb, text, kb)
            return True

        if act == "cfg" and len(parts) == 2:
            sub = parts[1]
            if sub == "menu":
                text, kb = await render_settings(owner_id)
                await safe_edit(cb, text, kb)
                return True
            if sub == "pin":
                val = repo.toggle_auto_pin(owner_id)
                await cb.answer(f"自动置顶已{'开启' if val else '关闭'}")
                text, kb = await render_settings(owner_id)
                await safe_edit(cb, text, kb, answer=False)
                return True
            if sub == "health":
                if not is_sys_admin(owner_id):
                    await cb.answer("无权执行系统维护操作", show_alert=True)
                    return True
                ok, fk, issues = await asyncio.to_thread(repo.health_check_detailed)
                if ok and fk == 0 and not issues:
                    msg = "数据库体检通过（quick_check=ok，外键=0，账务一致）"
                else:
                    brief = f"；首条：{issues[0][:60]}" if issues else ""
                    msg = f"体检异常（ok={ok}, fk={fk}, 账务异常={len(issues)}{brief}）"
                await cb.answer(msg[:195], show_alert=True)
                return True
            if sub == "backup":
                if not is_sys_admin(owner_id):
                    await cb.answer("无权执行系统维护操作", show_alert=True)
                    return True
                now_mono = time.monotonic()
                if now_mono - last_backup_at < BACKUP_COOLDOWN:
                    await cb.answer("热备份冷却中，请稍后再试", show_alert=True)
                    return True
                ts = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
                dest = backup_dir / f"jzbot-hot-{ts}.db"
                try:
                    await asyncio.to_thread(repo.hot_backup, dest, mirror_dir=backup_mirror_dir, verify=True)
                    last_backup_at = time.monotonic()
                    prune_backup_files(backup_dir, "jzbot-hot-*.db", backup_keep)
                    if backup_mirror_dir is not None:
                        prune_backup_files(backup_mirror_dir, "jzbot-hot-*.db", backup_keep)
                    await cb.answer(f"热备份完成并校验通过：{dest.name}", show_alert=True)
                except Exception as exc:
                    logger.exception("Hot backup failed")
                    await cb.answer(f"备份失败：{exc}", show_alert=True)
                return True

        if act == "rcpt" and len(parts) == 2:
            page = max(0, int(parts[1]))
            items, total = repo.list_pending_receipts(owner_id, limit=PAGE_SIZE, offset=page * PAGE_SIZE)
            text, kb = render_receipts_view(items, total, page, PAGE_SIZE)
            await safe_edit(cb, text, kb)
            return True

        if act == "rcpt_retry":
            cnt = repo.retry_pending_receipts(owner_id)
            if cnt:
                receipts.wake()
            await cb.answer(f"已触发立即重试（{cnt} 条）" if cnt else "当前无待发回执")
            text, kb = await render_settings(owner_id)
            await safe_edit(cb, text, kb, answer=False)
            return True

        if act == "rcpt_del" and len(parts) == 3:
            rid = int(parts[1])
            page = max(0, int(parts[2]))
            ok = repo.discard_receipt(owner_id, rid)
            await cb.answer(f"已忽略回执 #{rid}" if ok else "回执不存在或已发送")
            items, total = repo.list_pending_receipts(owner_id, limit=PAGE_SIZE, offset=page * PAGE_SIZE)
            if not items and page > 0:
                page -= 1
                items, total = repo.list_pending_receipts(owner_id, limit=PAGE_SIZE, offset=page * PAGE_SIZE)
            text, kb = render_receipts_view(items, total, page, PAGE_SIZE)
            await safe_edit(cb, text, kb, answer=False)
            return True

        return False

    async def handle_announce_cb(cb: CallbackQuery, owner_id: int, parts: list[str]) -> bool:
        sub = parts[1]
        if sub == "menu":
            latest = repo.get_latest_announcement(owner_id)
            if latest:
                text, kb = render_announce_status_view(
                    latest.id,
                    latest.status,
                    latest.target_desc,
                    repo.get_announcement_counts(latest.id),
                    allow_new=latest.status in ("done", "cancelled"),
                )
                await safe_edit(cb, text, kb)
                return True
            text, kb = render_announce_picker_view(repo.list_owner_tags(owner_id))
            await safe_edit(cb, text, kb)
            return True
        if sub == "new":
            text, kb = render_announce_picker_view(repo.list_owner_tags(owner_id))
            await safe_edit(cb, text, kb)
            return True
        if sub == "pick" and len(parts) >= 3:
            tkey = ":".join(parts[2:])
            prune_state()
            prompts[owner_id] = PendingPrompt(kind="announce_body", extra=tkey)
            await safe_edit(
                cb,
                f"{tg_emoji(ANNOUNCE)} <b>输入通知正文</b>\n\n<blockquote>目标范围：<code>{esc(_format_target_desc(tkey))}</code>\n请直接发送纯文本内容（最多 2000 字符）：</blockquote>",
                InlineKeyboardMarkup(inline_keyboard=[[btn("取消", "home", icon=NO)]]),
            )
            return True
        if sub == "confirm":
            draft = ann_drafts.pop(owner_id, None)
            if not draft or (time.monotonic() - draft.created_at > CONFIRM_TTL):
                await cb.answer("预览已过期，请重新发起", show_alert=True)
                return True
            try:
                ann_id = await asyncio.to_thread(
                    repo.create_announcement, owner_id, draft.target_label, draft.body_text, draft.chat_ids
                )
            except RuntimeError:
                await cb.answer("已有进行中的通知任务", show_alert=True)
                return True
            announcer.wake()
            await cb.answer("通知已启动")
            text, kb = render_announce_status_view(ann_id, "running", draft.target_label, repo.get_announcement_counts(ann_id))
            await safe_edit(cb, text, kb, answer=False)
            return True
        if sub in ("pause", "resume", "cancel") and len(parts) == 3:
            ann_id = int(parts[2])
            target = {"pause": "paused", "resume": "running", "cancel": "cancelled"}[sub]
            ok = repo.set_announcement_status(ann_id, owner_id, target)  # type: ignore[arg-type]
            if ok and target == "running":
                announcer.wake()
            await cb.answer("已更新" if ok else "任务状态已变更")
            latest = repo.get_latest_announcement(owner_id)
            if latest:
                text, kb = render_announce_status_view(
                    latest.id,
                    latest.status,
                    latest.target_desc,
                    repo.get_announcement_counts(latest.id),
                    allow_new=latest.status in ("done", "cancelled"),
                )
                await safe_edit(cb, text, kb, answer=False)
            return True
        return False

    async def handle_payment_cb(cb: CallbackQuery, bot: Bot, owner_id: int, parts: list[str]) -> bool:
        sub = parts[1]
        if sub == "menu":
            text, kb = render_payment_settings_view(repo.get_payment_profile(owner_id))
            await safe_edit(cb, text, kb)
            return True
        if sub == "addr":
            prune_state()
            prompts[owner_id] = PendingPrompt(kind="pay_addr")
            await safe_edit(
                cb,
                f"{tg_emoji(PAY)} <b>设置收款地址</b>\n\n<blockquote>请直接发送您的 TRC20 主收款地址（系统将自动验证格式与校验和，并在保存前二次确认）：</blockquote>",
                InlineKeyboardMarkup(inline_keyboard=[[btn("取消", "pay:menu", icon=NO)]]),
            )
            return True
        if sub == "addr_ok" and len(parts) == 3:
            prune_tokens()
            tok_item = pay_addr_tokens.pop(parts[2], None)
            if not tok_item or tok_item.owner_id != owner_id:
                await cb.answer("地址确认已过期或无效，请重新提交", show_alert=True)
                return True
            before_prof = repo.get_payment_profile(owner_id)
            had_photo_before = bool(before_prof and before_prof.photo_file_id)
            profile = repo.upsert_payment_profile(owner_id, address=tok_item.new_address)
            photo_cleared = had_photo_before and not profile.photo_file_id
            notice = (
                "已更新收款地址；因地址变更已自动清除原截图，请重新上传新二维码截图"
                if photo_cleared
                else "已更新收款地址"
            )
            await cb.answer(notice, show_alert=photo_cleared)
            text, kb = render_payment_settings_view(profile)
            await safe_edit(cb, f"<p><i>{esc(notice)}</i></p>{text}", kb, answer=False)
            return True
        if sub == "photo":
            prune_state()
            prompts[owner_id] = PendingPrompt(kind="pay_photo")
            await safe_edit(
                cb,
                f"{tg_emoji(CLIP)} <b>上传钱包截图</b>\n\n<blockquote>请直接向机器人发送一张钱包地址截图图片：</blockquote>",
                InlineKeyboardMarkup(inline_keyboard=[[btn("取消", "pay:menu", icon=NO)]]),
            )
            return True
        if sub == "note":
            prune_state()
            prompts[owner_id] = PendingPrompt(kind="pay_note")
            await safe_edit(
                cb,
                f"{tg_emoji(CHAT)} <b>设置底部补充说明</b>\n\n<blockquote>请发送底部附言（如 <code>另也支持 @okpay 收款</code>；发送 <code>清除</code> 可移除）：</blockquote>",
                InlineKeyboardMarkup(inline_keyboard=[[btn("取消", "pay:menu", icon=NO)]]),
            )
            return True
        if sub == "del_photo":
            profile = repo.upsert_payment_profile(owner_id, photo_file_id=None)
            await cb.answer("已清除收款截图")
            text, kb = render_payment_settings_view(profile)
            await safe_edit(cb, text, kb, answer=False)
            return True
        if sub == "preview":
            profile = repo.get_payment_profile(owner_id)
            if not profile or not profile.address.strip():
                await cb.answer("请先设置收款地址", show_alert=True)
                return True
            try:
                await send_payment_card(bot, chat_id=owner_id, profile=profile, unit=repo.currency_unit)
                await cb.answer("已发送预览卡片")
            except TelegramAPIError as exc:
                await cb.answer(f"预览发送失败：{exc}", show_alert=True)
            return True
        if sub == "send" and len(parts) == 3:
            cid = int(parts[2])
            profile = repo.get_payment_profile(owner_id)
            if not profile or not profile.address.strip():
                await cb.answer("请先在首页「收款设置」中配置收款地址", show_alert=True)
                return True
            link_id = await announcer.pick_live_link(owner_id)
            if not link_id:
                await cb.answer("未找到可用的 Business 连接", show_alert=True)
                return True
            c = repo.get_contact(owner_id, cid)
            due_tenths = -c.balance_tenths if (c and c.has_ledger and c.balance_tenths < 0) else 0
            try:
                await send_payment_card(
                    bot,
                    chat_id=cid,
                    profile=profile,
                    unit=repo.currency_unit,
                    due_tenths=due_tenths,
                    due_label="本次待结",
                    business_connection_id=link_id,
                )
                repo.log_audit(owner_id, "send_payment", cid, f"due={due_tenths}")
                await cb.answer("已发送收款卡片")
            except (TelegramBadRequest, TelegramForbiddenError) as exc:
                low = str(exc).lower()
                if "business" in low or "connection" in low:
                    announcer.invalidate_link(owner_id)
                await cb.answer(f"发送失败：{exc}", show_alert=True)
            except TelegramAPIError as exc:
                await cb.answer(f"发送失败：{exc}", show_alert=True)
            return True
        return False

    @router.callback_query()
    async def on_callback(cb: CallbackQuery, bot: Bot) -> None:
        if not cb.from_user or not cb.data or not cb.message or cb.message.chat.type != ChatType.PRIVATE:
            await cb.answer("无权操作", show_alert=True)
            return
        owner_id = cb.from_user.id
        if not repo.is_owner(owner_id):
            await cb.answer("无权操作", show_alert=True)
            return

        async with get_owner_lock(owner_id):
            prune_state()
            if cb.id in seen_cb_ids:
                await cb.answer("操作已处理，请勿重复点击")
                return
            seen_cb_ids[cb.id] = time.monotonic()

            parts = cb.data.split(":")
            act = parts[0]
            prompts.pop(owner_id, None)

            try:
                if act == "home":
                    text, kb = await render_home(owner_id)
                    await safe_edit(cb, text, kb)
                    return
                if await handle_contact_cb(cb, bot, owner_id, act, parts):
                    return
                if await handle_settings_cb(cb, owner_id, act, parts):
                    return
                if act == "ann" and len(parts) >= 2 and await handle_announce_cb(cb, owner_id, parts):
                    return
                if act == "pay" and len(parts) >= 2 and await handle_payment_cb(cb, bot, owner_id, parts):
                    return
                await cb.answer("未知操作")
            except ValueError:
                await cb.answer("参数无效", show_alert=True)

    return router
