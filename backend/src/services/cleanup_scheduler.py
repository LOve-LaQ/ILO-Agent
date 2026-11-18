# Cleanup Scheduler - 进程内数据生命周期定时调度
"""把 `retention_cleanup.run_cleanup()` 挂进应用生命周期，每天自动跑一次。

【为什么不是独立脚本】此前 `retention_cleanup.py` 写好了却没有任何调用方：
news_scheduler 只调度资讯采集，lifespan 也没挂。结果冷静期到期的账号永远停在
is_active=False，`deleted_at` 永不写入，注销承诺不兑现，行为流水也无限增长。
更隐蔽的是 Docker 镜像只 COPY backend/src/，根目录脚本压根没进镜像。

【为什么用进程内循环而不是 APScheduler】
- APScheduler 是可选依赖（缺了就静默降级），清理是合规动作，不能因为少装一个包就消失；
- 单进程 uvicorn 部署，一个 `asyncio.sleep` 循环足够，零新依赖、零额外进程；
- 多 worker 部署时靠 Redis 锁保证「全集群每天只跑一次」——拿不到锁的 worker 跳过当天。
Redis 不可用则退化为「每进程各跑一次」：清理幂等（按时间戳筛选 + deleted_at 哨兵），
重复执行无害，所以这里 fail-open 而非阻断。

执行时间：每天 UTC 的 CLEANUP_CRON_HOUR:CLEANUP_CRON_MINUTE（默认 03:00 UTC = 11:00 北京时间）。
任务本身是同步 DB IO，用 asyncio.to_thread 丢线程池，不阻塞事件循环。
"""

import asyncio
from datetime import datetime, timedelta, timezone
from typing import Optional

from loguru import logger

from src.core.config import settings
from src.core.redis_client import get_redis

# 锁的 TTL 必须大于「一次清理的最坏耗时」但小于调度间隔（24h）。
# 取 6 小时：即使某次清理卡住，也不会挡住第二天的窗口；又足够覆盖正常执行。
_LOCK_TTL_SECONDS = 6 * 3600
_LOCK_KEY = "cleanup:daily:lock"

_cleanup_task: Optional[asyncio.Task] = None
_stop_event: Optional[asyncio.Event] = None


def _seconds_until_next_run() -> float:
    """距离下一个 UTC HH:MM 的秒数（永远返回 > 0）"""
    now = datetime.now(timezone.utc)
    target = now.replace(
        hour=settings.cleanup_cron_hour % 24,
        minute=settings.cleanup_cron_minute % 60,
        second=0,
        microsecond=0,
    )
    if target <= now:
        target += timedelta(days=1)
    return max(1.0, (target - now).total_seconds())


def _acquire_day_lock() -> bool:
    """Redis SET NX 抢占当天执行权。返回 False 表示别的 worker 已经跑了。"""
    client = get_redis()
    if client is None:
        return True  # fail-open：幂等任务，多跑无害
    try:
        return bool(client.set(_LOCK_KEY, "1", nx=True, ex=_LOCK_TTL_SECONDS))
    except Exception as e:  # noqa: BLE001
        logger.warning(f"[cleanup] 抢占日锁失败，按本次执行处理: {e}")
        return True


async def _run_once() -> None:
    if not _acquire_day_lock():
        logger.info("[cleanup] 今日清理已由其他实例执行，本实例跳过")
        return
    from src.services.retention_cleanup import run_cleanup

    try:
        summary = await asyncio.to_thread(run_cleanup)
        logger.info(f"[cleanup] 定时清理完成: {summary}")
    except Exception as e:  # noqa: BLE001 - 清理失败不能拖垮整个服务
        logger.exception(f"[cleanup] 定时清理失败（不影响服务运行）: {e}")


async def _loop(stop: asyncio.Event) -> None:
    while not stop.is_set():
        wait = _seconds_until_next_run()
        logger.info(
            f"[cleanup] 下次数据生命周期清理在 "
            f"{wait / 3600:.1f} 小时后（UTC "
            f"{settings.cleanup_cron_hour:02d}:{settings.cleanup_cron_minute:02d}）"
        )
        try:
            await asyncio.wait_for(stop.wait(), timeout=wait)
            return  # stop 被设置，直接退出
        except asyncio.TimeoutError:
            pass  # 到点了，执行
        await _run_once()


def start_cleanup_scheduler() -> None:
    """在 lifespan 启动时调用。缺少数据库配置时直接跳过，避免无意义的每日告警。"""
    global _cleanup_task, _stop_event
    from src.core.db import is_database_configured

    if not settings.cleanup_enabled or not is_database_configured():
        logger.info("[cleanup] 定时清理未启动（开关关闭或未配置数据库）")
        return
    if _cleanup_task is not None and not _cleanup_task.done():
        return

    _stop_event = asyncio.Event()
    _cleanup_task = asyncio.create_task(_loop(_stop_event), name="retention-cleanup")
    logger.info("[cleanup] 数据生命周期定时清理已启动")


async def stop_cleanup_scheduler() -> None:
    """在 lifespan 关闭时调用：置停止事件并等待循环退出。"""
    global _cleanup_task, _stop_event
    if _stop_event is not None:
        _stop_event.set()
    if _cleanup_task is not None:
        try:
            await asyncio.wait_for(
                _cleanup_task, timeout=settings.cleanup_shutdown_timeout_seconds
            )
        except (asyncio.TimeoutError, asyncio.CancelledError):
            _cleanup_task.cancel()
        _cleanup_task = None
    _stop_event = None


__all__ = ["start_cleanup_scheduler", "stop_cleanup_scheduler"]
