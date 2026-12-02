"""FastAPI 入口：球幕调光发单服务。

启动：
    uvicorn app.main:app --host 0.0.0.0 --port 8000
或：
    docker compose up --build

交互文档：http://127.0.0.1:8000/docs
"""

from __future__ import annotations

import logging
from contextlib import asynccontextmanager
from typing import Any

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

from . import config, storage
from .errors import DomainError
from .schemas import (
    CompleteIn,
    CorrectionIn,
    DispatchIn,
    LinkageCheckIn,
    MeasurementIn,
    MeasurementsBulkIn,
    ProjectorIn,
    ProjectorsBulkIn,
    ResetIn,
    SeamIn,
    SeamsBulkIn,
)
from .worker import CorrectionWorker

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
)
log = logging.getLogger("dome.api")


@asynccontextmanager
async def lifespan(app: FastAPI):
    storage.init_db()
    seeded = False
    if config.SEED_DEMO:
        seeded = storage.seed_demo_if_empty()
    linkage_seeded = False
    if config.SEED_LINKAGE_DEMO:
        linkage_seeded = storage.seed_linkage_scenario_if_empty()
    worker = CorrectionWorker()
    worker.start()
    app.state.worker = worker
    app.state.seeded_demo = seeded
    app.state.seeded_linkage = linkage_seeded
    log.info(
        "%s v%s ready | db=%s reset=%s seed=%s linkage_seed=%s recompute_delay=%.2fs "
        "consoles=%s",
        config.APP_NAME, config.APP_VERSION, config.DB_PATH,
        config.ENABLE_RESET, config.SEED_DEMO, linkage_seeded, config.RECOMPUTE_DELAY_SECONDS,
        [(c["console_id"], c["capacity"]) for c in config.CONSOLES],
    )
    yield
    worker.stop()


TAGS_METADATA = [
    {"name": "meta", "description": "服务信息与健康检查"},
    {"name": "query", "description": "全场快照与查询"},
    {"name": "admin", "description": "全场重置（受 DOME_ENABLE_RESET 门控）"},
    {"name": "projectors", "description": "机位（投影机）档位范围录入"},
    {"name": "seams", "description": "生效接缝与接缝更正"},
    {"name": "orders", "description": "工单领单、完工与查询"},
    {"name": "corrections", "description": "接缝更正单与后台作业"},
    {
        "name": "measurements",
        "description": "全场实测档位（临时调暗后的现场读数）录入与查询",
    },
    {
        "name": "linkage",
        "description": (
            "**联动核查**：换用备用控台前，确认能否把临时调暗的机位按工单档位、"
            "每台只切一次地分批恢复。\n\n"
            "流程：① 录入实测档位 `POST /api/measurements/bulk`；"
            "② 各机工单完工后 `POST /api/linkage-checks` 发起核查，得到核查号 `LC-xxxx` "
            "与完整计划（不限容量下的强制同批组 → 最少单次同步台数 → 主控/备用控台容量裁定）；"
            "③ `GET /api/linkage-checks/{LC-xxxx}` 按号查验。\n\n"
            "核查基于发起时的同一份已提交配置快照；之后新增机位/接缝、接缝更正生效或全场重置，"
            "旧号返回 `409 LINKAGE_CHECK_STALE`；被退回的更正不影响旧号；公差改回原值也仍使旧号失效。\n\n"
            "两种控台容量由环境变量 `DOME_MAIN_CONSOLE_CAPACITY`（默认 12）与 "
            "`DOME_BACKUP_CONSOLE_CAPACITY`（默认 6）配置，也可用请求体 "
            "`capacity_overrides` 在本页临时对比任意容量；`GET /api/consoles` 查看档案。"
        ),
    },
]


app = FastAPI(
    title=config.APP_NAME,
    version=config.APP_VERSION,
    description=(
        "球幕放映前各机位技师就地领单调光的发单服务。\n\n"
        "- 录入至多 32 台投影机的整数可调档位范围；\n"
        "- 按顺序录入接缝（两台机号 + 第二台减第一台的允许档位差闭区间）；\n"
        "- 领单时上报机号与当前档位，系统只保留发单时仍使全场有共同解的档位，"
        "取离当前最近者；无解则提示且不发单；\n"
        "- 已发档位固定，重领返回原单；报完工不分先后、可重复；\n"
        "- 接缝更正先过「已发档位相容闸门」，不相容即退回（原接缝/工单照用），"
        "相容则入队后台重算应用；领单与完工不等待更正算完；\n"
        "- **联动核查（新）**：各机完工后录入全场实测档位，核查备用控台能否把"
        "临时调暗机位按工单档位分批回档：SCC 求任何合法次序都必须同批的机位组、"
        "给出最少同步台数并对比两种控台容量；核查号按号查验，配置变更即失效。"
    ),
    lifespan=lifespan,
    openapi_tags=TAGS_METADATA,
)


@app.exception_handler(DomainError)
async def domain_error_handler(request: Request, exc: DomainError) -> JSONResponse:
    return JSONResponse(
        status_code=exc.status_code,
        content={"ok": False, "error": {"code": exc.code, "message": exc.message, "details": exc.details}},
    )


# ---------------------------------------------------------------- 元信息

@app.get("/", tags=["meta"], summary="服务信息")
def root() -> dict[str, Any]:
    return {
        "ok": True,
        "service": config.APP_NAME,
        "version": config.APP_VERSION,
        "docs": "/docs",
        "health": "/api/health",
        "max_projectors": config.MAX_PROJECTORS,
        "linkage_restore_limit": config.LINKAGE_RESTORE_LIMIT,
        "consoles": [{"console_id": c["console_id"], "name": c["name"], "capacity": c["capacity"]}
                     for c in config.CONSOLES],
        "linkage_checks": "/api/linkage-checks",
        "demo_seeded": getattr(app.state, "seeded_demo", False),
        "linkage_demo_seeded": getattr(app.state, "seeded_linkage", False),
    }


@app.get("/api/health", tags=["meta"], summary="健康检查")
def health() -> dict[str, Any]:
    db_ok = storage.ping()
    return {"ok": db_ok, "status": "ok" if db_ok else "degraded", "db": config.DB_PATH}


@app.get("/api/state", tags=["query"], summary="全场快照：投影机/接缝/工单/更正/作业")
def state() -> dict[str, Any]:
    return {"ok": True, **storage.state_snapshot()}


# ---------------------------------------------------------------- 管理

@app.post("/api/admin/reset", tags=["admin"], summary="清空全场数据（仅 DOME_ENABLE_RESET=true 时可用）")
def admin_reset(body: ResetIn) -> dict[str, Any]:
    if not config.ENABLE_RESET:
        raise DomainError(
            403, "RESET_DISABLED",
            "重置接口未启用：请设置环境变量 DOME_ENABLE_RESET=true 后重启服务",
        )
    if not body.confirm:
        raise DomainError(400, "CONFIRM_REQUIRED", "请在请求体中传 {\"confirm\": true} 以确认清空")
    storage.reset_all()
    return {"ok": True, "message": "全场数据已清空（投影机、接缝、工单、更正、作业、实测档位）；历史联动核查号保留但已随版本推进失效"}


# ---------------------------------------------------------------- 投影机

@app.post("/api/projectors/bulk", tags=["projectors"], status_code=201,
           summary="批量录入投影机档位范围（至多 32 台）")
def create_projectors_bulk(body: ProjectorsBulkIn) -> dict[str, Any]:
    items = [p.model_dump() for p in body.projectors]
    created = storage.add_projectors(items)
    return {"ok": True, "created": len(created), "projectors": created}


@app.post("/api/projectors", tags=["projectors"], status_code=201, summary="录入单台投影机档位范围")
def create_projector(body: ProjectorIn) -> dict[str, Any]:
    created = storage.add_projectors([body.model_dump()])
    return {"ok": True, "projector": created[0]}


@app.get("/api/projectors", tags=["projectors"], summary="列出全部投影机")
def list_projectors() -> dict[str, Any]:
    return {"ok": True, "count": len(storage.list_projectors()), "projectors": storage.list_projectors()}


# ---------------------------------------------------------------- 接缝

@app.post("/api/seams/bulk", tags=["seams"], status_code=201, summary="按顺序批量录入接缝")
def create_seams_bulk(body: SeamsBulkIn) -> dict[str, Any]:
    items = [s.model_dump() for s in body.seams]
    created = storage.add_seams(items)
    return {"ok": True, "created": len(created), "seams": created}


@app.post("/api/seams", tags=["seams"], status_code=201, summary="录入一条接缝")
def create_seam(body: SeamIn) -> dict[str, Any]:
    created = storage.add_seams([body.model_dump()])
    return {"ok": True, "seam": created[0]}


@app.get("/api/seams", tags=["seams"], summary="列出当前生效接缝（按录入顺序）")
def list_seams() -> dict[str, Any]:
    seams = storage.list_seams(active_only=True)
    return {"ok": True, "count": len(seams), "seams": seams}


@app.get("/api/seams/{seam_id}", tags=["seams"], summary="查询单条接缝")
def get_seam(seam_id: int) -> dict[str, Any]:
    return {"ok": True, "seam": storage.get_seam(seam_id)}


# ---------------------------------------------------------------- 工单 / 领单 / 完工

@app.post("/api/orders/dispatch", tags=["orders"], summary="领单：报机号与当前档位，返回最近可行固定档")
def dispatch(body: DispatchIn) -> JSONResponse:
    order = storage.dispatch_order(body.machine_no, body.current_level)
    status_code = 200 if order["already_issued"] else 201
    return JSONResponse(
        status_code=status_code,
        content={
            "ok": True,
            "message": "重领，返回原单（已发档位固定）" if order["already_issued"]
            else f"发单成功：机号{order['machine_no']} 固定档位 {order['dispatch_gear']}",
            "order": order,
        },
    )


@app.post("/api/orders/complete", tags=["orders"], summary="报完工（按机号，不分先后、幂等）")
def complete_by_machine(body: CompleteIn) -> dict[str, Any]:
    if body.machine_no is None:
        raise DomainError(422, "BAD_REQUEST", "按机号报完工需要提供 machine_no（或改用 /api/orders/{id}/complete）")
    order = storage.complete_order(machine_no=body.machine_no)
    return {"ok": True, "message": f"机号{order['machine_no']} 工单 {order['order_no']} 已完工", "order": order}


@app.post("/api/orders/{order_id}/complete", tags=["orders"], summary="按工单 ID 报完工（不分先后、幂等）")
def complete_by_id(order_id: int, body: CompleteIn | None = None) -> dict[str, Any]:
    order = storage.complete_order(order_id=order_id)
    return {"ok": True, "message": f"工单 {order['order_no']} 已完工", "order": order}


@app.get("/api/orders", tags=["orders"], summary="列出全部工单")
def list_orders() -> dict[str, Any]:
    orders = storage.list_orders()
    return {"ok": True, "count": len(orders), "orders": orders}


@app.get("/api/orders/{order_id}", tags=["orders"], summary="查询工单")
def get_order(order_id: int) -> dict[str, Any]:
    return {"ok": True, "order": storage.get_order(order_id)}


@app.get("/api/orders/by-machine/{machine_no}", tags=["orders"], summary="按机号查询工单（无单返回 404）")
def get_order_by_machine(machine_no: int) -> dict[str, Any]:
    return {"ok": True, "order": storage.get_order_by_machine(machine_no)}


# ---------------------------------------------------------------- 接缝更正

@app.post("/api/seams/{seam_id}/corrections", tags=["corrections"],
          summary="提交接缝更正：不相容即 409 退回；相容则 202 入队异步应用")
def submit_correction(seam_id: int, body: CorrectionIn) -> JSONResponse:
    result = storage.submit_correction(
        target_seam_id=seam_id,
        new_dmin=body.dmin,
        new_dmax=body.dmax,
        new_a=body.a,
        new_b=body.b,
        reason=body.reason,
    )
    corr = result["correction"]
    return JSONResponse(
        status_code=202,
        content={
            "ok": True,
            "message": f"更正 {corr['correction_no']} 通过相容闸门，已入队后台重算应用",
            "correction": corr,
            "job": result["job"],
            "follow": f"GET /api/corrections/{corr['id']} 查看 applying/applied 状态",
        },
    )


@app.get("/api/corrections", tags=["corrections"], summary="列出全部更正单")
def list_corrections() -> dict[str, Any]:
    corrections = storage.list_corrections()
    return {"ok": True, "count": len(corrections), "corrections": corrections}


@app.get("/api/corrections/{correction_id}", tags=["corrections"], summary="查询更正单状态（rejected/applied/...）")
def get_correction(correction_id: int) -> dict[str, Any]:
    return {"ok": True, "correction": storage.get_correction(correction_id)}


@app.get("/api/jobs", tags=["corrections"], summary="列出后台作业")
def list_jobs() -> dict[str, Any]:
    return {"ok": True, "jobs": storage.list_jobs()}


# ---------------------------------------------------------------- 控台档案

@app.get("/api/consoles", tags=["linkage"], summary="两种控台档案：单次能同步换档的台数与联动核查上限")
def list_consoles() -> dict[str, Any]:
    return {
        "ok": True,
        "restore_limit": config.LINKAGE_RESTORE_LIMIT,
        "consoles": [dict(c) for c in config.CONSOLES],
        "note": (
            "容量可用环境变量 DOME_MAIN_CONSOLE_CAPACITY / DOME_BACKUP_CONSOLE_CAPACITY 配置；"
            "POST /api/linkage-checks 的 capacity_overrides 可在单次核查中临时对比其他容量。"
        ),
    }


# ---------------------------------------------------------------- 全场实测档位

@app.post("/api/measurements/bulk", tags=["measurements"], status_code=201,
          summary="批量录入/更新全场实测档位（按机号 upsert）")
def create_measurements_bulk(body: MeasurementsBulkIn) -> dict[str, Any]:
    items = [m.model_dump() for m in body.readings]
    measurements = storage.upsert_measurements(items)
    return {"ok": True, "upserted": len(items), "measurements": measurements}


@app.post("/api/measurements", tags=["measurements"], status_code=201,
          summary="录入/更新单台机位的实测档位")
def create_measurement(body: MeasurementIn) -> dict[str, Any]:
    storage.upsert_measurements([body.model_dump()])
    measurement = next(
        m for m in storage.list_measurements() if m["machine_no"] == body.machine_no
    )
    return {"ok": True, "measurement": measurement}


@app.get("/api/measurements", tags=["measurements"], summary="列出全部全场实测档位")
def list_measurements() -> dict[str, Any]:
    measurements = storage.list_measurements()
    return {"ok": True, "count": len(measurements), "measurements": measurements}


# ---------------------------------------------------------------- 联动核查

@app.post("/api/linkage-checks", tags=["linkage"], status_code=201,
          summary="发起联动核查：强制同批组、最少同步台数、两控台容量裁定（签发核查号）")
@app.post("/api/linkage/verify", tags=["linkage"], status_code=201,
          summary="发起联动核查（别名路径，请求/响应与 POST /api/linkage-checks 完全相同）")
def create_linkage_check(body: LinkageCheckIn) -> dict[str, Any]:
    if body.readings:
        readings = [m.model_dump() for m in body.readings]
    elif body.measurements:
        readings = [{"machine_no": int(no), "level": int(level)}
                    for no, level in body.measurements.items()]
    else:
        readings = None
    check = storage.create_linkage_check(
        readings=readings,
        console_ids=body.console_ids,
        capacity_overrides=body.capacity_overrides,
        note=body.note,
    )
    result = check["result"]
    decision = result.get("decision", {})
    return {
        "ok": True,
        "message": (
            f"联动核查 {check['check_no']} 已签发："
            f"需回档 {result['restore_count']} 台，最少需同步 {result['minimum_sync_count']} 台；"
            f"备用控台结论：{decision.get('summary', result['status'])}"
        ),
        "check_no": check["check_no"],
        "check": check,
        "follow": f"GET /api/linkage-checks/{check['check_no']} 按号查验",
    }


@app.get("/api/linkage-checks", tags=["linkage"], summary="列出最近的联动核查号及其有效性")
def list_linkage_checks() -> dict[str, Any]:
    return {"ok": True, **storage.list_linkage_checks()}


@app.get("/api/linkage-checks/{check_ref}", tags=["linkage"],
         summary="按号查验联动核查结果（LC-0001 / 数字 id；配置变更后旧号 409 失效）")
def get_linkage_check(check_ref: str) -> dict[str, Any]:
    check = storage.get_linkage_check(check_ref)
    return {"ok": True, "check": check}
