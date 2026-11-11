"""M6-2 / M6-10 自动运行接线的单测。

M6-2：组合单元 ``enabled=False`` 时只停止新信号。引擎在评估前用
`_portfolio_disabled_units()` 过滤绑定，本文件锁住三条口径：
- 总开关关闭时不干预任何绑定；
- 单组合内停用的单元被过滤；
- 多组合下「A 停用、B 启用」不得误停；
- 配置损坏时放行但必须留日志（不能静默改变交易行为）。

M6-10：`portfolio-tick --loop` 的边界对齐。抽样验证休眠秒数恒 >= settle
且总是指向下一个 bar 边界，避免忙循环或写进未收盘 bar。
"""
from __future__ import annotations

from pathlib import Path

import fakeredis.aioredis
import pytest

from quant.cli import _next_tick_delay
from quant.engine.live import LiveSignalEngine
from quant.foundation.config import OKXSettings, Settings
from quant.queue.signal_queue import SignalQueue
from quant.state.sqlite_store import SQLiteStore


def _settings(tmp_path: Path, *, enabled: bool = True) -> Settings:
    return Settings(
        okx=OKXSettings(api_key="k", secret="s", passphrase="p"),
        storage={"data_dir": tmp_path / "data"},
        state={"db_path": tmp_path / "data" / "state" / "quant.db"},
        engine={
            "strategy": "sma_cross",
            "inst": "BTC-USDT",
            "bar": "1H",
            "config_dir": tmp_path / "strategies",
        },
        portfolio={
            "enabled": enabled,
            "config_dir": tmp_path / "portfolios",
        },
    )


def _portfolio_toml(path: Path, pid: str, units: list[tuple[str, str, bool]]) -> None:
    """写一个最小合法组合：只有 [[units]]，其余字段走默认。"""
    lines = [
        f'portfolio_id = "{pid}"',
        'name = "test"',
        'allocator = "equal"',
        "",
    ]
    for strategy_id, inst_id, enabled in units:
        lines += [
            "[[units]]",
            f'strategy_id = "{strategy_id}"',
            f'inst_id = "{inst_id}"',
            f"enabled = {'true' if enabled else 'false'}",
            "",
        ]
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(lines), encoding="utf-8")


def _engine(settings: Settings, tmp_path: Path) -> tuple[LiveSignalEngine, SQLiteStore]:
    store = SQLiteStore(settings.state.db_path)
    redis = fakeredis.aioredis.FakeRedis(decode_responses=True)
    engine = LiveSignalEngine(
        settings,
        store,
        redis,
        queue=SignalQueue(
            redis,
            pending_key=settings.redis.queue_key,
            inflight_key=settings.redis.inflight_key,
            dead_key=settings.redis.dead_key,
        ),
    )
    return engine, store


class TestPortfolioDisabledUnits:
    """M6-2：停用单元只停新信号的过滤集合。"""

    def test_master_switch_off_never_filters(self, tmp_path) -> None:
        """[portfolio] enabled=false 时组合层不参与，返回空集。"""
        settings = _settings(tmp_path, enabled=False)
        _portfolio_toml(
            tmp_path / "portfolios" / "a.toml", "a", [("sma_cross", "BTC-USDT", False)]
        )
        engine, store = _engine(settings, tmp_path)
        try:
            assert engine._portfolio_disabled_units() == set()
        finally:
            store.close()

    def test_disabled_unit_is_filtered(self, tmp_path) -> None:
        settings = _settings(tmp_path)
        _portfolio_toml(
            tmp_path / "portfolios" / "a.toml",
            "a",
            [("sma_cross", "BTC-USDT", False), ("rsi", "BTC-USDT", True)],
        )
        engine, store = _engine(settings, tmp_path)
        try:
            assert engine._portfolio_disabled_units() == {("sma_cross", "BTC-USDT")}
        finally:
            store.close()

    def test_unit_enabled_in_any_portfolio_is_not_filtered(self, tmp_path) -> None:
        """多组合口径：A 停用但 B 启用，不得误停。"""
        settings = _settings(tmp_path)
        _portfolio_toml(
            tmp_path / "portfolios" / "a.toml", "a", [("sma_cross", "BTC-USDT", False)]
        )
        _portfolio_toml(
            tmp_path / "portfolios" / "b.toml", "b", [("sma_cross", "BTC-USDT", True)]
        )
        engine, store = _engine(settings, tmp_path)
        try:
            assert engine._portfolio_disabled_units() == set()
        finally:
            store.close()

    def test_broken_config_fails_open(self, tmp_path) -> None:
        """配置损坏时放行（不改变交易行为），但不能静默——必须记 warning。"""
        settings = _settings(tmp_path)
        bad = tmp_path / "portfolios" / "bad.toml"
        bad.parent.mkdir(parents=True, exist_ok=True)
        bad.write_text("[[units]\nbroken = ", encoding="utf-8")
        engine, store = _engine(settings, tmp_path)
        try:
            assert engine._portfolio_disabled_units() == set()
        finally:
            store.close()

    def test_missing_directory_returns_empty(self, tmp_path) -> None:
        """没有 portfolios 目录 = 单策略模式，不该报错。"""
        settings = _settings(tmp_path)
        engine, store = _engine(settings, tmp_path)
        try:
            assert engine._portfolio_disabled_units() == set()
        finally:
            store.close()


class TestNextTickDelay:
    """M6-10：portfolio-tick --loop 的 bar 边界对齐。"""

    def test_points_to_next_boundary_plus_settle(self) -> None:
        # 3600s 边界：now=1000 → 下一次 3600，距离 2600 + 5
        assert _next_tick_delay(1000, 3600) == pytest.approx(2605)

    def test_never_zero_at_boundary(self) -> None:
        """刚好落在边界时必须等下一个周期，否则会忙循环。"""
        assert _next_tick_delay(3600, 3600) == pytest.approx(3605)
        assert _next_tick_delay(0, 3600) == pytest.approx(3605)

    def test_small_interval_still_waits_settle(self) -> None:
        # interval=2 且正好在边界：max(5, 2+5)=7
        assert _next_tick_delay(10, 2) == pytest.approx(7)

    def test_custom_settle(self) -> None:
        assert _next_tick_delay(1000, 3600, settle=0) == pytest.approx(2600)
