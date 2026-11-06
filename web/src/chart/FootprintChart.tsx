import { useEffect, useMemo, useState, type ReactElement } from "react";
import type { FootprintBar, FootprintResponse } from "../api";

// 每个价格档的渲染参数（ATAS 风格：左红=主动卖/右绿=主动买，两列数字）
const CELL_H = 15; // 单档行高（px）
const BID_W = 33; // 左列（主动卖量）宽度
const ASK_W = 33; // 右列（主动买量）宽度
const BAR_W = BID_W + ASK_W;
const HEADER_H = 20; // 顶部累计 delta 小条区
const AXIS_H = 16; // 底部时间轴

// 语义色（沿用设计规范的 functional 色板）
const COL_BID = "#EF4444"; // 主动卖（taker sell）
const COL_ASK = "#22C55E"; // 主动买（taker buy）
const COL_POC = "#FACC15"; // POC 高亮
const COL_IMB = "#FB923C"; // 失衡档标记
const COL_GRID = "rgba(226,240,228,0.10)";

// 单档「失衡」阈值：某一侧占该档总量 ≥ 70% 视为失衡（ATAS 惯例）
const IMBALANCE_RATIO = 0.7;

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

function renderBar(
  bar: FootprintBar,
  x: number,
  rows: number,
  maxAbsCum: number,
): ReactElement {
  const levels = bar.levels;
  const n = levels.length;
  const cum = Number(bar.cum_delta);
  const maxAbs = Math.max(1, maxAbsCum);

  const cells: ReactElement[] = [];
  // 顶部为高价：levels[0] 是最低价，倒序后高价在前（y 向下递增）
  for (let i = 0; i < n; i++) {
    const lv = levels[n - 1 - i];
    const y = HEADER_H + i * CELL_H;
    const isPoc = Number(lv.price) === Number(bar.poc_price);
    const total = Number(lv.total);
    const ratio = total > 0 ? Math.abs(Number(lv.delta)) / total : 0;
    const isImb = ratio >= IMBALANCE_RATIO && total > 0;
    cells.push(
      <g key={i} className="fp-cell">
        {isPoc && (
          <rect x={0} y={y} width={BAR_W} height={CELL_H} fill={COL_POC} opacity={0.16} />
        )}
        <text
          x={BID_W - 3}
          y={y + CELL_H - 4}
          textAnchor="end"
          fontSize={9}
          fill={COL_BID}
          className="fp-num"
        >
          {fmtVol(lv.bid_vol)}
        </text>
        <text
          x={BID_W + 3}
          y={y + CELL_H - 4}
          textAnchor="start"
          fontSize={9}
          fill={COL_ASK}
          className="fp-num"
        >
          {fmtVol(lv.ask_vol)}
        </text>
        {isImb && (
          <rect
            x={0.5}
            y={y + 0.5}
            width={BAR_W - 1}
            height={CELL_H - 1}
            fill="none"
            stroke={COL_IMB}
            strokeWidth={1}
          />
        )}
        <title>
          {`价 ${lv.price}\n卖 ${lv.bid_vol}  买 ${lv.ask_vol}\nΔ ${lv.delta}  量 ${lv.total}`}
        </title>
      </g>,
    );
  }
  // 顶部累计 delta 小条
  const w = (Math.abs(cum) / maxAbs) * (BAR_W / 2);
  const cumColor = cum >= 0 ? COL_ASK : COL_BID;
  const cumX = cum >= 0 ? BID_W : BID_W - w;

  return (
    <g transform={`translate(${x},0)`}>
      <line x1={BID_W} y1={HEADER_H} x2={BID_W} y2={HEADER_H + rows * CELL_H} stroke={COL_GRID} />
      <rect x={0} y={0} width={BAR_W} height={HEADER_H} fill="transparent" />
      <rect x={cumX} y={4} width={w} height={HEADER_H - 9} rx={1} fill={cumColor} opacity={0.55} />
      <text
        x={BAR_W / 2}
        y={HEADER_H - 4}
        textAnchor="middle"
        fontSize={8}
        fill={cumColor}
        className="fp-num"
      >
        {fmtVol(bar.cum_delta)}
      </text>
      {cells}
    </g>
  );
}

export function FootprintChart({
  data,
  error = null,
}: {
  data: FootprintResponse | null;
  error?: string | null;
}) {
  const bars = data?.bars ?? [];
  const len = bars.length;

  const rows = useMemo(
    () => bars.reduce((m, b) => Math.max(m, b.levels.length), 0),
    [bars],
  );
  const maxAbsCum = useMemo(
    () => bars.reduce((m, b) => Math.max(m, Math.abs(Number(b.cum_delta))), 0),
    [bars],
  );

  const [count, setCount] = useState(60); // 可见根数（缩放）
  const [follow, setFollow] = useState(true); // 跟随最新
  const [start, setStart] = useState(0);

  const effCount = Math.min(count, Math.max(1, len));
  const maxStart = Math.max(0, len - effCount);
  const effStart = follow ? maxStart : Math.min(start, maxStart);
  const window = bars.slice(effStart, effStart + effCount);

  useEffect(() => {
    if (follow) return;
    setStart((s) => Math.min(s, maxStart));
  }, [follow, maxStart]);

  const pan = (dir: -1 | 1) => {
    setFollow(false);
    setStart((s) => Math.min(Math.max(0, s + dir * Math.max(1, Math.floor(effCount / 2))), maxStart));
  };

  const width = window.length * BAR_W;
  const height = HEADER_H + rows * CELL_H + AXIS_H;
  const labelEvery = Math.max(1, Math.ceil(window.length / 14));

  const degradedTrades = data?.degraded.includes("trades") ?? false;

  return (
    <div className="fp-wrap">
      <div className="fp-controls">
        <button type="button" className="fp-btn" onClick={() => pan(-1)} disabled={effStart <= 0} aria-label="向左">
          ◀
        </button>
        <span className="fp-count">显示 {window.length} 根</span>
        <button
          type="button"
          className="fp-btn"
          onClick={() => pan(1)}
          disabled={effStart >= maxStart}
          aria-label="向右"
        >
          ▶
        </button>
        <label className="fp-zoom">
          缩放
          <input
            type="range"
            min={10}
            max={200}
            value={count}
            onChange={(e) => setCount(Number(e.target.value))}
          />
        </label>
        <button
          type="button"
          className={follow ? "fp-btn fp-on" : "fp-btn"}
          onClick={() => setFollow(true)}
          disabled={follow}
        >
          实时
        </button>
        <span className="fp-legend">
          <i className="fp-dot fp-bid" /> 卖
          <i className="fp-dot fp-ask" /> 买
          <i className="fp-dot fp-poc" /> POC
          <i className="fp-dot fp-imb" /> 失衡
        </span>
      </div>

      <div className="chart-box fp-scroll">
        {len === 0 ? (
          <div className="chart-empty">
            {`本地暂无逐笔成交足迹数据。运行 quant sync-trades --inst ${data?.inst ?? "BTC-USDT"} --days 1 同步最近逐笔成交（模拟盘稀疏，实盘更密）；足迹图依赖逐笔 tick，与 K 线不同源。`}
          </div>
        ) : (
          <svg width={width} height={height} className="fp-svg">
            {window.map((bar, j) => (
              <g key={bar.ts}>
                {renderBar(bar, j * BAR_W, rows, maxAbsCum)}
                {j % labelEvery === 0 && (
                  <text
                    x={j * BAR_W + BAR_W / 2}
                    y={height - 4}
                    textAnchor="middle"
                    fontSize={8}
                    fill="var(--dim)"
                    className="fp-num"
                  >
                    {fmtTime(bar.ts)}
                  </text>
                )}
              </g>
            ))}
          </svg>
        )}
        {error && <div className="chart-empty">接口异常：{error}</div>}
      </div>

      <div className="chart-foot">
        <span>
          数据来源：本地逐笔成交 × K 线（{len} 根，每根 {rows} 档）
        </span>
        {data?.demo === false ? (
          <span>行情口径：OKX 实盘</span>
        ) : (
          <span>行情口径：OKX 模拟盘（Demo 虚拟市场，与实盘不可互作参考）</span>
        )}
        {degradedTrades && <span className="chart-stale">逐笔成交读取失败，已降级</span>}
        <span>左红主动卖 / 右绿主动买；POC 黄底；失衡档橙框；顶部小条为累计 delta</span>
      </div>
    </div>
  );
}
