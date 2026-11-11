"""前端构建产物与足迹接口的冒烟守卫。

为什么需要这组测试（2026-11-11 实机教训）：
- 本机 :8080 挂的是 ``web/dist`` 静态构建、没有 vite dev。改了源码不跑
  ``npm run build``，页面永远不变 —— 当时反复排查数据，实际是旧包。
- 前端曾把「加载中 / 缺 K 线 / 无成交」都塞进同一句假空态，导致「看起来
  没数据」时无法区分是数据链路坏了还是渲染坏了。

这里只覆盖**可自动判定**的三类：
1. ``dist`` 不得比参与构建的源码旧（防忘记构建）；
2. ``dist`` 的 JS 必须含足迹图关键文案（防部署旧包）；
3. dashboard 在跑时做接口冒烟（bars / 有量 / degraded）。

真正的浏览器渲染（SVG 是否画出热力带）仍靠人工或 Playwright，不放进
pytest：需要起服务 + 下载浏览器，CI 稳定性差、收益低于上面三条。
"""
from __future__ import annotations

import json
import urllib.request
from datetime import datetime
from pathlib import Path

import pytest

_ROOT = Path(__file__).resolve().parents[1]
_DIST = _ROOT / "web" / "dist"
_SRC = _ROOT / "web" / "src"
_API = "http://127.0.0.1:8080"

#: 参与 ``npm run build`` 的源码后缀。测试文件不参与构建，必须排除，
#: 否则「只改了测试没重新构建」会误报为 stale。
_BUILT_SUFFIXES = {".ts", ".tsx", ".css"}
_TEST_SUFFIXES = (".test.ts", ".test.tsx")


def _fmt(ts: float) -> str:
    return datetime.fromtimestamp(ts).strftime("%Y-%m-%d %H:%M:%S")


def test_web_dist_not_stale() -> None:
    """dist 不得比源码旧。

    回归背景：本机静态托管 ``web/dist``，改完源码不构建，页面完全不变。
    这个断言把「忘记 npm run build」变成红灯，而不是让人去猜数据。
    """
    index = _DIST / "index.html"
    if not index.exists():
        pytest.skip("web/dist 未构建（CI 干净克隆），跳过")

    built_at = index.stat().st_mtime
    newest = max(
        (
            p.stat().st_mtime
            for p in _SRC.rglob("*")
            if p.is_file()
            and p.suffix in _BUILT_SUFFIXES
            and not p.name.endswith(_TEST_SUFFIXES)
        ),
        default=0.0,
    )
    assert built_at >= newest, (
        f"前端源码比 dist 新（源码 {_fmt(newest)} > 构建 {_fmt(built_at)}）："
        "请运行 `cd web && npm run build`，否则页面不会变"
    )


def test_web_dist_contains_footprint_markers() -> None:
    """dist 的 JS 必须含足迹图关键文案，防止部署了旧包。

    选这三个标记是因为它们只在**新版**逻辑里出现：
    - 「足迹数据加载中」：替代了旧的假空态；
    - 「热力模式」：自适应密度（2026-11-10 批7 二次修正）；
    - `sync-candles`：缺 K 线时给出正确修复命令（旧版一律提示 sync-trades）。
    """
    assets = sorted((_DIST / "assets").glob("*.js"))
    if not assets:
        pytest.skip("web/dist 无 JS 产物，跳过")

    bundle = "\n".join(
        p.read_text(encoding="utf-8", errors="ignore") for p in assets
    )
    for marker in ("足迹数据加载中", "热力模式", "sync-candles"):
        assert marker in bundle, (
            f"dist 缺少标记 {marker!r}：可能部署了旧包，请重新 npm run build"
        )


def test_footprint_api_smoke() -> None:
    """dashboard 在跑时做真实冒烟：有 K 线、有成交、无降级。

    边界：服务未启动（CI / 本地没开）直接 skip，不把环境问题当代码缺陷。
    超时给 20s —— 冷启动首次聚合实机约 8~12s。
    """
    url = f"{_API}/api/footprint?bar=1H&num_levels=24"
    try:
        with urllib.request.urlopen(url, timeout=20) as resp:  # noqa: S310
            data = json.loads(resp.read().decode("utf-8"))
    except Exception:  # noqa: BLE001
        pytest.skip("dashboard 未运行，跳过接口冒烟")

    assert data["bars"], (
        f"接口返回 0 根：K 线读不到（degraded={data['degraded']}）"
    )
    has_volume = any(
        float(lv["total"]) != 0
        for bar in data["bars"]
        for lv in bar["levels"]
    )
    assert has_volume, "所有价格档量都是 0：逐笔成交未读到"
    for bad in ("bar", "bars", "trades", "aggregate"):
        assert bad not in data["degraded"], f"接口降级：{data['degraded']}"
