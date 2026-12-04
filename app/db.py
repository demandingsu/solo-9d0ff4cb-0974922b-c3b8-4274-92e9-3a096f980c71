"""SQLite 持久化层。

每个工单（work_order）保存原串珠色；珠段（segment）分两种生命周期：

* ``pending`` 未接：可更正珠色、可移除；
* ``connected`` 已接：按登记时的位置与朝向固定保留，成为后续分析的障碍位。
"""

from __future__ import annotations

import json
import os
import sqlite3
from contextlib import contextmanager
from typing import Any, Iterator, Optional

DB_PATH = os.environ.get("NECKLACE_DB", "/data/necklace.db")

SCHEMA = """
CREATE TABLE IF NOT EXISTS work_orders (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    base_colors TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'open',          -- open | completed
    created_at TEXT NOT NULL DEFAULT (datetime('now')),
    updated_at TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS segments (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    work_order_id INTEGER NOT NULL REFERENCES work_orders(id),
    label TEXT NOT NULL,
    colors TEXT NOT NULL,                         -- JSON 数组，记号端起
    state TEXT NOT NULL DEFAULT 'pending',        -- pending | connected | removed
    connected_start INTEGER,
    connected_end INTEGER,
    connected_orientation TEXT,
    updated_at TEXT NOT NULL DEFAULT (datetime('now')),
    UNIQUE(work_order_id, label)
);

CREATE TABLE IF NOT EXISTS analyses (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    work_order_id INTEGER NOT NULL REFERENCES work_orders(id),
    payload TEXT NOT NULL,
    created_at TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS corrections (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    work_order_id INTEGER NOT NULL REFERENCES work_orders(id),
    segment_label TEXT NOT NULL,
    action TEXT NOT NULL,                        -- correct | remove | rollback
    old_colors TEXT,
    new_colors TEXT,
    note TEXT,
    created_at TEXT NOT NULL DEFAULT (datetime('now'))
);
"""


def connect(db_path: Optional[str] = None) -> sqlite3.Connection:
    path = db_path or DB_PATH
    directory = os.path.dirname(path)
    if directory:
        os.makedirs(directory, exist_ok=True)
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    return conn


def init_db(db_path: Optional[str] = None) -> None:
    with connect(db_path) as conn:
        conn.executescript(SCHEMA)


@contextmanager
def get_conn() -> Iterator[sqlite3.Connection]:
    conn = connect()
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


# --------------------------------------------------------------------------- #
# 序列化辅助
# --------------------------------------------------------------------------- #
def dump_colors(colors: list[str]) -> str:
    return json.dumps(colors, ensure_ascii=False)


def load_colors(raw: str) -> list[str]:
    return json.loads(raw)


def row_to_work_order(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "id": row["id"],
        "base_colors": load_colors(row["base_colors"]),
        "status": row["status"],
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
    }


def row_to_segment(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "id": row["id"],
        "work_order_id": row["work_order_id"],
        "label": row["label"],
        "colors": load_colors(row["colors"]),
        "state": row["state"],
        "connected_start": row["connected_start"],
        "connected_end": row["connected_end"],
        "connected_orientation": row["connected_orientation"],
        "updated_at": row["updated_at"],
    }
