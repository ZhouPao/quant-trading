"""footprint 聚合单测（M2-14 批7 二次修正：按单根 K 线定档宽）。

验证：全局档索引与价格一一对应、每根 bar 档数接近目标、分档归属、
买卖量/delta、POC、累计 delta、一字线退化、区间外成交跳过、nice step、
无成交 bar 返回空档、二分归属的等价性。

本轮修复的核心回归（用户反馈「完全没用」）：
旧实现用**整段 300 根的极差**定档宽，12.5 天 1H 会把 step 抬到 100 美元，
单根 1H（振幅 400~500）只剩 3~5 档。现在按**单根振幅中位数 / levels_per_bar**
定档宽，单根恢复约 24 档，而所有 bar 仍共用同一 step（价格轴一致）。
"""
from __future__ import annotations

from decimal import Decimal

from quant.footprint import (
    DEFAULT_LEVELS_PER_BAR,
    aggregate_footprint,
    aggregate_footprint_fast,
    bar_ms,
    build_price_grid,
    typical_bar_span,
)
from quant.models.bar import Bar
from quant.models.trade import Trade
from quant.storage.trade_storage import TradeColumns


def _bar(ts: int, o: int = 100, h: int = 110, lo: int = 100, c: int = 105,
         vol: str = "100") -> Bar:
    return Bar(
        ts=ts, open=Decimal(o), high=Decimal(h), low=Decimal(lo), close=Decimal(c),
        vol=Decimal(vol), vol_quote=Decimal("0"), confirm=1,
        inst_id="BTC-USDT-SWAP", bar_size="1m",
    )


def _trade(ts: int, px: str, sz: str, side: str) -> Trade:
    return Trade(
        ts=ts, inst_id="BTC-USDT-SWAP", trade_id=f"t{ts}{side}{px}",
        px=Decimal(px), sz=Decimal(sz), side=side,
    )


def test_levels_per_bar_is_respected() -> None:
    """核心回归：单根 bar 的档数应接近 levels_per_bar，而不是被整段跨度稀释。

    构造 300 根 1H、整体价格从 74000 涨到 82000（跨度 8000），
    但单根振幅只有 400。旧算法 step=100 → 每根 4 档；新算法应约 24 档。
    """
    bars = []
    for i in range(300):
        base = 74000 + i * 26  # 12.5 天累计上涨约 8000
        bars.append(
            Bar(
                ts=1_000_000 + i * 3_600_000,
                open=Decimal(base), high=Decimal(base + 200),
                low=Decimal(base - 200), close=Decimal(base + 50),
                vol=Decimal("1"), vol_quote=Decimal("0"), confirm=1,
                inst_id="BTC-USDT-SWAP", bar_size="1H",
            )
        )
    grid = build_price_grid(bars, DEFAULT_LEVELS_PER_BAR)

    # 单根振幅 400，目标 24 档 → 档宽约 15~20；不该再是 100
    per_bar = Decimal(400) / grid.step
    assert per_bar >= 12, f"单根 bar 只有 {per_bar} 档，档宽仍过粗"
    assert grid.step < Decimal(50)
    # 全区间档数远大于单根档数，但仍受上限约束
    assert grid.count <= 8000


def test_global_grid_same_index_is_same_price() -> None:
    """同一全局 index 恒为同一价格：前端按 index 画 y 的前提。"""
    bars = [_bar(1_000_000), _bar(1_060_000, o=200, h=210, lo=200, c=205)]
    result = aggregate_footprint(
        [_trade(1_000_100, "105", "1", "buy"), _trade(1_060_100, "205", "1", "buy")],
        bars, levels_per_bar=20,
    )
    grid = result.grid

    by_index: dict[int, Decimal] = {}
    for bar in result.bars:
        for lv in bar.levels:
            assert by_index.setdefault(lv.index, lv.price) == lv.price
            assert lv.price == grid.price_of(lv.index)
    # 价格更高的一根必须落在更大的 index 上（趋势可读）
    first_idx = min(lv.index for lv in result.bars[0].levels)
    second_idx = min(lv.index for lv in result.bars[1].levels)
    assert second_idx > first_idx


def test_price_grid_is_shared_and_aligned() -> None:
    """所有 bar 共用同一 grid，档中点满足 low + (i+0.5)*step。"""
    bars = [_bar(1_000_000), _bar(1_060_000, o=103, h=113, lo=103, c=108)]
    trades = [_trade(1_000_100, "105", "1", "buy"), _trade(1_060_100, "108", "1", "buy")]
    result = aggregate_footprint(trades, bars, levels_per_bar=10)
    grid = result.grid

    for bar in result.bars:
        for lv in bar.levels:
            assert lv.price == grid.low + grid.step * (lv.index + Decimal("0.5"))


def test_aggregate_basic_levels_and_delta() -> None:
    """买卖量/delta/POC/累计 delta 正确，且同价买卖落同一档。"""
    bars = [_bar(1_000_000), _bar(1_060_000, o=106, h=116, lo=106, c=110)]
    trades = [
        _trade(1_000_100, "105", "2", "sell"),
        _trade(1_000_200, "105", "3", "buy"),
        _trade(1_060_100, "108", "5", "buy"),
    ]
    out = aggregate_footprint(trades, bars, levels_per_bar=20).bars

    b0 = out[0]
    hit = [lv for lv in b0.levels if lv.total == Decimal("5")]
    assert len(hit) == 1
    assert hit[0].bid_vol == Decimal("2")
    assert hit[0].ask_vol == Decimal("3")
    assert hit[0].delta == Decimal("1")
    assert b0.poc_price == hit[0].price
    assert b0.poc_vol == Decimal("5")
    assert b0.imbalance == Decimal("1")
    assert b0.cum_delta == Decimal("1")

    b1 = out[1]
    assert b1.imbalance == Decimal("5")
    assert b1.cum_delta == Decimal("6")


def test_cum_delta_accumulates_with_bisect_grouping() -> None:
    """二分归属把每笔成交放到正确的 bar（与旧线性扫描等价）。"""
    bars = [_bar(1_000_000 + i * 60_000, o=105, h=106, lo=104) for i in range(5)]
    trades = [
        _trade(1_000_000 + i * 60_000 + 1_000, "105", "2", "buy")
        for i in range(5)
    ]
    out = aggregate_footprint(trades, bars, levels_per_bar=20).bars

    assert [b.cum_delta for b in out] == [
        Decimal(2), Decimal(4), Decimal(6), Decimal(8), Decimal(10)
    ]


def test_bars_without_trades_return_empty_levels() -> None:
    """无成交 bar 返回空档（省响应体积），POC 落 low、量 0、delta 0。"""
    bars = [_bar(1_000_000)]
    out = aggregate_footprint([], bars, levels_per_bar=20).bars

    assert out[0].levels == ()
    assert out[0].poc_price == Decimal(100)
    assert out[0].poc_vol == Decimal(0)
    assert out[0].imbalance == Decimal(0)
    assert out[0].cum_delta == Decimal(0)


def test_poc_and_degenerate_single_level() -> None:
    """high==low 一字线：单档，成交仍落其中，不除零。"""
    bars = [_bar(1_000_000, o=200, h=200, lo=200, c=200)]
    trades = [_trade(1_000_100, "200", "4", "sell")]
    out = aggregate_footprint(trades, bars, levels_per_bar=10).bars

    assert out[0].poc_vol == Decimal("4")
    assert len(out[0].levels) == 1
    assert out[0].levels[0].bid_vol == Decimal("4")


def test_trade_outside_bar_or_price_skipped() -> None:
    """时间区间外、或价格落在网格外的成交都不参与聚合。"""
    bars = [_bar(1_000_000)]
    trades = [
        _trade(999_000, "105", "1", "buy"),   # 时间在外
        _trade(1_000_100, "99999", "9", "buy"),  # 价格在网格外
    ]
    out = aggregate_footprint(trades, bars, levels_per_bar=10).bars
    assert out[0].imbalance == Decimal("0")


def test_bar_size_case_insensitive() -> None:
    assert bar_ms("1H") == 3_600_000
    assert bar_ms("1h") == 3_600_000


def test_price_grid_nice_step_and_bounds() -> None:
    """档宽取 1/2/2.5/5 × 10^k，极端区间也不超上限。"""
    bars = [_bar(1_000_000, o=1, h=1_000_003, lo=1, c=2)]
    grid = build_price_grid(bars, levels_per_bar=24)
    assert grid.step > 0
    assert grid.count <= 8000
    assert grid.low <= Decimal(1)

    assert build_price_grid([], 24).count == 1
    try:
        build_price_grid(bars, 0)
    except ValueError:
        pass
    else:
        raise AssertionError("levels_per_bar<=0 应抛 ValueError")


def test_typical_bar_span_uses_median() -> None:
    """用中位数抗插针：一根超大振幅不应把档宽整体拉粗。"""
    bars = [
        _bar(1_000_000 + i * 60_000, o=101, h=104, lo=100, c=102)
        for i in range(9)
    ]
    bars.append(_bar(2_000_000, o=100, h=1000, lo=1))  # 插针
    span = typical_bar_span(bars)
    assert span == Decimal(4)  # 中位数忽略插针


def test_grid_index_of_and_span_of() -> None:
    grid = build_price_grid([_bar(1_000_000)], levels_per_bar=10)
    assert grid.index_of(grid.price_of(0)) == 0
    assert grid.index_of(grid.low - grid.step) is None
    first, last = grid.span_of(grid.low - grid.step * 5, grid.low + grid.step * 999)
    assert first == 0
    assert last == grid.count - 1


def _make_trades() -> list[Trade]:
    """跨 3 根 1H、多价位、买卖混合；含窗口外与网格外成交。"""
    base = 1_000_000
    out = [
        _trade(base + 1_000, "105", "2", "sell"),
        _trade(base + 2_000, "105", "3", "buy"),
        _trade(base + 60_000 + 500, "107", "1.5", "buy"),
        _trade(base + 60_000 + 900, "103", "4", "sell"),
        _trade(base + 120_000 + 100, "108", "2.5", "buy"),
        _trade(base + 120_000 + 200, "104", "1", "sell"),
        # 窗口外（早于第一根）与价格远超出网格的成交都应被跳过
        _trade(base - 10_000, "105", "9", "buy"),
        _trade(base + 1_000, "99999", "9", "buy"),
    ]
    return out


def test_fast_matches_reference_exactly() -> None:
    """向量化实现与 Trade 列表实现必须**逐档等价**。

    为什么必须测：`aggregate_footprint_fast` 是为了绕开百万级 Trade 对象
    构造（11s → 0.16s）而新增的第二条实现，一旦两条路径口径漂移，页面会
    显示错误成交量且极难发现。本测试同时覆盖：买卖方向、多档、多 bar、
    窗口外成交、网格外成交、累计 delta。
    """
    bars = [
        _bar(1_000_000, o=104, h=108, lo=102, c=106),
        _bar(1_060_000, o=106, h=109, lo=103, c=107),
        _bar(1_120_000, o=107, h=110, lo=102, c=105),
    ]
    trades = _make_trades()
    ref = aggregate_footprint(trades, bars, levels_per_bar=24)
    fast = aggregate_footprint_fast(
        TradeColumns.from_trades(trades), bars, levels_per_bar=24
    )

    assert ref.grid == fast.grid
    assert len(ref.bars) == len(fast.bars)
    for a, b in zip(ref.bars, fast.bars, strict=True):
        assert a.ts == b.ts
        assert a.poc_price == b.poc_price
        assert a.poc_vol == b.poc_vol
        assert a.imbalance == b.imbalance
        assert a.cum_delta == b.cum_delta
        assert len(a.levels) == len(b.levels), f"{a.ts} 档数不一致"
        for la, lb in zip(a.levels, b.levels, strict=True):
            assert la.index == lb.index
            assert la.price == lb.price
            assert la.bid_vol == lb.bid_vol, f"{a.ts}@{la.price} bid"
            assert la.ask_vol == lb.ask_vol, f"{a.ts}@{la.price} ask"
            assert la.total == lb.total


def test_fast_handles_empty_and_degenerate() -> None:
    """空成交 / 一字 bar：两版都必须返回空 levels 且不抛错。"""
    bars = [_bar(1_000_000, o=200, h=200, lo=200, c=200)]
    ref = aggregate_footprint([], bars, levels_per_bar=10)
    fast = aggregate_footprint_fast(TradeColumns.empty(), bars, levels_per_bar=10)

    assert ref.bars[0].levels == () and fast.bars[0].levels == ()
    assert fast.bars[0].poc_vol == Decimal(0)
    assert fast.bars[0].cum_delta == Decimal(0)

    # 一字线：单档，成交仍能落入
    one = [_trade(1_000_100, "200", "4", "sell")]
    fast2 = aggregate_footprint_fast(
        TradeColumns.from_trades(one), bars, levels_per_bar=10
    )
    assert len(fast2.bars[0].levels) == 1
    assert fast2.bars[0].levels[0].bid_vol == Decimal("4")


def test_fast_rejects_non_positive_levels() -> None:
    """参数校验与纯函数一致：levels_per_bar<=0 抛 ValueError。"""
    try:
        aggregate_footprint_fast(TradeColumns.empty(), [_bar(1_000_000)], 0)
    except ValueError:
        pass
    else:
        raise AssertionError("levels_per_bar<=0 应抛 ValueError")
