"""Core domain types, exact 0.1-unit integer arithmetic, command parser, and HTML formatters."""

from __future__ import annotations

import hashlib
import html
import re
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Literal

from ledgerflow.emojis import CASH, CHAT, DIAMOND, DOWN, OK, REFRESH, SHIELD, UP, tg_emoji

# 1 internal unit = 0.1 USDT. Max 15 integer digits safely fits SQLite signed INT64.
MAX_INT_DIGITS = 15
MAX_SAFE_TENTHS = 9_000_000_000_000_000_000
MAX_NOTE_LEN = 80

# Supports:
#   +100           -> deposit 100
#   +100.5 货款     -> deposit 100.5 with note "货款"
#   +100货款        -> deposit 100 with note "货款"
#   +100.50        -> deposit 100.5
#   -20.5 结账      -> withdraw 20.5 with note "结账"
# 仅匹配单行文本，且要求金额后有空白或中文字符，防止 "+10USDT"、"+1.23" 或多行聊天文本误触发
_TX_RE = re.compile(r"^([+-])(\d+)(?:\.(\d)0?)?(?:(?:\s+|(?=[\u4e00-\u9fff]))([^\r\n]+))?$")
_EXCESS_DECIMAL_RE = re.compile(r"^[+-]\d+\.\d{2,}(?:(?:\s+|(?=[\u4e00-\u9fff]))[^\r\n]*)?$")
_PAY_RE = re.compile(r"^地址(?:\s+(\d+)(?:\.(\d)0?)?)?$")
# 拦截常见国际手机号（如 +86 13800138000 / +1 415-555-0100）被误识别为入账指令
_PHONE_TAIL_RE = re.compile(r"^[\d\s\-()]{7,20}$")
_BASE58_ALPHABET = "123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz"
_BASE58_INDEX = {ch: idx for idx, ch in enumerate(_BASE58_ALPHABET)}
_EVM_ADDR_RE = re.compile(r"^0x[0-9a-fA-F]{40}$")
_EVM_NETWORKS = frozenset({"ERC20", "BEP20", "BSC", "ETH", "ARB", "ARBITRUM", "OP", "OPTIMISM", "POLYGON", "MATIC", "BASE", "AVAX"})

IntentKind = Literal["in", "out", "undo", "query", "settle", "pay"]


@dataclass(frozen=True)
class ParsedIntent:
    kind: IntentKind
    amount_tenths: int = 0
    note: str = ""


def parse_chat_intent(text: str | None) -> ParsedIntent | None:
    """Parse an owner message in a Business private chat into a structured intent.

    Supported commands:
      - `+100` / `+100.5 备注`   : credit (入账) with optional memo
      - `-50`  / `-50.5 备注`    : debit  (出账) with optional memo
      - `撤销` / `撤` / `-undo`   : void/reverse the latest active in/out entry
      - `/` / `账单` / `查账`     : show formatted balance & recent ledger card
      - `//` / `清账` / `结清`    : settle/clear balance to 0
    """
    if not text:
        return None
    # 多行消息几乎都是普通聊天或复制粘贴文本，不作为快捷记账指令触发
    if "\n" in text or "\r" in text:
        return None
    s = text.strip().replace("＋", "+").replace("－", "-").replace("／", "/").replace("．", ".")
    if not s:
        return None

    low = s.lower()
    if s in ("/", "账单", "查账"):
        return ParsedIntent(kind="query")
    if s in ("//", "清账", "结清"):
        return ParsedIntent(kind="settle")
    if s in ("撤销", "撤") or low == "-undo":
        return ParsedIntent(kind="undo")

    pm = _PAY_RE.match(s)
    if pm:
        p_int, p_frac = pm.groups()
        if p_int is None:
            return ParsedIntent(kind="pay", amount_tenths=0)
        if len(p_int.lstrip("0") or "0") > MAX_INT_DIGITS:
            return None
        tenths = int(p_int) * 10 + (int(p_frac) if p_frac is not None else 0)
        return ParsedIntent(kind="pay", amount_tenths=tenths) if tenths > 0 else None

    # Single-line matching for amounts (allow note on first line, trim & cap length)
    m = _TX_RE.match(s)
    if not m:
        return None
    sign, int_part, frac_part, raw_note = m.groups()
    if len(int_part.lstrip("0") or "0") > MAX_INT_DIGITS:
        return None
    # 防误触：+区号(1~3位) 空格 纯数字/短横线电话号码（7~15位数字），判定为手机号而非记账
    if sign == "+" and frac_part is None and raw_note and len(int_part) <= 3 and _PHONE_TAIL_RE.match(raw_note.strip()):
        digits_only = re.sub(r"\D", "", raw_note)
        if 7 <= len(digits_only) <= 15:
            return None
    tenths = int(int_part) * 10 + (int(frac_part) if frac_part is not None else 0)
    if tenths <= 0:
        return None
    note = ""
    if raw_note:
        note = " ".join(raw_note.split())[:MAX_NOTE_LEN]
    return ParsedIntent(
        kind="in" if sign == "+" else "out",
        amount_tenths=tenths,
        note=note,
    )


def is_excess_decimal_tx(text: str | None) -> bool:
    """判断输入是否为超过 1 位小数的无效记账指令（如 +10.25），用于给出明确提醒。"""
    if not text or "\n" in text or "\r" in text:
        return False
    s = text.strip().replace("＋", "+").replace("－", "-").replace("．", ".")
    if not s or _TX_RE.match(s):
        return False
    return bool(_EXCESS_DECIMAL_RE.match(s))


def check_safe_tenths(*values: int) -> None:
    """统一校验金额或累计值未超出安全边界，防止 SQLite INT64 溢出。"""
    for v in values:
        if abs(v) > MAX_SAFE_TENTHS:
            raise OverflowError("Ledger value exceeds safe INT64 bounds")


def mask_secret(value: str | None, keep: int = 4) -> str:
    """对日志中的敏感标识（如 Business connection ID）进行脱敏。"""
    s = (value or "").strip()
    if not s:
        return "<empty>"
    if len(s) <= keep * 2:
        return "*" * len(s)
    return f"{s[:keep]}...{s[-keep:]}"


def _decode_base58_25(address: str) -> bytes | None:
    """将 Base58Check 地址解码为固定 25 字节（含 21 字节载荷 + 4 字节双 SHA256 校验和）。"""
    num = 0
    for ch in address:
        val = _BASE58_INDEX.get(ch)
        if val is None:
            return None
        num = num * 58 + val
    try:
        raw = num.to_bytes(25, "big")
    except OverflowError:
        return None
    # 校验前导 '1' 对应的前导 0x00 字节数（TRON 地址首字节 0x41，不应有前导 '1'）
    leading_ones = len(address) - len(address.lstrip("1"))
    leading_zeros = len(raw) - len(raw.lstrip(b"\x00"))
    if leading_ones != leading_zeros:
        return None
    return raw


def validate_payment_address(address: str, network: str = "TRC20") -> tuple[bool, str]:
    """按对应区块链网络校验收款地址格式与校验和，防止手误配错收款地址。"""
    addr = address.strip()
    if not addr or any(ch.isspace() for ch in addr):
        return (False, "地址不能为空且不能包含空格或换行")

    net = (network or "TRC20").strip().upper()
    if net in ("TRC20", "TRON", "TRX"):
        if len(addr) != 34 or not addr.startswith("T"):
            return (False, "TRC20 地址须为以 T 开头的 34 位 Base58 字符串")
        raw = _decode_base58_25(addr)
        if raw is None or raw[0] != 0x41:
            return (False, "TRC20 地址包含非法字符或版本前缀不正确")
        checksum = hashlib.sha256(hashlib.sha256(raw[:-4]).digest()).digest()[:4]
        if checksum != raw[-4:]:
            return (False, "TRC20 地址校验和验证失败，请核对是否漏字或错字")
        return (True, "")

    if net in _EVM_NETWORKS:
        if not _EVM_ADDR_RE.match(addr):
            return (False, f"{net} 地址须为 0x 开头的 42 位十六进制字符串")
        return (True, "")

    if len(addr) < 12 or len(addr) > 128 or not addr.isascii():
        return (False, "地址长度须在 12~128 位 ASCII 字符之间")
    return (True, "")


def fmt_num(tenths: int) -> str:
    neg = tenths < 0
    val = abs(tenths)
    whole, frac = divmod(val, 10)
    sign = "-" if neg and val != 0 else ""
    if frac == 0:
        return f"{sign}{whole:,}"
    return f"{sign}{whole:,}.{frac}"


def fmt_money(tenths: int, unit: str = "USDT") -> str:
    return f"{fmt_num(tenths)} {unit}"


def esc(text: str | None) -> str:
    return html.escape(text or "")


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def parse_utc(iso_str: str) -> datetime:
    s = iso_str.strip()
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    dt = datetime.fromisoformat(s)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt


def fmt_local_dt(iso_utc: str, tz_offset_hours: int = 8) -> str:
    try:
        dt = parse_utc(iso_utc).astimezone(timezone(timedelta(hours=tz_offset_hours)))
        return dt.strftime("%m-%d %H:%M")
    except ValueError:
        return iso_utc[:16]


def fmt_tg_time(iso_utc: str, tz_offset_hours: int = 8, fmt: str = "dt") -> str:
    fallback = fmt_local_dt(iso_utc, tz_offset_hours)
    try:
        unix = int(parse_utc(iso_utc).timestamp())
        return f'<tg-time unix="{unix}" format="{fmt}">{esc(fallback)}</tg-time>'
    except ValueError:
        return esc(fallback)


def fmt_tg_now(fmt: str = "r") -> str:
    unix = int(datetime.now(timezone.utc).timestamp())
    return f'<tg-time unix="{unix}" format="{fmt}">刚刚</tg-time>'


def period_start_utc(period: Literal["today", "week", "month", "all"], tz_offset_hours: int = 8) -> str | None:
    if period == "all":
        return None
    tz = timezone(timedelta(hours=tz_offset_hours))
    now_local = datetime.now(tz)
    if period == "today":
        start_local = now_local.replace(hour=0, minute=0, second=0, microsecond=0)
    elif period == "week":
        monday = now_local - timedelta(days=now_local.weekday())
        start_local = monday.replace(hour=0, minute=0, second=0, microsecond=0)
    else:  # month
        start_local = now_local.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    return start_local.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def build_receipt_html(
    *,
    kind: Literal["in", "out", "void", "settle"],
    amount_tenths: int,
    balance_after: int,
    journal_id: int | None = None,
    note: str = "",
    unit: str = "USDT",
) -> str:
    note_str = f"  ·  {esc(note)}" if note else ""
    bal_sign = "+" if balance_after > 0 else ""
    if kind == "in":
        return f"<blockquote>{tg_emoji(UP)} <b>入账  <code>+{fmt_money(amount_tenths, unit)}</code></b>{note_str}\n当前余额　<b><code>{bal_sign}{fmt_money(balance_after, unit)}</code></b></blockquote>"
    if kind == "out":
        return f"<blockquote>{tg_emoji(DOWN)} <b>出账  <code>-{fmt_money(amount_tenths, unit)}</code></b>{note_str}\n当前余额　<b><code>{bal_sign}{fmt_money(balance_after, unit)}</code></b></blockquote>"
    if kind == "void":
        return f"<blockquote>{tg_emoji(REFRESH)} <b>已撤销上一笔</b>{note_str}\n当前余额　<b><code>{bal_sign}{fmt_money(balance_after, unit)}</code></b></blockquote>"
    return f"<blockquote>{tg_emoji(OK)} <b>账本已结清</b>\n当前余额　<b><code>0 {esc(unit)}</code></b></blockquote>"


def address_checksum_parts(address: str) -> tuple[str, str, str]:
    addr = address.strip()
    if len(addr) < 12:
        return (addr[:4], addr, addr[-4:])
    mid = (len(addr) - 4) // 2
    return (addr[:4], addr[mid : mid + 4], addr[-4:])


def build_payment_card_html(
    *,
    address: str,
    network: str = "TRC20",
    footer_note: str = "",
    due_tenths: int = 0,
    due_label: str = "本次待结",
    unit: str = "USDT",
) -> str:
    addr = address.strip()
    parts = [
        f"{tg_emoji(DIAMOND)} <b>{esc(network)}地址 点击可复制</b>",
        f"<blockquote><code>{esc(addr)}</code></blockquote>",
    ]
    if len(addr) >= 12:
        head, mid, tail = address_checksum_parts(addr)
        parts.append(f"{tg_emoji(SHIELD)} <b>转账请核对前四位{esc(head)} 中间四位 {esc(mid)} 尾数四位{esc(tail)}</b>")
    if due_tenths > 0:
        parts.append(f"{tg_emoji(CASH)} <b>{esc(due_label)}：<code>{fmt_money(due_tenths, unit)}</code></b>")
    note = footer_note.strip()
    if note:
        parts.append(f"{tg_emoji(CHAT)} {esc(note)}")
    return "\n\n".join(parts)
