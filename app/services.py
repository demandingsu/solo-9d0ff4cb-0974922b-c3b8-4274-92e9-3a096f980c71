"""工单业务逻辑：分析、登记接回、更正/移除与无解回退、珠料预留。"""

from __future__ import annotations

import json
import threading
from collections import Counter
from contextlib import contextmanager
from typing import Any, Optional

from . import db
from .solver import AnalysisResult, Placement, SegmentAnalysis, analyze


class ServiceError(Exception):
    """带 HTTP 状态码的业务错误；payload 会合并进错误响应体。"""

    def __init__(
        self,
        status_code: int,
        message: str,
        payload: Optional[dict[str, Any]] = None,
    ):
        self.status_code = status_code
        self.message = message
        self.payload = payload
        super().__init__(message)


# 单实例 SQLite 服务：用一个进程内锁串行化“读余量 -> 写预留”的整个过程，
# 覆盖 get_conn 的提交，避免两单并发预留透支同一批珠料。
MATERIAL_LOCK = threading.Lock()


@contextmanager
def material_transaction():
    with MATERIAL_LOCK:
        yield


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
    active = _active_reservation(conn, work_order_id)
    payload["reservation"] = (
        _reservation_to_dict(conn, active) if active else None
    )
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
# 珠料批次与余量
# --------------------------------------------------------------------------- #
def _reserved_totals(
    conn, exclude_reservation_id: Optional[int] = None
) -> dict[int, int]:
    """按批次汇总所有有效预留占用的颗数；可排除某一笔预留（调整时用）。"""
    sql = (
        "SELECT rl.batch_id, SUM(rl.quantity) AS qty "
        "FROM reservation_lines rl "
        "JOIN reservations r ON rl.reservation_id = r.id "
        "WHERE r.status = 'active'"
    )
    params: tuple[Any, ...] = ()
    if exclude_reservation_id is not None:
        sql += " AND r.id != ?"
        params = (exclude_reservation_id,)
    sql += " GROUP BY rl.batch_id"
    return {
        row["batch_id"]: row["qty"] for row in conn.execute(sql, params)
    }


def _batch_to_dict(row, reserved: int) -> dict[str, Any]:
    remaining = max(0, row["stock"] - reserved)
    return {
        "id": row["id"],
        "batch_no": row["batch_no"],
        "color": row["color"],
        "stock": row["stock"],
        "reserved": reserved,
        "remaining": remaining,
        "created_at": row["created_at"],
    }


def create_batch(
    conn, batch_no: str, color: str, stock: int
) -> dict[str, Any]:
    existing = conn.execute(
        "SELECT * FROM bead_batches WHERE batch_no = ?", (batch_no,)
    ).fetchone()
    if existing is not None:
        raise ServiceError(
            409,
            f"批号 {batch_no} 已存在（珠色 {existing['color']}，"
            f"实存 {existing['stock']} 颗）",
        )
    cur = conn.execute(
        "INSERT INTO bead_batches (batch_no, color, stock) VALUES (?, ?, ?)",
        (batch_no, color, stock),
    )
    row = conn.execute(
        "SELECT * FROM bead_batches WHERE id = ?", (cur.lastrowid,)
    ).fetchone()
    return _batch_to_dict(row, 0)


def list_batches(conn) -> list[dict[str, Any]]:
    reserved = _reserved_totals(conn)
    rows = conn.execute("SELECT * FROM bead_batches ORDER BY id").fetchall()
    return [_batch_to_dict(r, reserved.get(r["id"], 0)) for r in rows]


# --------------------------------------------------------------------------- #
# 缺珠计算：原串各色颗数 - 已接/待接珠段各色颗数
# --------------------------------------------------------------------------- #
def compute_deficits(
    base_colors: list[str], segments: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    base_counts = Counter(base_colors)
    used_counts: Counter[str] = Counter()
    for seg in segments:
        if seg["state"] in ("pending", "connected"):
            used_counts.update(seg["colors"])

    ordered: list[str] = []
    for color in base_colors:
        if color not in ordered:
            ordered.append(color)

    deficits: list[dict[str, Any]] = []
    for color in ordered:
        used = used_counts.get(color, 0)
        missing = base_counts[color] - used
        if missing > 0:
            deficits.append(
                {
                    "color": color,
                    "base_count": base_counts[color],
                    "used_count": used,
                    "missing": missing,
                }
            )
    return deficits


def _allocate(
    conn,
    deficits: list[dict[str, Any]],
    *,
    exclude_reservation_id: Optional[int] = None,
    preferred_batches: Optional[dict[str, int]] = None,
) -> tuple[list[dict[str, Any]] | None, list[dict[str, Any]]]:
    """为每个缺珠颜色挑选一个批次；同色只用单一批次，且余量不得透支。

    返回 (预留行列表, 缺料明细)。任一颜色无单批可满足时整单不分配。
    """
    preferred_batches = preferred_batches or {}
    batches = conn.execute(
        "SELECT * FROM bead_batches ORDER BY id"
    ).fetchall()
    reserved = _reserved_totals(conn, exclude_reservation_id)

    lines: list[dict[str, Any]] = []
    shortage: list[dict[str, Any]] = []

    for deficit in deficits:
        color = deficit["color"]
        quantity = deficit["missing"]
        by_color = [b for b in batches if b["color"] == color]
        available = {
            b["id"]: max(0, b["stock"] - reserved.get(b["id"], 0))
            for b in by_color
        }

        chosen = None
        pref_id = preferred_batches.get(color)
        if pref_id is not None:
            for b in by_color:
                if b["id"] == pref_id and available[b["id"]] >= quantity:
                    chosen = b
                    break
        if chosen is None:
            for b in by_color:
                if available[b["id"]] >= quantity:
                    chosen = b  # 按批次 id 先到先得
                    break

        if chosen is None:
            largest = max(available.values()) if available else 0
            shortage.append(
                {
                    "color": color,
                    "required": quantity,
                    "largest_single_batch_available": largest,
                    "batches": [
                        {
                            "batch_no": b["batch_no"],
                            "stock": b["stock"],
                            "remaining": available[b["id"]],
                        }
                        for b in by_color
                    ],
                    "message": (
                        f"珠色 {color} 需补 {quantity} 颗，但没有单一批次剩余量足够"
                        f"（当前最大单批剩余 {largest} 颗）"
                    ),
                }
            )
            continue

        lines.append(
            {
                "batch_id": chosen["id"],
                "batch_no": chosen["batch_no"],
                "color": color,
                "quantity": quantity,
                "stock": chosen["stock"],
            }
        )

    if shortage:
        return None, shortage
    return lines, []


# --------------------------------------------------------------------------- #
# 预留读取/序列化
# --------------------------------------------------------------------------- #
def _active_reservation(conn, work_order_id: int):
    return conn.execute(
        "SELECT * FROM reservations WHERE work_order_id = ? "
        "AND status = 'active' ORDER BY id DESC LIMIT 1",
        (work_order_id,),
    ).fetchone()


def _reservation_lines(conn, reservation_id: int) -> list[dict[str, Any]]:
    rows = conn.execute(
        "SELECT rl.*, b.batch_no, b.stock AS batch_stock "
        "FROM reservation_lines rl "
        "JOIN bead_batches b ON rl.batch_id = b.id "
        "WHERE rl.reservation_id = ? ORDER BY rl.id",
        (reservation_id,),
    ).fetchall()
    return [
        {
            "color": r["color"],
            "batch_no": r["batch_no"],
            "batch_id": r["batch_id"],
            "quantity": r["quantity"],
            "batch_stock": r["batch_stock"],
        }
        for r in rows
    ]


def _reservation_to_dict(conn, row) -> dict[str, Any]:
    return {
        "id": row["id"],
        "work_order_id": row["work_order_id"],
        "status": row["status"],
        "lines": _reservation_lines(conn, row["id"]),
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
        "released_at": row["released_at"],
    }


def _reservation_summary(lines: list[dict[str, Any]]) -> str:
    if not lines:
        return "无缺珠，无需预留珠料。"
    parts = [
        f"{line['color']} {line['quantity']} 颗（批号 {line['batch_no']}）"
        for line in lines
    ]
    return "已预留：" + "、".join(parts) + "。"


def _record_event(
    conn, work_order_id: int, action: str, details: dict[str, Any]
) -> None:
    conn.execute(
        "INSERT INTO reservation_events (work_order_id, action, details) "
        "VALUES (?, ?, ?)",
        (work_order_id, action, json.dumps(details, ensure_ascii=False)),
    )


def _insert_reservation_lines(
    conn, reservation_id: int, lines: list[dict[str, Any]]
) -> None:
    for line in lines:
        conn.execute(
            "INSERT INTO reservation_lines "
            "(reservation_id, color, batch_id, quantity) VALUES (?, ?, ?, ?)",
            (
                reservation_id,
                line["color"],
                line["batch_id"],
                line["quantity"],
            ),
        )


# --------------------------------------------------------------------------- #
# 预留：首次分配 / 幂等返回 / 撤销释放
# --------------------------------------------------------------------------- #
def _reservation_payload(
    conn,
    row,
    deficits: list[dict[str, Any]],
    *,
    reused: bool,
) -> dict[str, Any]:
    reservation = _reservation_to_dict(conn, row)
    return {
        "work_order_id": row["work_order_id"],
        "reused": reused,
        "deficits": deficits,
        "reservation": reservation,
        "summary": _reservation_summary(reservation["lines"]),
    }


def reserve_materials(conn, work_order_id: int) -> dict[str, Any]:
    work_order = get_work_order(conn, work_order_id)
    deficits = compute_deficits(
        work_order["base_colors"], list_segments(conn, work_order_id)
    )

    active = _active_reservation(conn, work_order_id)
    if active is not None:
        # 重复预留：不再重新分配，原样返回当前结果
        return _reservation_payload(conn, active, deficits, reused=True)

    # 前置条件：所有珠段都摆得下，才谈补珠
    analysis = compute_analysis(conn, work_order_id)
    if not analysis["solvable"]:
        raise ServiceError(
            409,
            "珠段尚未全部摆下，不能预留补珠",
            {
                "analysis_summary": analysis["summary"],
                "reason_codes": analysis["reason_codes"],
            },
        )

    lines, shortage = _allocate(conn, deficits)
    if shortage:
        messages = "；".join(item["message"] for item in shortage)
        raise ServiceError(
            409,
            f"珠料不足：{messages}。整单未预留任何珠料。",
            {"shortage": shortage},
        )

    cur = conn.execute(
        "INSERT INTO reservations (work_order_id) VALUES (?)",
        (work_order_id,),
    )
    reservation_id = cur.lastrowid
    _insert_reservation_lines(conn, reservation_id, lines)
    _record_event(
        conn,
        work_order_id,
        "reserve",
        {
            "reservation_id": reservation_id,
            "lines": [
                {
                    "color": line["color"],
                    "batch_no": line["batch_no"],
                    "quantity": line["quantity"],
                }
                for line in lines
            ],
        },
    )
    row = conn.execute(
        "SELECT * FROM reservations WHERE id = ?", (reservation_id,)
    ).fetchone()
    return _reservation_payload(conn, row, deficits, reused=False)


def release_reservation(conn, work_order_id: int) -> dict[str, Any]:
    get_work_order(conn, work_order_id)
    active = _active_reservation(conn, work_order_id)
    if active is None:
        raise ServiceError(404, "当前没有有效预留")
    old_lines = _reservation_lines(conn, active["id"])
    conn.execute(
        "UPDATE reservations SET status = 'released', "
        "released_at = datetime('now'), updated_at = datetime('now') "
        "WHERE id = ?",
        (active["id"],),
    )
    _record_event(
        conn,
        work_order_id,
        "release",
        {
            "reservation_id": active["id"],
            "released_lines": [
                {
                    "color": line["color"],
                    "batch_no": line["batch_no"],
                    "quantity": line["quantity"],
                }
                for line in old_lines
            ],
        },
    )
    row = conn.execute(
        "SELECT * FROM reservations WHERE id = ?", (active["id"],)
    ).fetchone()
    return {
        "work_order_id": work_order_id,
        "released": True,
        "reservation": _reservation_to_dict(conn, row),
        "summary": "已撤销预留并释放珠料。",
    }


def get_reservation_info(conn, work_order_id: int) -> dict[str, Any]:
    work_order = get_work_order(conn, work_order_id)
    segments = list_segments(conn, work_order_id)
    deficits = compute_deficits(work_order["base_colors"], segments)
    active = _active_reservation(conn, work_order_id)
    events = [
        {
            "id": r["id"],
            "action": r["action"],
            "details": json.loads(r["details"]) if r["details"] else None,
            "created_at": r["created_at"],
        }
        for r in conn.execute(
            "SELECT * FROM reservation_events WHERE work_order_id = ? "
            "ORDER BY id",
            (work_order_id,),
        ).fetchall()
    ]
    return {
        "work_order_id": work_order_id,
        "deficits": deficits,
        "reservation": (
            _reservation_to_dict(conn, active) if active else None
        ),
        "events": events,
    }


def _reallocate_reservation(
    conn, active, deficits: list[dict[str, Any]]
) -> tuple[Any | None, list[dict[str, Any]]]:
    """已有预留随珠段变更调整；缺料时不做任何修改，返回缺料明细。"""
    old_lines = _reservation_lines(conn, active["id"])
    preferred = {line["color"]: line["batch_id"] for line in old_lines}
    lines, shortage = _allocate(
        conn,
        deficits,
        exclude_reservation_id=active["id"],
        preferred_batches=preferred,
    )
    if shortage:
        return None, shortage

    before = {
        (line["color"], line["batch_id"], line["quantity"])
        for line in old_lines
    }
    after = {
        (line["color"], line["batch_id"], line["quantity"]) for line in lines
    }
    if before == after:
        # 缺珠明细未变：预留原样保留，不记调整事件
        return active, []

    conn.execute(
        "DELETE FROM reservation_lines WHERE reservation_id = ?",
        (active["id"],),
    )
    _insert_reservation_lines(conn, active["id"], lines)
    conn.execute(
        "UPDATE reservations SET updated_at = datetime('now') WHERE id = ?",
        (active["id"],),
    )
    _record_event(
        conn,
        active["work_order_id"],
        "adjust",
        {
            "reservation_id": active["id"],
            "before": [
                {
                    "color": line["color"],
                    "batch_no": line["batch_no"],
                    "quantity": line["quantity"],
                }
                for line in old_lines
            ],
            "after": [
                {
                    "color": line["color"],
                    "batch_no": line["batch_no"],
                    "quantity": line["quantity"],
                }
                for line in lines
            ],
        },
    )
    row = conn.execute(
        "SELECT * FROM reservations WHERE id = ?", (active["id"],)
    ).fetchone()
    return row, []


def _insert_correction(
    conn,
    work_order_id: int,
    label: str,
    action: str,
    old_colors: Optional[list[str]],
    new_colors: Optional[list[str]],
    note: str,
) -> None:
    conn.execute(
        "INSERT INTO corrections (work_order_id, segment_label, action, "
        "old_colors, new_colors, note) VALUES (?, ?, ?, ?, ?, ?)",
        (
            work_order_id,
            label,
            action,
            db.dump_colors(old_colors) if old_colors is not None else None,
            db.dump_colors(new_colors) if new_colors is not None else None,
            note,
        ),
    )


def _adjust_or_rollback(
    conn,
    work_order_id: int,
    label: str,
    *,
    action: str,
    old_colors: list[str],
    new_colors: Optional[list[str]],
    rollback_note: str,
    before_revert,
) -> Optional[dict[str, Any]]:
    """执行变更后的预留调整；缺料则调用 before_revert 并返回回退响应。"""
    active = _active_reservation(conn, work_order_id)
    if active is None:
        return None

    work_order = get_work_order(conn, work_order_id)
    deficits = compute_deficits(
        work_order["base_colors"], list_segments(conn, work_order_id)
    )
    _, shortage = _reallocate_reservation(conn, active, deficits)
    if not shortage:
        return None

    before_revert()
    _insert_correction(
        conn, work_order_id, label, "rollback", old_colors, new_colors,
        rollback_note,
    )
    _record_event(
        conn,
        work_order_id,
        "adjust_rollback",
        {"reservation_id": active["id"], "shortage": shortage},
    )
    _refresh_status(conn, work_order_id)
    final = compute_analysis(conn, work_order_id)
    final["rollback"] = {
        "segment": label,
        "action": action,
        "kept_colors": old_colors,
        "rejected_colors": new_colors,
        "shortage": shortage,
        "kept_reservation": _reservation_to_dict(conn, active),
        "message": rollback_note,
    }
    return final


# --------------------------------------------------------------------------- #
# 更正 / 移除（无解回退；已有预留时同步调整，缺料回退）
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

        def revert_removal() -> None:
            conn.execute(
                "UPDATE segments SET state = 'pending', "
                "updated_at = datetime('now') WHERE id = ?",
                (seg["id"],),
            )

        rollback = _adjust_or_rollback(
            conn,
            work_order_id,
            label,
            action="remove",
            old_colors=seg["colors"],
            new_colors=None,
            rollback_note="移除后补珠缺料不足，已退回并保留原珠段与预留",
            before_revert=revert_removal,
        )
        if rollback is not None:
            return rollback

        _insert_correction(
            conn, work_order_id, label, "remove", seg["colors"], None,
            "移除未接珠段",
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
        _insert_correction(
            conn, work_order_id, label, "rollback", old_colors, new_colors,
            "更正后无可行摆法，已退回并保留原工单与建议",
        )
        rolled_back = compute_analysis(conn, work_order_id)
        rolled_back["rollback"] = {
            "segment": label,
            "action": "correct",
            "rejected_colors": new_colors,
            "kept_colors": old_colors,
            "rejected_analysis_summary": trial["summary"],
            "rejected_reason_codes": trial["reason_codes"],
            "message": "更正后无解，已退回，原工单与建议保留",
        }
        return rolled_back

    def revert_colors() -> None:
        conn.execute(
            "UPDATE segments SET colors = ?, updated_at = datetime('now') "
            "WHERE id = ?",
            (db.dump_colors(old_colors), seg["id"]),
        )

    rollback = _adjust_or_rollback(
        conn,
        work_order_id,
        label,
        action="correct",
        old_colors=old_colors,
        new_colors=new_colors,
        rollback_note="更正后补珠缺料不足，已退回并保留原珠段与预留",
        before_revert=revert_colors,
    )
    if rollback is not None:
        rollback["rejected_analysis_summary"] = trial["summary"]
        return rollback

    _insert_correction(
        conn, work_order_id, label, "correct", old_colors, new_colors,
        "更正珠色后仍有可行摆法，已生效",
    )
    return compute_analysis(conn, work_order_id)
