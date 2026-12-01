"""Tests for LedgerFlow domain parser, formatting, and HTML receipts."""

from ledgerflow.domain import (
    address_checksum_parts,
    build_payment_card_html,
    build_receipt_html,
    fmt_money,
    fmt_num,
    is_excess_decimal_tx,
    parse_chat_intent,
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
