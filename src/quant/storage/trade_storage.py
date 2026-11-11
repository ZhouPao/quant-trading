"""Trade（逐笔成交）存储层（M2-14 订单流足迹图）。

parquet 按 UTC 日期分文件存储，同 trade_id 去重（保留最新）。
目录结构：data/trades/{inst_type}/{inst_id}/{YYYY-MM-DD}.parquet

trades 量远大于 K 线，故按日而非按年分区。Decimal 以 string 落盘保精度。
"""
from __future__ import annotations

import datetime as dt
import re
from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd

from quant.models.trade import Trade

#: inst_id 会直接拼进文件路径，且可能来自 CLI 参数：只允许安全字符（P2）
_INST_ID_RE = re.compile(r"[A-Za-z0-9-]{1,64}")


def validate_inst_id(inst_id: str) -> None:
    """校验 inst_id 可安全用作路径段；非法抛 ValueError。"""
    if not _INST_ID_RE.fullmatch(inst_id):
        raise ValueError(f"invalid inst_id: {inst_id!r}")


@dataclass(frozen=True, slots=True)
class TradeColumns:
    """逐笔成交的列式视图（足迹聚合专用）。

    为什么单独提供：足迹聚合只需要 ``(ts, px, sz, 方向)`` 四列，而
    ``load_trades`` 会为每一笔成交构造一个 ``Trade`` 对象 —— 实机 116 万笔
    耗时 11s，占接口总耗时 96%（聚合本身只要 0.39s）。列式 numpy 数组
    实测 0.13s，是这条路径的关键优化。

    精度说明：``px``/``sz`` 用 float64。足迹是**统计展示**（按价格档累加
    成交量），不是记账；float64 的 15~16 位有效数字对 75000.5 这类价格
    完全够用，且聚合后用 ``Decimal(str(round(x, 10)))`` 回精确十进制。
    真正涉及资金的运算仍走 ``Trade`` 的 Decimal 路径，不受影响。

    不变量：四个数组等长且按 ts 升序无关（分桶与顺序无关）。
    """

    ts: np.ndarray
    px: np.ndarray
    sz: np.ndarray
    is_buy: np.ndarray  # True=主动买(ask_vol)，False=主动卖(bid_vol)

    def __len__(self) -> int:
        return int(self.ts.size)

    @classmethod
    def empty(cls) -> TradeColumns:
        """空列视图：读取失败或区间内无成交时使用，保证下游不必判 None。"""
        return cls(
            ts=np.empty(0, dtype=np.int64),
            px=np.empty(0, dtype=np.float64),
            sz=np.empty(0, dtype=np.float64),
            is_buy=np.empty(0, dtype=bool),
        )

    @classmethod
    def from_trades(cls, trades: list[Trade]) -> TradeColumns:
        """从 ``Trade`` 列表转列视图（供测试与回退路径使用）。"""
        return cls(
            ts=np.array([t.ts for t in trades], dtype=np.int64),
            px=np.array([float(t.px) for t in trades], dtype=np.float64),
            sz=np.array([float(t.sz) for t in trades], dtype=np.float64),
            is_buy=np.array([t.side == "buy" for t in trades], dtype=bool),
        )


class TradeStorage:
    """逐笔成交 parquet 持久化。

    同一 (inst_id, date) 落到同一文件；写入时若文件已存在，merge + 按
    trade_id 去重（保留新值）；读取按时间区间返回 Trade 列表。

    写入为原子替换（tmp + rename），读取方不会读到半截文件。
    """

    def __init__(self, data_dir: Path) -> None:
        self._root = Path(data_dir)

    def save_trades(self, trades: list[Trade]) -> int:
        """批量保存逐笔成交，返回净新增/覆盖的条数（保存后 - 保存前）。

        同 trade_id 重复时，后出现的覆盖先出现的。
        """
        if not trades:
            return 0

        # 按 (inst_id, date) 分组
        groups: dict[tuple[str, str], list[Trade]] = {}
        for t in trades:
            groups.setdefault((t.inst_id, self._date_of(t.ts)), []).append(t)

        written = 0
        for (inst_id, date), group in groups.items():
            path = self._path_for(inst_id, date)
            path.parent.mkdir(parents=True, exist_ok=True)
            df_new = self._to_df(group)

            if path.exists():
                df_old = pd.read_parquet(path)
                old_count = len(df_old)
                df = pd.concat([df_old, df_new], ignore_index=True)
                df = df.drop_duplicates(subset=["trade_id"], keep="last")
                df = df.sort_values("ts").reset_index(drop=True)
                new_count = len(df)
            else:
                old_count = 0
                df = df_new.drop_duplicates(subset=["trade_id"], keep="last")
                df = df.sort_values("ts").reset_index(drop=True)
                new_count = len(df)

            # 原子写：先写临时文件再 replace，读取方不会读到半截 parquet
            tmp = path.with_name(path.name + ".tmp")
            df.to_parquet(
                tmp, index=False, engine="pyarrow", compression="zstd",
                row_group_size=8192,
            )
            tmp.replace(path)
            written += new_count - old_count
        return written

    def load_trades(
        self, inst_id: str, start_ts: int, end_ts: int
    ) -> list[Trade]:
        """按时间区间 [start_ts, end_ts] 读取逐笔成交（含端点）。"""
        validate_inst_id(inst_id)
        dfs: list[pd.DataFrame] = []
        for d in self._days_range(start_ts, end_ts):
            path = self._path_for(inst_id, d)
            if not path.exists():
                continue
            # 谓词下推：只解码命中区间所在的 row group
            df = pd.read_parquet(
                path,
                engine="pyarrow",
                filters=[("ts", ">=", start_ts), ("ts", "<=", end_ts)],
            )
            df = df[(df["ts"] >= start_ts) & (df["ts"] <= end_ts)]
            if not df.empty:
                dfs.append(df)
        if not dfs:
            return []
        df = pd.concat(dfs, ignore_index=True).sort_values("ts").reset_index(drop=True)
        return [self._row_to_trade(row, inst_id) for _, row in df.iterrows()]

    def load_trade_columns(
        self, inst_id: str, start_ts: int, end_ts: int
    ) -> TradeColumns:
        """按时间区间读取逐笔成交的列数组（不构造 Trade 对象）。

        与 ``load_trades`` 相同的分区遍历与谓词下推，但直接产出 numpy 数组，
        供足迹聚合向量化使用。实机 116 万笔：11.1s → 约 0.15s。

        参数：inst_id 品种；start_ts/end_ts 闭区间（UTC ms）。
        返回：TradeColumns；空区间返回长度 0 的数组，绝不返回 None。
        边界：px/sz 落盘为 string（保精度），此处转 float64 参与统计聚合。
        """
        validate_inst_id(inst_id)
        dfs: list[pd.DataFrame] = []
        for d in self._days_range(start_ts, end_ts):
            path = self._path_for(inst_id, d)
            if not path.exists():
                continue
            df = pd.read_parquet(
                path,
                engine="pyarrow",
                columns=["ts", "px", "sz", "side"],
                filters=[("ts", ">=", start_ts), ("ts", "<=", end_ts)],
            )
            df = df[(df["ts"] >= start_ts) & (df["ts"] <= end_ts)]
            if not df.empty:
                dfs.append(df)
        if not dfs:
            empty = np.empty(0)
            return TradeColumns(
                ts=empty.astype(np.int64),
                px=empty.astype(np.float64),
                sz=empty.astype(np.float64),
                is_buy=empty.astype(bool),
            )
        df = pd.concat(dfs, ignore_index=True)
        return TradeColumns(
            ts=df["ts"].to_numpy(dtype=np.int64),
            px=df["px"].astype(np.float64).to_numpy(),
            sz=df["sz"].astype(np.float64).to_numpy(),
            is_buy=(df["side"].to_numpy() == "buy"),
        )

    def latest_trade_id(self, inst_id: str) -> str | None:
        """返回该品种已存的最大（最新）trade_id，供回补续拉起点。

        OKX history-trades 的 after 游标取更旧的 trade_id；从已存最新处往旧
        翻页即可只补尚未落盘的更旧数据（避免重复拉取全量）。
        """
        validate_inst_id(inst_id)
        inst_type = self._infer_type(inst_id)
        dir_ = self._root / "trades" / inst_type / inst_id
        if not dir_.exists():
            return None
        best_ts = -1
        best_id: str | None = None
        for p in sorted(dir_.glob("*.parquet")):
            try:
                df = pd.read_parquet(p, engine="pyarrow", columns=["ts", "trade_id"])
            except Exception:  # noqa: BLE001
                continue
            if df.empty:
                continue
            idx = df["ts"].idxmax()
            row = df.loc[idx]
            if int(row["ts"]) > best_ts:
                best_ts = int(row["ts"])
                best_id = str(row["trade_id"])
        return best_id

    def latest_trade_ts(self, inst_id: str) -> int | None:
        """返回已存最大（最新）成交时间戳（UTC ms），供补断档判断接续点。

        为什么不用 trade_id 比较：OKX tradeId 是数字字符串，长度不一，
        字符串字典序与数值序不一致（"999" > "1000"），用时间戳判断才可靠。
        """
        validate_inst_id(inst_id)
        inst_type = self._infer_type(inst_id)
        dir_ = self._root / "trades" / inst_type / inst_id
        if not dir_.exists():
            return None
        best = -1
        for p in sorted(dir_.glob("*.parquet")):
            try:
                df = pd.read_parquet(p, engine="pyarrow", columns=["ts"])
            except Exception:  # noqa: BLE001
                continue
            if df.empty:
                continue
            best = max(best, int(df["ts"].max()))
        return best if best >= 0 else None

    # -------------------- 内部 --------------------

    def _path_for(self, inst_id: str, date: str) -> Path:
        validate_inst_id(inst_id)
        inst_type = self._infer_type(inst_id)
        return self._root / "trades" / inst_type / inst_id / f"{date}.parquet"

    @staticmethod
    def _date_of(ts_ms: int) -> str:
        """UTC 日期 YYYY-MM-DD。"""
        return dt.datetime.fromtimestamp(ts_ms / 1000, tz=dt.UTC).strftime("%Y-%m-%d")

    @staticmethod
    def _infer_type(inst_id: str) -> str:
        """从 inst_id 推断 inst_type（spec §6.1 目录结构）。"""
        parts = inst_id.split("-")
        if len(parts) >= 2 and parts[-1] == "SWAP":
            return "swap"
        if len(parts) >= 3 and parts[-1].isdigit():
            return "futures"
        if len(parts) >= 5 and parts[-1] in ("C", "P"):
            return "option"
        return "spot"

    @staticmethod
    def _days_range(start_ts: int, end_ts: int) -> list[str]:
        """[start_ts, end_ts] 覆盖的 UTC 日期列表（升序）。"""
        out: list[str] = []
        cur = dt.datetime.fromtimestamp(start_ts / 1000, tz=dt.UTC).date()
        end = dt.datetime.fromtimestamp(end_ts / 1000, tz=dt.UTC).date()
        while cur <= end:
            out.append(cur.strftime("%Y-%m-%d"))
            cur += dt.timedelta(days=1)
        return out

    @staticmethod
    def _to_df(trades: list[Trade]) -> pd.DataFrame:
        """Trade 列表转 DataFrame（Decimal 存为 string 以保精度）。"""
        return pd.DataFrame(
            [
                {
                    "ts": t.ts,
                    "inst_id": t.inst_id,
                    "trade_id": t.trade_id,
                    "px": str(t.px),
                    "sz": str(t.sz),
                    "side": t.side,
                }
                for t in trades
            ]
        )

    @staticmethod
    def _row_to_trade(row: Any, inst_id: str) -> Trade:
        """行转 Trade（Decimal 从 string 还原）。"""
        return Trade(
            ts=int(row["ts"]),
            inst_id=inst_id,
            trade_id=str(row["trade_id"]),
            px=Decimal(str(row["px"])),
            sz=Decimal(str(row["sz"])),
            side=str(row["side"]),
        )


__all__ = ["TradeColumns", "TradeStorage", "validate_inst_id"]
