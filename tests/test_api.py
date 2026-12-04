"""API 端到端测试：创建、多解、登记接回、更正/回退、移除与校验。"""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient


@pytest.fixture()
def client(tmp_path, monkeypatch):
    db_path = tmp_path / "test.db"
    monkeypatch.setenv("NECKLACE_DB", str(db_path))

    from app import db as db_module
    from app.main import app

    monkeypatch.setattr(db_module, "DB_PATH", str(db_path))
    db_module.init_db(str(db_path))
    with TestClient(app) as c:
        yield c


def _create(client, base, segments):
    resp = client.post(
        "/api/work-orders",
        json={"base_colors": base, "segments": segments},
    )
    assert resp.status_code == 201, resp.text
    return resp.json()


# --------------------------------------------------------------------------- #
# 主流程：唯一推荐登记 -> 已接保留 -> 更正剩余珠段 -> 工单完成
# --------------------------------------------------------------------------- #
def test_register_then_correct_and_complete(client):
    data = _create(
        client,
        ["R", "G", "B", "R", "G", "Y"],
        [
            {"label": "S1", "colors": ["G", "B"]},  # 唯一位置 1-2
            {"label": "S2", "colors": ["R"]},       # 位置 0 或 3，多解
        ],
    )
    analysis = data["analysis"]
    assert analysis["solvable"]
    s1 = next(s for s in analysis["segments"] if s["label"] == "S1")
    s2 = next(s for s in analysis["segments"] if s["label"] == "S2")
    assert s1["status"] == "recommended"
    assert s1["recommended"]["start"] == 1
    assert s1["recommended"]["orientation"] == "forward"
    assert s2["status"] == "ambiguous"

    # 只登记推荐珠段
    resp = client.post(
        f"/api/work-orders/{data['work_order']['id']}/register", json={}
    )
    assert resp.status_code == 200, resp.text
    after = resp.json()
    connected = {c["label"]: c for c in after["connected"]}
    assert "S1" in connected
    assert connected["S1"]["start"] == 1
    assert connected["S1"]["orientation"] == "forward"

    # 已接珠段不能更正/移除
    wid = data["work_order"]["id"]
    resp = client.post(
        f"/api/work-orders/{wid}/segments/S1/correct",
        json={"colors": ["Y"]},
    )
    assert resp.status_code == 409
    resp = client.delete(f"/api/work-orders/{wid}/segments/S1")
    assert resp.status_code == 409

    # 更正未接的 S2：改为 Y 后位置 5 唯一 => 推荐
    resp = client.post(
        f"/api/work-orders/{wid}/segments/S2/correct",
        json={"colors": ["Y"]},
    )
    assert resp.status_code == 200, resp.text
    fixed = resp.json()
    s2b = next(s for s in fixed["segments"] if s["label"] == "S2")
    assert s2b["status"] == "recommended"
    assert s2b["recommended"]["start"] == 5
    # 已接的 S1 仍是原位置原朝向
    assert fixed["connected"][0]["label"] == "S1"
    assert fixed["connected"][0]["start"] == 1

    # 登记后工单完成
    resp = client.post(f"/api/work-orders/{wid}/register", json={})
    assert resp.status_code == 200
    done = resp.json()
    assert done["work_order_status"] == "completed"
    assert len(done["connected"]) == 2


def test_multi_solution_register_rejected(client):
    data = _create(
        client,
        ["R", "R", "G", "G"],
        [
            {"label": "S1", "colors": ["R"]},
            {"label": "S2", "colors": ["R"]},
        ],
    )
    assert data["analysis"]["solvable"]
    assert data["analysis"]["arrangement_count"] >= 2
    assert all(
        s["status"] == "ambiguous" for s in data["analysis"]["segments"]
    )
    resp = client.post(
        f"/api/work-orders/{data['work_order']['id']}/register", json={}
    )
    assert resp.status_code == 409


# --------------------------------------------------------------------------- #
# 更正无解 -> 自动退回，保留原工单与建议
# --------------------------------------------------------------------------- #
def test_correction_no_solution_rolls_back(client):
    data = _create(
        client,
        ["R", "G", "B", "R"],
        [
            {"label": "S1", "colors": ["G", "B"]},
            {"label": "S2", "colors": ["R"]},
        ],
    )
    wid = data["work_order"]["id"]

    # 把 S2 改成原串不存在的颜色 => 无解，必须退回
    resp = client.post(
        f"/api/work-orders/{wid}/segments/S2/correct",
        json={"colors": ["Y", "Y"]},
    )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert "rollback" in body
    assert body["rollback"]["kept_colors"] == ["R"]
    assert body["rollback"]["rejected_colors"] == ["Y", "Y"]
    # 退回后工单仍可解，珠色保持原样
    assert body["solvable"]
    s2 = next(s for s in body["segments"] if s["label"] == "S2")
    assert s2["label"] == "S2"

    detail = client.get(f"/api/work-orders/{wid}").json()
    seg = next(s for s in detail["segments"] if s["label"] == "S2")
    assert seg["colors"] == ["R"] and seg["state"] == "pending"

    # 审计记录含 rollback
    audits = client.get(f"/api/work-orders/{wid}/corrections").json()[
        "corrections"
    ]
    actions = [a["action"] for a in audits]
    assert "rollback" in actions


def test_remove_pending_segment(client):
    data = _create(
        client,
        ["R", "G", "B"],
        [
            {"label": "S1", "colors": ["G", "B"]},
            {"label": "S2", "colors": ["R"]},
        ],
    )
    wid = data["work_order"]["id"]
    resp = client.delete(f"/api/work-orders/{wid}/segments/S2")
    assert resp.status_code == 200
    body = resp.json()
    assert len(body["segments"]) == 1
    detail = client.get(f"/api/work-orders/{wid}").json()
    s2 = next(s for s in detail["segments"] if s["label"] == "S2")
    assert s2["state"] == "removed"


def test_unplaceable_reason_returned(client):
    data = _create(
        client,
        ["R", "G", "B"],
        [{"label": "S1", "colors": ["Y", "Y"]}],
    )
    analysis = data["analysis"]
    assert not analysis["solvable"]
    assert analysis["reason_codes"][0]["code"] == "no_match"
    assert "摆不下" in analysis["summary"]
    # 无推荐时登记被拒
    resp = client.post(
        f"/api/work-orders/{data['work_order']['id']}/register", json={}
    )
    assert resp.status_code == 409


# --------------------------------------------------------------------------- #
# 入参校验
# --------------------------------------------------------------------------- #
def test_validation_limits(client):
    resp = client.post(
        "/api/work-orders",
        json={"base_colors": ["R"] * 81, "segments": []},
    )
    assert resp.status_code == 422

    resp = client.post(
        "/api/work-orders",
        json={
            "base_colors": ["R"],
            "segments": [
                {"label": f"S{i}", "colors": ["R"]} for i in range(9)
            ],
        },
    )
    assert resp.status_code == 422

    resp = client.post(
        "/api/work-orders",
        json={
            "base_colors": ["R", "G"],
            "segments": [
                {"label": "S1", "colors": ["R"]},
                {"label": "S1", "colors": ["G"]},
            ],
        },
    )
    assert resp.status_code == 422

    resp = client.post(
        "/api/work-orders",
        json={"base_colors": [], "segments": []},
    )
    assert resp.status_code == 422


def test_404_paths(client):
    assert client.get("/api/work-orders/9999").status_code == 404
    assert (
        client.post(
            "/api/work-orders/9999/segments/X/correct",
            json={"colors": ["R"]},
        ).status_code
        == 404
    )


def test_reversed_segment_end_to_end(client):
    # 段从记号端录 [B, G]，须调头才能与原串 [G, B] 吻合
    data = _create(
        client,
        ["R", "G", "B", "Y"],
        [{"label": "S1", "colors": ["B", "G"]}],
    )
    s1 = data["analysis"]["segments"][0]
    assert s1["status"] == "recommended"
    assert s1["recommended"]["orientation"] == "reversed"
    assert s1["recommended"]["start"] == 1
