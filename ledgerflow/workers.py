"""Async background dispatchers for guaranteed receipts and rate-limited announcements (aiogram 3)."""

from __future__ import annotations

import asyncio
import logging
import time
from datetime import datetime, timezone
from pathlib import Path

from aiogram import Bot
from aiogram.enums import ParseMode
from aiogram.exceptions import (
    TelegramAPIError,
    TelegramBadRequest,
    TelegramForbiddenError,
    TelegramNetworkError,
    TelegramRetryAfter,
)
from aiogram.types import ReplyParameters

from ledgerflow.domain import mask_secret
from ledgerflow.repository import LedgerRepository, ReceiptItem

logger = logging.getLogger(__name__)

RECEIPT_BACKOFF = (10.0, 30.0, 120.0, 300.0)
ANNOUNCE_PACE_SECONDS = 1.2
MAX_RETRY_AFTER = 3
MAX_RECEIPT_ATTEMPTS = 24
_PERMANENT_BAD_REQUEST_HINTS = ("chat not found", "user is deactivated", "peer_id_invalid", "message is too long")


class BusinessLinkCache:
    """在 Business 路由、回执派发与定向通知间共享的 Business 连接状态缓存。"""

    def __init__(self, max_size: int = 2000) -> None:
        self._by_link: dict[str, tuple[int, bool]] = {}
        self._owner_live: dict[int, tuple[str, float]] = {}
        self._max_size = max_size

    def get_link(self, link_id: str) -> tuple[int, bool] | None:
        return self._by_link.get(link_id)

    def set_link(self, link_id: str, owner_id: int, enabled: bool) -> None:
        if len(self._by_link) >= self._max_size:
            self._by_link.clear()
        self._by_link[link_id] = (owner_id, enabled)
        self._owner_live.pop(owner_id, None)

    def mark_link_disabled(self, link_id: str, owner_id: int) -> None:
        self.set_link(link_id, owner_id, False)

    def get_live_link(self, owner_id: int, ttl_seconds: float = 60.0) -> str | None:
        cached = self._owner_live.get(owner_id)
        if cached and time.monotonic() - cached[1] < ttl_seconds:
            return cached[0]
        return None

    def set_live_link(self, owner_id: int, link_id: str) -> None:
        if len(self._owner_live) >= self._max_size:
            self._owner_live.clear()
        self._owner_live[owner_id] = (link_id, time.monotonic())
        if len(self._by_link) >= self._max_size:
            self._by_link.clear()
        self._by_link[link_id] = (owner_id, True)

    def invalidate_owner(self, owner_id: int) -> None:
        self._owner_live.pop(owner_id, None)
        for lid in [k for k, (oid, _) in self._by_link.items() if oid == owner_id]:
            self._by_link.pop(lid, None)


def _receipt_retry_delay(attempts: int) -> float:
    idx = max(0, attempts)
    if idx < len(RECEIPT_BACKOFF):
        return RECEIPT_BACKOFF[idx]
    if idx < 12:
        return 300.0
    if idx < 20:
        return 1800.0
    return 3600.0


class ReceiptDispatcher:
    """Delivers queued HTML receipts and optional pins with claim-before-send, retry bounds, and anti-stale pin."""

    def __init__(self, repo: LedgerRepository, bot: Bot, link_cache: BusinessLinkCache | None = None) -> None:
        self.repo = repo
        self.bot = bot
        self.link_cache = link_cache or BusinessLinkCache()
        self._wake = asyncio.Event()
        self._stop = asyncio.Event()
        self._task: asyncio.Task[None] | None = None
        self._lock = asyncio.Lock()
        self._tried_links: dict[int, set[str]] = {}

    def wake(self) -> None:
        self._wake.set()

    def start(self) -> None:
        recovered = self.repo.recover_receipts_on_startup()
        if recovered:
            logger.warning("Recovered %s in-flight receipts as uncertain on startup", recovered)
        if self._task is None or self._task.done():
            self._stop.clear()
            self._task = asyncio.create_task(self._loop(), name="ledgerflow-receipts")

    async def stop(self) -> None:
        self._stop.set()
        self._wake.set()
        if self._task is not None:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
            self._task = None

    async def _loop(self) -> None:
        while not self._stop.is_set():
            try:
                await self.flush_due_once()
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("ReceiptDispatcher loop error")
            self._wake.clear()
            try:
                await asyncio.wait_for(self._wake.wait(), timeout=5.0)
            except asyncio.TimeoutError:
                pass

    async def flush_due_once(self) -> int:
        sent_count = 0
        seen_ids: set[int] = set()
        async with self._lock:
            for _ in range(20):
                if self._stop.is_set():
                    break
                item = self.repo.claim_due_receipt()
                if item is None:
                    break
                if item.id in seen_ids:
                    # 防止极端时钟回拨下同轮死循环
                    self.repo.mark_receipt_retry(item.id, 1.0, "Deferred to next cycle")
                    break
                seen_ids.add(item.id)
                if await self._send_one(item):
                    sent_count += 1
        return sent_count

    def _schedule_retry_or_fail(self, item: ReceiptItem, delay: float, reason: str) -> None:
        """统一执行重试上限检查：所有可重试异常达 MAX_RECEIPT_ATTEMPTS 后转为 failed 并保留记录。"""
        if item.attempts >= MAX_RECEIPT_ATTEMPTS:
            self.repo.mark_receipt_failed(
                item.id,
                item.owner_id,
                f"Max attempts ({MAX_RECEIPT_ATTEMPTS}) reached: {reason}",
            )
            self._tried_links.pop(item.id, None)
            logger.warning("Receipt #%s failed permanently after %s attempts: %s", item.id, item.attempts, reason)
            return
        self.repo.mark_receipt_retry(item.id, delay, reason)

    async def _try_switch_link(self, item: ReceiptItem, failed_link: str) -> bool:
        """核验失效连接并切换至尚未尝试过的其他有效连接，杜绝失效连接间乒乓切换。"""
        if len(self._tried_links) >= 2000:
            self._tried_links.clear()
        tried = self._tried_links.setdefault(item.id, set())
        tried.add(failed_link)

        # 探测确认当前连接是否确实失效或被撤销回复权限；确认失效则持久化禁用并同步缓存
        link_confirmed_dead = False
        if hasattr(self.bot, "get_business_connection"):
            try:
                info = await self.bot.get_business_connection(failed_link)
                rights = getattr(info, "rights", None)
                can_reply = rights is None or getattr(rights, "can_reply", True) is not False
                if info.user.id != item.owner_id or not info.is_enabled or not can_reply:
                    link_confirmed_dead = True
            except (TelegramBadRequest, TelegramForbiddenError):
                link_confirmed_dead = True
            except TelegramAPIError:
                pass

        if link_confirmed_dead:
            self.repo.upsert_link(failed_link, item.owner_id, False)
            self.link_cache.mark_link_disabled(failed_link, item.owner_id)
        else:
            self.link_cache.invalidate_owner(item.owner_id)

        for alt_id, enabled in self.repo.list_owner_links(item.owner_id, limit=8):
            if enabled and alt_id not in tried:
                self.repo.switch_receipt_link(item.id, alt_id)
                logger.info("Receipt #%s switched to alternate business link %s", item.id, mask_secret(alt_id))
                return True
        return False

    async def _send_one(self, item: ReceiptItem) -> bool:
        link_id = item.link_id
        reply_params = ReplyParameters(message_id=item.reply_msg_id, allow_sending_without_reply=True) if item.reply_msg_id else None
        try:
            sent = await self.bot.send_message(
                chat_id=item.chat_id,
                text=item.html_text,
                parse_mode=ParseMode.HTML,
                business_connection_id=link_id,
                reply_parameters=reply_params,
            )
        except TelegramRetryAfter as exc:
            delay = max(float(exc.retry_after), 1.0)
            self._schedule_retry_or_fail(item, delay, f"RetryAfter {delay}s")
            logger.warning("Receipt #%s rate-limited (%ss, attempt %s)", item.id, delay, item.attempts)
            return False
        except TelegramNetworkError as exc:
            # 网络超时或断连时，Telegram 可能已收到并投递消息，标记为 uncertain 防止静默重复发回执
            self.repo.mark_receipt_uncertain(item.id, item.owner_id, f"NetworkError (delivery uncertain): {exc}")
            self._tried_links.pop(item.id, None)
            logger.warning("Receipt #%s marked uncertain due to network error: %s", item.id, exc)
            return False
        except TelegramForbiddenError as exc:
            self.repo.mark_receipt_failed(item.id, item.owner_id, f"Forbidden: {exc}")
            self._tried_links.pop(item.id, None)
            logger.warning("Receipt #%s marked failed permanently (forbidden): %s", item.id, exc)
            return False
        except TelegramBadRequest as exc:
            low = str(exc).lower()
            if "business" in low or "connection" in low:
                await self._try_switch_link(item, link_id)
                delay = _receipt_retry_delay(item.attempts - 1)
                self._schedule_retry_or_fail(item, delay, f"BadRequest: {exc}")
                return False
            if any(h in low for h in _PERMANENT_BAD_REQUEST_HINTS):
                self.repo.mark_receipt_failed(item.id, item.owner_id, f"BadRequest: {exc}")
                self._tried_links.pop(item.id, None)
                logger.warning("Receipt #%s marked failed permanently (bad request): %s", item.id, exc)
                return False
            delay = _receipt_retry_delay(item.attempts - 1)
            self._schedule_retry_or_fail(item, delay, f"BadRequest: {exc}")
            return False
        except (TelegramAPIError, Exception) as exc:
            delay = _receipt_retry_delay(item.attempts - 1)
            self._schedule_retry_or_fail(item, delay, f"{type(exc).__name__}: {exc}")
            logger.warning("Receipt #%s delivery failed (attempt %s): %s", item.id, item.attempts, exc)
            return False

        sent_msg_id = getattr(sent, "message_id", None)
        self.repo.mark_receipt_sent(item.id, tg_msg_id=sent_msg_id)
        self._tried_links.pop(item.id, None)

        # 仅当本回执为该客户最新账务回执时才置顶，避免乱序重试的旧回执覆盖最新余额
        if item.should_pin and sent_msg_id:
            if not self.repo.is_latest_receipt_for_chat(item.owner_id, item.chat_id, item.id):
                logger.info("Skipped pinning stale receipt #%s for chat %s", item.id, item.chat_id)
            else:
                try:
                    await self.bot.pin_chat_message(
                        chat_id=item.chat_id,
                        message_id=sent_msg_id,
                        business_connection_id=link_id,
                        disable_notification=True,
                    )
                except TelegramAPIError as exc:
                    logger.info("Best-effort pin skipped for receipt #%s: %s", item.id, exc)
        return True


class AnnouncementDispatcher:
    """Rate-limited targeted notification dispatcher yielding to receipts."""

    def __init__(self, repo: LedgerRepository, bot: Bot, link_cache: BusinessLinkCache | None = None) -> None:
        self.repo = repo
        self.bot = bot
        self.link_cache = link_cache or BusinessLinkCache()
        self._link_cache = self.link_cache._owner_live
        self._wake = asyncio.Event()
        self._stop = asyncio.Event()
        self._task: asyncio.Task[None] | None = None

    def wake(self) -> None:
        self._wake.set()

    def start(self) -> None:
        self.repo.recover_announcements_on_startup()
        if self._task is None or self._task.done():
            self._stop.clear()
            self._task = asyncio.create_task(self._loop(), name="ledgerflow-announcements")

    async def stop(self) -> None:
        self._stop.set()
        self._wake.set()
        if self._task is not None:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
            self._task = None

    async def _loop(self) -> None:
        while not self._stop.is_set():
            idle_timeout = 30.0
            try:
                if self.repo.has_running_announcement():
                    idle_timeout = 3.0
                    if self.repo.has_due_receipts():
                        await asyncio.sleep(0.5)
                        continue
                    if await self.step_once():
                        await asyncio.sleep(ANNOUNCE_PACE_SECONDS)
                        continue
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("AnnouncementDispatcher loop error")
                idle_timeout = 3.0
            self._wake.clear()
            try:
                await asyncio.wait_for(self._wake.wait(), timeout=idle_timeout)
            except asyncio.TimeoutError:
                pass

    def invalidate_link(self, owner_id: int) -> None:
        self.link_cache.invalidate_owner(owner_id)

    async def pick_live_link(self, owner_id: int) -> str | None:
        cached = self.link_cache.get_live_link(owner_id, ttl_seconds=60.0)
        if cached:
            return cached
        for link_id, enabled in self.repo.list_owner_links(owner_id, limit=8):
            if not enabled:
                continue
            try:
                info = await self.bot.get_business_connection(link_id)
                rights = getattr(info, "rights", None)
                can_reply = rights is None or getattr(rights, "can_reply", True) is not False
                if info.user.id != owner_id or not info.is_enabled:
                    self.repo.upsert_link(link_id, info.user.id, bool(info.is_enabled))
                    self.link_cache.set_link(link_id, info.user.id, bool(info.is_enabled) and can_reply)
                    continue
                if not can_reply:
                    self.link_cache.mark_link_disabled(link_id, owner_id)
                    continue
                self.link_cache.set_live_link(owner_id, link_id)
                return link_id
            except (TelegramBadRequest, TelegramForbiddenError):
                self.repo.upsert_link(link_id, owner_id, False)
                self.link_cache.mark_link_disabled(link_id, owner_id)
            except TelegramNetworkError:
                return link_id
            except TelegramAPIError:
                continue
        self.link_cache.invalidate_owner(owner_id)
        return None

    async def step_once(self) -> bool:
        claimed = self.repo.claim_next_delivery()
        if not claimed:
            return False
        job, dlv = claimed
        link_id = await self.pick_live_link(job.owner_id)
        if not link_id:
            self.repo.finish_delivery(dlv.id, "failed", error_text="No active Business connection")
            return True

        try:
            sent = await self.bot.send_message(
                chat_id=dlv.chat_id,
                text=job.body_text,
                business_connection_id=link_id,
                disable_notification=True,
            )
            self.repo.finish_delivery(dlv.id, "sent", tg_msg_id=sent.message_id)
        except TelegramRetryAfter as exc:
            delay = max(float(exc.retry_after), 1.0)
            if dlv.attempts < MAX_RETRY_AFTER:
                self.repo.finish_delivery(dlv.id, "pending", error_text=f"RetryAfter {delay}s", delay_seconds=delay)
            else:
                self.repo.finish_delivery(dlv.id, "failed", error_text=f"RetryAfter exhausted: {exc}")
        except TelegramNetworkError as exc:
            self.repo.finish_delivery(dlv.id, "uncertain", error_text=f"Uncertain network delivery: {exc}")
        except (TelegramBadRequest, TelegramForbiddenError) as exc:
            low = str(exc).lower()
            if "business" in low or "connection" in low:
                self.invalidate_link(job.owner_id)
            self.repo.finish_delivery(dlv.id, "failed", error_text=f"{type(exc).__name__}: {exc}")
        except TelegramAPIError as exc:
            self.repo.finish_delivery(dlv.id, "failed", error_text=f"{type(exc).__name__}: {exc}")
        return True


def prune_backup_files(directory: Path, pattern: str, keep: int) -> None:
    """按文件名时间序保留最近 keep 份备份，仅在当前备份成功落盘后调用。"""
    if keep <= 0 or not directory.is_dir():
        return
    files = sorted(directory.glob(pattern))
    for old in files[:-keep]:
        old.unlink(missing_ok=True)


class BackupScheduler:
    """后台定时热备份调度器：定期执行原子热备份、完整性校验、旧备份清理与可选异地镜像。"""

    def __init__(
        self,
        repo: LedgerRepository,
        backup_dir: Path,
        *,
        interval_hours: int = 24,
        keep_count: int = 10,
        mirror_dir: Path | None = None,
    ) -> None:
        self.repo = repo
        self.backup_dir = backup_dir
        self.interval_hours = max(0, interval_hours)
        self.keep_count = max(1, keep_count)
        self.mirror_dir = mirror_dir
        self._stop = asyncio.Event()
        self._task: asyncio.Task[None] | None = None

    def start(self) -> None:
        if self.interval_hours <= 0:
            return
        if self._task is None or self._task.done():
            self._stop.clear()
            self._task = asyncio.create_task(self._loop(), name="ledgerflow-backup")

    async def stop(self) -> None:
        self._stop.set()
        if self._task is not None:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
            self._task = None

    async def run_once(self) -> Path:
        ts = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        dest = self.backup_dir / f"jzbot-auto-{ts}.db"
        path = await asyncio.to_thread(self.repo.hot_backup, dest, mirror_dir=self.mirror_dir, verify=True)
        prune_backup_files(self.backup_dir, "jzbot-auto-*.db", self.keep_count)
        if self.mirror_dir is not None:
            prune_backup_files(self.mirror_dir, "jzbot-auto-*.db", self.keep_count)
        logger.info("Scheduled hot backup verified: %s", path.name)
        return path

    async def _loop(self) -> None:
        interval_sec = float(self.interval_hours * 3600)
        while not self._stop.is_set():
            try:
                await asyncio.wait_for(self._stop.wait(), timeout=interval_sec)
                break
            except asyncio.TimeoutError:
                pass
            try:
                await self.run_once()
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("Scheduled hot backup failed")
