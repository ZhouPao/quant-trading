"""sync-candles 失败日志节流器单元测试。

覆盖：首次失败立即报、连续失败按间隔汇总、恢复记 INFO、按 key 独立。
只测日志聚合行为，不改变同步逻辑。
"""
from __future__ import annotations

from quant.cli.sync_candles import _FailureLogThrottle


class _RecordingLog:
    """记录 error/info 调用的假 logger。"""

    def __init__(self) -> None:
        self.errors: list[str] = []
        self.infos: list[str] = []

    def error(self, msg: str) -> None:
        self.errors.append(msg)

    def info(self, msg: str) -> None:
        self.infos.append(msg)

    def warning(self, msg: str) -> None:  # pragma: no cover - 本测试用不到
        pass


def test_first_failure_logged_immediately():
    """首次失败立即记 error。"""
    t = _FailureLogThrottle()
    log = _RecordingLog()
    t.record("BTC-USDT/1H", RuntimeError("boom"), log, now=0.0)
    assert len(log.errors) == 1
    assert "boom" in log.errors[0]


def test_consecutive_failures_throttled():
    """连续失败在汇总间隔内只记首次，超间隔才记汇总。"""
    t = _FailureLogThrottle()
    log = _RecordingLog()
    interval = t.SUMMARY_INTERVAL_S
    t.record("k", RuntimeError("e1"), log, now=0.0)       # 首次：记
    t.record("k", RuntimeError("e2"), log, now=interval / 2)  # 未到间隔：不记
    t.record("k", RuntimeError("e3"), log, now=interval + 1)  # 距上次汇总已超间隔：记汇总
    # 首次 + 1 条汇总 = 2 条（而非 3 条）
    assert len(log.errors) == 2
    assert "still failing" in log.errors[1]
    assert "3 failures" in log.errors[1]


def test_recovery_logged_once_and_counter_reset():
    """成功后记一条恢复 INFO，且计数清零（失败间隔重新计算）。"""
    t = _FailureLogThrottle()
    log = _RecordingLog()
    t.record("k", RuntimeError("boom"), log, now=0.0)
    t.reset("k", log)
    assert len(log.infos) == 1
    assert "recovered" in log.infos[0]
    # 计数已清零，下一次失败又是「首次」
    t.record("k", RuntimeError("boom2"), log, now=0.0)
    assert len(log.errors) == 2
    assert "boom2" in log.errors[1]


def test_keys_are_independent():
    """不同 key 的失败计数互不干扰。"""
    t = _FailureLogThrottle()
    log = _RecordingLog()
    t.record("BTC/1H", RuntimeError("a"), log, now=0.0)
    t.record("ETH/4H", RuntimeError("b"), log, now=0.0)
    assert len(log.errors) == 2  # 两个 key 各记一条首次
    t.reset("BTC/1H", log)
    assert len(log.infos) == 1
    assert "BTC/1H" in log.infos[0]
