"""Tests for LedgerFlow domain parser, formatting, and HTML receipts."""

import pytest

from ledgerflow.domain import (
    MAX_SAFE_TENTHS,
    address_checksum_parts,
    build_payment_card_html,
    build_receipt_html,
    check_safe_tenths,
    fmt_money,
    fmt_num,
    is_excess_decimal_tx,
    mask_secret,
    parse_chat_intent,
    validate_payment_address,
)


def test_parse_rich_intents():
    p1 = parse_chat_intent("+100")
    assert p1 and p1.kind == "in" and p1.amount_tenths == 1000 and p1.note == ""

    p2 = parse_chat_intent("+50.5 货款尾款")
    assert p2 and p2.kind == "in" and p2.amount_tenths == 505 and p2.note == "货款尾款"

    p3 = parse_chat_intent("  -12.3   转出测试 ")
    assert p3 and p3.kind == "out" and p3.amount_tenths == 123 and p3.note == "转出测试"

    # Full-width symbols, trailing zero decimal, and no-space Chinese memo
    p4 = parse_chat_intent("＋100货款")
    assert p4 and p4.kind == "in" and p4.amount_tenths == 1000 and p4.note == "货款"

    p5 = parse_chat_intent("－50.50")
    assert p5 and p5.kind == "out" and p5.amount_tenths == 505 and p5.note == ""

    assert parse_chat_intent("／").kind == "query"
    assert parse_chat_intent("／／").kind == "settle"

    assert parse_chat_intent("撤销").kind == "undo"
    assert parse_chat_intent("撤").kind == "undo"
    assert parse_chat_intent("-undo").kind == "undo"
    assert parse_chat_intent("/").kind == "query"
    assert parse_chat_intent("账单").kind == "query"
    assert parse_chat_intent("//").kind == "settle"
    assert parse_chat_intent("清账").kind == "settle"


    assert parse_chat_intent("地址").kind == "pay"
    assert parse_chat_intent("地址").amount_tenths == 0
    p_pay = parse_chat_intent("地址 64.5")
    assert p_pay and p_pay.kind == "pay" and p_pay.amount_tenths == 645


def test_parse_rejects_invalid():
    for bad in [None, "", "   ", "+0", "-0.0", "+1.23", "+10USDT", "+1000000000000000", "hello", "100", "发下地址", "地址 0"]:
        assert parse_chat_intent(bad) is None


def test_excess_decimal_detection():
    assert is_excess_decimal_tx("+10.25") is True
    assert is_excess_decimal_tx("－0.12 货款") is True
    assert is_excess_decimal_tx("+10.5") is False
    assert is_excess_decimal_tx("+10.50") is False
    assert is_excess_decimal_tx("+10USDT") is False
    assert is_excess_decimal_tx("hello") is False


def test_formatting_and_html_receipt():
    assert fmt_num(12345) == "1,234.5"
    assert fmt_money(-500) == "-50 USDT"
    html = build_receipt_html(kind="in", amount_tenths=1000, balance_after=2500, journal_id=42, note="换U")
    assert "<blockquote>" in html
    assert '<tg-emoji emoji-id="5244837092042750681">' in html
    assert "+100 USDT" in html
    assert "换U" in html
    assert "#42" not in html


def test_payment_card_formatting():
    addr = "TJE9CusUhfhKdPrCa5z1HfVJRWegG38LQd"
    head, mid, tail = address_checksum_parts(addr)
    assert head == "TJE9"
    assert len(mid) == 4
    assert tail == "8LQd"

    card_due = build_payment_card_html(
        address=addr,
        footer_note="另也支持 @okpay 收款",
        due_tenths=640,
        due_label="本次待结",
    )
    assert "TRC20地址 点击可复制" in card_due
    assert '<tg-emoji emoji-id="5427168083074628963">' in card_due
    assert '<tg-emoji emoji-id="5251203410396458957">' in card_due
    assert '<tg-emoji emoji-id="5409048419211682843">' in card_due
    assert '<tg-emoji emoji-id="5443038326535759644">' in card_due
    assert f"<blockquote><code>{addr}</code></blockquote>" in card_due
    assert f"前四位{head} 中间四位 {mid} 尾数四位{tail}" in card_due
    assert "本次待结：<code>64 USDT</code>" in card_due
    assert "另也支持 @okpay 收款" in card_due

    card_plain = build_payment_card_html(address=addr)
    assert "本次待结" not in card_plain


def test_validate_payment_address_trc20_and_evm():
    # 合法 TRC20（Base58Check 校验和通过）
    ok, err = validate_payment_address("TJE9CusUhfhKdPrCa5z1HfVJRWegG38LQd", "TRC20")
    assert ok and err == ""
    ok2, _ = validate_payment_address("TR7NHqjeKQxGTCi8q8ZY4pL8otSzgjLj6t", "TRC20")
    assert ok2

    # 篡改最后一位导致校验和失败
    bad_cs, err_cs = validate_payment_address("TJE9CusUhfhKdPrCa5z1HfVJRWegG38LQe", "TRC20")
    assert not bad_cs and "校验和" in err_cs

    # 长度/前缀/空格/非法字符失败
    for bad in ("T123456789012", "AJE9CusUhfhKdPrCa5z1HfVJRWegG38LQd", "TJE9CusUhfhKdPrCa5z1HfVJRWegG38LQ0", "TJE9CusUhfhKdPrCa5z1HfVJRWegG38L Qd"):
        ok_b, _ = validate_payment_address(bad, "TRC20")
        assert not ok_b

    # EVM 地址校验
    assert validate_payment_address("0x742d35Cc6634C0532925a3b844Bc454e4438f44e", "ERC20")[0]
    assert not validate_payment_address("0x1234", "ERC20")[0]


def test_parse_rejects_multiline_and_phone_numbers():
    # 多行聊天文本不得误触发记账或小数提醒
    assert parse_chat_intent("+100\n第二行内容") is None
    assert parse_chat_intent("+86 货款\r\n附言") is None
    assert is_excess_decimal_tx("+10.25\n普通聊天") is False

    # 常见国际手机号不得误触发入账
    assert parse_chat_intent("+86 13800138000") is None
    assert parse_chat_intent("+1 415-555-0100") is None
    assert parse_chat_intent("+852 9123 4567") is None

    # 正常快捷记账仍完全可用
    p = parse_chat_intent("+86 货款")
    assert p and p.kind == "in" and p.amount_tenths == 860 and p.note == "货款"
    p_short = parse_chat_intent("+100 1234")
    assert p_short and p_short.kind == "in" and p_short.amount_tenths == 1000 and p_short.note == "1234"


def test_mask_secret_and_safe_tenths():
    assert mask_secret("biz_conn_1234567890") == "biz_...7890"
    assert mask_secret("short") == "*****"
    check_safe_tenths(0, MAX_SAFE_TENTHS, -MAX_SAFE_TENTHS)
    with pytest.raises(OverflowError):
        check_safe_tenths(MAX_SAFE_TENTHS + 1)
