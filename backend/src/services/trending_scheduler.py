# Trending Scheduler - GitHub 官方日榜每日抓取调度
"""每天 UTC 00:20 抓一次 github.com/trending（全语言 + 中文榜），存入快照表。

【为什么用进程内循环】与 cleanup_scheduler 同一套理由：零新依赖、单进程足够，
多实例靠 Redis 锁防同时抓；每 30 分钟检查一次「今天是否缺数据」，缺就补抓 ——
因此服务在白天重启 / 容器重建后也能自动把当天的快照补上，不需要精确 cron。

【失败策略】抓取 / 解析失败只记 WARNING，**不写半截数据、不阻塞服务**；
30 分钟后自动重试，直到成功或当天结束。接口永远读最近一次成功快照并标注日期。
"""

import asyncio
from datetime import date, datetime, timedelta, timezone
from typing import Optional

from loguru import logger

from src.core.config import settings
from src.core.redis_client import get_redis
from src.modules.discovery import github_trending as gt
from src.services import trending_store

_LOCK_TTL_SECONDS = 300  # 单次抓取（1 次页面请求 + 解析 + 落库）远小于 5 分钟
_loop_task: Optional[asyncio.Task] = None
_stop_event: Optional[asyncio.Event] = None


def build_lock_key(day: date, scope: str) -> str:
    return f"trending:daily:lock:{day.isoformat()}:{scope}"


def capture_time_passed(now: datetime) -> bool:
    """当前 UTC 时间是否已过当天的抓取时刻（之后才允许抓当天榜单）。"""
    utc = now.astimezone(timezone.utc)
    return (utc.hour, utc.minute) >= (
        settings.trending_cron_hour % 24,
        settings.trending_cron_minute % 60,
    )


def seconds_until_next_capture(now: datetime) -> float:
    """距离下一个 UTC 抓取时刻的秒数（永远 > 0）。"""
    utc = now.astimezone(timezone.utc)
    target = utc.replace(
        hour=settings.trending_cron_hour % 24,
        minute=settings.trending_cron_minute % 60,
        second=0,
        microsecond=0,
    )
    if target <= utc:
        target += timedelta(days=1)
    return max(1.0, (target - utc).total_seconds())


def _acquire_lock(day: date, scope: str) -> bool:
    """抢占当天该 scope 的抓取权；拿不到说明别的实例正在抓，跳过即可。"""
    client = get_redis()
    if client is None:
        return True
    try:
        return bool(
            client.set(
                build_lock_key(day, scope), "1", nx=True, ex=_LOCK_TTL_SECONDS
            )
        )
    except Exception as exc:  # noqa: BLE001 - Redis 故障不阻塞抓取，幂等 upsert 兜底
        logger.warning(f"[trending] 抢占抓取锁失败，按可抓处理: {exc}")
        return True


def _release_lock(day: date, scope: str) -> None:
    client = get_redis()
    if client is None:
        return
    try:
        client.delete(build_lock_key(day, scope))
    except Exception:  # noqa: BLE001
        pass


async def capture_scope(scope: str, day: Optional[date] = None) -> bool:
    """抓取并保存一个 scope 的当天快照。成功返回 True；失败仅记日志返回 False。"""
    target_day = day or datetime.now(timezone.utc).date()
    if not _acquire_lock(target_day, scope):
        logger.info(f"[trending] {target_day} {scope} 正由其他实例抓取，跳过")
        return False
    try:
        items = await gt.fetch_trending(scope)
        await asyncio.to_thread(
            trending_store.save_snapshot,
            target_day,
            scope,
            items,
            source_url=gt.build_url(scope),
            parser_version=gt.PARSER_VERSION,
        )
        top = items[0] if items else {}
        logger.info(
            f"[trending] 快照已保存 day={target_day} scope={scope} "
            f"count={len(items)} top={top.get('full_name')} "
            f"stars_today={top.get('stars_today')}"
        )
        return True
    except Exception as exc:  # noqa: BLE001 - 外部页面异常不能拖垮服务
        logger.warning(
            f"[trending] 抓取失败 day={target_day} scope={scope} "
            f"reason={type(exc).__name__}: {exc}"
        )
        return False
    finally:
        _release_lock(target_day, scope)


async def run_once(now: Optional[datetime] = None) -> int:
    """抓取当天所有缺失的 scope，返回成功保存的数量（调度与手工触发共用）。"""
    utc = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    day = utc.date()
    saved = 0
    for scope in gt.TRENDING_SCOPES:
        try:
            exists = await asyncio.to_thread(trending_store.has_snapshot, day, scope)
        except Exception:  # noqa: BLE001
            exists = False
        if exists:
            continue
        if await capture_scope(scope, day):
            saved += 1
    return saved


async def _loop(stop: asyncio.Event) -> None:
    while not stop.is_set():
        now = datetime.now(timezone.utc)
        if not capture_time_passed(now):
            wait = seconds_until_next_capture(now)
        else:
            try:
                await run_once(now)
            except Exception as exc:  # noqa: BLE001 - 循环本身不能死
                logger.warning(f"[trending] 定时抓取异常: {exc}")
            # 成功也再等一次检查：成功后 has_snapshot 为 True，下次直接睡到明天
            wait = min(
                float(settings.trending_retry_seconds),
                seconds_until_next_capture(now),
            )
            wait = max(60.0, wait)
        try:
            await asyncio.wait_for(stop.wait(), timeout=wait)
            return
        except asyncio.TimeoutError:
            pass


def start_trending_scheduler() -> None:
    """lifespan 启动时调用。开关关闭或未配置数据库时跳过。"""
    global _loop_task, _stop_event
    from src.core.db import is_database_configured

    if not settings.trending_enabled or not is_database_configured():
        logger.info("[trending] 官方日榜定时抓取未启动（开关关闭或未配置数据库）")
        return
    if _loop_task is not None and not _loop_task.done():
        return

    _stop_event = asyncio.Event()
    _loop_task = asyncio.create_task(_loop(_stop_event), name="trending-daily")
    logger.info(
        f"[trending] 官方日榜定时抓取已启动（UTC "
        f"{settings.trending_cron_hour:02d}:{settings.trending_cron_minute:02d}）"
    )


async def stop_trending_scheduler() -> None:
    global _loop_task, _stop_event
    if _stop_event is not None:
        _stop_event.set()
    if _loop_task is not None:
        try:
            await asyncio.wait_for(
                _loop_task, timeout=settings.trending_shutdown_timeout_seconds
            )
        except (asyncio.TimeoutError, asyncio.CancelledError):
            _loop_task.cancel()
        _loop_task = None
    _stop_event = None


__all__ = [
    "build_lock_key",
    "capture_scope",
    "capture_time_passed",
    "run_once",
    "seconds_until_next_capture",
    "start_trending_scheduler",
    "stop_trending_scheduler",
]
