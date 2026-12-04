"""珠料批次与补珠预留测试：缺珠计算、单批约束、多单共用、撤销、变更回退。"""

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


def _order(client, base, segments):
    resp = client.post(
        "/api/work-orders",
        json={"base_colors": base, "segments": segments},
    )
    assert resp.status_code == 201, resp.text
    return resp.json()


def _batch(client, batch_no, color, stock):
    resp = client.post(
        "/api/batches",
        json={"batch_no": batch_no, "color": color, "stock": stock},
    )
    assert resp.status_code == 201, resp.text
    return resp.json()


def _lines(body):
    return {
        line["color"]: (line["batch_no"], line["quantity"])
        for line in body["reservation"]["lines"]
    }


# --------------------------------------------------------------------------- #
# 缺珠计算与基本预留
# --------------------------------------------------------------------------- #
def test_deficits_subtract_connected_and_pending(client):
    # 原串 R×2 G×2 B×1 Y×1；珠段合计 G×1 B×1 R×2 => 缺 G1、Y1
    data = _order(
        client,
        ["R", "G", "B", "R", "G", "Y"],
        [
            {"label": "S1", "colors": ["G", "B"]},
            {"label": "S2", "colors": ["R"]},
            {"label": "S3", "colors": ["R"]},
        ],
    )
    wid = data["work_order"]["id"]
    assert data["analysis"]["solvable"]

    _batch(client, "G-1", "G", 5)
    _batch(client, "Y-1", "Y", 5)

    resp = client.post(f"/api/work-orders/{wid}/reservation")
    assert resp.status_code == 201, resp.text
    body = resp.json()
    assert body["reused"] is False
    deficits = {d["color"]: d["missing"] for d in body["deficits"]}
    assert deficits == {"G": 1, "Y": 1}
    assert _lines(body) == {"G": ("G-1", 1), "Y": ("Y-1", 1)}
    assert "G-1" in body["summary"] and "Y-1" in body["summary"]

    # 重复预留：返回当前结果，不再分配
    resp2 = client.post(f"/api/work-orders/{wid}/reservation")
    assert resp2.status_code == 200, resp2.text
    assert resp2.json()["reused"] is True
    assert resp2.json()["reservation"]["id"] == body["reservation"]["id"]
    assert _lines(resp2.json()) == _lines(body)


def test_connected_segment_counts_against_base(client):
    # 已接段也计入“已有珠子”，只有未覆盖的颜色才缺
    data2 = _order(
        client,
        ["R", "G", "R", "Y"],
        [{"label": "S1", "colors": ["G", "R"]}, {"label": "S2", "colors": ["Y"]}],
    )
    wid2 = data2["work_order"]["id"]
    assert (
        client.post(f"/api/work-orders/{wid2}/register", json={}).status_code
        == 200
    )
    info = client.get(f"/api/work-orders/{wid2}/reservation").json()
    # 原串 R2 G1 Y1；全部珠段已接 G1 R1 Y1 => 仅缺 R1
    assert {d["color"]: d["missing"] for d in info["deficits"]} == {"R": 1}
    _batch(client, "R-1", "R", 3)
    resp = client.post(f"/api/work-orders/{wid2}/reservation")
    assert resp.status_code == 201, resp.text
    assert _lines(resp.json()) == {"R": ("R-1", 1)}


def test_same_color_must_fit_in_one_batch(client):
    # 缺 G×4；G-1 只有 2 颗，G-2 有 10 颗 => 必须整批用 G-2，不能拆分
    data = _order(
        client,
        ["R", "G", "B", "G"],
        [{"label": "S3", "colors": ["B", "G"]}],
    )
    wid = data["work_order"]["id"]
    _batch(client, "G-1", "G", 2)
    _batch(client, "G-2", "G", 10)
    _batch(client, "R-1", "R", 5)
    resp = client.post(f"/api/work-orders/{wid}/reservation")
    assert resp.status_code == 201, resp.text
    # 原串 R1 G2 B1；珠段 B1 G1 => 缺 R1、G1  (G 需求 1 可被 G-1 满足)
    assert _lines(resp.json()) == {"R": ("R-1", 1), "G": ("G-1", 1)}

    # 再构造缺 G×3 的工单：G-1 不够、G-2 够 => 只用 G-2
    data2 = _order(
        client,
        ["R", "G", "G", "G", "B"],
        [{"label": "S", "colors": ["B"]}],
    )
    resp2 = client.post(f"/api/work-orders/{data2['work_order']['id']}/reservation")
    assert resp2.status_code == 201, resp2.text
    lines = _lines(resp2.json())
    assert lines["G"] == ("G-2", 3)  # 单批整取，不拆 G-1+G-2


# --------------------------------------------------------------------------- #
# 缺料：整单不留料
# --------------------------------------------------------------------------- #
def test_shortage_blocks_whole_order_and_leaves_no_partial(client):
    # 缺 G1、Y1；G 有货、Y 无任何批次 => 整单 409，连 G 也不留
    data = _order(
        client,
        ["R", "G", "B", "R", "G", "Y"],
        [{"label": "S1", "colors": ["G", "B"]}, {"label": "S2", "colors": ["R"]}],
    )
    wid = data["work_order"]["id"]
    _batch(client, "G-1", "G", 5)
    resp = client.post(f"/api/work-orders/{wid}/reservation")
    assert resp.status_code == 409, resp.text
    body = resp.json()
    assert "珠料不足" in body["detail"]
    assert {s["color"] for s in body["shortage"]} == {"Y", "R"}
    # 无任何预留，批次占用仍为 0
    info = client.get(f"/api/work-orders/{wid}/reservation").json()
    assert info["reservation"] is None
    batches = {b["batch_no"]: b for b in client.get("/api/batches").json()["batches"]}
    assert batches["G-1"]["reserved"] == 0


def test_shortage_when_single_batch_cannot_cover(client):
    _batch(client, "G-small", "G", 1)
    _batch(client, "G-big", "G", 4)
    _batch(client, "R-1", "R", 5)
    data = _order(
        client,
        ["R", "G", "G", "G", "G", "G", "R"],
        [{"label": "S", "colors": ["R"]}],
    )
    resp = client.post(
        f"/api/work-orders/{data['work_order']['id']}/reservation"
    )
    assert resp.status_code == 409, resp.text
    shortage = resp.json()["shortage"]
    assert shortage[0]["color"] == "G"
    assert shortage[0]["required"] == 5
    assert shortage[0]["largest_single_batch_available"] == 4


def test_single_batch_exact_boundary_ok(client):
    _batch(client, "G-5", "G", 5)
    _batch(client, "R-1", "R", 5)
    data = _order(
        client,
        ["R", "G", "G", "G", "G", "G", "R"],
        [{"label": "S", "colors": ["R"]}],
    )
    resp = client.post(
        f"/api/work-orders/{data['work_order']['id']}/reservation"
    )
    assert resp.status_code == 201, resp.text
    assert _lines(resp.json())["G"] == ("G-5", 5)


def test_reserved_but_not_placeable_rejected(client):
    data = _order(client, ["R", "G"], [{"label": "S", "colors": ["Y"]}])
    assert not data["analysis"]["solvable"]
    _batch(client, "Y-1", "Y", 9)
    resp = client.post(f"/api/work-orders/{data['work_order']['id']}/reservation")
    assert resp.status_code == 409, resp.text
    assert "尚未全部摆下" in resp.json()["detail"]
    assert resp.json()["analysis_summary"]


# --------------------------------------------------------------------------- #
# 多单争料 / 共用批次 / 撤销释放
# --------------------------------------------------------------------------- #
def test_two_orders_share_one_batch_without_overdraw(client):
    _batch(client, "G-1", "G", 3)
    order_a = _order(
        client, ["R", "G", "B"], [{"label": "S", "colors": ["B"]}]
    )  # 缺 R1、G1
    order_b = _order(
        client, ["B", "G", "G"], [{"label": "S", "colors": ["B"]}]
    )  # 缺 G2
    _batch(client, "R-1", "R", 3)

    a = client.post(f"/api/work-orders/{order_a['work_order']['id']}/reservation")
    assert a.status_code == 201, a.text
    assert _lines(a.json())["G"] == ("G-1", 1)

    b = client.post(f"/api/work-orders/{order_b['work_order']['id']}/reservation")
    assert b.status_code == 201, b.text
    assert _lines(b.json())["G"] == ("G-1", 2)  # 与工单 A 共用同一批

    batches = {x["batch_no"]: x for x in client.get("/api/batches").json()["batches"]}
    assert batches["G-1"]["reserved"] == 3 and batches["G-1"]["remaining"] == 0

    # 第三单再要 G 即透支 => 409
    order_c = _order(
        client,
        ["R", "G", "B"],
        [{"label": "S", "colors": ["R"]}, {"label": "T", "colors": ["B"]}],
    )  # 缺 G1、R1
    c = client.post(f"/api/work-orders/{order_c['work_order']['id']}/reservation")
    assert c.status_code == 409, c.text
    assert c.json()["shortage"][0]["largest_single_batch_available"] == 0

    # 工单 A 撤销后释放 1 颗，第三单即可预留 G1
    rel = client.delete(f"/api/work-orders/{order_a['work_order']['id']}/reservation")
    assert rel.status_code == 200, rel.text
    assert rel.json()["released"] is True
    batches = {x["batch_no"]: x for x in client.get("/api/batches").json()["batches"]}
    assert batches["G-1"]["reserved"] == 2 and batches["G-1"]["remaining"] == 1

    c2 = client.post(f"/api/work-orders/{order_c['work_order']['id']}/reservation")
    assert c2.status_code == 201, c2.text
    assert _lines(c2.json())["G"] == ("G-1", 1)


def test_release_then_reserve_again(client):
    data = _order(
        client, ["R", "G", "B"], [{"label": "S", "colors": ["B"]}]
    )
    wid = data["work_order"]["id"]
    _batch(client, "G-1", "G", 4)
    _batch(client, "R-1", "R", 4)
    first = client.post(f"/api/work-orders/{wid}/reservation").json()
    assert client.delete(f"/api/work-orders/{wid}/reservation").status_code == 200
    assert client.delete(f"/api/work-orders/{wid}/reservation").status_code == 404

    info = client.get(f"/api/work-orders/{wid}/reservation").json()
    assert info["reservation"] is None
    assert [e["action"] for e in info["events"]] == ["reserve", "release"]

    again = client.post(f"/api/work-orders/{wid}/reservation")
    assert again.status_code == 201, again.text
    assert again.json()["reservation"]["id"] != first["reservation"]["id"]
    assert _lines(again.json()) == _lines(first)


def test_batch_validation(client):
    assert (
        client.post(
            "/api/batches",
            json={"batch_no": "G-1", "color": "G", "stock": 1},
        ).status_code
        == 201
    )
    dup = client.post(
        "/api/batches", json={"batch_no": "G-1", "color": "G", "stock": 2}
    )
    assert dup.status_code == 409
    assert (
        client.post(
            "/api/batches", json={"batch_no": "X", "color": "G", "stock": -1}
        ).status_code
        == 422
    )
    assert (
        client.post(
            "/api/batches", json={"batch_no": "X", "color": "", "stock": 1}
        ).status_code
        == 422
    )
    assert (
        client.post(
            "/api/batches", json={"batch_no": "X Y", "color": "G", "stock": 1}
        ).status_code
        == 422
    )


# --------------------------------------------------------------------------- #
# 已有预留时的更正 / 移除：调整；缺料则退回
# --------------------------------------------------------------------------- #
def test_correction_adjusts_reservation(client):
    # 原串 R3 G2；S1 ["R"]、S2 ["G"] 均可放多处 => 缺 R2、G1
    data = _order(
        client,
        ["R", "G", "R", "G", "R"],
        [{"label": "S1", "colors": ["R"]}, {"label": "S2", "colors": ["G"]}],
    )
    wid = data["work_order"]["id"]
    _batch(client, "R-1", "R", 5)
    _batch(client, "G-1", "G", 5)
    reserved = client.post(f"/api/work-orders/{wid}/reservation").json()
    assert _lines(reserved) == {"R": ("R-1", 2), "G": ("G-1", 1)}

    # S2 更正为 G,R => 多用 1 颗 R，缺 R 降为 1
    resp = client.post(
        f"/api/work-orders/{wid}/segments/S2/correct",
        json={"colors": ["G", "R"]},
    )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["solvable"]
    assert _lines(body) == {"R": ("R-1", 1), "G": ("G-1", 1)}

    info = client.get(f"/api/work-orders/{wid}/reservation").json()
    assert info["events"][-1]["action"] == "adjust"
    assert info["events"][-1]["details"]["before"][0]["quantity"] == 2
    assert info["events"][-1]["details"]["after"][0]["quantity"] == 1


def test_correction_shortage_rolls_back_segment_and_reservation(client):
    # 缺 R1、B1；R 批只剩 1 颗。把 S1 从 R 更正为 B => 缺 R 变 2 > 1 => 退回
    data = _order(
        client,
        ["R", "G", "R", "B"],
        [{"label": "S1", "colors": ["R"]}, {"label": "S2", "colors": ["G"]}],
    )
    wid = data["work_order"]["id"]
    _batch(client, "R-1", "R", 1)
    _batch(client, "B-1", "B", 5)
    reserved = client.post(f"/api/work-orders/{wid}/reservation")
    assert reserved.status_code == 201, reserved.text
    before = _lines(reserved.json())
    assert before == {"R": ("R-1", 1), "B": ("B-1", 1)}

    resp = client.post(
        f"/api/work-orders/{wid}/segments/S1/correct",
        json={"colors": ["B"]},
    )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert "rollback" in body
    assert body["rollback"]["kept_colors"] == ["R"]
    assert body["rollback"]["rejected_colors"] == ["B"]
    assert {s["color"] for s in body["rollback"]["shortage"]} == {"R"}
    assert body["rollback"]["kept_reservation"]["lines"]

    # 珠段与预留均保持原样
    detail = client.get(f"/api/work-orders/{wid}").json()
    s1 = next(s for s in detail["segments"] if s["label"] == "S1")
    assert s1["colors"] == ["R"] and s1["state"] == "pending"
    info = client.get(f"/api/work-orders/{wid}/reservation").json()
    assert _lines(info) == before
    assert info["events"][-1]["action"] == "adjust_rollback"

    # 审计含普通 rollback 动作
    audits = client.get(f"/api/work-orders/{wid}/corrections").json()["corrections"]
    assert audits[-1]["action"] == "rollback"


def test_remove_pending_adjusts_reservation(client):
    # 先无缺珠预留（空预留），移除 G 段 => 缺 G1，调整后加 G 批次
    data = _order(
        client,
        ["R", "G"],
        [{"label": "S1", "colors": ["R"]}, {"label": "S2", "colors": ["G"]}],
    )
    wid = data["work_order"]["id"]
    _batch(client, "G-1", "G", 3)
    reserved = client.post(f"/api/work-orders/{wid}/reservation")
    assert reserved.status_code == 201, reserved.text
    assert reserved.json()["reservation"]["lines"] == []

    resp = client.delete(f"/api/work-orders/{wid}/segments/S2")
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert _lines(body) == {"G": ("G-1", 1)}
    info = client.get(f"/api/work-orders/{wid}/reservation").json()
    assert info["events"][-1]["action"] == "adjust"


def test_remove_shortage_rolls_back_removal(client):
    # 无 G 批次；移除 G 段 => 缺 G1 无法满足 => 退回，珠段仍为 pending
    data = _order(
        client,
        ["R", "G"],
        [{"label": "S1", "colors": ["R"]}, {"label": "S2", "colors": ["G"]}],
    )
    wid = data["work_order"]["id"]
    reserved = client.post(f"/api/work-orders/{wid}/reservation")
    assert reserved.status_code == 201, reserved.text

    resp = client.delete(f"/api/work-orders/{wid}/segments/S2")
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert "rollback" in body and {s["color"] for s in body["rollback"]["shortage"]} == {"G"}
    detail = client.get(f"/api/work-orders/{wid}").json()
    s2 = next(s for s in detail["segments"] if s["label"] == "S2")
    assert s2["state"] == "pending"

    # 补上 G 批次后，同样的移除即可生效并调整预留
    _batch(client, "G-1", "G", 2)
    resp = client.delete(f"/api/work-orders/{wid}/segments/S2")
    assert resp.status_code == 200, resp.text
    assert _lines(resp.json()) == {"G": ("G-1", 1)}
    detail = client.get(f"/api/work-orders/{wid}").json()
    s2 = next(s for s in detail["segments"] if s["label"] == "S2")
    assert s2["state"] == "removed"


def test_reservation_after_unsolvable_correction_unchanged(client):
    # 更正导致无解时沿用原有回退逻辑，预留不受影响
    data = _order(
        client,
        ["R", "G", "R", "B"],
        [{"label": "S1", "colors": ["R"]}, {"label": "S2", "colors": ["G"]}],
    )
    wid = data["work_order"]["id"]
    _batch(client, "R-1", "R", 2)
    _batch(client, "B-1", "B", 2)
    first = client.post(f"/api/work-orders/{wid}/reservation").json()
    resp = client.post(
        f"/api/work-orders/{wid}/segments/S1/correct",
        json={"colors": ["Y", "Y"]},
    )
    assert resp.status_code == 200
    assert "rollback" in resp.json()
    info = client.get(f"/api/work-orders/{wid}/reservation").json()
    assert info["reservation"]["id"] == first["reservation"]["id"]
    assert _lines(info) == _lines(first)
    assert [e["action"] for e in info["events"]] == ["reserve"]
