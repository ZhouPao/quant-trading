# 订单流足迹图设计（M2-14）

> 在 K 线页新增「类 ATAS 订单流足迹图」：按价格档展示每根 K 线内主动买/主动卖的成交量分布、delta、POC（最大成交量价位）、imbalance（失衡），从订单流视角读盘。
> 复用现有 K 线页，新增「K线 ↔ 足迹图」分段开关（同一时间轴），不叠加常驻。

---

## 1. 背景与口径

- **数据源**：逐笔成交（tick）。与现有 OHLCV K 线**完全不同源**——K 线来自 `history-candles`/`BarStorage`，足迹来自 `history-trades`/`TradeStorage`。
- **ATAS 惯例（方向约定）**：
  - `side='buy'`（主动买 / taker buy）→ 记为 **ask 量**，显示在档**右侧 / 绿色**。
  - `side='sell'`（主动卖 / taker sell）→ 记为 **bid 量**，显示在档**左侧 / 红色**。
  - `delta = ask_vol - bid_vol`；bar 净 delta > 0 表示买控、< 0 表示卖控。
- **模拟盘 vs 实盘**：模拟盘是独立虚拟市场、成交稀疏，足迹图会显稀疏，属数据源特性；切到实盘（真实 `ws.okx.com` / `www.okx.com`）同代码自动变密。
- **限频**：`history-trades` 走独立 `history` 桶（10/2s）；`trades` WS 走 `public` 桶（20/2s）。

---

## 2. 数据 Schema

### 2.1 `Trade`（逐笔成交模型） `src/quant/models/trade.py`

| 字段 | 类型 | 说明 |
|---|---|---|
| `ts` | int（UTC ms） | 成交时间 |
| `inst_id` | str | 品种，如 `BTC-USDT-SWAP` |
| `trade_id` | str | OKX 成交号（去重键） |
| `px` | Decimal | 成交价 |
| `sz` | Decimal | 成交量（合约/币） |
| `side` | str | 仅 `'buy'` / `'sell'`（taker 方向） |

> frozen + slots + Decimal，沿用 `Bar` 的 `__post_init__` 校验约定；`side` 非法即报错。

### 2.2 `TradeStorage`（落盘） `src/quant/storage/trade_storage.py`

- **路径**：`data/trades/{inst_type}/{inst_id}/{YYYY-MM-DD}.parquet`（按 UTC **日**分区，trades 量大）
- 列：`ts / inst_id / trade_id / px / sz / side`；Decimal 以 **string** 落盘保精度
- `trade_id` 去重（保留最新）；原子写（`tmp + rename`）
- 方法：`save_trades`、`load_trades(start, end)`、`latest_trade_id(inst)`
- `inst_type` 由 `inst_id` 推断：`*SWAP`→swap、`*C`/`*P`→option、末段纯数字→futures、否则 spot

### 2.3 采集

- `OKXClient.get_recent_trades`（/market/trades）、`get_history_trades`（/market/history-trades，`after=tradeId` 游标往旧翻页），`_trade_from_raw` 解析；`PATH_TO_GROUP` 把 `history-trades` 置于 `public` 通配前，走独立 `history` 桶
- `WSClient.parse_trade(item)` 解析 trades 频道（字段 `instId/tradeId/px/sz/side/ts`），导出 `__all__`
- `TradeFetcher`：
  - `backfill(inst, days=1)`：从 `latest_trade_id` 起循环 `get_history_trades(after=...)` 翻到 `days` 边界 / 空 / 游标未推进（防死循环）/ 10000 页上限，带进度日志
  - `run`（实时）：订阅 `trades` 频道，内存缓冲 500 条或 1s 批量 flush，**严禁每笔写**
- CLI：`quant sync-trades --inst BTC-USDT-SWAP --days 1 [--loop]`；`supervisor` 常驻托管 `trades` 子进程

---

## 3. 聚合算法（纯函数） `src/quant/footprint.py`

`aggregate_footprint(trades, bars, num_levels=20) -> list[FootprintBar]`

1. 由 `bars` 构建时间区间（span）：`[b.ts, b.ts + bar_ms(b.bar_size))`，按 `ts` 排序。
2. 每笔 trade 落入对应 bar（线性查找；`bar_ms` 大小写归一，含 1m/1H/1D 等）。区间外成交跳过。
3. 每 bar 内按 `[low, high]` 均分 `num_levels` 档（档宽 = (high-low)/num_levels）；`trade.px` 落档：
   - `sell` → `bid_vol`（左/红），`buy` → `ask_vol`（右/绿）
4. 逐档产出 `FootprintLevel(price, bid_vol, ask_vol, delta, total)`，`price` 为档中点。
5. **POC** = 量最大档的中点与量；**imbalance** = bar 净 delta（sum(ask-bid)）；**cum_delta** 按 bar 顺序累加（含本 bar）。
6. 退化：high==low（一字 doji）或异常 → 单档；空 bar → POC 落 low、vol=0。

```python
@dataclass(frozen=True, slots=True)
class FootprintLevel:
    price: Decimal; bid_vol: Decimal; ask_vol: Decimal
    delta: Decimal; total: Decimal

@dataclass(frozen=True, slots=True)
class FootprintBar:
    ts: int; inst_id: str; bar_size: str
    open/high/low/close: Decimal; vol: Decimal; vol_quote: Decimal
    levels: tuple[FootprintLevel, ...]
    poc_price: Decimal; poc_vol: Decimal
    imbalance: Decimal; cum_delta: Decimal
```

> 无 IO，便于单测（`tests/test_footprint.py`，5 passed）；service 层调用 `TradeStorage.load_trades` + `BarStorage.load_bars` + `aggregate_footprint`。

---

## 4. 后端接口 `GET /api/footprint` `src/quant/dashboard/app.py` + `service.py`

- 参数：`inst`（默认 `engine.inst`）、`bar`（默认 `engine.bar`）、`num_levels`（4~50，默认 20）、`limit`（20~1000）
- 流程：`list_bar_sizes` → `load_bars(inst, bar, since, now)` → `TradeStorage.load_trades(inst, since, now)` → `aggregate_footprint` → 拼 JSON
- 各数据源失败分别写入 `degraded`（来源名）其余照常返回；`bar` 非法 → `degraded:["bar"]` 空数组
- 响应（与 `web/src/api.ts` 严格对齐，硬规则 #6）：

```jsonc
{
  "ts": 0, "inst": "BTC-USDT-SWAP", "bar": "1H", "demo": true,
  "available_bars": ["1H"], "num_levels": 20,
  "bars": [{
    "ts": 0, "open": "100", "high": "101", "low": "99", "close": "100", "vol": "1.5",
    "poc_price": "100.55", "poc_vol": "3", "imbalance": "2", "cum_delta": "2",
    "levels": [{"price":"99.05","bid_vol":"0","ask_vol":"0","delta":"0","total":"0"}]
  }],
  "degraded": []
}
```

---

## 5. 前端渲染 `web/src/chart/FootprintChart.tsx`

- **入口**：`ChartPanel` 顶部新增「K线 / 足迹图」分段开关（`view` 状态），同一 `bar`/品种/时间轴不丢；仅 footprint 视图轮询 `/api/footprint`（不双倍流量）。
- **SVG 自绘**（ECharts 不擅长档内数字排布）：
  - 每根 bar 竖向按价格档排列，**顶=高价、底=低价**，每档两列数字：左红主动卖量 / 右绿主动买量（等宽字体 `--mono`）。
  - **POC 行黄底高亮**（`#FACC15`，低透明度）；**失衡档橙框**（`#FB923C`，单档某一侧占比 ≥ 70% 视为失衡）。
  - **顶部累计 delta 小条**：长度 ∝ |cum_delta|，绿/红按符号，下方标注数值。
  - **时间轴**在底部，按可视宽度抽稀标注（HH:MM）。
- **性能**：缩放（10~200 根可见）与平移（◀ ▶ / 实时跟随最新）仅渲染可视区间的 bar；hover 档显示精确价/买卖量/delta/占比（`title`）。
- **降级/空态**：沿用 `chart-empty` 风格——无数据提示 `quant sync-trades --inst ... --days 1`；读取失败显式 `degraded` 注记。
- 样式沿用终端深色变量（`styles.css` 新增 `.fp-*` 类：控件/图例/滚动容器/数字/`hover` 微动效）。

---

## 6. 验证状态

- 单测：`tests/test_footprint.py`（聚合）5 passed；`tests/test_dashboard.py::TestFootprint`（契约）4 passed；`pytest` 全量基线通过。
- 实机（BTC-USDT-SWAP，模拟盘）：回补落 25 万+ 笔；聚合 POC/imbalance/cum_delta 经单测 + 实机抽样核对通过。
- 实时 WS：当前开发机受 macOS 系统级 SOCKS 代理 + 模拟盘 `wspap` 端点 reset 限制（非代码缺陷），逻辑完整，待实盘/网络恢复即生效。
