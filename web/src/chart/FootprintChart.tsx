/**
 * 订单流足迹图（M2-14 批7：全局价格网格 + 与 K 线同屏联动）。
 *
 * 职责：把 /api/footprint 的「bar × 全局价格档」矩阵画成 ATAS 风格网格，
 * 并与上方的 CandleChart 共享时间窗缩放、十字光标高亮，让用户能一边看
 * K 线趋势一边读订单流（价格重心、主动买卖堆积、累计 delta）。
 *
 * 数据源：后端 service.footprint()（本地 K 线 × 逐笔成交 parquet）。
 *
 * 关键不变量（批7 修复的核心可读性问题）：
 * - 所有 bar 共用响应里的 price_grid（low/step/count）。y 由**全局档 index**
 *   计算，不再由「bar 内档序号」计算 —— 同一水平线恒为同一价格，价格上行时
 *   数字带会整体右上移，趋势可读。
 * - 只渲染当前可见时间窗内 bars 覆盖的价格档区间，y 轴随缩放自适应，
 *   避免 60+ 档全画把图撑到上千像素。
 * - bars 为空一定不是「缺成交」（后端对每根 K 线恒定产出 1 个 FootprintBar），
 *   空态按 degraded / counts 分诊，不误导用户重复同步。
 *
 * 调用方：App.tsx 的 ChartPanel（K 线下方的同屏副图）。
 * 外部依赖：react；api.ts 的响应类型；options.ts 的 ZoomRange。
 */
import {
  useEffect, useMemo, useRef, useState,
  type ReactElement, type WheelEvent,
} from "react";
import type { FootprintBar, FootprintLevel, FootprintResponse } from "../api";
import type { ZoomRange } from "./options";

// 每根 bar 一列的宽度（左红主动卖 / 右绿主动买）
// 列宽自适应：一屏要放下 120 根时每根只有约 7px（只能热力），
// 放大到 20~30 根时才展开成 33+33 的双列数字（ATAS 同样行为）。
const MIN_BAR_W = 4;
const MAX_BAR_W = 66;
const MIN_BAR_W_FOR_TEXT = 44; // 低于此列宽不画数字（双列数字需约 33+33）
const PRICE_W = 58; // 左侧价格轴宽度
const HEADER_H = 34; // 顶部累计 delta 曲线区
const AXIS_H = 16; // 底部时间轴
const DEFAULT_VISIBLE = 120; // 与 K 线 VISIBLE_BARS 一致

//: 缩放下限（百分比）。1.5% ≈ 300 根里的 4~5 根：自适应密度要「放大到能看
//: 数字」，而数字模式要求 cellH ≥ 11px（可见档数 ≤ 41）。1H 每根跨度约 20 档，
//: 若下限停在 4%（12 根 ≈ 75 档）则 cellH 永远够不到阈值，数字模式等于不存在。
const MIN_ZOOM_SPAN = 1.5;
//: 每次滚轮的缩放系数。0.72 而非更温和的 0.87：从 63 根放大到能看数字的
//: 6 根只需 6 次滚轮，而不是 22 次（实测手感差异极大）。
const ZOOM_IN_FACTOR = 0.72;
const ZOOM_OUT_FACTOR = 1.15;

/**
 * 计算下一次缩放后的可见跨度百分比（与 K 线 dataZoom 同口径）。
 *
 * 参数：span 当前跨度百分比；zoomOut 是否缩小（滚轮向下）。
 * 返回：夹在 [MIN_ZOOM_SPAN, 100] 内的新跨度。
 * 不变量：永不返回 0 或负值，保证至少能看到一根 bar 的一段。
 */
export function nextZoomSpan(span: number, zoomOut: boolean): number {
  const factor = zoomOut ? ZOOM_OUT_FACTOR : ZOOM_IN_FACTOR;
  return Math.max(MIN_ZOOM_SPAN, Math.min(100, span * factor));
}

// 自适应密度：档多时压缩行高，低于阈值不画数字改画色块。
// 用户实测反馈「一屏看 120 根时档位被压缩、数字显示不下」，这与 ATAS 一致：
// 缩小看分布（热力），放大看精确数值。TARGET_PLOT_H 是期望绘图区高度。
const TARGET_PLOT_H = 460;
const MIN_CELL_H = 3;
const MAX_CELL_H = 14;
const MIN_CELL_H_FOR_TEXT = 11; // 低于此行高只画色块，避免数字叠在一起
const EMPTY_CELL_FILL = "rgba(226,240,228,0.022)"; // 该档在 bar 内无成交

// 语义色（沿用设计规范的 functional 色板）
const COL_BID = "#EF4444"; // 主动卖（taker sell）
const COL_ASK = "#22C55E"; // 主动买（taker buy）
const COL_POC = "#FACC15"; // POC 高亮 / 连线
const COL_IMB = "#FB923C"; // 失衡档标记
const COL_GRID = "rgba(226,240,228,0.10)";
const COL_TEXT = "#7d8b81";

const IMBALANCE_RATIO = 0.7; // 单档某一侧占比 ≥ 70% 视为失衡

function fmtVol(value: string): string {
  const n = Number(value);
  if (!Number.isFinite(n)) return "0";
  if (n === 0) return "0";
  const a = Math.abs(n);
  if (a >= 1000) return (n / 1000).toFixed(1) + "k";
  if (a >= 100) return n.toFixed(0);
  if (a >= 10) return n.toFixed(1);
  return n.toFixed(2);
}

function fmtTime(ts: number): string {
  const d = new Date(ts);
  const pad = (x: number) => String(x).padStart(2, "0");
  return `${pad(d.getMonth() + 1)}/${pad(d.getDate())} ${pad(d.getHours())}:${pad(d.getMinutes())}`;
}

function fmtPrice(price: number): string {
  if (!Number.isFinite(price)) return "—";
  return price >= 1000 ? price.toFixed(0) : price.toFixed(2);
}

/**
 * 生成足迹图的空态文案：按后端的 degraded / counts 给出可执行的原因。
 *
 * 参数：data 为 /api/footprint 响应（非 null）；hasVolume 表示档位里是否
 *   存在非零买卖量，false 即「有 K 线但整段无成交」的全 0 网格。
 * 返回：面向用户的中文提示，附可直接执行的修复命令。
 * 边界：老后端可能不带 counts，回退用 bars.length；degraded 为空但全 0 时
 *   仍给出同步成交提示，避免用户只看到一片空白网格。
 */
export function emptyMessage(data: FootprintResponse, hasVolume: boolean): string {
  const inst = data.inst;
  const bar = data.bar;
  const degraded = data.degraded;
  const barCount = data.counts?.bars ?? data.bars.length;

  if (degraded.includes("bar")) {
    const avail = data.available_bars.join(", ") || "无";
    return `不支持的 K 线周期 ${bar}。本机已有周期：${avail}。`;
  }
  if (degraded.includes("bars")) {
    const avail = data.available_bars.join(", ") || "无";
    return `本地没有 ${inst} ${bar} 的 K 线（或读取失败）。足迹图必须先有 K 线：运行 quant sync-candles --inst ${inst} --bar ${bar} --lookback-bars 320。本机已有周期：${avail}。`;
  }
  if (degraded.includes("aggregate")) {
    return "足迹聚合失败（K 线 / 逐笔成交数据异常），请查看 dashboard 日志中的 footprint aggregate failed。";
  }
  if (degraded.includes("trades")) {
    return "逐笔成交读取失败（parquet 可能损坏），请重新同步并查看日志。";
  }
  if (degraded.includes("no_trades") || !hasVolume) {
    return `已有 ${barCount} 根 ${bar} K 线，但该区间没有逐笔成交。运行 quant sync-trades --inst ${inst} --days 3 同步；注意必须与后端进程在同一工作目录，否则写不进它读取的 data/。`;
  }
  return "本地暂无足迹数据。";
}

export type NumericGrid = { low: number; step: number; count: number } | null;

/**
 * 把响应里的价格网格解析成数值；老后端无该字段时返回 null。
 * 参数：data 为 /api/footprint 响应。返回：数值网格或 null。
 * 边界：low/step 非有限数或 step<=0 时视为无效网格，避免渲染出 NaN 坐标。
 */
export function readGrid(data: FootprintResponse): NumericGrid {
  const grid = data.price_grid;
  if (!grid) return null;
  const low = Number(grid.low);
  const step = Number(grid.step);
  if (!Number.isFinite(low) || !Number.isFinite(step) || step <= 0) return null;
  return { low, step, count: grid.count };
}

/**
 * 档的全局索引：优先用后端 index，老后端回退按 price 反推。
 * 这是「同一水平线恒为同一价格」的核心映射，前端 y 坐标只依赖此结果。
 * 返回 null 表示该档无法定位（老后端且无网格），渲染时跳过而非画错位置。
 */
export function levelIndex(
  lv: FootprintLevel,
  grid: NumericGrid,
): number | null {
  if (typeof lv.index === "number" && Number.isFinite(lv.index)) return lv.index;
  if (!grid) return null;
  const price = Number(lv.price);
  if (!Number.isFinite(price)) return null;
  return Math.floor((price - grid.low) / grid.step);
}

/**
 * 找出「有成交 bar 的最长连续段」（闭区间索引）。
 *
 * 为什么按最长段而不是首尾范围：本地逐笔可能断档（停机、只补了部分天数），
 * 首尾范围会把中间的空白也框进来 —— 实机曾出现 146 根可见里 61 列全空。
 * 聚焦最长连续段才能保证「打开就看到有数据的那一段」。
 *
 * 参数：bars 全部足迹 bar；`levels` 非空即视为该 bar 有成交
 *   （后端对无成交 bar 返回空 levels，见 aggregate_footprint）。
 * 返回：{ start, end } 闭区间，或 null（全无成交）。
 * 不变量：多段等长时返回**最早**的一段，保证多次轮询结果稳定、不抖动。
 */
export function longestTradingSegment(
  bars: FootprintBar[],
): { start: number; end: number } | null {
  let bestStart = -1;
  let bestLen = 0;
  let curStart = -1;
  let curLen = 0;
  for (let i = 0; i < bars.length; i++) {
    if (bars[i].levels.length === 0) {
      curStart = -1;
      curLen = 0;
      continue;
    }
    if (curStart < 0) {
      curStart = i;
      curLen = 0;
    }
    curLen += 1;
    if (curLen > bestLen) {
      bestLen = curLen;
      bestStart = curStart;
    }
  }
  if (bestStart < 0) return null;
  return { start: bestStart, end: bestStart + bestLen - 1 };
}

/**
 * 按共享 zoom（百分比口径）切出与 K 线一致的时间窗。
 *
 * 参数：bars 全部足迹 bar；zoom 为 K 线 dataZoom 的 start/end 百分比，
 *   null 时取最近 DEFAULT_VISIBLE 根。
 * 返回：{ window, startIdx }；window 至少 1 根（若 bars 非空）。
 * 不变量：与 CandleChart 的 dataZoom 用同一百分比，故两图可见 bar 对齐。
 */
export function visibleWindow(
  bars: FootprintBar[],
  zoom: ZoomRange | null,
): { window: FootprintBar[]; startIdx: number } {
  const len = bars.length;
  const start = zoom
    ? Math.max(0, Math.floor((zoom.start / 100) * len))
    : Math.max(0, len - DEFAULT_VISIBLE);
  const end = zoom ? Math.min(len, Math.ceil((zoom.end / 100) * len)) : len;
  return {
    window: bars.slice(start, Math.max(start + 1, end)),
    startIdx: start,
  };
}

/**
 * 可见窗的价格轴视口（全局档索引区间），决定价格轴高度与刻度。
 *
 * 策略：按可见窗**所有 bar 的 low/high 并集**取视口，与上方 K 线同一价格
 * 范围。批7 首版曾"只框有量档"来消空白，结果足迹图的价格轴和 K 线对不上，
 * 用户无法把走势与价位对应。现在宁可保留少量空白，也要保证同屏可读。
 *
 * 参数：window 可见窗 bars；grid 全局价格网格。
 * 返回：{ minIdx, maxIdx }（含端点）；无有效数据时退化为 {0,0}。
 * 边界：无成交 bar 的 levels 为空，故用 bar.low/high 而非 levels 推导。
 */
export function visiblePriceSpan(
  window: FootprintBar[],
  grid: NumericGrid,
): { minIdx: number; maxIdx: number } {
  if (!grid) {
    // 老后端无 price_grid：只能退回 levels 的 index 并集
    let lo = Infinity;
    let hi = -Infinity;
    for (const bar of window) {
      for (const lv of bar.levels) {
        if (typeof lv.index !== "number") continue;
        lo = Math.min(lo, lv.index);
        hi = Math.max(hi, lv.index);
      }
    }
    return Number.isFinite(lo) ? { minIdx: lo, maxIdx: hi } : { minIdx: 0, maxIdx: 0 };
  }

  const clampIdx = (px: number) =>
    Math.max(0, Math.min(grid.count - 1, Math.floor((px - grid.low) / grid.step)));
  let lo = Infinity;
  let hi = -Infinity;
  for (const bar of window) {
    const low = Number(bar.low);
    const high = Number(bar.high);
    if (!Number.isFinite(low) || !Number.isFinite(high)) continue;
    lo = Math.min(lo, clampIdx(low));
    hi = Math.max(hi, clampIdx(high));
  }
  if (!Number.isFinite(lo)) return { minIdx: 0, maxIdx: 0 };
  return { minIdx: lo, maxIdx: hi };
}

/**
 * 渲染一根 bar 的足迹列。
 *
 * 密度自适应：
 * - `showText=true`（cellH ≥ 11）→ 数字模式，与 ATAS 桌面端一致，可读精确量。
 * - `showText=false` → 热力模式：左半格红（主动卖）/ 右半格绿（主动买），
 *   透明度 ∝ 该档量 / 该 bar 最大档量。一屏 120 根时必须走这条，
 *   否则 3~6px 行高下的数字会糊成一团（用户反馈的「完全没用」主因之一）。
 *
 * 无成交 bar：后端不再为空 bar 生成全 0 档（省响应体积），这里按
 * `bar.low/high` 反推它覆盖的档区间并画淡底色，让「这根 K 线没成交」
 * 与「这根 K 线不存在」在视觉上可区分。
 */
function renderBar(
  bar: FootprintBar,
  x: number,
  yOfIndex: (index: number) => number,
  grid: NumericGrid,
  cellH: number,
  barW: number,
  showText: boolean,
  maxLevelVol: number,
  highlighted: boolean,
): ReactElement {
  const bidW = barW / 2;
  const askW = barW / 2;
  const cells: ReactElement[] = [];
  const hasTrades = bar.levels.length > 0;

  // 无成交 bar：按其价格区间铺一层极淡底色（档数可能很多，只画覆盖段）
  if (!hasTrades && grid) {
    const lo = Number(bar.low);
    const hi = Number(bar.high);
    const first = Math.max(0, Math.floor((lo - grid.low) / grid.step));
    const last = Math.min(grid.count - 1, Math.floor((hi - grid.low) / grid.step));
    for (let idx = first; idx <= last; idx++) {
      cells.push(
        <rect key={idx} x={0} y={yOfIndex(idx)} width={barW} height={cellH}
          fill={EMPTY_CELL_FILL} />,
      );
    }
  }

  for (const lv of bar.levels) {
    const idx = levelIndex(lv, grid);
    if (idx === null) continue;
    const y = yOfIndex(idx);
    const total = Number(lv.total);
    const bid = Number(lv.bid_vol);
    const ask = Number(lv.ask_vol);
    const ratio = total > 0 ? Math.abs(Number(lv.delta)) / total : 0;
    const isImb = ratio >= IMBALANCE_RATIO && total > 0;
    const isPoc = Math.abs(Number(lv.price) - Number(bar.poc_price)) < 1e-9;

    if (showText) {
      cells.push(
        <g key={idx} className="fp-cell">
          {isPoc && (
            <rect x={0} y={y} width={barW} height={cellH} fill={COL_POC} opacity={0.2} />
          )}
          <text x={bidW - 3} y={y + cellH - 3} textAnchor="end" fontSize={9}
            fill={COL_BID} className="fp-num">
            {fmtVol(lv.bid_vol)}
          </text>
          <text x={bidW + 3} y={y + cellH - 3} textAnchor="start" fontSize={9}
            fill={COL_ASK} className="fp-num">
            {fmtVol(lv.ask_vol)}
          </text>
          {isImb && (
            <rect x={0.5} y={y + 0.5} width={barW - 1} height={cellH - 1}
              fill="none" stroke={COL_IMB} strokeWidth={1} />
          )}
          <title>
            {`价 ${lv.price}\n卖 ${lv.bid_vol}  买 ${lv.ask_vol}\nΔ ${lv.delta}  量 ${lv.total}`}
          </title>
        </g>,
      );
      continue;
    }

    // 热力模式：两半格分别表示卖/买，透明度按该 bar 内最大档量归一
    const norm = Math.max(1, maxLevelVol);
    const opBid = bid > 0 ? 0.15 + 0.75 * Math.min(1, bid / norm) : 0;
    const opAsk = ask > 0 ? 0.15 + 0.75 * Math.min(1, ask / norm) : 0;
    cells.push(
      <g key={idx} className="fp-cell">
        {isPoc && (
          <rect x={0} y={y} width={barW} height={cellH} fill={COL_POC} opacity={0.22} />
        )}
        {opBid > 0 && (
          <rect x={0} y={y} width={bidW} height={cellH} fill={COL_BID} opacity={opBid} />
        )}
        {opAsk > 0 && (
          <rect x={bidW} y={y} width={askW} height={cellH} fill={COL_ASK} opacity={opAsk} />
        )}
        {isImb && (
          <rect x={0.5} y={y + 0.5} width={barW - 1} height={Math.max(1, cellH - 1)}
            fill="none" stroke={COL_IMB} strokeWidth={0.6} opacity={0.8} />
        )}
        <title>
          {`价 ${lv.price}\n卖 ${lv.bid_vol}  买 ${lv.ask_vol}\nΔ ${lv.delta}  量 ${lv.total}`}
        </title>
      </g>,
    );
  }

  return (
    <g transform={`translate(${x},0)`}>
      {highlighted && (
        <rect x={0} y={0} width={barW} height="100%" fill={COL_POC} opacity={0.07} />
      )}
      <line x1={bidW} y1={HEADER_H} x2={bidW} y2="100%" stroke={COL_GRID} />
      {cells}
    </g>
  );
}

export type FootprintChartProps = {
  data: FootprintResponse | null;
  error?: string | null;
  /** 共享时间窗（与 K 线 dataZoom 同一百分比口径）；null = 未缩放 */
  zoom: ZoomRange | null;
  /** 共享十字光标：高亮该 ts 对应的 bar 列 */
  hoverTs: number | null;
  onHoverTs: (ts: number | null) => void;
  /** 滚轮缩放足迹图时同步回 K 线 */
  onZoom: (zoom: ZoomRange) => void;
};

/**
 * 渲染足迹副图。判定顺序：接口异常 → 加载中 → 空态/全 0 → 正常 SVG。
 *
 * 参数：zoom/hoverTs 由 ChartPanel 统一持有，保证与 K 线同屏联动；
 *   onHoverTs/onZoom 为反向回写，任意一侧交互都会同步另一侧。
 * 不变量：y 只由全局档 index 决定；可见窗变化时价格轴按窗内 min/max 档裁剪。
 * 已知坑：数字以 string 传输保精度，判断有量必须 Number() 转换后比较。
 */
export function FootprintChart({
  data,
  error = null,
  zoom,
  hoverTs,
  onHoverTs,
  onZoom,
}: FootprintChartProps) {
  const bars = data?.bars ?? [];
  const len = bars.length;
  const grid = data ? readGrid(data) : null;

  // 容器可用宽度：列宽自适应需要它（窗口 resize 时重算）
  const boxRef = useRef<HTMLDivElement | null>(null);
  const [fpBoxW, setFpBoxW] = useState(900);
  useEffect(() => {
    const el = boxRef.current;
    if (!el) return;
    const update = () => setFpBoxW(el.clientWidth || 900);
    update();
    const ro = new ResizeObserver(update);
    ro.observe(el);
    return () => ro.disconnect();
  }, []);

  const hasVolume = useMemo(
    () => bars.some((b) => b.levels.some(
      (lv) => Number(lv.bid_vol) !== 0 || Number(lv.ask_vol) !== 0,
    )),
    [bars],
  );

  // 与 K 线共享时间窗 / 全局价格轴范围：均走已单测的纯函数
  const { window, startIdx } = useMemo(
    () => visibleWindow(bars, zoom),
    [bars, zoom],
  );
  const { minIdx, maxIdx } = useMemo(
    () => visiblePriceSpan(window, grid),
    [window, grid],
  );

  const rows = maxIdx - minIdx + 1;
  // 自适应密度：可见档越多行高越小；低于阈值切热力模式（不画数字）。
  // 一屏 120 根 1H 时 rows ≈ 120~200 → cellH 压到 3~4px，只能看色块；
  // 缩放到 30~40 根时 rows ≈ 40~60 → cellH ≥ 11，自动恢复精确数字。
  const cellH = Math.max(
    MIN_CELL_H,
    Math.min(MAX_CELL_H, TARGET_PLOT_H / Math.max(1, rows)),
  );
  // 每根 bar 内最大单档量：热力模式用它归一化透明度（不同 bar 量级差异大，
  // 用全局最大值会让小 bar 全变成透明，看不出相对强度）。
  const barMaxVol = useMemo(() => {
    const out = new Map<number, number>();
    for (const bar of window) {
      let m = 0;
      for (const lv of bar.levels) {
        m = Math.max(m, Number(lv.total) || 0);
      }
      out.set(bar.ts, m);
    }
    return out;
  }, [window]);

  const plotH = rows * cellH;
  const height = HEADER_H + plotH + AXIS_H;
  // 横纵都自适应：列宽按「可用宽度 / 可见根数」，档高按「目标高度 / 档数」。
  // 一屏 120 根时每根约 7px（热力带），放大到 20~30 根才展开成双列数字。
  const plotWidth = Math.max(320, fpBoxW - PRICE_W);
  const barW = Math.max(
    MIN_BAR_W, Math.min(MAX_BAR_W, plotWidth / Math.max(1, window.length)),
  );
  const showText = cellH >= MIN_CELL_H_FOR_TEXT && barW >= MIN_BAR_W_FOR_TEXT;
  const width = PRICE_W + window.length * barW;
  const yOfIndex = (index: number) => HEADER_H + (maxIdx - index) * cellH;
  const labelEvery = Math.max(1, Math.ceil(window.length / 14));

  // 默认纵向定位到「最后一根有成交 bar 的 POC」附近。
  // 为什么需要：147 根可见时价格跨度约 400 档、SVG 高 1268px 而容器只有
  // 520px，默认停在顶部（最早的高价段）会显示成「左侧几列 + 右侧全空」，
  // 用户会以为没数据。滚到当前价格区才是打开就想看的那一段。
  // 只在首次/切换品种周期后执行一次，之后尊重用户手动滚动。
  const scrollRef = useRef<HTMLDivElement | null>(null);
  const autoScrolledRef = useRef(false);
  useEffect(() => {
    const el = scrollRef.current;
    if (!el || autoScrolledRef.current || !grid || window.length === 0) return;
    const last = [...window].reverse().find((b) => b.levels.length > 0);
    if (!last) return;
    const idx = Math.floor((Number(last.poc_price) - grid.low) / grid.step);
    if (!Number.isFinite(idx)) return;
    const y = HEADER_H + (maxIdx - idx) * cellH;
    el.scrollTop = Math.max(0, y - el.clientHeight / 2);
    autoScrolledRef.current = true;
  }, [window, grid, maxIdx, cellH]);

  // POC 连线：价格重心轨迹，是「结合 K 线读趋势」最直观的一条线。
  // 无成交 bar 的 poc_price 会退化成 bar.low（后端约定），连进去会画出一条
  // 假下跌，故按「有成交的连续段」拆成多条 polyline，缺口处断开。
  const pocSegments = useMemo(() => {
    if (!grid) return [];
    const segments: string[] = [];
    let current: string[] = [];
    window.forEach((bar, j) => {
      const hasTrade = bar.levels.length > 0 && bar.levels.some((lv) => Number(lv.total) !== 0);
      if (!hasTrade) {
        if (current.length) segments.push(current.join(" "));
        current = [];
        return;
      }
      const idx = Math.floor((Number(bar.poc_price) - grid.low) / grid.step);
      if (!Number.isFinite(idx)) {
        if (current.length) segments.push(current.join(" "));
        current = [];
        return;
      }
      current.push(
        `${PRICE_W + j * barW + barW / 2},${yOfIndex(idx) + cellH / 2}`,
      );
    });
    if (current.length) segments.push(current.join(" "));
    return segments;
  }, [window, grid, minIdx, maxIdx, cellH]);

  // 累计 delta 曲线：多空力量累计，画在顶部窄带
  const cumPoints = useMemo(() => {
    const vals = window.map((b) => Number(b.cum_delta));
    if (vals.length === 0) return "";
    const maxAbs = Math.max(1, ...vals.map((v) => Math.abs(v)));
    return vals
      .map((v, j) => {
        const y = HEADER_H / 2 - (v / maxAbs) * (HEADER_H / 2 - 3);
        return `${PRICE_W + j * barW + barW / 2},${y.toFixed(1)}`;
      })
      .join(" ");
  }, [window]);

  // 价格轴刻度：每隔若干档标一个真实价格
  const priceTicks = useMemo(() => {
    if (!grid) return [];
    const every = Math.max(1, Math.ceil(rows / 8));
    const out: { y: number; price: string }[] = [];
    for (let idx = maxIdx; idx >= minIdx; idx -= every) {
      out.push({
        y: yOfIndex(idx) + cellH - 3,
        price: fmtPrice(grid.low + grid.step * (idx + 0.5)),
      });
    }
    return out;
  }, [grid, minIdx, maxIdx, rows, cellH]);

  const handleWheel = (e: WheelEvent<HTMLDivElement>) => {
    if (len === 0) return;
    e.preventDefault();
    const current = zoom ?? {
      start: (startIdx / len) * 100,
      end: 100,
    };
    const span = current.end - current.start;
    const nextSpan = nextZoomSpan(span, e.deltaY > 0);
    const focus = current.start + span / 2;
    let start = focus - nextSpan / 2;
    let end = focus + nextSpan / 2;
    if (start < 0) { start = 0; end = nextSpan; }
    if (end > 100) { end = 100; start = 100 - nextSpan; }
    onZoom({ start, end });
  };

  return (
    <div className="fp-wrap" ref={boxRef}>
      <div className="fp-controls">
        <span className="fp-title">订单流足迹</span>
        <span className="fp-count">显示 {window.length} 根</span>
        <span className="fp-legend">
          <i className="fp-dot fp-bid" /> 卖
          <i className="fp-dot fp-ask" /> 买
          <i className="fp-dot fp-poc" /> POC 连线
          <i className="fp-dot fp-imb" /> 失衡
        </span>
        <span className="fp-hint">
          滚轮缩放与 K 线同步 · 每根 K 线 {data?.num_levels ?? 24} 档 ·{" "}
          {showText ? "数字" : "热力"}模式
        </span>
      </div>

      <div className="chart-box fp-scroll" onWheel={handleWheel} ref={scrollRef}>
        {error ? (
          <div className="chart-empty">接口异常：{error}</div>
        ) : data === null ? (
          <div className="chart-empty">足迹数据加载中…</div>
        ) : len === 0 || !hasVolume ? (
          <div className="chart-empty">{emptyMessage(data, hasVolume)}</div>
        ) : (
          <svg width={width} height={height} className="fp-svg">
            {/* 顶部累计 delta 基线与曲线 */}
            <line x1={PRICE_W} y1={HEADER_H / 2} x2={width} y2={HEADER_H / 2}
              stroke={COL_GRID} />
            {cumPoints && (
              <polyline points={cumPoints} fill="none" stroke={COL_ASK}
                strokeWidth={1.2} opacity={0.75} />
            )}
            {/* 水平价格网格 + 左侧价格刻度 */}
            {priceTicks.map((tick) => (
              <g key={tick.price + tick.y}>
                <line x1={PRICE_W} y1={tick.y - cellH / 2} x2={width}
                  y2={tick.y - cellH / 2} stroke={COL_GRID} />
                <text x={PRICE_W - 5} y={tick.y} textAnchor="end" fontSize={9}
                  fill={COL_TEXT} className="fp-num">{tick.price}</text>
              </g>
            ))}
            {/* 每根 bar 一列 */}
            {window.map((bar, j) => {
              const x = PRICE_W + j * barW;
              return (
                <g key={bar.ts}
                  onMouseEnter={() => onHoverTs(bar.ts)}
                  onMouseLeave={() => onHoverTs(null)}>
                  {renderBar(
                    bar, x, yOfIndex, grid, cellH, barW, showText,
                    barMaxVol.get(bar.ts) ?? 0, hoverTs === bar.ts,
                  )}
                  {hoverTs === bar.ts && (
                    <line x1={x + barW / 2} y1={0} x2={x + barW / 2}
                      y2={height} stroke={COL_POC} strokeWidth={1} opacity={0.5} />
                  )}
                  {j % labelEvery === 0 && (
                    <text x={x + barW / 2} y={height - 4} textAnchor="middle"
                      fontSize={8} fill="var(--dim)" className="fp-num">
                      {fmtTime(bar.ts)}
                    </text>
                  )}
                </g>
              );
            })}
            {/* POC 连线置于最上层，跨列展示价格重心趋势；无成交段断开 */}
            {pocSegments.map((points, i) => (
              <polyline key={i} points={points} fill="none" stroke={COL_POC}
                strokeWidth={1.6} opacity={0.9} />
            ))}
          </svg>
        )}
      </div>

      <div className="chart-foot">
        <span>
          数据来源：本地逐笔成交 × K 线（{len} 根，全局 {grid?.count ?? rows} 档，
          当前显示 {rows} 档）
        </span>
        {!!data?.degraded.length && (
          <span className="chart-stale">降级：{data.degraded.join(", ")}</span>
        )}
        {data?.counts && (
          <span>
            计数：K 线 {data.counts.bars} 根 / 逐笔 {data.counts.trades} 笔 /
            足迹 {data.counts.fp_bars} 根
          </span>
        )}
        <span>
          {showText
            ? "数字模式：左红主动卖 / 右绿主动买 · 缩小回热力看分布"
            : "热力模式：左红主动卖 / 右绿主动买，颜色越浓量越大 · 放大到约 6 根可看精确数字"}
        </span>
        <span>POC 黄线为价格重心轨迹</span>
      </div>
    </div>
  );
}
