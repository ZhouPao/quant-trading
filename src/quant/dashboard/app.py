"""运维看板 FastAPI 应用（M4 扩展）。

端点：
- GET /api/health    存活探针
- GET /api/overview  账户/指标/心跳/队列/kill-switch 汇总
- GET /api/positions 本地持仓 + monitor 市场快照
- GET /api/orders    最近订单
- GET /api/fills     最近成交
- GET /api/pnl       成交盈亏汇总（FIFO 回合，含手续费）
- GET /api/risk-limits 生效风控限额与当前已用额度（worker 发布 + 本地现算）
- GET /api/reports   模拟盘偏离日报（读取 reports/daily/*.csv）
- GET /api/quality   数据质量报告（可选 inst_id/bar_size，不传返回全部摘要）
- GET /api/alerts    告警列表（SQLite 为准，支持级别/规则/状态/时间区间与分页）
- GET /api/alerts/stats 近 N 天各规则触发次数（M9-14）
- POST /api/alerts/{id}/ack 确认告警（写操作）
- POST /api/alerts/silence  创建静音（写操作）
- DELETE /api/alerts/silence/{id} 解除静音（写操作）
- GET /api/dead-letters 死信列表（stage/since/pending_only + 分页）
- POST /api/dead-letters/{id}/replay 重放单条死信（写操作）
- POST /api/dead-letters/replay 批量重放（写操作）
- POST /api/dead-letters/{id}/discard 标记丢弃（写操作）
- GET /api/reconciliations 三项对账差异（kind/only_open + 分页）
- POST /api/reconciliations/{id}/resolve 标记差异已处理（写操作）
- GET /api/processes 7 个常驻进程健康
- GET /api/equity    权益时序（默认近 24 小时）
- GET /api/engine    策略引擎健康度（心跳/水位/补评估计数）
- GET /api/readiness 上线检查清单（双副本一致性/Pine 偏离/样本外/模拟盘时长，P0-2）
- GET /api/portfolio 组合页聚合（配置/权重/快照/归因/再平衡记录，M6-14）
- GET /api/candles   K 线面板（本地 parquet + 成交 + 持仓均价）
- GET /api/footprint K 线页订单流足迹图（M2-14：本地逐笔成交 × K 线 → 分档买卖量/POC/imbalance）
- GET /api/strategies 可用策略清单（含 param_spec / 生效来源 / 可编辑字段）
- GET /api/strategies/{id}/params 单个策略的生效参数与来源
- PUT /api/strategies/{id}/params 保存参数覆盖并写审计（写操作）
- GET /api/strategies/{id}/param-changes 参数变更历史（分页）
- POST /api/strategies/{id}/param-changes/{change_id}/rollback 回滚到历史值（写操作）
- GET /api/strategies/{id}/evaluations 最近 N 次评估（默认 10 条）
- GET /api/strategies/{id}/bindings 启停矩阵（策略 × 品种）
- PUT /api/strategies/{id}/bindings/{inst_id} 启用/停用或新增绑定（写操作）
- POST /api/backtest  提交回测任务，立即返回 run_id（?sync=1 走旧同步路径）
- POST /api/backtest/batch 提交批量回测（多品种 × 多周期 × 多参数），立即返回 run_id
- GET /api/backtest/runs 回测历史（筛选 + 分页）
- GET /api/backtest/compare 多组对比（同品种同周期）
- GET /api/backtest/{run_id} 状态 + 指标 + 产物清单
- GET /api/backtest/{run_id}/equity 降采样权益曲线
- GET /api/backtest/{run_id}/trades 成交明细（分页）
- GET /api/backtest/{run_id}/segments walk-forward 逐段 IS/OOS 明细
- GET /api/backtest/{run_id}/batch 批量回测逐格结果
- POST /api/backtest/{run_id}/cancel 取消任务（写操作）
- POST /api/backtest/{run_id}/rerun  复制参数重跑（写操作）
- POST /api/backtest/{run_id}/pine  导入 Pine 回测结果并算偏离度（写操作）
- POST /api/optimize  参数网格寻优：登记式任务，立即返回 job_id，进度落 optimize_jobs
- POST /api/walkforward 滚动 IS/OOS 验证任务，立即返回 run_id（?sync=1 同步）
- POST /api/kill-switch 切换紧急停止标志，激活时默认同时撤销交易所挂单（写操作）
- POST /api/risk/circuits/{inst_id}/resume 人工确认恢复熔断中的品种（写操作）
- POST /api/positions/reduce  手动减仓（写操作，直连 OKX，只减不开）
- POST /api/positions/flatten 一键全平（写操作，直连 OKX）
- POST /api/manual/orders 手工下单：市价/限价开仓，走风控与审计（写操作）
- POST /api/manual/orders/{order_id}/cancel 撤单（写操作）
- POST /api/manual/orders/{order_id}/amend 改价/改量，仅限限价单（写操作）

若前端构建产物存在（默认 web/dist），同一进程在 / 下托管静态页面。
手动交易类接口以外全部只读；写操作都要求本机 Host、自定义头与
（配置了 token 时的）token。
"""
from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Literal

from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from quant.dashboard.backtest import (
    BacktestRequest,
    BacktestRequestError,
    BacktestService,
    BatchRequest,
    BindingUpdateRequest,
    OptimizeRequest,
    ParamUpdateRequest,
    PineImportRequest,
    ProcessControlRequest,
    StrategyParamError,
    WalkforwardRequest,
)
from quant.dashboard.config_view import (
    RELOAD_MODES,
    config_snapshot,
    hot_reload_rules,
)
from quant.dashboard.credentials import credential_status
from quant.dashboard.factors import (
    FactorError,
    FactorNotFound,
    FactorService,
    parse_params,
)
from quant.dashboard.manual import ManualTradeError, ManualTrader
from quant.dashboard.portfolio_view import PortfolioView
from quant.dashboard.readiness import ReadinessView
from quant.dashboard.service import DashboardService, ProcessControlError
from quant.dashboard.tasks import ARTIFACT_KINDS, RunNotFound, TaskRunner
from quant.foundation.errors import QuantError
from quant.foundation.logger import get_logger
from quant.monitor.alert_service import AlertService
from quant.monitor.alerter import EmailAlerter
from quant.risk.overrides import OverrideError
from quant.webhook.auth import verify_token

log = get_logger("dashboard.app")

MAX_LIMIT = 200
LOCAL_HOSTS = {"127.0.0.1", "localhost", "::1"}


class KillSwitchRequest(BaseModel):
    action: Literal["on", "off"]
    reason: str = ""
    # 激活时默认同时撤掉交易所挂单；置 false 只拦新开仓（M7-4）
    cancel_orders: bool = True


class ReduceRequest(BaseModel):
    """手动减仓：ratio 与 qty 二选一。"""

    inst_id: str
    ratio: float | None = None
    qty: str | None = None
    reason: str


class FlattenRequest(BaseModel):
    """一键全平：必须手动输入 FLATTEN 才提交。"""

    reason: str
    confirm: str


class ManualOrderRequest(BaseModel):
    """手工下单：限价单必填 price，市价单忽略该字段。"""

    inst_id: str
    side: Literal["buy", "sell"]
    order_type: Literal["market", "limit"]
    qty: str
    price: str | None = None
    reason: str


class AmendOrderRequest(BaseModel):
    """改单：qty 与 price 至少提供一个。"""

    qty: str | None = None
    price: str | None = None
    reason: str


class CancelOrderRequest(BaseModel):
    reason: str


class AckRequest(BaseModel):
    """告警确认：记录操作人。"""

    by: str = "owner"


class SilenceRequest(BaseModel):
    """创建静音：`inst_id` 为空表示该规则全部品种；`rule` 为空表示全局临时静音。"""

    rule: str = ""
    inst_id: str | None = None
    hours: float = 4
    reason: str = ""
    by: str = "owner"


class ReplayBatchRequest(BaseModel):
    """批量重放死信。"""

    ids: list[str]


class RiskOverrideRequest(BaseModel):
    """阈值在线调整：值用字符串传，避免浮点丢精度。"""

    strategy_id: str
    param: str
    value: str
    reason: str
    # 操作人：看板提交时由前端带上，缺省记 dashboard；写入 risk_overrides 审计
    by: str = "dashboard"


class RollbackRequest(BaseModel):
    """参数回滚请求（M3-14）。"""

    # 审计字段落 SQLite 并在页面展示，不设上限会撑大库/表格（P2）
    reason: str = Field("", max_length=200)
    changed_by: str = Field("owner", max_length=64)


def _host_only(raw: str) -> str:
    """从 Host 头里取出主机名（兼容 `host:port` 与 `[::1]:port`）。"""
    if raw.startswith("["):
        return raw.split("]")[0].lstrip("[")
    return raw.split(":")[0]


def _guard_write(request: Request, token: str) -> None:
    """写操作守卫：本机 Host + 自定义头 + 可选 token。

    自定义头会让浏览器跨站请求先发预检，而本应用不返回任何 CORS 头，
    因此能挡住「恶意网页静默停掉交易」这类 CSRF；Host 限制则挡 DNS 重绑定。
    """
    host = _host_only(request.headers.get("host", ""))
    if host not in LOCAL_HOSTS:
        raise HTTPException(
            status_code=403, detail="dashboard only accepts local requests"
        )
    if request.headers.get("X-Dashboard-Request") != "1":
        raise HTTPException(
            status_code=400, detail="missing X-Dashboard-Request header"
        )
    if token and not verify_token(
        request.headers.get("X-Dashboard-Token", ""), token
    ):
        raise HTTPException(status_code=401, detail="invalid dashboard token")


def create_app(
    service: DashboardService,
    web_dir: Path | None = None,
    manual: ManualTrader | None = None,
    config_path: Path | None = None,
) -> FastAPI:
    backtests = BacktestService(service.settings, service.store, service.redis)
    factor_service = FactorService(service.settings)
    portfolio_view = PortfolioView(service.store, service.settings)
    readiness_view = ReadinessView(service.store, service.settings)
    # 回测失败要发邮件（M9-11）：这里用真实 SMTP 配置，而不是 service 里
    # 那个「只查不发」的 no-op alerter
    backtest_alerts = AlertService(
        service.store,
        service.redis,
        EmailAlerter(service.settings.smtp),
        service.settings.monitor,
    )
    tasks = TaskRunner(
        service.store, service.settings, backtests, alerts=backtest_alerts
    )

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        # 上次进程留下的 running 任务不会自己动，启动时统一标 failed
        await tasks.recover()
        try:
            yield
        finally:
            await tasks.close()

    app = FastAPI(
        title="quant-trading dashboard",
        description="只读运维看板（含紧急停止与手动交易）",
        docs_url=None,
        redoc_url=None,
        lifespan=lifespan,
    )

    def _trader() -> ManualTrader:
        if manual is None:
            raise HTTPException(
                status_code=503, detail="手动交易未启用（缺少 OKX 客户端）"
            )
        return manual

    async def _cancel_open_orders() -> dict[str, object]:
        """急停时撤掉全部挂单；失败只回报，不改变已置的停止标志。"""
        if manual is None:
            return {"ok": False, "error": "手动交易未启用（缺少 OKX 客户端）"}
        try:
            detail = await manual.cancel_open_orders()
        except Exception as e:  # noqa: BLE001
            log.warning(f"kill switch cancel failed: {e}")
            return {"ok": False, "error": str(e)}
        return {"ok": True, **detail}

    @app.get("/api/health")
    async def health() -> dict:
        return {"status": "ok"}

    @app.get("/api/overview")
    async def overview() -> JSONResponse:
        return JSONResponse(await service.overview())

    @app.get("/api/positions")
    async def positions() -> JSONResponse:
        return JSONResponse(await service.positions())

    @app.get("/api/orders")
    async def orders(
        limit: int = Query(50, ge=1, le=MAX_LIMIT),
        inst: str | None = Query(None),
        strategy: str | None = Query(None),
        status: str | None = Query(None),
        source: str | None = Query(None),
    ) -> JSONResponse:
        return JSONResponse(
            await service.orders(
                limit,
                inst_id=inst,
                strategy_id=strategy,
                status=status,
                source=source,
            )
        )

    @app.get("/api/fills")
    async def fills(
        limit: int = Query(50, ge=1, le=MAX_LIMIT),
        inst: str | None = Query(None),
    ) -> JSONResponse:
        return JSONResponse(await service.fills(limit, inst_id=inst))

    @app.get("/api/reports")
    async def reports(limit: int = 20) -> JSONResponse:
        return JSONResponse(await service.reports(min(max(limit, 1), MAX_LIMIT)))

    @app.get("/api/quality")
    async def quality(
        inst_id: str | None = Query(None),
        bar_size: str | None = Query(None),
    ) -> JSONResponse:
        # 参数不齐直接 422：原先返回 200 + error 形状，与 list/detail 两个
        # 响应类型都不匹配，前端按任一形状解析都会 TypeError（P1）
        if bool(inst_id) != bool(bar_size):
            raise HTTPException(
                status_code=422,
                detail="inst_id 与 bar_size 需要同时提供",
            )
        return JSONResponse(await service.quality(inst_id, bar_size))

    @app.get("/api/pnl")
    async def pnl() -> JSONResponse:
        return JSONResponse(await service.pnl())

    @app.get("/api/today-pnl")
    async def today_pnl() -> JSONResponse:
        return JSONResponse(await service.today_pnl())

    @app.get("/api/risk-limits")
    async def risk_limits() -> JSONResponse:
        return JSONResponse(await service.risk_limits())

    @app.get("/api/risk/overrides")
    async def risk_overrides(
        strategy_id: str | None = Query(None),
        limit: int = Query(50, ge=1, le=MAX_LIMIT),
        offset: int = Query(0, ge=0),
        include_revoked: bool = Query(True),
    ) -> JSONResponse:
        return JSONResponse(
            await service.risk_overrides(
                strategy_id=strategy_id,
                limit=limit,
                offset=offset,
                include_revoked=include_revoked,
            )
        )

    @app.post("/api/risk/overrides")
    async def set_risk_override(
        request: Request, req: RiskOverrideRequest
    ) -> JSONResponse:
        _guard_write(request, service.settings.dashboard.token)
        try:
            result = await service.set_risk_override(
                req.strategy_id,
                req.param,
                req.value,
                reason=req.reason,
                by=req.by,
            )
        except OverrideError as e:
            # 字段名/取值/原因不合法属于调用方问题，不是服务故障
            raise HTTPException(status_code=400, detail=str(e)) from e
        return JSONResponse(result)

    @app.delete("/api/risk/overrides/{strategy_id}/{param}")
    async def clear_risk_override(
        request: Request,
        strategy_id: str,
        param: str,
        by: str = Query("dashboard"),
    ) -> JSONResponse:
        _guard_write(request, service.settings.dashboard.token)
        try:
            result = await service.clear_risk_override(
                strategy_id, param, by=by
            )
        except OverrideError as e:
            raise HTTPException(status_code=400, detail=str(e)) from e
        return JSONResponse(result)

    @app.get("/api/alerts")
    async def alerts(
        limit: int = Query(50, ge=1, le=MAX_LIMIT),
        offset: int = Query(0, ge=0),
        level: str | None = Query(None),
        rule: str | None = Query(None),
        state: str | None = Query(None),
        since: int | None = Query(None),
        until: int | None = Query(None),
    ) -> JSONResponse:
        return JSONResponse(
            await service.alerts(
                limit,
                offset,
                level=level,
                rule=rule,
                state=state,
                since_ms=since,
                until_ms=until,
            )
        )

    @app.get("/api/alerts/stats")
    async def alert_stats(
        days: int = Query(7, ge=1, le=90),
    ) -> JSONResponse:
        return JSONResponse(await service.alert_stats(days))

    @app.post("/api/alerts/{alert_id}/ack")
    async def ack_alert(
        request: Request, alert_id: str, req: AckRequest
    ) -> JSONResponse:
        _guard_write(request, service.settings.dashboard.token)
        return JSONResponse(
            await service.ack_alert(alert_id, req.by.strip() or "owner")
        )

    @app.post("/api/alerts/silence")
    async def create_silence(
        request: Request, req: SilenceRequest
    ) -> JSONResponse:
        _guard_write(request, service.settings.dashboard.token)
        return JSONResponse(
            await service.create_silence(
                req.rule,
                inst_id=req.inst_id,
                hours=req.hours,
                reason=req.reason,
                by=req.by.strip() or "owner",
            )
        )

    @app.delete("/api/alerts/silence/{silence_id}")
    async def revoke_silence(
        request: Request, silence_id: str
    ) -> JSONResponse:
        _guard_write(request, service.settings.dashboard.token)
        return JSONResponse(await service.revoke_silence(silence_id))

    @app.get("/api/dead-letters")
    async def dead_letters(
        limit: int = Query(50, ge=1, le=MAX_LIMIT),
        offset: int = Query(0, ge=0),
        stage: str | None = Query(None),
        since: int | None = Query(None),
        pending_only: bool = Query(False),
    ) -> JSONResponse:
        return JSONResponse(
            await service.dead_letters(
                limit,
                offset,
                stage=stage,
                since=since,
                only_pending=pending_only,
            )
        )

    @app.post("/api/dead-letters/replay")
    async def replay_dead_letters(
        request: Request, req: ReplayBatchRequest
    ) -> JSONResponse:
        _guard_write(request, service.settings.dashboard.token)
        return JSONResponse(await service.replay_dead_letters(req.ids))

    @app.post("/api/dead-letters/{dead_id}/replay")
    async def replay_dead_letter(
        request: Request, dead_id: str
    ) -> JSONResponse:
        _guard_write(request, service.settings.dashboard.token)
        return JSONResponse(await service.replay_dead_letter(dead_id))

    @app.post("/api/dead-letters/{dead_id}/discard")
    async def discard_dead_letter(
        request: Request, dead_id: str
    ) -> JSONResponse:
        _guard_write(request, service.settings.dashboard.token)
        return JSONResponse(await service.discard_dead_letter(dead_id))

    @app.get("/api/reconciliations")
    async def reconciliations(
        limit: int = Query(50, ge=1, le=MAX_LIMIT),
        offset: int = Query(0, ge=0),
        kind: str | None = Query(None),
        only_open: bool = Query(False),
    ) -> JSONResponse:
        return JSONResponse(
            await service.reconciliations(
                limit, offset, kind=kind, only_open=only_open
            )
        )

    @app.post("/api/reconciliations/{rec_id}/resolve")
    async def resolve_reconciliation(
        request: Request, rec_id: str
    ) -> JSONResponse:
        _guard_write(request, service.settings.dashboard.token)
        return JSONResponse(await service.resolve_reconciliation(rec_id))

    @app.get("/api/readiness")
    async def readiness(
        strategy: str | None = Query(None),
    ) -> JSONResponse:
        """P0-2 上线检查清单：双副本一致性 / Pine 偏离 / 样本外 / 模拟盘时长。"""
        return JSONResponse(
            await asyncio.to_thread(readiness_view.snapshot, strategy)
        )

    @app.get("/api/portfolio")
    async def portfolio(
        limit: int = Query(200, ge=1, le=1000),
    ) -> JSONResponse:
        """组合页聚合（M6-14）：配置/权重/快照/归因/再平衡记录。"""
        return JSONResponse(
            await asyncio.to_thread(portfolio_view.snapshot, limit)
        )

    @app.get("/api/factors")
    async def factors() -> JSONResponse:
        """因子列表（M5-15）。"""
        return JSONResponse(
            {"factors": await asyncio.to_thread(factor_service.list)}
        )

    @app.get("/api/factors/meta")
    async def factor_meta(
        inst: str | None = Query(None),
        bar: str | None = Query(None),
    ) -> JSONResponse:
        """可用品种/周期与数据覆盖范围（M5-15 首屏默认区间用）。"""
        return JSONResponse(
            await asyncio.to_thread(factor_service.meta, inst, bar)
        )

    @app.get("/api/factors/correlations")
    async def factor_correlations(
        inst: str = Query(...),
        bar: str = Query("1H"),
        start: str = Query(...),
        end: str = Query(...),
        ids: str = Query(...),
    ) -> JSONResponse:
        try:
            return JSONResponse(
                await asyncio.to_thread(
                    factor_service.correlations, ids, inst, bar, start, end
                )
            )
        except FactorError as e:
            raise HTTPException(status_code=400, detail=str(e)) from e

    @app.get("/api/factors/{factor_id}/values")
    async def factor_values(
        factor_id: str,
        inst: str = Query(...),
        bar: str = Query("1H"),
        start: str = Query(...),
        end: str = Query(...),
        params: str | None = Query(None),
    ) -> JSONResponse:
        try:
            return JSONResponse(
                await asyncio.to_thread(
                    factor_service.values,
                    factor_id,
                    inst,
                    bar,
                    start,
                    end,
                    parse_params(params),
                )
            )
        except FactorNotFound as e:
            raise HTTPException(status_code=404, detail=str(e)) from e
        except FactorError as e:
            raise HTTPException(status_code=400, detail=str(e)) from e

    @app.get("/api/factors/{factor_id}/evaluate")
    async def factor_evaluate(
        factor_id: str,
        insts: str = Query(""),
        bar: str = Query("1H"),
        start: str = Query(...),
        end: str = Query(...),
        horizon: int = Query(1, ge=1, le=20),
        quantiles: int = Query(5, ge=2, le=10),
    ) -> JSONResponse:
        try:
            return JSONResponse(
                await asyncio.to_thread(
                    factor_service.evaluate,
                    factor_id,
                    insts,
                    bar,
                    start,
                    end,
                    horizon=horizon,
                    quantiles=quantiles,
                )
            )
        except FactorNotFound as e:
            raise HTTPException(status_code=404, detail=str(e)) from e
        except FactorError as e:
            raise HTTPException(status_code=400, detail=str(e)) from e

    @app.get("/api/config")
    async def config_view() -> JSONResponse:
        """脱敏后的生效配置 + 每项来源与生效方式（M10-1 / M10-9 / M10-10）。"""
        return JSONResponse(
            config_snapshot(service.settings, config_path)
        )

    @app.get("/api/credentials")
    async def credentials(force: bool = Query(False)) -> JSONResponse:
        """凭证状态（M10-2）：只回显权限/配置状态，永不回显密钥。"""
        return JSONResponse(
            await asyncio.to_thread(
                credential_status, service.settings, force=force
            )
        )

    @app.get("/api/config/hot-reload")
    async def hot_reload_whitelist() -> JSONResponse:
        """热改白名单：哪些能在线改、哪些必须改文件（M10-10）。"""
        return JSONResponse(
            {"modes": RELOAD_MODES, "rules": hot_reload_rules()}
        )

    @app.get("/api/processes")
    async def processes() -> JSONResponse:
        return JSONResponse(await service.processes())

    @app.get("/api/processes/commands")
    async def process_commands(
        limit: int = Query(50, ge=1, le=200),
    ) -> JSONResponse:
        """最近的控制命令审计（M10-6）。"""
        return JSONResponse(await service.process_commands(limit))

    async def _control_process(
        request: Request, name: str, action: str, req: ProcessControlRequest
    ) -> JSONResponse:
        _guard_write(request, service.settings.dashboard.token)
        try:
            return JSONResponse(
                await service.process_command(name, action, req.operator)
            )
        except ProcessControlError as e:
            raise HTTPException(
                status_code=e.status_code, detail=str(e)
            ) from e

    @app.post("/api/processes/{name}/stop")
    async def stop_process(
        request: Request, name: str, req: ProcessControlRequest
    ) -> JSONResponse:
        return await _control_process(request, name, "stop", req)

    @app.post("/api/processes/{name}/start")
    async def start_process(
        request: Request, name: str, req: ProcessControlRequest
    ) -> JSONResponse:
        return await _control_process(request, name, "start", req)

    @app.get("/api/equity")
    async def equity(
        hours: int = Query(24, ge=1, le=720),
    ) -> JSONResponse:
        return JSONResponse(await service.equity(hours))

    @app.get("/api/engine")
    async def engine() -> JSONResponse:
        return JSONResponse(await service.engine())

    @app.get("/api/freshness")
    async def freshness() -> JSONResponse:
        return JSONResponse(await service.freshness())

    @app.get("/api/timeline")
    async def timeline(
        kinds: str | None = Query(
            None, description="逗号分隔：alert,signal,order,fill；空为全部"
        ),
        limit: int = Query(50, ge=1, le=MAX_LIMIT),
        offset: int = Query(0, ge=0),
    ) -> JSONResponse:
        parsed = (
            [part.strip().lower() for part in kinds.split(",") if part.strip()]
            if kinds
            else []
        )
        return JSONResponse(await service.timeline(parsed, limit, offset))

    @app.get("/api/candles")
    async def candles(
        inst: str | None = Query(None, description="默认取 engine.inst"),
        bar: str | None = Query(None, description="默认取 engine.bar"),
        limit: int = Query(300, ge=20, le=1000),
    ) -> JSONResponse:
        return JSONResponse(await service.candles(inst, bar, limit))

    @app.get("/api/footprint")
    async def footprint(
        inst: str | None = Query(None, description="默认取 engine.inst"),
        bar: str | None = Query(None, description="默认取 engine.bar"),
        num_levels: int = Query(
            24, ge=4, le=60, description="每根 K 线的目标价格档数（4~60）"
        ),
        limit: int = Query(300, ge=20, le=1000),
    ) -> JSONResponse:
        return JSONResponse(await service.footprint(inst, bar, num_levels, limit))

    @app.get("/api/strategies")
    async def strategies() -> JSONResponse:
        return JSONResponse({"strategies": await backtests.strategies()})

    @app.get("/api/strategies/{strategy_id}/params")
    async def strategy_params(strategy_id: str) -> JSONResponse:
        try:
            return JSONResponse(await backtests.params(strategy_id))
        except StrategyParamError as e:
            raise HTTPException(status_code=404, detail=str(e)) from e

    @app.put("/api/strategies/{strategy_id}/params")
    async def update_strategy_params(
        request: Request, strategy_id: str, req: ParamUpdateRequest
    ) -> JSONResponse:
        _guard_write(request, service.settings.dashboard.token)
        try:
            return JSONResponse(await backtests.set_params(strategy_id, req))
        except StrategyParamError as e:
            raise HTTPException(status_code=400, detail=str(e)) from e

    @app.get("/api/strategies/{strategy_id}/param-changes")
    async def strategy_param_changes(
        strategy_id: str,
        limit: int = Query(50, ge=1, le=MAX_LIMIT),
        offset: int = Query(0, ge=0),
    ) -> JSONResponse:
        try:
            return JSONResponse(
                await backtests.param_changes(strategy_id, limit, offset)
            )
        except StrategyParamError as e:
            raise HTTPException(status_code=404, detail=str(e)) from e

    @app.get("/api/strategies/{strategy_id}/evaluations")
    async def strategy_evaluations(
        strategy_id: str,
        limit: int = Query(10, ge=1, le=10),
    ) -> JSONResponse:
        return JSONResponse(await service.evaluations(strategy_id, limit))

    @app.post("/api/strategies/{strategy_id}/param-changes/{change_id}/rollback")
    async def rollback_strategy_param(
        request: Request,
        strategy_id: str,
        change_id: int,
        req: RollbackRequest | None = None,
    ) -> JSONResponse:
        _guard_write(request, service.settings.dashboard.token)
        result = await service.rollback_param(
            strategy_id,
            change_id,
            reason=req.reason if req else "",
            changed_by=req.changed_by if req else "owner",
        )
        if not result["ok"]:
            raise HTTPException(status_code=400, detail=result.get("message"))
        return JSONResponse(result)

    @app.get("/api/strategies/{strategy_id}/bindings")
    async def strategy_bindings(strategy_id: str) -> JSONResponse:
        try:
            return JSONResponse(await backtests.bindings(strategy_id))
        except StrategyParamError as e:
            raise HTTPException(status_code=404, detail=str(e)) from e

    @app.put("/api/strategies/{strategy_id}/bindings/{inst_id}")
    async def update_strategy_binding(
        request: Request,
        strategy_id: str,
        inst_id: str,
        req: BindingUpdateRequest,
    ) -> JSONResponse:
        _guard_write(request, service.settings.dashboard.token)
        try:
            return JSONResponse(
                await backtests.set_binding(strategy_id, inst_id, req)
            )
        except StrategyParamError as e:
            raise HTTPException(status_code=400, detail=str(e)) from e

    @app.delete("/api/strategies/{strategy_id}/bindings/{inst_id}")
    async def delete_strategy_binding(
        request: Request, strategy_id: str, inst_id: str
    ) -> JSONResponse:
        """解绑：改周期前必须走这里（此前只提示「请先解绑」却没有入口）。"""
        _guard_write(request, service.settings.dashboard.token)
        try:
            return JSONResponse(
                await backtests.delete_binding(strategy_id, inst_id)
            )
        except StrategyParamError as e:
            raise HTTPException(status_code=400, detail=str(e)) from e

    @app.post("/api/backtest")
    async def backtest(
        req: BacktestRequest, sync: bool = Query(False)
    ) -> JSONResponse:
        if sync:
            # 兼容旧前端的一版路径；前端切换后可删
            try:
                return JSONResponse(await backtests.run(req))
            except BacktestRequestError as e:
                raise HTTPException(status_code=400, detail=str(e)) from e
        try:
            run_id = await tasks.submit(req)
        except BacktestRequestError as e:
            raise HTTPException(status_code=400, detail=str(e)) from e
        return JSONResponse({"run_id": run_id, "status": "pending"})

    @app.post("/api/walkforward")
    async def walkforward(
        req: WalkforwardRequest, sync: bool = Query(False)
    ) -> JSONResponse:
        if sync:
            try:
                return JSONResponse(await backtests.walkforward(req))
            except BacktestRequestError as e:
                raise HTTPException(status_code=400, detail=str(e)) from e
        try:
            run_id = await tasks.submit_walkforward(req)
        except BacktestRequestError as e:
            raise HTTPException(status_code=400, detail=str(e)) from e
        return JSONResponse({"run_id": run_id, "status": "pending"})

    @app.post("/api/backtest/batch")
    async def backtest_batch(
        req: BatchRequest, sync: bool = Query(False)
    ) -> JSONResponse:
        """批量回测：多品种 × 多周期 × 多参数（M4-7）。"""
        if sync:
            try:
                payload, _result = await backtests.build_batch_async(req)
                return JSONResponse(payload)
            except BacktestRequestError as e:
                raise HTTPException(status_code=400, detail=str(e)) from e
        try:
            run_id = await tasks.submit_batch(req)
        except BacktestRequestError as e:
            raise HTTPException(status_code=400, detail=str(e)) from e
        return JSONResponse({"run_id": run_id, "status": "pending"})

    @app.get("/api/backtest/runs")
    async def backtest_runs(
        limit: int = Query(50, ge=1, le=MAX_LIMIT),
        offset: int = Query(0, ge=0),
        strategy: str | None = Query(None),
        inst: str | None = Query(None),
        bar: str | None = Query(None),
        status: str | None = Query(None),
        kind: str | None = Query(None),
        since: int | None = Query(None),
        until: int | None = Query(None),
    ) -> JSONResponse:
        return JSONResponse(
            tasks.list_runs(
                limit,
                offset,
                strategy_id=strategy,
                inst_id=inst,
                bar=bar,
                status=status,
                kind=kind,
                since_ms=since,
                until_ms=until,
            )
        )

    @app.get("/api/backtest/compare")
    async def backtest_compare(
        ids: str = Query(..., description="逗号分隔的 run_id"),
    ) -> JSONResponse:
        run_ids = [item.strip() for item in ids.split(",") if item.strip()]
        try:
            return JSONResponse(tasks.compare(run_ids))
        except RunNotFound as e:
            raise HTTPException(status_code=404, detail=f"run not found: {e}") from e
        except ValueError as e:
            raise HTTPException(status_code=400, detail=str(e)) from e

    @app.get("/api/backtest/{run_id}")
    async def backtest_detail(run_id: str) -> JSONResponse:
        try:
            return JSONResponse(tasks.get(run_id))
        except RunNotFound as e:
            raise HTTPException(status_code=404, detail=f"run not found: {e}") from e

    @app.get("/api/backtest/{run_id}/equity")
    async def backtest_equity(
        run_id: str, limit: int = Query(2000, ge=20, le=10000)
    ) -> JSONResponse:
        try:
            tasks.get(run_id)
        except RunNotFound as e:
            raise HTTPException(status_code=404, detail=f"run not found: {e}") from e
        return JSONResponse({"points": tasks.equity(run_id, limit)})

    @app.get("/api/backtest/{run_id}/artifacts/{kind}")
    async def backtest_artifact(run_id: str, kind: str) -> FileResponse:
        """下载回测产物（M4-4：CSV/HTML 报告、权益曲线、成交明细等）。

        kind 走白名单，路径只取该 run 已登记的产物——不接受调用方拼路径。
        """
        if kind not in ARTIFACT_KINDS:
            raise HTTPException(
                status_code=404, detail=f"unknown artifact: {kind}"
            )
        try:
            path = await asyncio.to_thread(
                tasks.artifact_path, run_id, kind
            )
        except RunNotFound as e:
            raise HTTPException(
                status_code=404, detail=f"run not found: {e}"
            ) from e
        if path is None:
            raise HTTPException(
                status_code=404, detail=f"artifact not found: {kind}"
            )
        return FileResponse(
            path,
            filename=f"{run_id}-{kind}{path.suffix}",
        )

    @app.get("/api/backtest/{run_id}/trades")
    async def backtest_trades(
        run_id: str,
        limit: int = Query(100, ge=1, le=MAX_LIMIT),
        offset: int = Query(0, ge=0),
    ) -> JSONResponse:
        try:
            tasks.get(run_id)
        except RunNotFound as e:
            raise HTTPException(status_code=404, detail=f"run not found: {e}") from e
        return JSONResponse(tasks.trades(run_id, limit, offset))

    @app.get("/api/backtest/{run_id}/segments")
    async def backtest_segments(run_id: str) -> JSONResponse:
        try:
            tasks.get(run_id)
        except RunNotFound as e:
            raise HTTPException(status_code=404, detail=f"run not found: {e}") from e
        return JSONResponse({"segments": tasks.segments(run_id)})

    @app.get("/api/backtest/{run_id}/batch")
    async def backtest_batch_rows(run_id: str) -> JSONResponse:
        """批量回测逐格结果（M4-7），按指标排序后的成功行 + 失败行。"""
        try:
            tasks.get(run_id)
        except RunNotFound as e:
            raise HTTPException(status_code=404, detail=f"run not found: {e}") from e
        return JSONResponse({"rows": tasks.batches(run_id)})

    @app.post("/api/backtest/{run_id}/cancel")
    async def backtest_cancel(request: Request, run_id: str) -> JSONResponse:
        _guard_write(request, service.settings.dashboard.token)
        try:
            return JSONResponse({"run_id": run_id, "status": await tasks.cancel(run_id)})
        except RunNotFound as e:
            raise HTTPException(status_code=404, detail=f"run not found: {e}") from e

    @app.post("/api/backtest/{run_id}/rerun")
    async def backtest_rerun(request: Request, run_id: str) -> JSONResponse:
        _guard_write(request, service.settings.dashboard.token)
        try:
            new_id = await tasks.rerun(run_id)
        except RunNotFound as e:
            raise HTTPException(status_code=404, detail=f"run not found: {e}") from e
        except BacktestRequestError as e:
            raise HTTPException(status_code=400, detail=str(e)) from e
        return JSONResponse({"run_id": new_id, "status": "pending"})

    @app.post("/api/backtest/{run_id}/pine")
    async def backtest_pine(
        request: Request, run_id: str, req: PineImportRequest
    ) -> JSONResponse:
        """导入 Pine 回测结果并逐项算偏离度（M4-16，写操作）。"""
        _guard_write(request, service.settings.dashboard.token)
        try:
            return JSONResponse(await backtests.import_pine(run_id, req.csv))
        except BacktestRequestError as e:
            raise HTTPException(status_code=400, detail=str(e)) from e

    @app.post("/api/optimize")
    async def optimize(req: OptimizeRequest) -> JSONResponse:
        """登记式寻优：立即返回 job_id，后台跑搜索并落进度（M4-13 / A2-P2）。"""
        try:
            return JSONResponse(await backtests.start_optimize(req))
        except BacktestRequestError as e:
            raise HTTPException(status_code=400, detail=str(e)) from e

    @app.get("/api/optimize/{job_id}")
    async def optimize_job(job_id: str) -> JSONResponse:
        """寻优进度查询（M4-13 / A2-P3）：按 job_id 拉取进度，done 时带完整结果。"""
        job = backtests.get_optimize_job(job_id)
        if job is None:
            raise HTTPException(status_code=404, detail="optimize job not found")
        return JSONResponse(job)

    @app.post("/api/kill-switch")
    async def kill_switch(
        request: Request, req: KillSwitchRequest
    ) -> JSONResponse:
        _guard_write(request, service.settings.dashboard.token)
        reason = req.reason.strip()
        try:
            result = await service.set_kill_switch(req.action == "on", reason)
        except Exception as e:  # noqa: BLE001
            log.warning(f"kill switch write failed: {e}")
            raise HTTPException(
                status_code=503, detail="redis unavailable"
            ) from e
        # 写操作留痕：谁在什么时候因为什么停了策略
        log.warning(f"kill switch -> {req.action} (reason={reason!r})")

        # 先置标志再撤单：撤单失败也要保持「停止」状态，绝不因撤单失败而恢复交易
        if req.action == "on" and req.cancel_orders:
            result["cancel"] = await _cancel_open_orders()
        return JSONResponse(result)

    @app.post("/api/risk/circuits/{inst_id}/resume")
    async def resume_circuit(request: Request, inst_id: str) -> JSONResponse:
        _guard_write(request, service.settings.dashboard.token)
        try:
            result = await service.resume_circuit(inst_id)
        except Exception as e:  # noqa: BLE001
            log.warning(f"circuit resume failed inst={inst_id}: {e}")
            raise HTTPException(
                status_code=503, detail="redis unavailable"
            ) from e
        if result.get("resumed"):
            log.warning(f"circuit breaker resumed by operator inst={inst_id}")
        return JSONResponse(result)

    @app.post("/api/positions/reduce")
    async def reduce_position(
        request: Request, req: ReduceRequest
    ) -> JSONResponse:
        _guard_write(request, service.settings.dashboard.token)
        try:
            qty = Decimal(req.qty) if req.qty else None
        except (InvalidOperation, ValueError) as e:
            raise HTTPException(status_code=400, detail=f"qty 非法：{e}") from e
        try:
            result = await _trader().reduce(
                req.inst_id.strip(),
                ratio=Decimal(str(req.ratio)) if req.ratio is not None else None,
                qty=qty,
                reason=req.reason,
            )
        except ManualTradeError as e:
            raise HTTPException(status_code=e.status, detail=str(e)) from e
        except QuantError as e:
            # 交易所拒单/网络异常：502 让前端区分「请求本身有问题」
            raise HTTPException(
                status_code=502, detail=f"交易所下单失败：{e}"
            ) from e
        return JSONResponse(result)

    @app.post("/api/positions/flatten")
    async def flatten_positions(
        request: Request, req: FlattenRequest
    ) -> JSONResponse:
        _guard_write(request, service.settings.dashboard.token)
        if req.confirm.strip().upper() != "FLATTEN":
            raise HTTPException(
                status_code=400, detail="确认词不匹配：请输入 FLATTEN"
            )
        try:
            result = await _trader().flatten(reason=req.reason)
        except ManualTradeError as e:
            raise HTTPException(status_code=e.status, detail=str(e)) from e
        except QuantError as e:
            raise HTTPException(
                status_code=502, detail=f"交易所下单失败：{e}"
            ) from e
        return JSONResponse(result)

    @app.post("/api/manual/orders")
    async def manual_place_order(
        request: Request, req: ManualOrderRequest
    ) -> JSONResponse:
        """手工下单：与自动单共用风控、审计与状态机（M8-17）。"""
        _guard_write(request, service.settings.dashboard.token)
        try:
            qty = Decimal(req.qty)
            price = Decimal(req.price) if req.price not in (None, "") else None
        except (InvalidOperation, TypeError, ValueError) as e:
            raise HTTPException(
                status_code=400, detail="qty/price 必须是数字字符串"
            ) from e
        try:
            result = await _trader().place_order(
                req.inst_id.strip().upper(),
                side=req.side,
                order_type=req.order_type,
                qty=qty,
                price=price,
                reason=req.reason,
            )
        except ManualTradeError as e:
            raise HTTPException(status_code=e.status, detail=str(e)) from e
        except QuantError as e:
            raise HTTPException(
                status_code=502, detail=f"交易所下单失败：{e}"
            ) from e
        return JSONResponse(result)

    @app.post("/api/manual/orders/{order_id}/cancel")
    async def manual_cancel_order(
        request: Request, order_id: str, req: CancelOrderRequest
    ) -> JSONResponse:
        _guard_write(request, service.settings.dashboard.token)
        try:
            result = await _trader().cancel_order(
                order_id, reason=req.reason
            )
        except ManualTradeError as e:
            raise HTTPException(status_code=e.status, detail=str(e)) from e
        except QuantError as e:
            raise HTTPException(
                status_code=502, detail=f"交易所撤单失败：{e}"
            ) from e
        return JSONResponse(result)

    @app.post("/api/manual/orders/{order_id}/amend")
    async def manual_amend_order(
        request: Request, order_id: str, req: AmendOrderRequest
    ) -> JSONResponse:
        _guard_write(request, service.settings.dashboard.token)
        try:
            qty = (
                Decimal(req.qty) if req.qty not in (None, "") else None
            )
            price = (
                Decimal(req.price) if req.price not in (None, "") else None
            )
        except (InvalidOperation, TypeError, ValueError) as e:
            raise HTTPException(
                status_code=400, detail="qty/price 必须是数字字符串"
            ) from e
        try:
            result = await _trader().amend_order(
                order_id, qty=qty, price=price, reason=req.reason
            )
        except ManualTradeError as e:
            raise HTTPException(status_code=e.status, detail=str(e)) from e
        except QuantError as e:
            raise HTTPException(
                status_code=502, detail=f"交易所改单失败：{e}"
            ) from e
        return JSONResponse(result)

    index = web_dir / "index.html" if web_dir is not None else None
    if index is not None and index.is_file():
        app.mount("/", StaticFiles(directory=str(web_dir), html=True), name="web")
    else:
        log.warning(
            f"web assets not found at {web_dir}, serving API only "
            f"(run `npm run build` in web/)"
        )

        @app.get("/")
        async def root() -> dict:
            return {
                "service": "quant-trading dashboard",
                "hint": "前端未构建：cd web && npm install && npm run build",
                "api": [
                    "/api/overview",
                    "/api/positions",
                    "/api/orders",
                    "/api/fills",
                    "/api/alerts",
                    "/api/equity",
                    "/api/candles",
                    "/api/footprint",
                    "/api/strategies",
                    "/api/strategies/{id}/params",
                    "/api/strategies/{id}/param-changes",
                    "/api/strategies/{id}/bindings",
                    "/api/backtest",
                    "/api/backtest/batch",
                    "/api/backtest/runs",
                    "/api/optimize",
                    "/api/walkforward",
                    "/api/processes",
                ],
            }

    return app


__all__ = ["create_app"]
