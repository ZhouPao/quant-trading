# 订单流足迹图设计（M2-14）

> 在 K 线页新增「类 ATAS 订单流足迹图」：按价格档展示每根 K 线内主动买/主动卖的成交量分布、delta、POC（最大成交量价位）、imbalance（失衡），从订单流视角读盘。
> **批7（2026-11-08）改为 K 线 + 足迹同屏**：原「二选一切换、不叠加常驻」的决策被用户反馈推翻——切换后 K 线消失、两图缩放不共享、且每根 bar 用自身 high/low 分档导致纵向不是价格轴，结构上无法读趋势。详见 §7。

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
- **回补分两段（2026-11-10 修复）**：
  1. `_catch_up`：`after=None` 从**交易所最新**往旧翻，直到某页最旧 `ts ≤`
     `TradeStorage.latest_trade_ts()`（本地最新）——连续覆盖断档，**不能用
     `before` 参数**（OKX 的 `before` 只返回「比它更新的最新 N 条」，会跳过中间）。
  2. `_backfill_history`：从本地最新 `trade_id` 往旧翻到 `days` 边界。
  两段从同一点反向出发，互不重叠。
  > 旧实现只有第 2 段：数据一旦断档（停机几天），断档期间的新数据永远补不到，
  > 表现为足迹图一直缺最近几天（实机故障）。
- **保鲜 vs 补历史的分工（2026-11-11 实机教训）**：supervisor 的 `trades`
  常驻只带 `--days 1` —— 启动快、每次重启只补最近一天；**历史缺口**（停机
  数天留下的洞）要单独跑一次 `sync-trades --days N`。
  为什么不能把 `--days` 设大：`backfill` 每次启动都会从最新往旧翻到 `days`
  边界，设 5 天意味着每次 supervisor 重启都白扫 5 天（约百万笔、几十分钟）。
  补历史时若常驻进程在跑，两者写的日期文件不同（历史 vs 当天），互不覆盖。
- `WSClient.parse_trade(item)` 解析 trades 频道（字段 `instId/tradeId/px/sz/side/ts`），导出 `__all__`
- `TradeFetcher`：
  - `backfill(inst, days=1)`：从 `latest_trade_id` 起循环 `get_history_trades(after=...)` 翻到 `days` 边界 / 空 / 游标未推进（防死循环）/ 10000 页上限，带进度日志
  - `run`（实时）：订阅 `trades` 频道，内存缓冲 500 条或 1s 批量 flush，**严禁每笔写**
- CLI：`quant sync-trades --inst BTC-USDT-SWAP --days 1 [--loop]`；`supervisor` 常驻托管 `trades` 子进程

---

## 3. 聚合算法（纯函数） `src/quant/footprint.py`

`aggregate_footprint(trades, bars, levels_per_bar=24) -> FootprintResult`
（批7 首版为 `num_levels`「全局档数」，二次修正改为「每根 K 线档数」，见 §7.5）

1. **构建全局价格网格** `build_price_grid(bars, levels_per_bar)`：取整段 bars 的
   `low`/`high` 定**上下界**，但档宽 `step` 由 `typical_bar_span(bars)`（单根振幅
   **中位数**，抗插针）/ `levels_per_bar` **向下**取到 1/2/2.5/5 × 10^k 的整齐值。
   所有 bar 共用这一张网格，`price = low + step × (index + 0.5)`。
   `count` 上限 `MAX_GRID_LEVELS=480`，超限按 2× 放粗档宽（保证一屏可读）。
2. 由 `bars` 构建时间区间（span）：`[b.ts, b.ts + bar_ms(b.bar_size))`，按 `ts` 排序。
3. 每笔 trade 用 **`bisect` 二分**落入对应 bar（批7 前为线性查找，O(N×B) → O(N log B)）；
   `bar_ms` 大小写归一。时间或价格落在网格外的成交跳过。
4. 每根 bar 只产出其 `[low, high]` 覆盖的那一段全局档（`grid.span_of`），`trade.px` 按
   `grid.index_of` 落档：`sell` → `bid_vol`（左/红），`buy` → `ask_vol`（右/绿）。
5. 逐档产出 `FootprintLevel(index, price, bid_vol, ask_vol, delta, total)`；`index` 是**全局档坐标**，
   前端据此把档映射到固定 y，同一水平线恒为同一价格。
6. **POC** = 量最大档的中点与量；**imbalance** = bar 净 delta（sum(ask-bid)）；**cum_delta** 按 bar 顺序累加（含本 bar）。
7. 退化：high==low（一字 doji）→ 单档；空 bar → POC 落 low、vol=0，但仍产出其覆盖的档（全 0）。

```python
@dataclass(frozen=True, slots=True)
class PriceGrid:
    low: Decimal; step: Decimal; count: int

@dataclass(frozen=True, slots=True)
class FootprintLevel:
    index: int; price: Decimal; bid_vol: Decimal; ask_vol: Decimal
    delta: Decimal; total: Decimal

@dataclass(frozen=True, slots=True)
class FootprintBar:
    ts: int; inst_id: str; bar_size: str
    open/high/low/close: Decimal; vol: Decimal; vol_quote: Decimal
    levels: tuple[FootprintLevel, ...]
    poc_price: Decimal; poc_vol: Decimal
    imbalance: Decimal; cum_delta: Decimal

@dataclass(frozen=True, slots=True)
class FootprintResult:
    bars: tuple[FootprintBar, ...]; grid: PriceGrid
```

> 无 IO，便于单测（`tests/test_footprint.py`，11 passed）；service 层调用
> `TradeStorage.load_trades` + `BarStorage.load_bars` + `aggregate_footprint`，
> 把 `result.grid` 与 `result.bars` 一起序列化进响应。

---

## 4. 后端接口 `GET /api/footprint` `src/quant/dashboard/app.py` + `service.py`

- 参数：`inst`（默认 `engine.inst`）、`bar`（默认 `engine.bar`）、`num_levels`（**4~60，默认 24**）、`limit`（20~1000）
- `num_levels` 语义（二次修正后）=「**每根 K 线的目标价格档数**」；全局档数由整段跨度/档宽决定（实机 436），受 `MAX_GRID_LEVELS=480` 约束
- 流程：`list_bar_sizes` → `load_bars(inst, bar, since, now)` → `TradeStorage.load_trades(inst, since, now)` → `build_price_grid` + `aggregate_footprint` → 拼 JSON
- 各数据源失败分别写入 `degraded`（来源名）其余照常返回；`bar` 非法 → `degraded:["bar"]` 空数组
- 成交读取成功但为 0 笔 → `degraded` 追加 `no_trades`（与读取失败 `trades` 区分）；聚合抛错 → `aggregate` 且带堆栈日志
- 响应（与 `web/src/api.ts` 严格对齐，硬规则 #6）。`counts` 为三层真实计数，用于让前端/排障者区分「缺 K 线」与「有 K 线但没成交」，避免把降级静默渲染成全 0（硬规则 #7）：

```jsonc
{
  "ts": 0, "inst": "BTC-USDT-SWAP", "bar": "1H", "demo": true,
  "available_bars": ["1H"], "num_levels": 60,
  // 全局价格网格：整段 K 线共用，定点字符串（不输出科学计数法）
  "price_grid": {"low": "99", "step": "0.1", "count": 20},
  "bars": [{
    "ts": 0, "open": "100", "high": "101", "low": "99", "close": "100", "vol": "1.5",
    "poc_price": "100.55", "poc_vol": "3", "imbalance": "2", "cum_delta": "2",
    // index 是全局档坐标，不是 bar 内序号
    "levels": [{"index": 15, "price": "100.55", "bid_vol": "1", "ask_vol": "3", "delta": "2", "total": "4"}]
  }],
  // bars=读到的 K 线数，trades=逐笔成交笔数，fp_bars=聚合出的足迹 bar 数
  "counts": {"bars": 1, "trades": 2, "fp_bars": 1},
  "degraded": []
}
```

- **关键口径 1**：`aggregate_footprint` 对每根 K 线恒定产出 1 个 FootprintBar（无成交时生成全 0 档位），
  故 `bars == []` 只可能是「K 线为空」或「聚合抛错」，**绝不代表缺逐笔成交**。
  前端不得把 `bars == []` 提示成「同步成交」。
- **结果缓存（2026-11-11）**：`DashboardService` 进程内缓存完整响应，
  键 =`(inst, bar, num_levels, limit, 最后一根已收盘 bar 的 ts)`。
  为什么必须缓存：接口要读数十万笔逐笔并聚合（实机 8~12s），而前端每 5s 轮询、
  1H bar 每 3600s 才新增一根，不缓存等于每轮重算。命中点在 `load_trades` 之前。
  `ts` 返回前刷新；`degraded` 含错误项时不写缓存（保证可恢复）；容量 8 + TTL 120s。
  实测冷 8.15s / 热 0.01s。
- **关键口径 2（批7）**：所有 bar 共用 `price_grid`，`levels[].index` 是全局价格坐标。
  `price = low + step × (index + 0.5)`，前端 y 只由 index 决定 → 同一水平线恒为同一价格。
  档宽用 1/2/2.5/5 × 10^k **向下**取整齐值（向上取会把档数压到几十，一根 K 线只占 1~3 档）。
  成交归属用 `bisect` 从 O(N×B) 降到 O(N log B)；实机 45 万笔耗时 6.5s → 4.4s。

---

## 5. 前端渲染 `web/src/chart/FootprintChart.tsx`

- **入口（批7）**：`ChartPanel` 默认 `view="split"` —— **K 线在上、足迹副图在下同屏**；
  开关为「仅K线 / K线+足迹」，切到「仅K线」才停止 `/api/footprint` 轮询（不双倍流量）。
- **SVG 自绘**（ECharts 不擅长档内数字排布）：
  - 左侧固定 `PRICE_W=58` 的**真实价格轴**（全局 index → 固定 y，刻度为真实价位）；
    每根 bar 一列，只画该 bar 覆盖的全局档，顶=高价、底=低价。
  - 每档两列数字：左红主动卖量 / 右绿主动买量（等宽字体 `--mono`）。
  - **POC 连线**（黄色折线）跨列展示价格重心轨迹；无成交 bar 的 `poc_price` 退化为 `low`，
    连进去会画出假下跌，故按「有成交的连续段」拆成多条 polyline，缺口断开。
  - **POC 档黄底**、**失衡档橙框**（单档某一侧占比 ≥ 70%）、顶部**累计 delta 曲线**。
  - **时间轴**在底部，按可视宽度抽稀标注（HH:MM）。
- **价格轴视口**：`visiblePriceSpan()` 优先按「有成交的档」收缩视口（上下各留 2 档）。
  本地逐笔常只覆盖最近几天而 K 线有 300 根（12.5 天），按全区间铺开会把有量档挤在角落、
  中间大片空白（实机截图暴露）。视口只决定「看哪一段」，y 仍由全局 index 定，趋势语义不变。
- **性能/联动**：`visibleWindow()` 按与 K 线 `dataZoom` 相同的百分比切片；
  共享 `zoom`（滚轮/滑块）与 `hoverTs`（十字光标）由 `ChartPanel` 统一持有。
- **自适应密度（二次修正）**：`barW = clamp(4, 容器宽/可见根数, 66)`、
  `cellH = clamp(3, 460/档数, 14)`；`showText = cellH≥11 && barW≥44`，
  否则走**热力模式**（左红卖 / 右绿买，透明度按该 bar 内最大档量归一）。
  一屏 120 根时是热力带；放大到 20~30 根自动展开成双列数字。
- **默认视野**：首次拿到数据自动聚焦「有成交的连续段」（只一次，之后尊重用户缩放），
  避免逐笔只补几天时打开先看到几十根空白列。
- **状态判定**（顺序固定）：`接口异常` → `加载中`（`data === null`）→ `空态/全 0` → 正常 SVG。
  `emptyMessage(data, hasVolume)` 按 `degraded` 分诊给出可执行提示：缺 K 线 → `sync-candles`；
  非法周期 / 聚合失败 / 成交读取失败各有专属文案；`no_trades` 或档位全 0 → `sync-trades`。
  页脚显示完整 `degraded` 与 `counts`，便于一眼看出缺哪份数据（硬规则 #7）。
- **轮询竞态修复**：`/api/footprint` 实机耗时约 6.5s（45 万笔逐笔成交 + 300 根聚合），
  超过 `POLL_MS = 5s`。原实现每轮轮询递增 `fpSeq` 并让旧结果过期，导致**每轮结果都被
  下一轮判为过期而丢弃**，`fpData` 恒为 `null`，页面永远显示「本地暂无…」空态。
  改由 `web/src/api/footprintLoader.ts` 的 `createPollingLoader` 保证「在途跳过 + 取消后不写状态」。
- 样式沿用终端深色变量（`styles.css` 新增 `.fp-*` 类：控件/图例/滚动容器/数字/`hover` 微动效）。

---

## 6. 验证状态

- 单测：`tests/test_footprint.py`（聚合/全局网格）11 passed；`tests/test_dashboard.py::TestFootprint`（契约）7 passed；
  `FootprintChart.test.ts` 12、`CandleChart.test.ts` 6、`footprintLoader.test.ts` 5。
- 全量：`pytest` 2055 passed / 0 failed；`vitest` 80 passed；`ruff` / `tsc -b` / `npm run build` 全过。
- 实机（BTC-USDT，模拟盘，2026-11-08）：`bars 300`、`degraded []`、261 个有量档、
  `price_grid {low:74400, step:100, count:76}`；接口 6.5s → 4.4s；同屏联动经浏览器点击验证。
  详见 §7。
- 实机（BTC-USDT-SWAP，模拟盘）：回补落 25 万+ 笔；聚合 POC/imbalance/cum_delta 经单测 + 实机抽样核对通过。
- 实时 WS：当前开发机受 macOS 系统级 SOCKS 代理 + 模拟盘 `wspap` 端点 reset 限制（非代码缺陷），逻辑完整，待实盘/网络恢复即生效。

---

## 7. 批7：可结合 K 线读趋势（2026-11-08）

### 7.1 用户反馈与三个根因

用户反馈「足迹图很模糊，完全无法结合 K 线看到结果，怎么分析趋势」。核对后确认是**结构性缺陷**，不是数据问题：

1. **互斥切换**：`App.tsx` 用 `view === "kline" ? <CandleChart> : <FootprintChart>`，K 线、均线、成交量、支撑压力在切到足迹后全部消失。
2. **时间轴名不副实**：K 线用 ECharts `dataZoom`（`zoomRef`），足迹图自有 `count/follow/start`，两套缩放状态完全独立，切换后位置不共享。
3. **纵向不是价格轴（最致命）**：旧 `_aggregate_one_bar` 用 `step = (bar.high - bar.low) / num_levels` 对每根 bar **自身**分档，前端 `y = HEADER_H + i * CELL_H` 又用「bar 内档序号」当 y。
   同一水平线在不同 bar 代表不同价格 → 价格上行时数字不会上移，趋势被归一化抹平。ATAS 的足迹图是全局固定价格网格，所有 bar 共用同一标尺。

### 7.2 改造内容

| 层 | 改动 |
|---|---|
| `quant/footprint.py` | 新增 `PriceGrid`（low/step/count）与 `FootprintResult`；`FootprintLevel.index` 为全局档索引；`build_price_grid` 按 nice step 向下取整；成交归属改 `bisect`；Span 裁剪避免 400 档上限 |
| `dashboard/service.py` + `app.py` | 响应新增 `price_grid`、档位 `index`；价格定点格式化（不输出 `7.59E+4`）；`num_levels` 语义改全局档数，默认 60、上限 200 |
| `web/src/api.ts` | 同步 `PriceGrid` / `price_grid?` / `index?`；`fetchFootprint` 默认 50（旧后端上限 50，避免滚动升级 422） |
| `FootprintChart.tsx` | 真实价格轴 + POC 连线（无成交段断开）+ 累计 delta 曲线 + 价格轴视口聚焦有量档；`visibleWindow` / `visiblePriceSpan` / `readGrid` / `levelIndex` 为可单测纯函数 |
| `CandleChart.tsx` | 接受共享 `zoom` / `hoverTs`，`dataZoom` 与鼠标 x 换算回写；`barIndexFromPixel` 与足迹图同口径 |
| `App.tsx` | `ChartPanel` 提升 `zoom` / `hoverTs` 状态，默认「K线+足迹」同屏，副图带十字光标提示条 |

**为何 `barIndexFromPixel` 不用 ECharts `convertFromPixel`**：本页有多个 grid（主图 + VOL/MACD/KDJ），
实测 `convertFromPixel({xAxisIndex:0}, [x,y])` 返回 `null`，十字光标完全失效。改为按 `dataZoom`
的 start/end 百分比线性映射，既绕开内部坐标系，又与 `FootprintChart.visibleWindow` 天然对齐。

### 7.3 验证（2026-11-08 实机）

- `pytest` **2055 passed / 0 failed**；`vitest` **80 passed**；`ruff` / `tsc -b` / `npm run build` 全过。
- 接口：`bars 300`、`degraded []`、`price_grid {low:74400, step:100, count:76}`、
  `counts {bars:300, trades:455201, fp_bars:300}`、261 个有量档；耗时 **6.5s → 4.4s**。
- 真实浏览器：默认同屏；价格轴显示递降真实价位；有量档从「挤在底部一小块」变为沿价格轴
  **上升的阶梯**（77150 → 77950），黄色 POC 块随之抬升；十字光标随鼠标 x 单调推进
  （11-04 14:00 → 11-05 20:00 → 11-07 02:00）；滚轮缩放 120 根 → 106 根，两图同步。
- 静态产物重建多次，最终 `index-7ujtinYN.js`；dashboard 由 supervisor 重生加载新契约。

### 7.4 已知边界

- 本地逐笔只覆盖最近 3 天（37/300 根 bar 有量），更早区间仍是全 0 档；价格轴视口已聚焦有量段，
  但要看完整 12.5 天足迹仍需 `quant sync-trades --inst BTC-USDT --days 14`。
- 同屏后首屏要等约 4.4s 的聚合响应；`createPollingLoader` 的「在途跳过」保证不会被 5s 轮询挤掉。
- K 线与足迹图共享时间轴/缩放/十字光标，但**价格 y 轴不做像素级对齐**（K 线由 ECharts 自适应 scale，
  足迹由全局网格决定）；趋势判断靠共享时间位置 + 真实价格刻度 + POC 连线，不靠两图纵向像素重合。

---

## 7.5 批7 二次修正：信息密度（2026-11-10）

用户反馈「足迹图效果太差、完全没用」。量化后确认**不是数据问题，是密度不够**：

| 指标 | 首版 | 二次修正 |
|---|---|---|
| 单根 K 线档数 | 5.3 | **27**（中位） |
| 档宽 | 100 美元 | 20 美元 |
| 列宽 | 固定 66px（120 根 = 7920px，一屏看 1/8） | 自适应 22.7px（铺满） |
| 打开视野 | 最近 120 根（88% 空白） | 自动聚焦有成交的 39 根 |
| 数字 | 恒画（3px 行高糊成一片） | 档高<11px 或列宽<44px 切热力色块 |

**根因**：`build_price_grid` 用整段 300 根极差（12.5 天 7600 美元）算档宽 →
`7600/24≈317 → nice step=100`，而单根 1H 振幅仅 400~500 → 只剩 3~5 档。
档宽应描述「一根 K 线内部怎么分」，不该被整段跨度稀释。

**代价与取舍**：
- 档宽变细 → 全区间档数从 76 涨到 436；再加细则一屏放不下，故设 480 上限，
  超限按 2× 放粗（宁可单根档数少一点，也要趋势可读）。
- 无成交 bar 不再返回全 0 档（37/300 有量场景省几千个对象），前端用
  `bar.low/high` 推档区间画淡底色。
- 纵向 299 档 × 3px = 950px，仍要滚动约 1.8 屏；这是「一屏 39 根 × 27 档」
  的物理约束，靠补数据（更长可见区间）或缩放缓解。
