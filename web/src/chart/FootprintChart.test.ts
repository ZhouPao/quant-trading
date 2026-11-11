import { describe, expect, it } from "vitest";

import type { FootprintBar, FootprintResponse } from "../api";
import {
  emptyMessage,
  levelIndex,
  longestTradingSegment,
  nextZoomSpan,
  readGrid,
  visiblePriceSpan,
  visibleWindow,
} from "./FootprintChart";

/** 构造最小响应：只覆盖分诊用到的字段。 */
function response(overrides: Partial<FootprintResponse> = {}): FootprintResponse {
  return {
    ts: 0,
    inst: "BTC-USDT",
    bar: "1H",
    demo: true,
    available_bars: ["1H", "4H"],
    num_levels: 20,
    bars: [],
    counts: { bars: 0, trades: 0, fp_bars: 0 },
    degraded: [],
    ...overrides,
  };
}

describe("emptyMessage", () => {
  it("缺 K 线时提示 sync-candles，绝不再误导去同步逐笔成交", () => {
    const msg = emptyMessage(
      response({ degraded: ["bars"], counts: { bars: 0, trades: 0, fp_bars: 0 } }),
      false,
    );

    expect(msg).toContain("sync-candles");
    expect(msg).toContain("1H");
    expect(msg).not.toContain("sync-trades");
  });

  it("列出本机已有周期，便于选对 bar", () => {
    const msg = emptyMessage(
      response({ degraded: ["bars"], available_bars: ["5m", "1H"] }),
      false,
    );

    expect(msg).toContain("5m, 1H");
  });

  it("非法周期给出专属提示", () => {
    expect(emptyMessage(response({ degraded: ["bar"] }), false)).toContain(
      "不支持的 K 线周期",
    );
  });

  it("聚合失败提示查日志而非同步数据", () => {
    const msg = emptyMessage(response({ degraded: ["aggregate"] }), false);

    expect(msg).toContain("聚合失败");
    expect(msg).toContain("footprint aggregate failed");
    expect(msg).not.toContain("sync-trades");
  });

  it("成交读取失败与「没有成交」是不同提示", () => {
    expect(emptyMessage(response({ degraded: ["trades"] }), false)).toContain(
      "逐笔成交读取失败",
    );
    expect(emptyMessage(response({ degraded: ["no_trades"] }), false)).toContain(
      "sync-trades",
    );
  });

  it("有 K 线但档位全 0 时提示同步成交，并带上 K 线根数", () => {
    const msg = emptyMessage(
      response({ counts: { bars: 300, trades: 0, fp_bars: 300 } }),
      false,
    );

    expect(msg).toContain("300 根");
    expect(msg).toContain("sync-trades");
  });

  it("老后端不带 counts 时回退用 bars.length", () => {
    const data = response({ counts: undefined });
    data.bars = [{ levels: [] }] as unknown as FootprintResponse["bars"];

    expect(emptyMessage(data, false)).toContain("1 根");
  });
});

/** 构造一根带全局档索引的 bar（low/high 由 prices 推导，供价格轴视口使用）。 */
function bar(
  ts: number, indices: number[], prices: number[], withVolume = false,
  low = 90, high = 110,
): FootprintBar {
  return {
    ts,
    open: String((low + high) / 2), high: String(high), low: String(low),
    close: String((low + high) / 2), vol: "1",
    poc_price: String(prices[0] ?? 100),
    poc_vol: withVolume ? "3" : "0",
    imbalance: withVolume ? "3" : "0",
    cum_delta: withVolume ? "3" : "0",
    levels: indices.map((index, i) => ({
      index,
      price: String(prices[i] ?? 100 + index),
      bid_vol: withVolume ? "1" : "0",
      ask_vol: withVolume ? "2" : "0",
      delta: withVolume ? "1" : "0",
      total: withVolume ? "3" : "0",
    })),
  };
}

describe("全局价格网格（批7 核心回归）", () => {
  it("readGrid 解析有效网格，拒绝非法 step", () => {
    const ok = response({ price_grid: { low: "75000", step: "10", count: 60 } });
    expect(readGrid(ok)).toEqual({ low: 75000, step: 10, count: 60 });
    expect(readGrid(response())).toBeNull();
    expect(readGrid(response({ price_grid: { low: "x", step: "10", count: 5 } }))).toBeNull();
    expect(readGrid(response({ price_grid: { low: "1", step: "0", count: 5 } }))).toBeNull();
  });

  it("同一全局 index 恒映射到同一 y（价格趋势不再被抹平）", () => {
    const grid = { low: 75000, step: 10, count: 100 };
    // 两根 bar 价格带不同：低价 bar 覆盖 idx 0~2，高价 bar 覆盖 idx 8~10
    const low = bar(1, [0, 1, 2], [75005, 75015, 75025]);
    const high = bar(2, [8, 9, 10], [75085, 75095, 75105]);
    const CELL_H = 14;
    const maxIdx = 10;
    const yOfIndex = (index: number) => (maxIdx - index) * CELL_H;

    for (const lv of [...low.levels, ...high.levels]) {
      expect(levelIndex(lv, grid)).toBe(lv.index);
      // 后端 index 与按 price 反推必须一致
      expect(Math.floor((Number(lv.price) - grid.low) / grid.step)).toBe(lv.index);
    }
    // 价格上涨体现为 index 增大 → y 变小（图上向上）
    expect(levelIndex(high.levels[0], grid)!).toBeGreaterThan(levelIndex(low.levels[0], grid)!);
    expect(yOfIndex(levelIndex(high.levels[0], grid)!)).toBeLessThan(
      yOfIndex(levelIndex(low.levels[0], grid)!),
    );
  });

  it("老后端无 index 时按 price 反推；无网格时返回 null", () => {
    const legacy = { price: "75015", bid_vol: "0", ask_vol: "0", delta: "0", total: "0" };
    expect(levelIndex(legacy, { low: 75000, step: 10, count: 100 })).toBe(1);
    expect(levelIndex(legacy, null)).toBeNull();
  });

  it("visibleWindow 与 K 线 dataZoom 用同一百分比口径", () => {
    const bars = Array.from({ length: 100 }, (_, i) => bar(i, [i % 10], [75005], true));
    const { window, startIdx } = visibleWindow(bars, { start: 50, end: 100 });
    expect(startIdx).toBe(50);
    expect(window).toHaveLength(50);
    expect(window[0].ts).toBe(50);
    // 无 zoom 时取最近 120 根；总数不足则全量
    expect(visibleWindow(bars, null).window).toHaveLength(100);
  });

  it("visiblePriceSpan 按 bar.low/high 取视口，与上方 K 线同价格范围", () => {
    const grid = { low: 75000, step: 10, count: 100 };
    // 批7 二次修正：视口改用 bar.low/high（含无成交 bar），不再只框有量档，
    // 否则足迹价格轴和 K 线对不上，无法把走势与价位对应。
    const a = bar(1, [2, 3], [75025, 75035], true, 75020, 75040);
    const b = bar(2, [7, 8], [75075, 75085], false, 75070, 75090);
    expect(visiblePriceSpan([a, b], grid)).toEqual({ minIdx: 2, maxIdx: 9 });
  });

  it("visiblePriceSpan 空窗退化为 {0,0}", () => {
    const grid = { low: 75000, step: 10, count: 100 };
    expect(visiblePriceSpan([], grid)).toEqual({ minIdx: 0, maxIdx: 0 });
  });
});

describe("longestTradingSegment（自动聚焦最长连续段）", () => {
  const empty = (ts: number) => bar(ts, [], []);

  it("无 bar 或全无成交时返回 null", () => {
    expect(longestTradingSegment([])).toBeNull();
    expect(longestTradingSegment([empty(1), empty(2)])).toBeNull();
  });

  it("单段返回闭区间索引", () => {
    const bars = [
      empty(1), bar(2, [5], [75005], true), bar(3, [6], [75015], true), empty(4),
    ];
    expect(longestTradingSegment(bars)).toEqual({ start: 1, end: 2 });
  });

  it("多段取最长段", () => {
    const bars = [
      empty(0),
      bar(1, [1], [75005], true), bar(2, [2], [75015], true),
      empty(3),
      bar(4, [3], [75025], true), bar(5, [4], [75035], true), bar(6, [5], [75045], true),
      empty(7),
    ];
    expect(longestTradingSegment(bars)).toEqual({ start: 4, end: 6 });
  });

  it("等长多段取最早的一段（保证轮询时不抖动）", () => {
    const tie = [
      bar(0, [1], [75005], true), bar(1, [2], [75015], true),
      empty(2),
      bar(3, [3], [75025], true), bar(4, [4], [75035], true),
    ];
    expect(longestTradingSegment(tie)).toEqual({ start: 0, end: 1 });
  });

  it("全部有成交时返回整段（等价于不缩放）", () => {
    const bars = [bar(0, [1], [75005], true), bar(1, [2], [75015], true)];
    expect(longestTradingSegment(bars)).toEqual({ start: 0, end: 1 });
  });

  it("回归：首尾有量但中间断档时不返回首尾范围", () => {
    // 旧实现取「第一个有量 ~ 最后一个有量」= {0,5}，把 2..3 的空洞也框进来
    const bars = [
      bar(0, [1], [75005], true),
      bar(1, [2], [75015], true),
      empty(2), empty(3),
      bar(4, [3], [75025], true), bar(5, [4], [75035], true),
    ];
    expect(longestTradingSegment(bars)).toEqual({ start: 0, end: 1 });
    expect(longestTradingSegment(bars)).not.toEqual({ start: 0, end: 5 });
  });
});

describe("nextZoomSpan（自适应密度的缩放口径）", () => {
  it("放大按 0.72 收缩、缩小按 1.15 扩张", () => {
    expect(nextZoomSpan(20, false)).toBeCloseTo(14.4);
    expect(nextZoomSpan(20, true)).toBeCloseTo(23);
  });

  it("连续放大能到下限，且不会低于下限", () => {
    let span = 21; // 63/300 根
    for (let i = 0; i < 40; i++) span = nextZoomSpan(span, false);
    expect(span).toBe(1.5);
  });

  it("放大 7 次即可从 63 根进入数字模式区间（跨度约 2%）", () => {
    // 21% × 0.72^7 ≈ 2.1% ≈ 6 根；此时价格跨度约 700 美元 / 20 ≈ 35 档，
    // cellH = 460/35 ≈ 13px ≥ 11，自动切数字模式（实测已确认）。
    let span = 21;
    for (let i = 0; i < 7; i++) span = nextZoomSpan(span, false);
    expect(span).toBeLessThanOrEqual(2.5);
  });

  it("缩小不超过 100%", () => {
    expect(nextZoomSpan(90, true)).toBe(100);
    expect(nextZoomSpan(100, true)).toBe(100);
  });
});
