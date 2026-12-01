"""LedgerFlow aiogram 3 application lifecycle, logging, and polling entry point."""

from __future__ import annotations

import asyncio
import logging
import os
from logging.handlers import RotatingFileHandler

from aiogram import Bot, Dispatcher
from aiogram.types import BotCommand

from ledgerflow.config import AppConfig, ProcessLock
from ledgerflow.handlers.admin import create_admin_router
from ledgerflow.handlers.business import create_business_router
from ledgerflow.repository import LedgerRepository
from ledgerflow.workers import AnnouncementDispatcher, BackupScheduler, BusinessLinkCache, ReceiptDispatcher

logger = logging.getLogger(__name__)


def setup_logging(cfg: AppConfig) -> None:
    cfg.log_path.parent.mkdir(parents=True, exist_ok=True)
    fmt = logging.Formatter("%(asctime)s [%(levelname)s] %(name)s: %(message)s")
    root = logging.getLogger()
    root.setLevel(logging.INFO)
    root.handlers.clear()

    fh = RotatingFileHandler(cfg.log_path, maxBytes=5 * 1024 * 1024, backupCount=5, encoding="utf-8")
    fh.setFormatter(fmt)
    if os.name == "posix" and cfg.log_path.exists():
        try:
            os.chmod(cfg.log_path, 0o600)
        except OSError:
            pass
    sh = logging.StreamHandler()
    sh.setFormatter(fmt)
    root.addHandler(fh)
    root.addHandler(sh)
    logging.getLogger("aiogram.event").setLevel(logging.WARNING)


async def run_async(cfg: AppConfig) -> None:
    repo = LedgerRepository(cfg.db_path, cfg.currency_unit)
    ok, fk, issues = repo.health_check_detailed()
    if not ok or fk != 0:
        repo.close()
        raise RuntimeError(f"Database health check failed (quick_check={ok}, fk_errors={fk})")
    if issues:
        logger.error("Ledger consistency check found %s issue(s) (no data auto-modified): %s", len(issues), issues[0])
    if not cfg.admin_ids:
        logger.warning("LEDGERFLOW_ADMIN_IDS is empty; system maintenance actions (backup/health) are disabled by default")

    bot = Bot(token=cfg.bot_token)
    dp = Dispatcher()

    link_cache = BusinessLinkCache()
    receipts = ReceiptDispatcher(repo, bot, link_cache=link_cache)
    announcer = AnnouncementDispatcher(repo, bot, link_cache=link_cache)
    backups = BackupScheduler(
        repo,
        cfg.backup_dir,
        interval_hours=cfg.auto_backup_hours,
        keep_count=cfg.backup_keep,
        mirror_dir=cfg.backup_mirror_dir,
    )

    dp.include_router(
        create_business_router(
            repo,
            receipts,
            cfg.tz_offset_hours,
            on_link_change=announcer.invalidate_link,
            link_cache=link_cache,
        )
    )
    dp.include_router(
        create_admin_router(
            repo,
            receipts,
            announcer,
            cfg.backup_dir,
            cfg.tz_offset_hours,
            admin_ids=cfg.admin_ids,
            backup_mirror_dir=cfg.backup_mirror_dir,
            backup_keep=cfg.backup_keep,
        )
    )

    @dp.startup()
    async def on_startup() -> None:
        me = await bot.get_me()
        logger.info("LedgerFlow authenticated as @%s (id=%s, business=%s)", me.username, me.id, getattr(me, "can_connect_to_business", None))
        await bot.set_my_commands([BotCommand(command="start", description="打开记账财务总控台")])
        receipts.start()
        announcer.start()
        backups.start()

    @dp.shutdown()
    async def on_shutdown() -> None:
        await backups.stop()
        await announcer.stop()
        await receipts.stop()
        repo.close()
        await bot.session.close()
        logger.info("LedgerFlow shutdown complete")

    logger.info("Starting LedgerFlow polling (db=%s)", cfg.db_path)
    await dp.start_polling(
        bot,
        allowed_updates=["business_connection", "business_message", "message", "callback_query"],
    )


def main() -> None:
    cfg = AppConfig.load()
    setup_logging(cfg)
    with ProcessLock(cfg.lock_path):
        asyncio.run(run_async(cfg))
