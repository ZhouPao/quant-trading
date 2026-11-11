"""订单流足迹图聚合（M2-14 批7：全局统一价格网格）。

纯函数：输入逐笔成交 + K 线 bar 边界，按「全局价格网格 × bar」聚合出
footprint 矩阵（每档主动买/卖量、delta、总量），以及 bar 级 POC / 净 delta /
累计 delta。不依赖 IO，便于单测与 service 层复用。

与批3 的根本差异（本轮修复的核心可读性问题）：
- 旧实现每根 bar 用**自己的** [low, high] 均分 num_levels 档，档位价格是
  相对值；前端按「档索引」画 y，导致同一水平线在不同 bar 代表不同价格，
  价格趋势被归一化抹平，用户无法结合 K 线读趋势。
- 新实现整个响应共用一张 PriceGrid（low/step/count 固定），每档带全局
  index；前端按 index 映射到 y，同一水平线恒为同一价格，POC 可连成趋势线。
- 批7 二次修正（用户反馈「完全没用」）：档宽若按**整段跨度**均分，12.5 天
  1H 会把 step 抬到 100 美元，单根 1H（振幅 400~500）只剩 3~5 档。改为按
  **单根 K 线振幅中位数 / levels_per_bar** 定档宽，单根恢复约 24 档；
  全局仍共用同一 step，价格轴一致性不受影响。
- `levels_per_bar` 语义是「每根 bar 的目标档数」；全局档数 = 整段跨度/step，
  可能远大于它（12.5 天 1H 约 500 档），由 MAX_GRID_LEVELS 兜底。

约定（ATAS 惯例）：
- side='buy'（主动买 / taker buy）→ ask 量（吃掉卖单，档右侧/绿）
- side='sell'（主动卖 / taker sell）→ bid 量（吃掉买单，档左侧/红）
- delta = ask_vol - bid_vol；bar 净 delta 即失衡代理（>0 买控）

性能：trade → bar 的归属用 bisect 在对数时间定位。旧线性扫描在
45 万笔 × 300 根时约 1.3 亿次比较，是 /api/footprint 慢的主因。
"""
from __future__ import annotations

import bisect
from dataclasses import dataclass
from decimal import ROUND_CEILING, ROUND_FLOOR, Decimal

import numpy as np

from quant.models.bar import Bar
from quant.models.trade import Trade
from quant.storage.trade_storage import TradeColumns

# bar_size(大小写归一) -> 毫秒
_BAR_MS = {
    "1M": 60_000, "3M": 180_000, "5M": 300_000, "15M": 900_000,
    "30M": 1_800_000, "1H": 3_600_000, "2H": 7_200_000, "4H": 14_400_000,
    "6H": 21_600_000, "12H": 43_200_000, "1D": 86_400_000, "1W": 604_800_000,
}

#: 默认「每根 K 线目标档数」。ATAS 上单根 bar 通常 20~40 档：档太少
#: （批7 实测只有 5.3 档）就看不出买卖在哪个价位堆积，等于没有信息。
DEFAULT_LEVELS_PER_BAR = 24

#: 全局档数上限：既要保证单根 bar 有足够细节，也要保证「一屏可见区间」
#: 不会铺成上千档（实机 12.5 天 1H 曾出现 871 档、纵向要滚动 3 屏）。
#: 超限就放粗档宽——宁可单根档数少一点，也要让趋势一屏可读。
MAX_GRID_LEVELS = 480


def bar_ms(bar_size: str) -> int:
    """bar_size（如 '1H'/'1h'/'1m'）转毫秒。"""
    v = _BAR_MS.get(bar_size) or _BAR_MS.get(bar_size.upper())
    if v is None:
        raise ValueError(f"unsupported bar_size: {bar_size!r}")
    return v


@dataclass(frozen=True, slots=True)
class PriceGrid:
    """全局统一价格网格：所有 bar 共用同一档边界。

    Attributes:
        low:   第 0 档的下边界价。
        step:  档宽（全局固定，取 1/2/5 × 10^k 的「整齐」值，便于读价格轴）。
        count: 档数；第 i 档覆盖 [low + i*step, low + (i+1)*step)。
    """

    low: Decimal
    step: Decimal
    count: int

    def index_of(self, px: Decimal) -> int | None:
        """价格落在哪个全局档；越界返回 None。"""
        idx = int((px - self.low) / self.step)
        return idx if 0 <= idx < self.count else None

    def price_of(self, index: int) -> Decimal:
        """第 index 档的中点价（显示用）。"""
        return self.low + self.step * (index + Decimal("0.5"))

    def span_of(self, low: Decimal, high: Decimal) -> tuple[int, int]:
        """返回 [low, high] 覆盖的全局档索引区间（含端点、已 clamp）。

        用于只渲染该 bar 价格区间内的档，避免每根 bar 都返回全网格导致
        响应体膨胀；空档仍以 0 量保留，ATAS 风格下「哪些价位没成交」可读。
        """
        first = max(0, int((low - self.low) / self.step))
        last = min(self.count - 1, int((high - self.low) / self.step))
        if last < first:
            first = last = max(0, min(self.count - 1, first))
        return first, last


@dataclass(frozen=True, slots=True)
class FootprintLevel:
    """单个价格档的聚合结果（index 为**全局**档索引，非 bar 内序号）。"""

    index: int
    price: Decimal       # 档中点价
    bid_vol: Decimal     # 主动卖量（taker sell）
    ask_vol: Decimal     # 主动买量（taker buy）
    delta: Decimal       # ask_vol - bid_vol
    total: Decimal       # bid_vol + ask_vol


@dataclass(frozen=True, slots=True)
class FootprintBar:
    """单个 bar 的 footprint 聚合。

    levels 仅含该 bar [low, high] 覆盖的全局档（空档保留 0 量），
    按 index 升序。前端按 index 映射 y，价格轴因此全局一致。
    """

    ts: int
    inst_id: str
    bar_size: str
    open: Decimal
    high: Decimal
    low: Decimal
    close: Decimal
    vol: Decimal
    vol_quote: Decimal
    levels: tuple[FootprintLevel, ...]
    poc_price: Decimal   # 最大量档中点（POC）
    poc_vol: Decimal     # POC 对应量
    imbalance: Decimal   # bar 净 delta（买控为正，卖控为负）
    cum_delta: Decimal   # 跨 bar 累计 delta（含本 bar）


@dataclass(frozen=True, slots=True)
class FootprintResult:
    """聚合结果：bar 列表 + 它们共用的全局价格网格。"""

    bars: tuple[FootprintBar, ...]
    grid: PriceGrid


def _nice_step(raw: Decimal) -> Decimal:
    """把原始档宽**向下**取到 1/2/2.5/5 × 10^k 的整齐值。

    为什么向下而不是向上：向上会把 (hi-lo)/num_levels 抬到下一个数量级，
    例如 raw=126 会变成 200，整段只剩 38 档，一根 1H K 线只覆盖 1~3 档，
    订单流细节被抹平。向下取 100 得到约 76 档，前端又只渲染可见窗覆盖的
    档区间（y 轴随缩放自适应），档数多一点不会把画布撑高，但明显更精细。
    """
    if raw <= 0:
        return Decimal(1)
    exp = raw.adjusted()  # floor(log10(raw))
    base = Decimal(1).scaleb(exp)
    candidates = (
        base * Decimal("0.5"), base, base * Decimal("2"),
        base * Decimal("2.5"), base * Decimal("5"), base * Decimal("10"),
    )
    chosen = candidates[0]
    for candidate in candidates:
        if candidate <= raw:
            chosen = candidate
        else:
            break
    return chosen


def typical_bar_span(bars: list[Bar]) -> Decimal | None:
    """单根 K 线振幅（high-low）的中位数，代表「一根 bar 通常跨多少价格」。

    为什么用中位数而不是全区间极差：整段 300 根 1H 覆盖 12.5 天，
    价格跨度约 7600 美元，按跨度均分会把档宽抬到 100 美元；而单根 1H
    振幅只有 400~500 美元，100 一档就只剩 3~5 档，足迹图退化成几个数字。
    中位数不受个别大阳线/插针影响，是「单根 bar 需要多少档」的稳健代理。
    """
    spans = sorted(b.high - b.low for b in bars if b.high > b.low)
    if not spans:
        return None
    return spans[len(spans) // 2]


def build_price_grid(
    bars: list[Bar], levels_per_bar: int = DEFAULT_LEVELS_PER_BAR
) -> PriceGrid:
    """构建全局统一价格网格，档宽由**单根 K 线典型振幅**决定。

    参数：
        bars: 本次响应覆盖的所有 K 线（决定价格轴上下界）。
        levels_per_bar: 每根 K 线期望的档数（4~60），决定档宽粗细。
    返回：PriceGrid；无 bar 或一字线时退化为单档，绝不抛错。
    不变量：所有 bar 共用同一 step —— 同一 y 恒为同一价格，价格轴才可读。
    边界：全局档数超 MAX_GRID_LEVELS 时按 2× 放大档宽，防止响应膨胀。
    """
    if levels_per_bar <= 0:
        raise ValueError("levels_per_bar must be positive")
    if not bars:
        return PriceGrid(Decimal(0), Decimal(1), 1)

    lo = min(b.low for b in bars)
    hi = max(b.high for b in bars)
    span = typical_bar_span(bars)
    if hi <= lo or span is None or span <= 0:
        low = lo.quantize(Decimal("1"), rounding=ROUND_FLOOR)
        return PriceGrid(low, Decimal(1), 1)

    step = _nice_step(span / Decimal(levels_per_bar))
    while True:
        low = (lo / step).to_integral_value(rounding=ROUND_FLOOR) * step
        count = int(((hi - low) / step).to_integral_value(rounding=ROUND_CEILING))
        if count <= MAX_GRID_LEVELS:
            return PriceGrid(low, step, max(1, count))
        # 极端行情（如插针导致区间异常大）逐级放粗，避免返回上万档
        step *= 2


def aggregate_footprint(
    trades: list[Trade], bars: list[Bar],
    levels_per_bar: int = DEFAULT_LEVELS_PER_BAR,
) -> FootprintResult:
    """按「全局价格网格 × bar」聚合 footprint。

    - 先用 build_price_grid 定出所有 bar 共用的价格轴（同一 y 恒为同一价）
    - trade.px 落入全局档；bid_vol(sell)/ask_vol(buy) 累加
    - 有成交的 bar 只产出其 [low, high] 覆盖的档；**无成交的 bar 返回空档**
      （前端按 bar.low/high 自行推导档区间画底色，避免 37/300 有量时
      为 263 根空 bar 传几千个全 0 档位对象）
    - POC = 量最大档；imbalance = 净 delta；cum_delta 按 bar 顺序累计

    参数：trades 逐笔成交；bars K 线；levels_per_bar 每根 K 线目标档数。
    返回：FootprintResult(bars, grid)；bars 为空时 grid 退化为单档。
    边界：不属于任何 bar 时间区间、或落在网格外的成交会被跳过；
      high==low 的一字 bar 仍能落在单档内，不会除零。
    已知坑：levels_per_bar 是「每 bar 档数」，不是全局档数——全局档数由
      整段价格跨度 / step 决定，可能远大于它（12.5 天 1H 约 500 档）。
    """
    if levels_per_bar <= 0:
        raise ValueError("levels_per_bar must be positive")

    grid = build_price_grid(bars, levels_per_bar)
    spans = sorted(
        ((b.ts, b.ts + bar_ms(b.bar_size), b) for b in bars), key=lambda x: x[0]
    )
    starts = [s for s, _e, _b in spans]

    grouped: dict[int, list[Trade]] = {}
    for t in trades:
        # 二分找最后一个 start <= ts 的 bar；再确认 ts 落在其区间内
        pos = bisect.bisect_right(starts, t.ts) - 1
        if pos < 0:
            continue
        _s, end, _b = spans[pos]
        if t.ts >= end:
            continue
        grouped.setdefault(pos, []).append(t)

    out: list[FootprintBar] = []
    cum = Decimal(0)
    for i, (_s, _e, bar) in enumerate(spans):
        fp = _aggregate_one_bar(bar, grouped.get(i, []), grid, cum)
        cum += fp.imbalance
        out.append(fp)
    return FootprintResult(tuple(out), grid)


def _empty_bar(bar: Bar, running_cum: Decimal) -> FootprintBar:
    """无成交 bar：空 levels（POC 落 low、量 0、delta 0）。

    两条聚合实现（Trade 列表版与列式向量版）共用，避免语义漂移。
    """
    return FootprintBar(
        ts=bar.ts, inst_id=bar.inst_id, bar_size=bar.bar_size,
        open=bar.open, high=bar.high, low=bar.low, close=bar.close,
        vol=bar.vol, vol_quote=bar.vol_quote,
        levels=(),
        poc_price=bar.low, poc_vol=Decimal(0),
        imbalance=Decimal(0), cum_delta=running_cum,
    )


def _aggregate_one_bar(
    bar: Bar, trades: list[Trade], grid: PriceGrid, running_cum: Decimal
) -> FootprintBar:
    """聚合单根 bar：把成交投到全局网格中该 bar 覆盖的档。

    无成交时直接返回空 `levels`（POC 落 low、量 0）：实机上 300 根里
    常只有 30~40 根有逐笔，若给空 bar 也生成 24 档全 0 对象，响应会多出
    几千条无意义数据；前端改用 bar.low/high 推导档区间来画底色。
    """
    if not trades:
        return _empty_bar(bar, running_cum)

    first, last = grid.span_of(bar.low, bar.high)
    n = last - first + 1
    sums: list[tuple[Decimal, Decimal]] = [
        (Decimal(0), Decimal(0)) for _ in range(n)
    ]  # (bid_vol, ask_vol)

    for t in trades:
        idx = grid.index_of(t.px)
        if idx is None or idx < first or idx > last:
            continue
        offset = idx - first
        bid, ask = sums[offset]
        if t.side == "sell":
            sums[offset] = (bid + t.sz, ask)
        else:  # buy -> ask
            sums[offset] = (bid, ask + t.sz)

    levels = tuple(
        FootprintLevel(
            index=first + i,
            price=grid.price_of(first + i),
            bid_vol=bid,
            ask_vol=ask,
            delta=ask - bid,
            total=bid + ask,
        )
        for i, (bid, ask) in enumerate(sums)
    )

    if levels:
        poc = max(levels, key=lambda lv: lv.total)
        poc_price, poc_vol = poc.price, poc.total
    else:
        poc_price, poc_vol = bar.low, Decimal(0)

    net = sum((ask - bid) for bid, ask in sums)
    return FootprintBar(
        ts=bar.ts,
        inst_id=bar.inst_id,
        bar_size=bar.bar_size,
        open=bar.open,
        high=bar.high,
        low=bar.low,
        close=bar.close,
        vol=bar.vol,
        vol_quote=bar.vol_quote,
        levels=levels,
        poc_price=poc_price,
        poc_vol=poc_vol,
        imbalance=net,
        cum_delta=running_cum + net,
    )


def _dec(value: float) -> Decimal:
    """float 累加结果转 Decimal：先 round(10) 抹掉二进制浮点噪声。"""
    return Decimal(str(round(float(value), 10)))


def aggregate_footprint_fast(
    columns: TradeColumns,
    bars: list[Bar],
    levels_per_bar: int = DEFAULT_LEVELS_PER_BAR,
) -> FootprintResult:
    """向量化聚合（列式输入），与 `aggregate_footprint` 结果逐档等价。

    为什么要第二条实现：`aggregate_footprint` 接收 ``list[Trade]``，而构造
    百万级 Trade 对象本身就要 11s（实机 116 万笔，占接口总耗时 96%，聚合仅
    0.39s）。本函数直接吃 numpy 列数组，用 ``searchsorted`` 定位 bar、
    ``floor((px-low)/step)`` 定位档、``bincount`` 二维累加，实机 < 0.1s。

    参数：
        columns: `TradeColumns`（ts/px/sz/is_buy 四个等长数组）。
        bars: 本次响应覆盖的 K 线；决定 bar 边界与价格轴上下界。
        levels_per_bar: 每根 K 线目标档数。
    返回：`FootprintResult`；无成交时每根 bar 返回空 levels（与纯函数一致）。
    不变量：
        - 与 `aggregate_footprint` 对同一批成交必须**逐档相等**，由
          `tests/test_footprint.py::test_fast_matches_reference` 锁定；
        - 时间窗与价格窗外的成交一律跳过（与纯函数一致）。
    已知坑：时间分桶依赖所有 bar 同周期（footprint 按单周期查询，成立）。
    """
    if levels_per_bar <= 0:
        raise ValueError("levels_per_bar must be positive")

    grid = build_price_grid(bars, levels_per_bar)
    n_bars = len(bars)
    if n_bars == 0:
        return FootprintResult((), grid)

    if len(columns) == 0:
        cum = Decimal(0)
        out: list[FootprintBar] = []
        for b in bars:
            out.append(_empty_bar(b, cum))
        return FootprintResult(tuple(out), grid)

    bar_ms_v = bar_ms(bars[0].bar_size)
    starts = np.fromiter((b.ts for b in bars), dtype=np.int64, count=n_bars)

    # 时间分桶：searchsorted 找「起点 <= ts 的最后一根」，再用 bar_ms 校验
    # 上界（bars 可能有缺口，不能仅靠相邻起点推断归属）。
    bidx = np.searchsorted(starts, columns.ts, side="right") - 1
    ok = bidx >= 0
    bidx_c = np.clip(bidx, 0, n_bars - 1)
    ok &= columns.ts < starts[bidx_c] + bar_ms_v

    # 价格分桶：与 grid.index_of 同一公式，落在网格外的丢弃
    pidx = np.floor(
        (columns.px - float(grid.low)) / float(grid.step)
    ).astype(np.int64)
    ok &= (pidx >= 0) & (pidx < grid.count)

    b_sel = bidx_c[ok]
    p_sel = pidx[ok]
    weights = columns.sz[ok]
    is_buy = columns.is_buy[ok]
    size = n_bars * grid.count
    key = b_sel * grid.count + p_sel

    ask_flat = np.bincount(key[is_buy], weights=weights[is_buy], minlength=size)
    bid_flat = np.bincount(key[~is_buy], weights=weights[~is_buy], minlength=size)
    cnt_flat = np.bincount(key, minlength=size)
    ask_mat = ask_flat.reshape(n_bars, grid.count)
    bid_mat = bid_flat.reshape(n_bars, grid.count)
    cnt_mat = cnt_flat.reshape(n_bars, grid.count)

    out = []
    cum = Decimal(0)
    for i, b in enumerate(bars):
        if not cnt_mat[i].any():
            out.append(_empty_bar(b, cum))
            continue
        first, last = grid.span_of(b.low, b.high)
        levels_list: list[FootprintLevel] = []
        for idx_ in range(first, last + 1):
            bv = _dec(bid_mat[i, idx_])
            av = _dec(ask_mat[i, idx_])
            levels_list.append(
                FootprintLevel(
                    index=idx_,
                    price=grid.price_of(idx_),
                    bid_vol=bv,
                    ask_vol=av,
                    delta=av - bv,
                    total=av + bv,
                )
            )
        levels = tuple(levels_list)
        poc = max(levels, key=lambda lv: lv.total)
        net = sum((lv.delta for lv in levels), Decimal(0))
        cum += net
        out.append(
            FootprintBar(
                ts=b.ts, inst_id=b.inst_id, bar_size=b.bar_size,
                open=b.open, high=b.high, low=b.low, close=b.close,
                vol=b.vol, vol_quote=b.vol_quote,
                levels=levels,
                poc_price=poc.price, poc_vol=poc.total,
                imbalance=net, cum_delta=cum,
            )
        )
    return FootprintResult(tuple(out), grid)


__all__ = [
    "DEFAULT_LEVELS_PER_BAR", "FootprintBar", "FootprintLevel",
    "FootprintResult", "PriceGrid", "aggregate_footprint",
    "aggregate_footprint_fast", "bar_ms",
    "build_price_grid", "typical_bar_span",
]
