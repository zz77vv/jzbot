"""Private-bank inspired Telegram UI design system for LedgerFlow.

Uses Telegram Bot API native features supported by aiogram 3.34:
- Shaded <blockquote> cards and <blockquote expandable> collapsible detail blocks
- NewsEmoji custom emoji icons on cards (<tg-emoji>) and buttons (icon_custom_emoji_id)
- Colored semantic InlineKeyboardButton styles ('primary', 'success', 'danger')
- CopyTextButton for one-tap clipboard copy
"""

from __future__ import annotations

from aiogram.types import CopyTextButton, InlineKeyboardButton, InlineKeyboardMarkup

from ledgerflow.domain import address_checksum_parts, esc, fmt_money, fmt_num, fmt_tg_now, fmt_tg_time
from ledgerflow.emojis import (
    ANNOUNCE,
    BRONZE,
    CALENDAR,
    CASH,
    CHART,
    CHAT,
    CLIP,
    DIAMOND,
    DOWN,
    EDIT,
    EYE,
    GLOBE,
    GOLD,
    GREEN,
    HOME,
    LINK,
    MAIL,
    NO,
    OK,
    PAUSE,
    PAY,
    PIN_LOC,
    PIN_MSG,
    PLAY,
    RED,
    REFRESH,
    SETTINGS,
    SHIELD,
    SILVER,
    TAG,
    TRASH,
    UP,
    WARN,
    tg_emoji,
)
from ledgerflow.repository import Contact, DashboardStats, FinancialReport, JournalEntry, PaymentProfile, ReceiptItem


def _eid(icon: tuple[str, str] | str | None) -> str | None:
    if icon is None:
        return None
    return icon[0] if isinstance(icon, tuple) else icon


def btn(text: str, cb: str, style: str | None = None, icon: tuple[str, str] | str | None = None) -> InlineKeyboardButton:
    return InlineKeyboardButton(text=text, callback_data=cb, style=style, icon_custom_emoji_id=_eid(icon))


def btn_primary(text: str, cb: str, icon: tuple[str, str] | str | None = None) -> InlineKeyboardButton:
    return InlineKeyboardButton(text=text, callback_data=cb, style="primary", icon_custom_emoji_id=_eid(icon))


def btn_success(text: str, cb: str, icon: tuple[str, str] | str | None = None) -> InlineKeyboardButton:
    return InlineKeyboardButton(text=text, callback_data=cb, style="success", icon_custom_emoji_id=_eid(icon))


def btn_danger(text: str, cb: str, icon: tuple[str, str] | str | None = None) -> InlineKeyboardButton:
    return InlineKeyboardButton(text=text, callback_data=cb, style="danger", icon_custom_emoji_id=_eid(icon))


def btn_copy(text: str, value: str, style: str | None = None, icon: tuple[str, str] | str | None = None) -> InlineKeyboardButton:
    return InlineKeyboardButton(text=text, copy_text=CopyTextButton(text=value), style=style, icon_custom_emoji_id=_eid(icon))


def strip_button_icons(kb: InlineKeyboardMarkup) -> InlineKeyboardMarkup:
    """Return a copy of the keyboard without icon_custom_emoji_id for safe fallback."""
    rows: list[list[InlineKeyboardButton]] = []
    for row in kb.inline_keyboard:
        rows.append([b.model_copy(update={"icon_custom_emoji_id": None}) for b in row])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def _kv_table(rows: list[tuple[str, str]], headers: tuple[str, str] | None = None) -> str:
    head = f'<tr><th>{headers[0]}</th><th align="right">{headers[1]}</th></tr>' if headers else ""
    trs = "".join(f'<tr><td>{k}</td><td align="right">{v}</td></tr>' for k, v in rows)
    return f"<table bordered striped>{head}{trs}</table>"


def _hero_card(title: str, value: str, subtitle: str = "") -> str:
    sub = f"<br><i>{subtitle}</i>" if subtitle else ""
    return f"<blockquote>{title}<br><mark><b><code>{value}</code></b></mark>{sub}</blockquote>"


def format_tx_line(tx: JournalEntry, unit: str = "USDT", tz_offset: int = 8, show_id: bool = True) -> str:
    ts = fmt_tg_time(tx.created_at, tz_offset, "dt")
    display_note = "" if (not show_id and tx.kind == "void") else tx.note
    note = f"  ·  {esc(display_note)}" if display_note else ""
    if tx.kind == "in":
        op = f"<b>+{fmt_money(tx.amount_tenths, unit)}</b>"
    elif tx.kind == "out":
        op = f"<b>-{fmt_money(tx.amount_tenths, unit)}</b>"
    elif tx.kind == "void":
        sign = "+" if tx.delta_tenths >= 0 else ""
        op = f"撤销 <code>{sign}{fmt_money(tx.delta_tenths, unit)}</code>"
    elif tx.kind == "settle":
        op = "结清归零"
    else:
        sign = "+" if tx.delta_tenths >= 0 else ""
        op = f"调账 <code>{sign}{fmt_money(tx.delta_tenths, unit)}</code>"
    prefix = f"<code>#{tx.id}</code>  " if show_id else ""
    line = f"{prefix}{ts}  {op}{note}  →  <code>{fmt_money(tx.balance_after, unit)}</code>"
    return f"<s>{line}</s>" if tx.voided_by_id else line


def render_home_view(d: DashboardStats, unit: str = "USDT") -> tuple[str, InlineKeyboardMarkup]:
    net = d.positive_sum + d.debt_sum
    net_sign = "+" if net > 0 else ""
    rows = [
        (f"{tg_emoji(GREEN)} <b>客户预存</b>", f"<code>+{fmt_money(d.positive_sum, unit)}</code>（{d.positive_count}人）"),
        (f"{tg_emoji(RED)} <b>客户未结</b>", f"<code>{fmt_money(d.debt_sum, unit)}</code>（{d.debt_count}人）"),
        (f"{tg_emoji(UP)} <b>今日入账</b>", f"<code>+{fmt_money(d.today_in, unit)}</code>"),
        (f"{tg_emoji(DOWN)} <b>今日出账</b>", f"<code>-{fmt_money(d.today_out, unit)}</code>（{d.today_tx_count}笔）"),
        (f"{tg_emoji(GLOBE)} <b>客户账本</b>", f"<code>{d.total_contacts}</code> 位"),
    ]
    if d.pending_receipts > 0:
        rows.append((f"{tg_emoji(WARN)} <b>待发回执</b>", f"<b><code>{d.pending_receipts}</code> 条</b>"))

    hero = _hero_card(
        f"{tg_emoji(CASH)} <b>账面净额</b>",
        f"{net_sign}{fmt_money(net, unit)}",
        f"更新于 {fmt_tg_now('r')}",
    )
    text = (
        f"<h3>{tg_emoji(DIAMOND)} 木函记账 · 财务总控台</h3>"
        f"{hero}"
        f"{_kv_table(rows, headers=('财务指标', '当前数值'))}"
        "<details><summary>使用说明</summary>"
        "<p>在客户私聊直接发：<code>+100</code> 入账 · <code>-50</code> 出账 · <code>撤销</code> 冲正 · <code>/</code> 对账单 · <code>//</code> 清账 · <code>地址</code> 收款卡</p>"
        "</details>"
    )
    kb = InlineKeyboardMarkup(
        inline_keyboard=[
            [
                btn_success(f"预存 ({d.positive_count})", "lst:positive:0", icon=GREEN),
                btn_danger(f"未结 ({d.debt_count})", "lst:debt:0", icon=RED),
            ],
            [
                btn_primary(f"全部账本 ({d.total_contacts})", "lst:all:0", icon=GLOBE),
                btn("今日活跃", "lst:today:0", icon=CALENDAR),
            ],
            [
                btn_primary("财务报表", "rep:today", icon=CHART),
                btn("标签筛选", "tags:menu", icon=TAG),
            ],
            [
                btn_success("收款设置", "pay:menu", icon=PAY),
                btn("定向通知", "ann:menu", icon=ANNOUNCE),
            ],
            [
                btn("系统维护", "cfg:menu", icon=SETTINGS),
                btn("刷新数据", "home", icon=REFRESH),
            ],
        ]
    )
    return (text, kb)


def render_contact_list_view(
    items: list[Contact],
    total: int,
    mode: str,
    page: int,
    page_size: int,
    unit: str = "USDT",
    sum_balance: int = 0,
) -> tuple[str, InlineKeyboardMarkup]:
    titles = {
        "all": "全部客户",
        "positive": "预存排行",
        "debt": "未结排行",
        "today": "今日活跃",
    }
    title = f"标签 #{mode[4:]}" if mode.startswith("tag:") else titles.get(mode, "客户列表")
    if mode == "positive":
        title_icon = GREEN
    elif mode == "debt":
        title_icon = RED
    elif mode == "today":
        title_icon = CALENDAR
    elif mode.startswith("tag:"):
        title_icon = TAG
    else:
        title_icon = GLOBE
    pages = max(1, (total + page_size - 1) // page_size)
    sum_sign = "+" if sum_balance > 0 else ""
    header = (
        f"<h3>{tg_emoji(title_icon)} {esc(title)}</h3>"
        f"<p>第 <code>{page + 1}/{pages}</code> 页 · 共 <b>{total}</b> 位客户 · 余额合计 <b><code>{sum_sign}{fmt_money(sum_balance, unit)}</code></b></p>"
    )
    rows: list[list[InlineKeyboardButton]] = []
    short_unit = "U" if unit == "USDT" else unit
    for c in items:
        sign = "+" if c.balance_tenths > 0 else ""
        short_name = c.label if len(c.label) <= 10 else c.label[:9] + "…"
        label = f"{sign}{fmt_num(c.balance_tenths)} {short_unit}  ·  {short_name}"
        row_icon = GREEN if c.balance_tenths > 0 else (RED if c.balance_tenths < 0 else None)
        rows.append([btn(label, f"ct:{c.chat_id}", icon=row_icon)])
    nav: list[InlineKeyboardButton] = []
    if page > 0:
        nav.append(btn("← 上一页", f"lst:{mode}:{page - 1}"))
    if (page + 1) * page_size < total:
        nav.append(btn("下一页 →", f"lst:{mode}:{page + 1}"))
    if nav:
        rows.append(nav)
    rows.append([btn("返回首页", "home", icon=HOME)])
    return (header, InlineKeyboardMarkup(inline_keyboard=rows))


def render_contact_detail_view(
    c: Contact,
    recent_txs: list[JournalEntry],
    back_cb: str,
    unit: str = "USDT",
    tz_offset: int = 8,
) -> tuple[str, InlineKeyboardMarkup]:
    uname = f"@{esc(c.tg_username)}" if c.tg_username else "无"
    bal_sign = "+" if c.balance_tenths > 0 else ""
    title_icon = GREEN if c.balance_tenths > 0 else (RED if c.balance_tenths < 0 else CASH)

    info_rows = [
        (f"{tg_emoji(UP)} <b>累计入账</b>", f"<code>+{fmt_money(c.total_in_tenths, unit)}</code>"),
        (f"{tg_emoji(DOWN)} <b>累计出账</b>", f"<code>-{fmt_money(c.total_out_tenths, unit)}</code>"),
        (f"{tg_emoji(GLOBE)} <b>TG 账号</b>", f"{esc(c.tg_display_name)}（{uname}）"),
        (f"{tg_emoji(LINK)} <b>数字 ID</b>", f"<code>{c.chat_id}</code>"),
    ]
    if c.tags:
        info_rows.append((f"{tg_emoji(TAG)} <b>客户标签</b>", " ".join(f"<code>#{esc(t)}</code>" for t in c.tags)))

    hero = _hero_card(
        f"{tg_emoji(CASH)} <b>当前余额</b>",
        f"{bal_sign}{fmt_money(c.balance_tenths, unit)}",
        f"累计流水 {c.tx_count} 笔",
    )
    parts = [
        f'<h3>{tg_emoji(title_icon)} <a href="tg://user?id={c.chat_id}">{esc(c.label)}</a></h3>',
        hero,
        _kv_table(info_rows, headers=("账本信息", "详情")),
    ]
    if recent_txs:
        tx_lines = "<br>".join(format_tx_line(tx, unit, tz_offset) for tx in recent_txs)
        parts.append(f"<details><summary>最近 {len(recent_txs)} 笔流水</summary><p>{tx_lines}</p></details>")

    kb = InlineKeyboardMarkup(
        inline_keyboard=[
            [
                btn_primary("后台调账", f"adj:{c.chat_id}", icon=EDIT),
                btn_success("发收款卡", f"pay:send:{c.chat_id}", icon=PAY),
            ],
            [
                btn("全部流水", f"hist:{c.chat_id}:0", icon=CHART),
                btn("定位聊天", f"loc:{c.chat_id}", icon=PIN_LOC),
            ],
            [
                btn("设别名", f"alias:{c.chat_id}", icon=EDIT),
                btn("设标签", f"tagset:{c.chat_id}", icon=TAG),
            ],
            [
                btn_copy("复制 ID", str(c.chat_id), icon=LINK),
                btn_danger("结清归零", f"stl_ask:{c.chat_id}", icon=TRASH),
            ],
            [
                btn("← 返回列表", back_cb),
                btn("首页", "home", icon=HOME),
            ],
        ]
    )
    return ("".join(parts), kb)


def render_history_view(
    c: Contact | None,
    chat_id: int,
    txs: list[JournalEntry],
    total: int,
    page: int,
    page_size: int,
    unit: str = "USDT",
    tz_offset: int = 8,
) -> tuple[str, InlineKeyboardMarkup]:
    pages = max(1, (total + page_size - 1) // page_size)
    name = esc(c.label) if c else str(chat_id)
    body = "<br>".join(format_tx_line(tx, unit, tz_offset) for tx in txs) if txs else "<i>暂无流水记录</i>"
    text = (
        f"<h3>{tg_emoji(CHART)} {name} · 流水明细</h3>"
        f"<p>第 <code>{page + 1}/{pages}</code> 页 · 共 <code>{total}</code> 笔</p>"
        f"<p>{body}</p>"
    )
    rows: list[list[InlineKeyboardButton]] = []
    nav: list[InlineKeyboardButton] = []
    if page > 0:
        nav.append(btn("← 上一页", f"hist:{chat_id}:{page - 1}"))
    if (page + 1) * page_size < total:
        nav.append(btn("下一页 →", f"hist:{chat_id}:{page + 1}"))
    if nav:
        rows.append(nav)
    rows.append([btn("← 返回客户", f"ct:{chat_id}"), btn("首页", "home", icon=HOME)])
    return (text, InlineKeyboardMarkup(inline_keyboard=rows))


def render_report_view(rep: FinancialReport, unit: str = "USDT") -> tuple[str, InlineKeyboardMarkup]:
    labels = {"today": "今日", "week": "本周", "month": "本月", "all": "全部历史"}
    period = rep.period
    net_sign = "+" if rep.net_flow > 0 else ""
    medals = (GOLD, SILVER, BRONZE)

    table_rows = [
        (f"{tg_emoji(UP)} <b>总入账</b>", f"<code>+{fmt_money(rep.total_in, unit)}</code>"),
        (f"{tg_emoji(DOWN)} <b>总出账</b>", f"<code>-{fmt_money(rep.total_out, unit)}</code>"),
    ]
    if rep.cross_period_void_net != 0:
        v_sign = "+" if rep.cross_period_void_net > 0 else ""
        table_rows.append((f"{tg_emoji(REFRESH)} <b>跨期冲正</b>", f"<code>{v_sign}{fmt_money(rep.cross_period_void_net, unit)}</code>"))
    table_rows.extend(
        [
            (f"{tg_emoji(CHART)} <b>有效笔数</b>", f"<code>{rep.tx_count}</code> 笔"),
            (f"{tg_emoji(GLOBE)} <b>活跃客户</b>", f"<code>{rep.active_contacts}</code> 人"),
        ]
    )
    hero = _hero_card(
        f"{tg_emoji(CASH)} <b>{labels[period]}净流入</b>",
        f"{net_sign}{fmt_money(rep.net_flow, unit)}",
    )
    blocks = [
        f"<h3>{tg_emoji(CHART)} 财务报表 · {labels[period]}</h3>",
        hero,
        _kv_table(table_rows, headers=("收支项目", "统计数据")),
    ]
    if rep.top_positive:
        pos_rows = [
            (
                f'{tg_emoji(medals[i - 1]) if i <= 3 else f"{i}."} <a href="tg://user?id={c.chat_id}">{esc(c.label)}</a>',
                f"<code>+{fmt_money(c.balance_tenths, unit)}</code>",
            )
            for i, c in enumerate(rep.top_positive, 1)
        ]
        blocks.append(f"<details><summary>预存 Top 5</summary>{_kv_table(pos_rows, headers=('客户', '余额'))}</details>")
    if rep.top_debt:
        debt_rows = [
            (
                f'{tg_emoji(medals[i - 1]) if i <= 3 else f"{i}."} <a href="tg://user?id={c.chat_id}">{esc(c.label)}</a>',
                f"<code>{fmt_money(c.balance_tenths, unit)}</code>",
            )
            for i, c in enumerate(rep.top_debt, 1)
        ]
        blocks.append(f"<details><summary>未结 Top 5</summary>{_kv_table(debt_rows, headers=('客户', '余额'))}</details>")

    def pbtn(key: str, text: str) -> InlineKeyboardButton:
        return btn_primary(text, f"rep:{key}") if period == key else btn(text, f"rep:{key}")

    kb = InlineKeyboardMarkup(
        inline_keyboard=[
            [pbtn("today", "今日"), pbtn("week", "本周"), pbtn("month", "本月"), pbtn("all", "全部")],
            [btn("返回首页", "home", icon=HOME)],
        ]
    )
    return ("".join(blocks), kb)


def render_settings_view(d: DashboardStats, *, is_admin: bool = False) -> tuple[str, InlineKeyboardMarkup]:
    text = (
        f"<h3>{tg_emoji(SETTINGS)} 系统维护与设置</h3>"
        + _kv_table(
            [
                (f"{tg_emoji(MAIL)} <b>待发回执数</b>", f"<code>{d.pending_receipts}</code> 条"),
                (f"{tg_emoji(PIN_MSG)} <b>回执自动置顶</b>", f"<code>{'已开启' if d.auto_pin else '已关闭'}</code>"),
            ],
            headers=("配置项", "当前状态"),
        )
    )
    rows = [
        [btn_primary(f"自动置顶：{'开' if d.auto_pin else '关'}（点击切换）", "cfg:pin", icon=PIN_MSG)],
        [
            btn(f"待发回执 ({d.pending_receipts})", "rcpt:0", icon=MAIL),
            btn("立即重试回执", "rcpt_retry", icon=REFRESH),
        ],
    ]
    if is_admin:
        rows.append(
            [
                btn_success("立即热备份账本", "cfg:backup", icon=SHIELD),
                btn("账本健康体检", "cfg:health", icon=OK),
            ]
        )
    rows.append([btn("返回首页", "home", icon=HOME)])
    return (text, InlineKeyboardMarkup(inline_keyboard=rows))


def render_receipts_view(
    items: list[ReceiptItem],
    total: int,
    page: int = 0,
    page_size: int = 10,
) -> tuple[str, InlineKeyboardMarkup]:
    pages = max(1, (total + page_size - 1) // page_size)
    if not items:
        body = "当前队列为空，所有回执均已送达。"
    else:
        status_labels = {"pending": "待重试", "uncertain": "状态不确定", "failed": "已失败"}
        body = "<br>".join(
            f"<code>#{r.id}</code> [{status_labels.get(r.status, r.status)}] 客户 <code>{r.chat_id}</code> · 尝试 <code>{r.attempts}</code> 次"
            + (f" · {esc(r.last_error[:36])}" if r.last_error else "")
            for r in items
        )
    text = f"<h3>{tg_emoji(MAIL)} 待发回执队列</h3><p>共 <code>{total}</code> 条 · 第 <code>{page + 1}/{pages}</code> 页</p><p>{body}</p>"
    rows: list[list[InlineKeyboardButton]] = []
    if total > 0:
        rows.append([btn_primary("立即重试全部", "rcpt_retry", icon=REFRESH)])
        for i in range(0, len(items), 2):
            rows.append([btn_danger(f"忽略 #{r.id}", f"rcpt_del:{r.id}:{page}", icon=TRASH) for r in items[i : i + 2]])
    nav: list[InlineKeyboardButton] = []
    if page > 0:
        nav.append(btn("← 上一页", f"rcpt:{page - 1}"))
    if (page + 1) * page_size < total:
        nav.append(btn("下一页 →", f"rcpt:{page + 1}"))
    if nav:
        rows.append(nav)
    rows.append([btn("← 返回维护", "cfg:menu"), btn("首页", "home", icon=HOME)])
    return (text, InlineKeyboardMarkup(inline_keyboard=rows))


def render_announce_status_view(
    ann_id: int,
    status: str,
    target_desc: str,
    counts: dict[str, int],
    allow_new: bool = False,
) -> tuple[str, InlineKeyboardMarkup]:
    text = (
        f"<h3>{tg_emoji(ANNOUNCE)} 定向通知 #{ann_id} · <code>{status}</code></h3>"
        + _kv_table(
            [
                (f"{tg_emoji(TAG)} <b>目标范围</b>", f"<code>{esc(target_desc)}</code>"),
                (f"{tg_emoji(REFRESH)} <b>等待 / 发送中</b>", f"<code>{counts['pending']}</code> / <code>{counts['sending']}</code>"),
                (f"{tg_emoji(OK)} <b>已发 / 失败</b>", f"<code>{counts['sent']}</code> / <code>{counts['failed']}</code>"),
                (f"{tg_emoji(WARN)} <b>不确定 / 已取消</b>", f"<code>{counts['uncertain']}</code> / <code>{counts['cancelled']}</code>"),
            ],
            headers=("进度项", "统计"),
        )
    )
    rows: list[list[InlineKeyboardButton]] = []
    if status == "running":
        rows.append([btn("暂停发送", f"ann:pause:{ann_id}", icon=PAUSE), btn_danger("取消任务", f"ann:cancel:{ann_id}", icon=NO)])
    elif status == "paused":
        rows.append([btn_primary("继续发送", f"ann:resume:{ann_id}", icon=PLAY), btn_danger("取消任务", f"ann:cancel:{ann_id}", icon=NO)])
    if allow_new:
        rows.append([btn_primary("新建定向通知", "ann:new", icon=ANNOUNCE)])
    rows.append([btn("刷新进度", "ann:menu", icon=REFRESH), btn("返回首页", "home", icon=HOME)])
    return (text, InlineKeyboardMarkup(inline_keyboard=rows))


def render_announce_picker_view(tags: list[str]) -> tuple[str, InlineKeyboardMarkup]:
    text = (
        f"<h3>{tg_emoji(ANNOUNCE)} 新建定向通知</h3>"
        "<p>请选择本次通知的目标客户范围（静默发送，1.2 秒/条，不影响记账回执）。</p>"
    )
    rows = [
        [btn_primary("全部有账本客户", "ann:pick:all", icon=CASH)],
        [btn_success("预存客户（余额 > 0）", "ann:pick:positive", icon=GREEN), btn("非负余额（含零）", "ann:pick:non_negative")],
        [btn_danger("未结客户（余额 < 0）", "ann:pick:debt", icon=RED)],
    ]
    safe_tags = [t for t in tags if len(f"ann:pick:tag:{t}".encode("utf-8")) <= 64]
    for i in range(0, min(len(safe_tags), 6), 2):
        row = [btn(f"标签 #{t}", f"ann:pick:tag:{t}", icon=TAG) for t in safe_tags[i : i + 2]]
        rows.append(row)
    rows.append([btn("返回首页", "home", icon=HOME)])
    return (text, InlineKeyboardMarkup(inline_keyboard=rows))


def render_payment_settings_view(profile: PaymentProfile | None) -> tuple[str, InlineKeyboardMarkup]:
    addr = profile.address.strip() if profile else ""
    has_photo = bool(profile and profile.photo_file_id)
    note = profile.footer_note.strip() if profile else ""
    network = profile.network if profile else "TRC20"

    rows = [(f"{tg_emoji(PAY)} <b>主地址</b>", f"<code>{esc(addr)}</code>" if addr else "<i>未设置</i>")]
    if addr:
        if len(addr) >= 12:
            head, mid, tail = address_checksum_parts(addr)
            rows.append((f"{tg_emoji(SHIELD)} <b>核对码</b>", f"<code>{esc(head)}</code> / <code>{esc(mid)}</code> / <code>{esc(tail)}</code>"))
        else:
            rows.append((f"{tg_emoji(SHIELD)} <b>核对码</b>", "<i>地址不足 12 位</i>"))
    rows.append((f"{tg_emoji(CLIP)} <b>顶部截图</b>", "已上传" if has_photo else "未上传（纯文字）"))
    rows.append((f"{tg_emoji(CHAT)} <b>底部说明</b>", esc(note) if note else "<i>未设置</i>"))

    text = (
        f"<h3>{tg_emoji(PAY)} 收款卡片设置（{esc(network)}）</h3>"
        f"{_kv_table(rows, headers=('收款项', '当前配置'))}"
        "<footer>在客户私聊发送 <code>地址</code>（仅您自己发才触发），或在客户详情页点「发收款卡」，将自动附带客户当前未结金额。</footer>"
    )
    row2 = [btn("底部补充说明", "pay:note", icon=CHAT)]
    if has_photo:
        row2.append(btn("清除截图", "pay:del_photo", icon=TRASH))
    row3 = [btn_success("预览收款卡", "pay:preview", icon=EYE)]
    if addr:
        row3.append(btn_copy("复制地址", addr, icon=LINK))
    row3.append(btn("返回首页", "home", icon=HOME))
    kb = InlineKeyboardMarkup(
        inline_keyboard=[
            [btn_primary("设置地址", "pay:addr", icon=EDIT), btn("上传截图", "pay:photo", icon=CLIP)],
            row2,
            row3,
        ]
    )
    return (text, kb)
