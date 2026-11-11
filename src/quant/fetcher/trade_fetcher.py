"""逐笔成交采集器（M2-14 订单流足迹图）。

- backfill: 分两段 —— `_catch_up` 从交易所最新往旧翻到与本地接上（补断档），
  `_backfill_history` 从本地最新往旧翻到 days 边界（补历史）。
- run: 订阅 WS trades 频道，内存缓冲批量落盘（高频流严禁每笔写）

为什么 backfill 需要两段：OKX history-trades 只能按 tradeId 往旧翻。若只用
「从本地最新往旧」，一旦停机断档，断档期间的新数据永远补不到（实机停机
3 天后足迹图一直缺最近几天即此）。先补断档再补历史，才能保证时间轴连续。

实时流（BTC 每秒几条~几十条）必须缓冲后批量写，否则单笔 INSERT 会拖垮
进程并放大 parquet 重写开销；缓冲满或定时 flush 双触发。
"""
from __future__ import annotations

import asyncio
import time
from collections.abc import Callable
from typing import Any

from quant.foundation.logger import get_logger
from quant.models.trade import Trade
from quant.okx.client import OKXClient
from quant.okx.ws_client import WSClient, parse_trade
from quant.storage.trade_storage import TradeStorage


class TradeFetcher:
    """OKX 逐笔成交的回补 + 实时采集编排。"""

    def __init__(
        self,
        client: OKXClient,
        storage: TradeStorage,
        demo: bool = False,
        buffer_size: int = 500,
        flush_interval: float = 1.0,
    ) -> None:
        self._client = client
        self._storage = storage
        self._demo = demo
        self._buffer_size = buffer_size
        self._flush_interval = flush_interval
        self._buffer: list[Trade] = []
        self._lock = asyncio.Lock()
        self._log = get_logger("fetcher.trade")

    def backfill(self, inst_id: str, days: int = 1) -> int:
        """历史回补：先补断档（往新），再从最新往旧翻页到 days 天前。

        返回净新增条数。遵守 RateLimiter（history 桶）。

        为什么分两段：
        - 旧实现只用 `after`（往旧翻），起点是本地最新 tradeId。一旦数据断档
          （停机几天后再跑），从旧的最新处往旧翻**永远补不到断档期间的新数据**，
          足迹图会一直缺最近几天（本次实机故障即此）。
        - 现在先 `_catch_up`：从交易所最新往旧翻，直到与本地上次最新接上；
          再 `_backfill_history`：从（已更新的）本地最新往旧翻到 days 边界。
        - days 同时约束两段，避免长时间停机后一次拉取无限历史。
        """
        if days <= 0:
            return 0
        cutoff_ms = int(time.time() * 1000) - days * 24 * 3600 * 1000
        resume_id = self._storage.latest_trade_id(inst_id)
        self._log.info(
            f"backfill start inst={inst_id} days={days} from={resume_id or 'latest'}"
        )

        total = 0
        resume_ts = self._storage.latest_trade_ts(inst_id)
        if resume_id is not None:
            # 先补断档（最新 → 本地接续点），再从接续点往旧补历史
            total += self._catch_up(inst_id, resume_ts)
            total += self._backfill_history(inst_id, resume_id, cutoff_ms)
        else:
            # 本地无数据：直接从最新往旧翻
            total += self._backfill_history(inst_id, None, cutoff_ms)

        self._log.info(f"backfill done inst={inst_id} days={days} new={total}")
        return total

    # 单段翻页上限：history 桶 10 次/2s，1 万页≈100 万笔，足够覆盖一天现货；
    # 超出只记警告后停止，避免异常行情把 CLI 挂死。
    _MAX_PAGES = 10_000

    def _catch_up(self, inst_id: str, resume_ts: int | None) -> int:
        """补断档：从**交易所最新**用 after 往旧翻，翻到已接上本地数据为止。

        为什么不用 before：OKX `before=X` 返回「比 X 更新的**最新** N 条」，
        会跳过断档中间部分（实测只拿到 100 条就断），无法连续补齐。
        `after=None` 才是「从最新开始」，配合 after 游标逐页往旧，才能把
        断档区间连续覆盖。

        参数 resume_ts：本地已有最新成交的 ts；本页最旧 ts ≤ 它即视为接上。
        返回本段净新增数。边界：页数上限 + 游标未推进 双重防死循环。
        """
        if resume_ts is None:
            return 0
        total = 0
        page = 0
        after: str | None = None
        while True:
            page += 1
            rows = self._client.get_history_trades(inst_id, after=after, limit=100)
            if not rows:
                break
            total += self._storage.save_trades(rows)
            if page % 10 == 0:
                self._log.info(
                    f"backfill catch-up progress inst={inst_id} page={page} new={total}"
                )
            oldest_ts = min(int(t.ts) for t in rows)
            # 本页已翻到本地最新之前 → 断档区间已连续覆盖
            if oldest_ts <= resume_ts:
                self._log.info(
                    f"backfill caught up inst={inst_id} page={page} new={total}"
                )
                break
            prev = after
            after = rows[-1].trade_id  # 降序返回，最后一条最旧
            if after == prev:
                self._log.warning(f"backfill catch-up cursor stuck inst={inst_id}")
                break
            if page >= self._MAX_PAGES:
                self._log.warning(f"backfill catch-up page cap inst={inst_id}")
                break
        return total

    def _backfill_history(
        self, inst_id: str, start_id: str | None, cutoff_ms: int
    ) -> int:
        """从 start_id 往旧翻，补到 cutoff（原 backfill 行为）。

        start_id 用**补断档前**的本地最新：与 `_catch_up` 从同一点反向出发，
        避免重复拉取断档段。None 表示本地无数据，从交易所最新开始。
        """
        after = start_id
        total = 0
        page = 0
        while True:
            page += 1
            rows = self._client.get_history_trades(inst_id, after=after, limit=100)
            if not rows:
                break
            total += self._storage.save_trades(rows)
            if page % 10 == 0:
                self._log.info(
                    f"backfill history progress inst={inst_id} page={page} new={total}"
                )
            oldest_ts = min(int(t.ts) for t in rows)
            if oldest_ts < cutoff_ms:
                self._log.info(f"backfill hit days cutoff inst={inst_id} page={page}")
                break
            prev_after = after
            after = rows[-1].trade_id
            if after == prev_after:
                self._log.warning(f"backfill cursor stuck inst={inst_id}; stop")
                break
            if page >= self._MAX_PAGES:
                self._log.warning(f"backfill page cap reached inst={inst_id}; stop")
                break
        return total

    async def run(self, inst_id: str) -> None:
        """实时采集主循环：订阅 trades 频道 + 后台定时 flush，直到取消/断开。

        与 ws.run() 同 task 树：ws.run 断线自动重连，run() 不主动结束；
        进程退出时由调用方取消 task，finally 冲刷剩余缓冲并关闭 ws。
        """
        ws = WSClient(demo=self._demo)
        await ws.subscribe("trades", inst_id, self._on_trade)
        flush = asyncio.create_task(self._flush_loop())
        try:
            await ws.run()
        finally:
            flush.cancel()
            async with self._lock:
                await self._flush_locked()
            await ws.close()

    async def _on_trade(self, item: dict[str, Any]) -> None:
        """WS trades 频道回调：解析入缓冲，满则冲刷。"""
        trade = parse_trade(item)
        if trade is None:
            return
        async with self._lock:
            self._buffer.append(trade)
            if len(self._buffer) >= self._buffer_size:
                await self._flush_locked()

    async def _flush_loop(self) -> None:
        """后台定时 flush，避免低频品种数据滞留内存或进程崩溃丢数据。"""
        try:
            while True:
                await asyncio.sleep(self._flush_interval)
                async with self._lock:
                    await self._flush_locked()
        except asyncio.CancelledError:
            raise

    async def _flush_locked(self) -> None:
        """在持锁前提下把缓冲批量落盘（调用方负责加锁）。"""
        if not self._buffer:
            return
        batch = self._buffer
        self._buffer = []
        try:
            saved = self._storage.save_trades(batch)
            self._log.debug(f"flush trades batch={len(batch)} saved={saved}")
        except Exception as e:  # noqa: BLE001
            self._log.warning(f"trade flush failed: {e}")


# 占位以满足类型检查（Callback 签名为 (dict) -> Awaitable[None]）
_ = Callable
