/**
 * K 线主图（ECharts Canvas 渲染）。
 *
 * 批7 起作为「市场监控」同屏布局的上半部分，与下方 FootprintChart 共享
 * 时间窗缩放与十字光标：zoom/hoverTs 由 ChartPanel 统一持有，本组件只负责
 * 把 ECharts 的 dataZoom / mousemove 事件回写，并应用外部传入的 zoom。
 *
 * 不变量：
 * - zoom 为 null 时沿用 buildChartOption 的 defaultZoom（最近 120 根）。
 * - 轮询刷新时保留用户缩放；切换 inst/bar 时重置（key = inst-bar）。
 * - 外部 zoom 与本组件回写的 zoom 用 ref 比较，避免 dispatchAction 与
 *   dataZoom 事件互相触发造成死循环。
 *
 * 调用方：App.tsx 的 ChartPanel。
 */
import { useEffect, useRef, type MouseEvent } from "react";
import * as echarts from "echarts/core";
import { BarChart, CandlestickChart, LineChart, ScatterChart } from "echarts/charts";
import {
  AxisPointerComponent,
  DataZoomComponent,
  GridComponent,
  MarkLineComponent,
  TooltipComponent,
} from "echarts/components";
import { CanvasRenderer } from "echarts/renderers";
import type { CandlesResponse } from "../api";
import { buildChartOption, defaultZoom, toBars, type ZoomRange } from "./options";
import type { ChartSettings } from "./types";

echarts.use([
  CandlestickChart,
  LineChart,
  BarChart,
  ScatterChart,
  GridComponent,
  TooltipComponent,
  DataZoomComponent,
  MarkLineComponent,
  AxisPointerComponent,
  CanvasRenderer,
]);

// 主图 x 轴绘图区占画布的比例：与 options.ts:layoutGrids 的 left/right 一致。
// 刻意共享同一口径：两图都按「zoom 百分比 → bar 索引」切片，天然对齐。
const PLOT_LEFT = 0.08;
const PLOT_RIGHT = 0.93;

/**
 * 把画布内的鼠标 x 换算成 bar 索引（与 FootprintChart.visibleWindow 同口径）。
 *
 * 为什么不直接用 ECharts `convertFromPixel`：本页启用了多个 grid（主图 +
 * VOL/MACD/KDJ 副图），实测 `convertFromPixel({xAxisIndex:0}, [x,y])` 会返回
 * null，十字光标因此完全失效。改为按 dataZoom 的 start/end 百分比直接线性
 * 映射，既绕开 ECharts 内部坐标系，又保证 K 线与足迹副图落在同一根 bar 上。
 *
 * 参数：x 为相对画布左边的像素；width 画布宽；length bars 总数；
 *   zoom 共享时间窗（null 时用 defaultZoom 最近 N 根）。
 * 返回：bar 索引，或 null（落在左侧价格轴 / 越界 / 无数据）。
 */
export function barIndexFromPixel(
  x: number,
  width: number,
  length: number,
  zoom: ZoomRange | null,
): number | null {
  if (length <= 0 || width <= 0) return null;
  const left = PLOT_LEFT * width;
  const plotW = (PLOT_RIGHT - PLOT_LEFT) * width;
  const ratio = (x - left) / plotW;
  if (ratio < 0 || ratio > 1) return null;

  const z = zoom ?? defaultZoom(length);
  const start = Math.max(0, Math.floor((z.start / 100) * length));
  const end = Math.min(length, Math.ceil((z.end / 100) * length));
  const span = Math.max(1, end - start);
  return Math.min(length - 1, start + Math.floor(ratio * span));
}

export type CandleChartProps = {
  data: CandlesResponse | null;
  settings: ChartSettings;
  /** 共享时间窗（百分比口径）；null 表示沿用默认最近 120 根 */
  zoom: ZoomRange | null;
  /** ECharts dataZoom 变化时回写，供足迹副图同步 */
  onZoom: (zoom: ZoomRange) => void;
  /** 共享十字光标（UTC ms），由 ChartPanel 统一持有 */
  hoverTs: number | null;
  onHoverTs: (ts: number | null) => void;
};

type ZoomEvent = {
  start?: number;
  end?: number;
  batch?: { start?: number; end?: number }[];
};

export function CandleChart({
  data,
  settings,
  zoom,
  onZoom,
  hoverTs,
  onHoverTs,
}: CandleChartProps) {
  const boxRef = useRef<HTMLDivElement | null>(null);
  const chartRef = useRef<echarts.ECharts | null>(null);
  // 用户缩放位置：轮询刷新时保留，切换周期时重置
  const zoomRef = useRef<ZoomRange | null>(null);
  const keyRef = useRef("");
  // 回调用 ref 持有：事件监听只在 mount 时注册一次，避免闭包读到旧 props
  const onZoomRef = useRef(onZoom);
  const onHoverTsRef = useRef(onHoverTs);
  onZoomRef.current = onZoom;
  onHoverTsRef.current = onHoverTs;
  // 当前 bars 的 ts 序列，用于把像素位置换算成十字光标的 ts
  const tsRef = useRef<number[]>([]);
  // 上一次「本组件回写的 zoom」，用于过滤外部回灌造成的事件循环
  const lastEmittedRef = useRef<ZoomRange | null>(null);

  useEffect(() => {
    const el = boxRef.current;
    if (!el) return;
    const chart = echarts.init(el, undefined, { renderer: "canvas" });
    chartRef.current = chart;

    chart.on("dataZoom", (params: unknown) => {
      const item = (params as ZoomEvent).batch?.[0] ?? (params as ZoomEvent);
      if (typeof item.start !== "number" || typeof item.end !== "number") return;
      const next = { start: item.start, end: item.end };
      zoomRef.current = next;
      const last = lastEmittedRef.current;
      if (
        last &&
        Math.abs(last.start - next.start) < 0.01 &&
        Math.abs(last.end - next.end) < 0.01
      ) {
        return; // 外部 zoom 回灌触发的事件，不再向上回写
      }
      lastEmittedRef.current = next;
      onZoomRef.current(next);
    });

    const observer = new ResizeObserver(() => chart.resize());
    observer.observe(el);

    return () => {
      observer.disconnect();
      chart.dispose();
      chartRef.current = null;
    };
  }, []);

  /**
   * 十字光标：把鼠标 x 换算成 dataIndex，再取对应 bar 的 ts 向上回写。
   * 挂在包裹 div 的 React 事件而非 zrender 上：hover 到网格空白区域也能
   * 联动，且不受 ECharts 内部事件代理/canvas 层级影响（实测 zr.mousemove
   * 在部分环境下不回写）。offsetX 用 clientX - rect.left 规避 target 差异。
   */
  const handleMouseMove = (e: MouseEvent<HTMLDivElement>) => {
    if (tsRef.current.length === 0) return;
    const rect = e.currentTarget.getBoundingClientRect();
    const x = e.clientX - rect.left;
    const idx = barIndexFromPixel(
      x, rect.width, tsRef.current.length, zoomRef.current,
    );
    const ts = idx === null ? null : tsRef.current[idx];
    onHoverTsRef.current(Number.isFinite(ts) ? ts : null);
  };

  useEffect(() => {
    const chart = chartRef.current;
    if (!chart || !data) return;

    const key = `${data.inst}-${data.bar}`;
    if (keyRef.current !== key) {
      zoomRef.current = null;
      lastEmittedRef.current = null;
      keyRef.current = key;
    }
    // 外部（足迹副图 / App）改变了共享 zoom 时同步内部 ref，保证十字光标
    // 换算与 ECharts 实际显示的窗口一致；null 时保留用户在本图拖动的位置。
    if (zoom) zoomRef.current = zoom;

    const bars = toBars(data.bars);
    tsRef.current = bars.map((b) => b.ts);
    if (bars.length === 0) {
      chart.clear();
      return;
    }

    chart.setOption(
      buildChartOption({
        bars,
        settings,
        fills: data.fills,
        position: data.position,
        bar: data.bar,
        zoom: zoom ?? zoomRef.current,
      }),
      { notMerge: true, lazyUpdate: true },
    );
  }, [data, settings, zoom]);

  // 副图越多主图越容易被压扁，按启用数量撑高画布。
  // 每副图 160px：启用 VOL+MACD 时小成交量柱子才不会被压到看不见。
  const subCount =
    Number(settings.vol.enabled) + Number(settings.macd.enabled) + Number(settings.kdj.enabled);

  return (
    <div
      className="chart-canvas"
      ref={boxRef}
      data-hover-ts={hoverTs ?? ""}
      // 可观测：记录本图实际应用的共享 zoom 与 bar 数，便于排查两图错位
      data-zoom={zoom ? `${zoom.start.toFixed(1)}~${zoom.end.toFixed(1)}` : "null"}
      data-bars={tsRef.current.length}
      onMouseMove={handleMouseMove}
      onMouseLeave={() => onHoverTsRef.current(null)}
      style={{ height: 340 + subCount * 160 }}
    />
  );
}
