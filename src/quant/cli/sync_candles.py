"""sync-candles 命令：把本地 K线增量同步到最近一根已收盘 bar。

用法：
  quant sync-candles                                  # 按配置同步一次后退出
  quant sync-candles --inst BTC-USDT,ETH-USDT --bar 1H,4H
  quant sync-candles --loop --interval 300            # 常驻，供 supervisor 托管

与 `fetch-candles` 的区别：不需要传日期，终点自动取「最近已收盘的 bar」，
起点取断点，适合定时轮询。未收盘的最后一根不落盘，避免污染回测与日报。
默认同步 `[candles] bars` 列出的全部周期。
"""
from __future__ import annotations

import json
import os
import time

from redis import Redis as SyncRedis

from quant.fetcher.candle_fetcher import CandleFetcher
from quant.foundation.config import Settings
from quant.foundation.heartbeat import HEARTBEAT_PREFIX, default_ttl
from quant.foundation.logger import get_logger, setup_logger
from quant.okx.client import OKXClient
from quant.storage.quality import QualityReporter


def _beat(redis_client, interval: int, log) -> None:
    """写一轮心跳（同步进程，不额外起后台 task）。

    candles 是同步 CLI，用同步 Redis 客户端逐轮写；写失败只记日志，
    不能让 Redis 抖动打断 K 线同步。
    """
    if redis_client is None:
        return
    payload = {"ts": int(time.time() * 1000), "pid": os.getpid()}
    try:
        redis_client.set(
            f"{HEARTBEAT_PREFIX}:candles",
            json.dumps(payload),
            ex=default_ttl(interval),
        )
    except Exception as e:  # noqa: BLE001
        log.warning(f"heartbeat write failed: {e}")


def _connect_redis(settings: Settings, log):
    """连接同步 Redis；失败返回 None（心跳缺失不影响 K 线同步）。"""
    try:
        client = SyncRedis.from_url(settings.redis.url, decode_responses=True)
        client.ping()
        return client
    except Exception as e:  # noqa: BLE001
        log.warning(f"redis unavailable, heartbeat disabled: {e}")
        return None


class _FailureLogThrottle:
    """连续失败日志节流：首次立即报，之后按间隔汇总，恢复时记一条 INFO。

    代理欠费等持续故障下，--loop 每轮每个组合都记一条 error 会迅速淹没日志。
    本类只聚合日志，不改变同步行为：每轮仍照常尝试，成功立即记「已恢复」。
    每个 key（inst×bar）独立计数，互不干扰。
    """

    SUMMARY_INTERVAL_S = 600.0  # 连续失败时每 10 分钟一条汇总

    def __init__(self) -> None:
        self._failures: dict[str, int] = {}
        self._first_ts: dict[str, float] = {}
        self._last_summary: dict[str, float] = {}

    def record(self, key: str, error: Exception, log, now: float | None = None) -> None:
        """记一次失败（首次立即报，之后按间隔汇总）。"""
        now = time.monotonic() if now is None else now
        count = self._failures.get(key, 0) + 1
        first = self._first_ts.get(key, now)
        self._failures[key] = count
        self._first_ts[key] = first
        if count == 1:
            log.error(f"sync failed key={key}: {error}")
            self._last_summary[key] = now
            return
        last = self._last_summary.get(key, first)
        if now - last >= self.SUMMARY_INTERVAL_S:
            dur = (now - first) / 60
            log.error(
                f"sync still failing key={key}: {count} failures over {dur:.0f}min, "
                f"last: {error}"
            )
            self._last_summary[key] = now

    def reset(self, key: str, log) -> None:
        """成功时调用：若之前连续失败过，记一条恢复 INFO 并清空计数。"""
        count = self._failures.pop(key, 0)
        self._first_ts.pop(key, None)
        self._last_summary.pop(key, None)
        if count > 0:
            log.info(f"sync recovered key={key} after {count} failures")


def _sync_once(
    fetcher: CandleFetcher,
    insts: list[str],
    bars: list[str],
    lookback_bars: int,
    log,
    reporter=None,
    window_bars: int = 5000,
    first_sync_bars: int = 0,
    throttle: _FailureLogThrottle | None = None,
) -> int:
    """同步一轮（insts × bars），返回净增根数合计。

    单个品种/周期失败只记日志，不影响其余组合继续同步。
    同步成功后顺带刷新数据质量报告（失败不影响同步结果）。
    """
    total = 0
    for bar in bars:
        for inst in insts:
            key = f"{inst}/{bar}"
            try:
                total += fetcher.sync(
                    inst,
                    bar,
                    lookback_bars=lookback_bars,
                    first_sync_bars=first_sync_bars,
                )
            except Exception as e:  # noqa: BLE001
                if throttle is not None:
                    throttle.record(key, e, log)
                else:
                    log.error(f"sync failed inst={inst} bar={bar}: {e}")
                continue
            if throttle is not None:
                throttle.reset(key, log)
            if reporter is None:
                continue
            try:
                report = reporter.check(inst, bar, window_bars=window_bars)
            except Exception as e:  # noqa: BLE001
                log.warning(f"quality report failed inst={inst} bar={bar}: {e}")
                continue
            if report is not None and report["summary"].get("gaps_open"):
                log.warning(
                    f"quality gaps inst={inst} bar={bar} "
                    f"open={report['summary']['gaps_open']}"
                )
    return total


def main(args) -> int:
    """同步 K线。返回退出码。"""
    settings = Settings.load(args.config)
    setup_logger(**settings.logging.model_dump())
    log = get_logger("cli.sync_candles")

    insts = (
        [s.strip() for s in args.inst.split(",") if s.strip()]
        if args.inst
        else list(settings.candles.insts)
    )
    if not insts:
        log.error("no inst configured (set [candles] insts or pass --inst)")
        return 1

    bars = (
        [s.strip() for s in args.bar.split(",") if s.strip()]
        if args.bar
        else settings.candles.resolved_bars
    )
    if not bars:
        log.error("no bar configured (set [candles] bars or pass --bar)")
        return 1
    interval = (
        args.interval
        if args.interval is not None
        else settings.candles.interval_seconds
    )
    lookback = (
        args.lookback_bars
        if args.lookback_bars is not None
        else settings.candles.lookback_bars
    )
    first_sync_bars = settings.candles.first_sync_bars

    client = OKXClient(settings.okx)
    redis_client = None
    try:
        fetcher = CandleFetcher(client, settings.storage.data_dir)
        reporter = (
            QualityReporter(settings.storage.data_dir)
            if settings.quality.enabled
            else None
        )
        window_bars = settings.quality.window_bars
        if not args.loop:
            total = _sync_once(
                fetcher, insts, bars, lookback, log, reporter, window_bars,
                first_sync_bars,
            )
            log.info(f"sync done insts={insts} bars={bars} new={total}")
            return 0

        if interval <= 0:
            log.error(f"--loop requires positive interval, got {interval}")
            return 1
        redis_client = _connect_redis(settings, log)
        throttle = _FailureLogThrottle()
        log.info(
            f"candle sync loop started insts={insts} bars={bars} "
            f"interval={interval}s lookback={lookback}"
        )
        while True:
            started = time.monotonic()
            total = _sync_once(
                fetcher, insts, bars, lookback, log, reporter, window_bars,
                first_sync_bars, throttle,
            )
            _beat(redis_client, interval, log)
            log.info(f"sync round done insts={insts} bars={bars} new={total}")
            # 扣除本轮耗时，避免慢网络下间隔不断被拉长
            elapsed = time.monotonic() - started
            time.sleep(max(1.0, interval - elapsed))
    finally:
        if redis_client is not None:
            try:
                redis_client.close()
            except Exception as e:  # noqa: BLE001
                log.warning(f"close redis failed: {e}")
        client.close()
