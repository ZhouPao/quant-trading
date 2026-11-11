import { describe, expect, it } from "vitest";

import { barIndexFromPixel } from "./CandleChart";
import { defaultZoom } from "./options";

describe("barIndexFromPixel（K 线十字光标 → 共享 hoverTs）", () => {
  const WIDTH = 1000;
  const LENGTH = 300;

  it("绘图区左边界命中可见窗第一根，右边界命中最后一根", () => {
    const zoom = { start: 0, end: 100 };
    expect(barIndexFromPixel(80, WIDTH, LENGTH, zoom)).toBe(0);
    expect(barIndexFromPixel(930, WIDTH, LENGTH, zoom)).toBe(299);
  });

  it("左侧价格轴区域不产生高亮", () => {
    expect(barIndexFromPixel(20, WIDTH, LENGTH, { start: 0, end: 100 })).toBeNull();
    expect(barIndexFromPixel(950, WIDTH, LENGTH, { start: 0, end: 100 })).toBeNull();
  });

  it("缩放窗口改变时索引落在可见段内（与足迹图同口径）", () => {
    const zoom = { start: 50, end: 100 };
    const first = barIndexFromPixel(80, WIDTH, LENGTH, zoom);
    const last = barIndexFromPixel(930, WIDTH, LENGTH, zoom);
    expect(first).toBe(150);
    expect(last).toBe(299);
  });

  it("zoom 为 null 时沿用 defaultZoom 的最近 120 根", () => {
    const z = defaultZoom(LENGTH);
    expect(z.start).toBeCloseTo(60);
    expect(barIndexFromPixel(80, WIDTH, LENGTH, null)).toBe(180);
  });

  it("无数据 / 零宽画布不产生索引", () => {
    expect(barIndexFromPixel(500, WIDTH, 0, null)).toBeNull();
    expect(barIndexFromPixel(500, 0, LENGTH, null)).toBeNull();
  });

  it("单调性：鼠标右移索引不回退", () => {
    const zoom = { start: 0, end: 100 };
    let prev = -1;
    for (let x = 80; x <= 930; x += 25) {
      const idx = barIndexFromPixel(x, WIDTH, LENGTH, zoom);
      expect(idx).not.toBeNull();
      expect(idx!).toBeGreaterThanOrEqual(prev);
      prev = idx!;
    }
  });
});
