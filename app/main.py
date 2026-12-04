"""项链复串工单 FastAPI 入口。

启动后访问 /docs 可交互演示全部接口。
"""

from __future__ import annotations

from contextlib import asynccontextmanager

from fastapi import FastAPI, Request, Response
from fastapi.responses import JSONResponse

from . import db, services
from .schemas import BatchIn, CorrectIn, RegisterIn, WorkOrderIn


@asynccontextmanager
async def lifespan(app: FastAPI):
    db.init_db()
    yield


app = FastAPI(
    title="项链复串工单 API",
    version="1.1.0",
    lifespan=lifespan,
    description=(
        "项链断线后，将仍串在残线上的珠段重新接回原串。\n\n"
        "- 录入从扣头起的原串珠色（最多 80 颗）与最多 8 个珠段；\n"
        "- 珠段从记号端起录珠色，可调头，须整段吻合、互不重叠；\n"
        "- 仅推荐在所有可行摆法中位置与朝向都一致的珠段；\n"
        "- 未接珠段可更正珠色或移除；更正无解时自动退回并保留原工单与建议；\n"
        "- 已接珠段按原位置和朝向固定保留；\n"
        "- 录入珠料批号/珠色/实存颗数后，可为已能全部摆下的工单预留补珠；\n"
        "- 同单同色只占一批，多单可共用一批，合计不超过实存；缺料整单不留料；\n"
        "- 重复预留返回当前结果，可撤销释放；更正/移除会同步调整预留，缺料则回退。"
    ),
)


@app.exception_handler(services.ServiceError)
async def _service_error_handler(
    request: Request, exc: services.ServiceError
) -> JSONResponse:
    content = {"detail": exc.message}
    if exc.payload:
        content.update(exc.payload)
    return JSONResponse(status_code=exc.status_code, content=content)


@app.get("/", tags=["meta"])
def root() -> dict:
    return {"service": "necklace-rethread-workorders", "docs": "/docs"}


@app.post("/api/work-orders", tags=["work-orders"], status_code=201)
def create_work_order(payload: WorkOrderIn) -> dict:
    """创建工单并返回首次分析（推荐、全部可行摆法与摆不下原因）。"""
    with db.get_conn() as conn:
        work_order = services.create_work_order(
            conn,
            payload.base_colors,
            [s.model_dump() for s in payload.segments],
        )
        analysis = services.compute_analysis(conn, work_order["id"])
        return {"work_order": work_order, "analysis": analysis}


@app.get("/api/work-orders", tags=["work-orders"])
def list_work_orders() -> dict:
    with db.get_conn() as conn:
        rows = conn.execute(
            "SELECT * FROM work_orders ORDER BY id DESC"
        ).fetchall()
        return {"work_orders": [db.row_to_work_order(r) for r in rows]}


@app.get("/api/work-orders/{work_order_id}", tags=["work-orders"])
def get_work_order(work_order_id: int) -> dict:
    with db.get_conn() as conn:
        work_order = services.get_work_order(conn, work_order_id)
        segments = services.list_segments(conn, work_order_id)
        analysis = services.latest_analysis(conn, work_order_id)
        return {
            "work_order": work_order,
            "segments": segments,
            "latest_analysis": analysis,
        }


@app.get("/api/work-orders/{work_order_id}/analysis", tags=["analysis"])
def analyze_work_order(work_order_id: int) -> dict:
    """重新计算并持久化一次分析（推荐、可行摆法、摆不下原因）。"""
    with db.get_conn() as conn:
        services.get_work_order(conn, work_order_id)
        return services.compute_analysis(conn, work_order_id)


@app.post(
    "/api/work-orders/{work_order_id}/register",
    tags=["work-orders"],
)
def register(work_order_id: int, payload: RegisterIn) -> dict:
    """按当前推荐登记接回。默认登记全部推荐珠段，也可指定子集。"""
    with db.get_conn() as conn:
        return services.register_connections(
            conn, work_order_id, payload.labels
        )


@app.post(
    "/api/work-orders/{work_order_id}/segments/{label}/correct",
    tags=["segments"],
)
def correct_segment(
    work_order_id: int, label: str, payload: CorrectIn
) -> dict:
    """更正未接珠段的珠色；若更正后无解则自动退回，保留原工单和建议。

    工单已有有效预留时同步调整预留；调整后缺料则本次更正整体退回。
    """
    with services.material_transaction():
        with db.get_conn() as conn:
            return services.correct_or_remove(
                conn, work_order_id, label, payload.colors, payload.remove
            )


@app.delete(
    "/api/work-orders/{work_order_id}/segments/{label}",
    tags=["segments"],
)
def remove_segment(work_order_id: int, label: str) -> dict:
    """移除未接珠段（已接珠段不可移除）；已有预留时同步调整，缺料则退回。"""
    with services.material_transaction():
        with db.get_conn() as conn:
            return services.correct_or_remove(
                conn, work_order_id, label, None, True
            )


@app.get(
    "/api/work-orders/{work_order_id}/corrections",
    tags=["segments"],
)
def list_corrections(work_order_id: int) -> dict:
    """查看更正/移除/回退审计记录。"""
    with db.get_conn() as conn:
        services.get_work_order(conn, work_order_id)
        rows = conn.execute(
            "SELECT * FROM corrections WHERE work_order_id = ? ORDER BY id",
            (work_order_id,),
        ).fetchall()
        return {
            "corrections": [
                {
                    "id": r["id"],
                    "segment_label": r["segment_label"],
                    "action": r["action"],
                    "old_colors": db.load_colors(r["old_colors"])
                    if r["old_colors"]
                    else None,
                    "new_colors": db.load_colors(r["new_colors"])
                    if r["new_colors"]
                    else None,
                    "note": r["note"],
                    "created_at": r["created_at"],
                }
                for r in rows
            ]
        }


# --------------------------------------------------------------------------- #
# 珠料批次与预留
# --------------------------------------------------------------------------- #
@app.post("/api/batches", tags=["materials"], status_code=201)
def create_batch(payload: BatchIn) -> dict:
    """录入珠料批次：批号（全局唯一）、珠色（单一颜色）、实存颗数。"""
    with services.material_transaction():
        with db.get_conn() as conn:
            return services.create_batch(
                conn, payload.batch_no, payload.color, payload.stock
            )


@app.get("/api/batches", tags=["materials"])
def list_batches() -> dict:
    """珠料批次列表，含已被有效预留占用的颗数与剩余可用颗数。"""
    with db.get_conn() as conn:
        return {"batches": services.list_batches(conn)}


@app.post(
    "/api/work-orders/{work_order_id}/reservation",
    tags=["materials"],
    status_code=201,
)
def reserve_materials(work_order_id: int, response: Response) -> dict:
    """为工单预留补珠：按原串各色颗数减去已接/待接珠段，算出缺几颗。

    同单同色只用一批，几单可分用不同批次，合计不超过实存。首次缺料整单不留料；
    重复调用返回当前预留（200）；撤销请用 DELETE。
    """
    with services.material_transaction():
        with db.get_conn() as conn:
            result = services.reserve_materials(conn, work_order_id)
            if result["reused"]:
                response.status_code = 200
            return result


@app.get(
    "/api/work-orders/{work_order_id}/reservation",
    tags=["materials"],
)
def get_reservation(work_order_id: int) -> dict:
    """查看工单当前缺珠明细、有效预留与预留事件记录。"""
    with db.get_conn() as conn:
        return services.get_reservation_info(conn, work_order_id)


@app.delete(
    "/api/work-orders/{work_order_id}/reservation",
    tags=["materials"],
)
def release_reservation(work_order_id: int) -> dict:
    """撤销工单的有效预留，释放占用的珠料。"""
    with services.material_transaction():
        with db.get_conn() as conn:
            return services.release_reservation(conn, work_order_id)
