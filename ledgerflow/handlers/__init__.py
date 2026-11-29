"""aiogram 3 routers and shared delivery helpers for LedgerFlow."""

from __future__ import annotations

import logging

from aiogram import Bot
from aiogram.enums import ParseMode
from aiogram.exceptions import TelegramBadRequest

from ledgerflow.domain import build_payment_card_html
from ledgerflow.repository import PaymentProfile

logger = logging.getLogger(__name__)


async def send_payment_card(
    bot: Bot,
    *,
    chat_id: int,
    profile: PaymentProfile,
    unit: str = "USDT",
    due_tenths: int = 0,
    due_label: str = "本次待结",
    business_connection_id: str | None = None,
) -> None:
    """Send a payment card with optional wallet screenshot, falling back to text if photo fails."""
    card_html = build_payment_card_html(
        address=profile.address,
        network=profile.network,
        footer_note=profile.footer_note,
        due_tenths=due_tenths,
        due_label=due_label,
        unit=unit,
    )
    if profile.photo_file_id:
        try:
            await bot.send_photo(
                chat_id=chat_id,
                photo=profile.photo_file_id,
                caption=card_html,
                parse_mode=ParseMode.HTML,
                business_connection_id=business_connection_id,
            )
            return
        except TelegramBadRequest as exc:
            low = str(exc).lower()
            if "business" in low or "connection" in low:
                raise
            logger.warning("Payment photo rejected for chat %s, falling back to text: %s", chat_id, exc)
    await bot.send_message(
        chat_id=chat_id,
        text=card_html,
        parse_mode=ParseMode.HTML,
        business_connection_id=business_connection_id,
    )
