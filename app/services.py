"""工单业务逻辑：分析、登记接回、更正/移除与无解回退。"""

from __future__ import annotations

import json
from typing import Any, Optional

from . import db
from .solver import AnalysisResult, Placement, SegmentAnalysis, analyze


class ServiceError(Exception):
    """带 HTTP 状态码的业务错误。"""

    def __init__(self, status_code: int, message: str):
        self.status_code = status_code
        self.message = message
        super().__init__(message)


# --------------------------------------------------------------------------- #
# 读取
# --------------------------------------------------------------------------- #
def get_work_order(conn, work_order_id: int) -> dict[str, Any]:
    row = conn.execute(
        "SELECT * FROM work_orders WHERE id = ?", (work_order_id,)
    ).fetchone()
    if row is None:
        raise ServiceError(404, f"工单 {work_order_id} 不存在")
    return db.row_to_work_order(row)


def list_segments(conn, work_order_id: int) -> list[dict[str, Any]]:
    rows = conn.execute(
        "SELECT * FROM segments WHERE work_order_id = ? ORDER BY id",
        (work_order_id,),
    ).fetchall()
    return [db.row_to_segment(r) for r in rows]


def get_segment(conn, work_order_id: int, label: str) -> dict[str, Any]:
    row = conn.execute(
        "SELECT * FROM segments WHERE work_order_id = ? AND label = ?",
        (work_order_id, label),
    ).fetchone()
    if row is None:
        raise ServiceError(404, f"珠段 {label} 不存在于该工单")
    return db.row_to_segment(row)


# --------------------------------------------------------------------------- #
# 分析
# --------------------------------------------------------------------------- #
def _blocked_mask(connected: list[dict[str, Any]]) -> int:
    mask = 0
    for seg in connected:
        for i in range(seg["connected_start"], seg["connected_end"] + 1):
            mask |= 1 << i
    return mask


def _placement_to_dict(p: Placement) -> dict[str, Any]:
    return {
        "segment": p.segment_label,
        "start": p.start,
        "end": p.end,
        "positions": p.positions,
        "orientation": p.orientation,
    }


def _segment_analysis_to_dict(a: SegmentAnalysis) -> dict[str, Any]:
    return {
        "label": a.label,
        "bead_count": a.bead_count,
        "candidate_count": a.candidate_count,
        "status": a.status,
        "reason": a.reason,
        "recommended": (
            _placement_to_dict(a.recommended) if a.recommended else None
        ),
        "candidates": [_placement_to_dict(c) for c in a.candidates],
    }


def result_to_dict(result: AnalysisResult) -> dict[str, Any]:
    return {
        "base_length": result.base_length,
        "blocked_positions": [
            i for i in range(result.base_length) if result.blocked_mask & (1 << i)
        ],
        "solvable": result.solvable,
        "arrangement_count": len(result.arrangements),
        "arrangements_truncated": result.arrangements_truncated,
        "node_budget_exhausted": result.node_budget_exhausted,
        "summary": result.summary,
        "reason_codes": result.reason_codes,
        "segments": [_segment_analysis_to_dict(a) for a in result.segments],
        "arrangements": [
            [_placement_to_dict(p) for p in arr] for arr in result.arrangements
        ],
    }


def compute_analysis(conn, work_order_id: int) -> dict[str, Any]:
    work_order = get_work_order(conn, work_order_id)
    segments = list_segments(conn, work_order_id)
    connected = [s for s in segments if s["state"] == "connected"]
    pending = [s for s in segments if s["state"] == "pending"]

    blocked = _blocked_mask(connected)
    result = analyze(
        work_order["base_colors"],
        [(s["label"], s["colors"]) for s in pending],
        blocked_mask=blocked,
    )
    payload = result_to_dict(result)

    # 已接珠段也回显在分析结果中，说明其固定位置与朝向
    payload["connected"] = [
        {
            "label": s["label"],
            "colors": s["colors"],
            "start": s["connected_start"],
            "end": s["connected_end"],
            "orientation": s["connected_orientation"],
        }
        for s in connected
    ]
    payload["work_order_id"] = work_order_id
    payload["work_order_status"] = work_order["status"]

    conn.execute(
        "INSERT INTO analyses (work_order_id, payload) VALUES (?, ?)",
        (work_order_id, json.dumps(payload, ensure_ascii=False)),
    )
    return payload


def latest_analysis(conn, work_order_id: int) -> Optional[dict[str, Any]]:
    row = conn.execute(
        "SELECT payload FROM analyses WHERE work_order_id = ? "
        "ORDER BY id DESC LIMIT 1",
        (work_order_id,),
    ).fetchone()
    return json.loads(row["payload"]) if row else None


# --------------------------------------------------------------------------- #
# 工单创建
# --------------------------------------------------------------------------- #
def create_work_order(
    conn, base_colors: list[str], segments: list[dict[str, Any]]
) -> dict[str, Any]:
    cur = conn.execute(
        "INSERT INTO work_orders (base_colors) VALUES (?)",
        (db.dump_colors(base_colors),),
    )
    work_order_id = cur.lastrowid
    for seg in segments:
        conn.execute(
            "INSERT INTO segments (work_order_id, label, colors) VALUES (?, ?, ?)",
            (work_order_id, seg["label"], db.dump_colors(seg["colors"])),
        )
    conn.execute(
        "UPDATE work_orders SET updated_at = datetime('now') WHERE id = ?",
        (work_order_id,),
    )
    return get_work_order(conn, work_order_id)


# --------------------------------------------------------------------------- #
# 登记接回
# --------------------------------------------------------------------------- #
def register_connections(
    conn, work_order_id: int, labels: Optional[list[str]]
) -> dict[str, Any]:
    get_work_order(conn, work_order_id)
    analysis = compute_analysis(conn, work_order_id)

    recommended = {
        s["label"]: s["recommended"]
        for s in analysis["segments"]
        if s["status"] == "recommended"
    }
    if not recommended:
        raise ServiceError(
            409,
            "当前没有在所有可行摆法中位置和朝向都一致的珠段，无法登记接回",
        )

    wanted = set(labels) if labels else set(recommended.keys())
    unknown = wanted - set(recommended.keys())
    if unknown:
        raise ServiceError(
            409,
            f"以下珠段不在当前推荐中，不能登记：{sorted(unknown)}",
        )

    for seg in list_segments(conn, work_order_id):
        if seg["label"] not in wanted:
            continue
        placement = recommended[seg["label"]]
        conn.execute(
            "UPDATE segments SET state = 'connected', "
            "connected_start = ?, connected_end = ?, connected_orientation = ?, "
            "updated_at = datetime('now') WHERE id = ?",
            (
                placement["start"],
                placement["end"],
                placement["orientation"],
                seg["id"],
            ),
        )

    _refresh_status(conn, work_order_id)
    return compute_analysis(conn, work_order_id)


def _refresh_status(conn, work_order_id: int) -> None:
    pending = conn.execute(
        "SELECT COUNT(*) AS c FROM segments "
        "WHERE work_order_id = ? AND state = 'pending'",
        (work_order_id,),
    ).fetchone()["c"]
    status = "completed" if pending == 0 else "open"
    conn.execute(
        "UPDATE work_orders SET status = ?, updated_at = datetime('now') WHERE id = ?",
        (status, work_order_id),
    )


# --------------------------------------------------------------------------- #
# 更正 / 移除（无解回退，保留原工单与建议）
# --------------------------------------------------------------------------- #
def correct_or_remove(
    conn,
    work_order_id: int,
    label: str,
    new_colors: Optional[list[str]],
    remove: bool,
) -> dict[str, Any]:
    get_work_order(conn, work_order_id)
    seg = get_segment(conn, work_order_id, label)

    if seg["state"] == "connected":
        raise ServiceError(
            409,
            f"珠段 {label} 已接回，按原位置和朝向保留，不能更正或移除",
        )
    if seg["state"] == "removed":
        raise ServiceError(409, f"珠段 {label} 已移除")

    if remove:
        conn.execute(
            "UPDATE segments SET state = 'removed', "
            "updated_at = datetime('now') WHERE id = ?",
            (seg["id"],),
        )
        conn.execute(
            "INSERT INTO corrections (work_order_id, segment_label, action, "
            "old_colors, new_colors, note) VALUES (?, ?, 'remove', ?, NULL, ?)",
            (
                work_order_id,
                label,
                db.dump_colors(seg["colors"]),
                "移除未接珠段",
            ),
        )
        _refresh_status(conn, work_order_id)
        return compute_analysis(conn, work_order_id)

    if new_colors is None:
        raise ServiceError(
            400, "请提供更正后的珠色，或设置 remove=true 移除珠段"
        )

    old_colors = seg["colors"]
    # 先尝试应用更正，再重新分析；无解则整体回退
    conn.execute(
        "UPDATE segments SET colors = ?, updated_at = datetime('now') WHERE id = ?",
        (db.dump_colors(new_colors), seg["id"]),
    )
    trial = compute_analysis(conn, work_order_id)

    if not trial["solvable"]:
        # 回退珠色；本次分析快照保留作为“建议”，并补记一条 rollback 审计
        conn.execute(
            "UPDATE segments SET colors = ?, updated_at = datetime('now') WHERE id = ?",
            (db.dump_colors(old_colors), seg["id"]),
        )
        conn.execute(
            "INSERT INTO corrections (work_order_id, segment_label, action, "
            "old_colors, new_colors, note) VALUES (?, ?, 'rollback', ?, ?, ?)",
            (
                work_order_id,
                label,
                db.dump_colors(old_colors),
                db.dump_colors(new_colors),
                "更正后无可行摆法，已退回并保留原工单与建议",
            ),
        )
        rolled_back = compute_analysis(conn, work_order_id)
        rolled_back["rollback"] = {
            "segment": label,
            "rejected_colors": new_colors,
            "kept_colors": old_colors,
            "rejected_analysis_summary": trial["summary"],
            "rejected_reason_codes": trial["reason_codes"],
            "message": "更正后无解，已退回，原工单与建议保留",
        }
        return rolled_back

    conn.execute(
        "INSERT INTO corrections (work_order_id, segment_label, action, "
        "old_colors, new_colors, note) VALUES (?, ?, 'correct', ?, ?, ?)",
        (
            work_order_id,
            label,
            db.dump_colors(old_colors),
            db.dump_colors(new_colors),
            "更正珠色后仍有可行摆法，已生效",
        ),
    )
    return trial
