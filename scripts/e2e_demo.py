"""针对运行中服务的端到端回归脚本：python scripts/e2e_demo.py"""
import json
import sys
import urllib.error
import urllib.request
import uuid

BASE = "http://127.0.0.1:8000"


def call(method, path, body=None):
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(
        BASE + path,
        data=data,
        method=method,
        headers={"Content-Type": "application/json"},
    )
    try:
        with urllib.request.urlopen(req) as resp:
            return resp.status, json.loads(resp.read().decode())
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read().decode())


def check(name, cond, extra=""):
    print(f"[{'PASS' if cond else 'FAIL'}] {name} {extra}")
    if not cond:
        check.failed += 1


check.failed = 0

# A. 创建多解工单
status, body = call(
    "POST",
    "/api/work-orders",
    {
        "base_colors": ["R", "G", "B", "R", "R", "Y"],
        "segments": [
            {"label": "S1", "colors": ["G", "B"]},
            {"label": "S2", "colors": ["R"]},
            {"label": "S3", "colors": ["R"]},
        ],
    },
)
check("创建工单 201", status == 201, str(status))
wid = body["work_order"]["id"]
ana = body["analysis"]
check("6 种摆法", ana["arrangement_count"] == 6, str(ana["arrangement_count"]))
by_label = {s["label"]: s for s in ana["segments"]}
check("S1 强制推荐", by_label["S1"]["status"] == "recommended")
check(
    "S1 位置 1-2 forward",
    by_label["S1"]["recommended"]["start"] == 1
    and by_label["S1"]["recommended"]["orientation"] == "forward",
)
check("S2 多解不推荐", by_label["S2"]["status"] == "ambiguous")
check("S3 多解不推荐", by_label["S3"]["status"] == "ambiguous")

# B. 登记推荐 + 拒绝登记非推荐
status, body = call("POST", f"/api/work-orders/{wid}/register", {})
check("登记推荐 200", status == 200, str(status))
check(
    "S1 已接固定",
    any(c["label"] == "S1" and c["start"] == 1 for c in body["connected"]),
)
status, body = call(
    "POST", f"/api/work-orders/{wid}/register", {"labels": ["S2"]}
)
check("登记非推荐被拒 409", status == 409, str(status))

# 已接珠段不可更正/移除
status, _ = call(
    "POST", f"/api/work-orders/{wid}/segments/S1/correct", {"colors": ["Y"]}
)
check("已接拒绝更正 409", status == 409, str(status))
status, _ = call("DELETE", f"/api/work-orders/{wid}/segments/S1")
check("已接拒绝移除 409", status == 409, str(status))

# C. 更正：无解退回 -> 有效更正 -> 已接保留
status, body = call(
    "POST", f"/api/work-orders/{wid}/segments/S2/correct", {"colors": ["Y", "Y"]}
)
check("无解更正 200 且退回", status == 200 and "rollback" in body, str(status))
check(
    "退回保留原珠色",
    body["rollback"]["kept_colors"] == ["R"]
    and body["rollback"]["rejected_colors"] == ["Y", "Y"],
)
check("退回后仍可解", body["solvable"] is True)

status, body = call(
    "POST", f"/api/work-orders/{wid}/segments/S2/correct", {"colors": ["Y"]}
)
check("有效更正 200", status == 200, str(status))
s2 = next(s for s in body["segments"] if s["label"] == "S2")
check(
    "S2 更正后推荐位置 5",
    s2["status"] == "recommended" and s2["recommended"]["start"] == 5,
)
check(
    "已接 S1 原位原朝向保留",
    any(
        c["label"] == "S1"
        and c["start"] == 1
        and c["orientation"] == "forward"
        for c in body["connected"]
    ),
)

# D. 移除 S3 -> 登记 S2 -> 工单完成
status, body = call("DELETE", f"/api/work-orders/{wid}/segments/S3")
check("移除 S3 200", status == 200 and len(body["segments"]) == 1, str(status))
status, body = call("POST", f"/api/work-orders/{wid}/register", {})
check("工单完成", body["work_order_status"] == "completed", str(status))
check(
    "两段均已接",
    {(c["label"], c["start"], c["orientation"]) for c in body["connected"]}
    == {("S1", 1, "forward"), ("S2", 5, "forward")},
)

# E. 审计
status, body = call("GET", f"/api/work-orders/{wid}/corrections")
actions = [c["action"] for c in body["corrections"]]
check("审计含 rollback/correct/remove", {"rollback", "correct", "remove"} <= set(actions), str(actions))

# F. 摆不下：零候选 / 成对冲突
status, body = call(
    "POST",
    "/api/work-orders",
    {"base_colors": ["R", "G", "B"], "segments": [{"label": "X", "colors": ["Y", "Y"]}]},
)
ana = body["analysis"]
check("零候选摆不下", not ana["solvable"] and ana["reason_codes"][0]["code"] == "no_match")
status, body = call(
    "POST",
    "/api/work-orders",
    {
        "base_colors": ["R", "R", "G"],
        "segments": [
            {"label": "A", "colors": ["R", "R"]},
            {"label": "B", "colors": ["R", "R"]},
        ],
    },
)
ana = body["analysis"]
check("成对冲突诊断", not ana["solvable"] and ana["reason_codes"][0]["code"] == "pair_conflict")

# G. 调头
status, body = call(
    "POST",
    "/api/work-orders",
    {"base_colors": ["R", "G", "B", "Y"], "segments": [{"label": "T", "colors": ["B", "G"]}]},
)
rec = body["analysis"]["segments"][0]["recommended"]
check("调头推荐 reversed@1", rec["orientation"] == "reversed" and rec["start"] == 1)

# H. 入参校验
status, _ = call("POST", "/api/work-orders", {"base_colors": ["R"] * 81, "segments": []})
check("81 颗拒绝 422", status == 422, str(status))
status, _ = call(
    "POST",
    "/api/work-orders",
    {
        "base_colors": ["R"],
        "segments": [{"label": f"S{i}", "colors": ["R"]} for i in range(9)],
    },
)
check("9 段拒绝 422", status == 422, str(status))
status, _ = call(
    "POST",
    "/api/work-orders",
    {
        "base_colors": ["R", "G"],
        "segments": [
            {"label": "S1", "colors": ["R"]},
            {"label": "S1", "colors": ["G"]},
        ],
    },
)
check("重复编号拒绝 422", status == 422, str(status))
status, _ = call("GET", "/api/work-orders/99999")
check("不存在工单 404", status == 404, str(status))

# I. 珠料批次录入（本轮用唯一颜色/批号，脚本可对同一持久库重复运行）
suffix = uuid.uuid4().hex[:8]
cg, cr, cb, cw, cy = (f"{c}{suffix}" for c in ("G", "R", "B", "W", "Y"))
batch_g = f"G-{suffix}"
batch_r = f"R-{suffix}"
batch_b = f"B-{suffix}"
status, _ = call(
    "POST", "/api/batches", {"batch_no": batch_g, "color": cg, "stock": 3}
)
check("录入 G 批次 201", status == 201, str(status))
status, _ = call(
    "POST", "/api/batches", {"batch_no": batch_r, "color": cr, "stock": 3}
)
check("录入 R 批次 201", status == 201, str(status))
status, _ = call(
    "POST", "/api/batches", {"batch_no": batch_b, "color": cb, "stock": 5}
)
check("录入 B 批次 201", status == 201, str(status))
status, _ = call(
    "POST", "/api/batches", {"batch_no": batch_g, "color": cg, "stock": 1}
)
check("重复批号 409", status == 409, str(status))
status, _ = call(
    "POST", "/api/batches", {"batch_no": f"X-{suffix}", "color": cg, "stock": -1}
)
check("负实存 422", status == 422, str(status))

# J. 两单争料：同批共用，超出实存报缺，撤销释放后可再预留
status, body_a = call(
    "POST",
    "/api/work-orders",
    {"base_colors": [cr, cg, cb], "segments": [{"label": "S", "colors": [cb]}]},
)
wid_a = body_a["work_order"]["id"]
status, body_b = call(
    "POST",
    "/api/work-orders",
    {"base_colors": [cb, cg, cg], "segments": [{"label": "S", "colors": [cb]}]},
)
wid_b = body_b["work_order"]["id"]
status, res_a = call("POST", f"/api/work-orders/{wid_a}/reservation")
check("工单 A 预留 201", status == 201, str(status))
lines_a = {l["color"]: (l["batch_no"], l["quantity"]) for l in res_a["reservation"]["lines"]}
check(
    "A 缺 G1/R1 各取一批",
    lines_a.get(cg) == (batch_g, 1) and lines_a.get(cr) == (batch_r, 1),
    str(lines_a),
)
status, res_b = call("POST", f"/api/work-orders/{wid_b}/reservation")
check("工单 B 预留 201（同批共用）", status == 201, str(status))
lines_b = {l["color"]: (l["batch_no"], l["quantity"]) for l in res_b["reservation"]["lines"]}
check("B 用同批 G 2 颗", lines_b.get(cg) == (batch_g, 2), str(lines_b))

status, body_c = call(
    "POST",
    "/api/work-orders",
    {
        "base_colors": [cr, cg, cb],
        "segments": [
            {"label": "S", "colors": [cr]},
            {"label": "T", "colors": [cb]},
        ],
    },
)
wid_c = body_c["work_order"]["id"]
status, short = call("POST", f"/api/work-orders/{wid_c}/reservation")
check("第三单争料不足 409", status == 409, str(status))
check(
    "报缺说明最大单批剩余 0",
    short["shortage"][0]["largest_single_batch_available"] == 0,
    str(short["shortage"]),
)
status, batches = call("GET", "/api/batches")
gb = next(b for b in batches["batches"] if b["batch_no"] == batch_g)
check("G 批合计预留 3/3", gb["reserved"] == 3 and gb["remaining"] == 0, str(gb))

status, rel = call("DELETE", f"/api/work-orders/{wid_a}/reservation")
check("撤销 A 预留 200", status == 200 and rel["released"] is True, str(status))
batches = call("GET", "/api/batches")[1]["batches"]
gb = next(b for b in batches if b["batch_no"] == batch_g)
check("撤销后 G 批释放 1 颗", gb["reserved"] == 2 and gb["remaining"] == 1, str(gb))
status, again = call("POST", f"/api/work-orders/{wid_a}/reservation")
check("撤销后可重新预留 201", status == 201, str(status))
status, dup = call("POST", f"/api/work-orders/{wid_a}/reservation")
check("重复预留 200 且 reused", status == 200 and dup["reused"] is True, str(status))
check("重复预留返回同一预留", dup["reservation"]["id"] == again["reservation"]["id"])
status, short2 = call("POST", f"/api/work-orders/{wid_c}/reservation")
check("A 重新占用后 C 仍不足 409", status == 409, str(status))
status, _ = call("DELETE", f"/api/work-orders/{wid_a}/reservation")
check("再次撤销 200", status == 200, str(status))
status, res_c = call("POST", f"/api/work-orders/{wid_c}/reservation")
check("释放后 C 可预留 201", status == 201, str(status))
check(
    "C 使用同批 G1",
    {l["color"]: (l["batch_no"], l["quantity"]) for l in res_c["reservation"]["lines"]}[cg]
    == (batch_g, 1),
)
status, _ = call("DELETE", f"/api/work-orders/{wid_a}/reservation")
check("无有效预留时撤销 404", status == 404, str(status))

# K. 已有预留时更正缺料 => 退回本次变更，保留原珠段与预留
status, body_d = call(
    "POST",
    "/api/work-orders",
    {
        "base_colors": [cw, cg, cw, cb],
        "segments": [
            {"label": "S1", "colors": [cw]},
            {"label": "S2", "colors": [cg]},
        ],
    },
)
wid_d = body_d["work_order"]["id"]
call(
    "POST", "/api/batches", {"batch_no": f"D-W-{suffix}", "color": cw, "stock": 1}
)
call(
    "POST", "/api/batches", {"batch_no": f"D-B-{suffix}", "color": cb, "stock": 5}
)
status, first_d = call("POST", f"/api/work-orders/{wid_d}/reservation")
check("工单 D 首次预留 201", status == 201, str(status))
res_id = first_d["reservation"]["id"]
status, corr = call(
    "POST", f"/api/work-orders/{wid_d}/segments/S1/correct", {"colors": [cb]}
)
check("更正缺料 200 且退回", status == 200 and "rollback" in corr, str(status))
check(
    "退回保留原珠色",
    corr["rollback"]["kept_colors"] == [cw]
    and corr["rollback"]["rejected_colors"] == [cb],
)
check("退回附缺料明细", {s["color"] for s in corr["rollback"]["shortage"]} == {cw})
status, detail = call("GET", f"/api/work-orders/{wid_d}")
seg = next(s for s in detail["segments"] if s["label"] == "S1")
check("原珠段保留 pending", seg["colors"] == [cw] and seg["state"] == "pending")
status, info = call("GET", f"/api/work-orders/{wid_d}/reservation")
check("原预留保留", info["reservation"]["id"] == res_id)
check(
    "预留行未变",
    {(l["color"], l["quantity"]) for l in info["reservation"]["lines"]}
    == {(l["color"], l["quantity"]) for l in first_d["reservation"]["lines"]},
)
check(
    "留有 adjust_rollback 事件",
    info["events"][-1]["action"] == "adjust_rollback",
    str([e["action"] for e in info["events"]]),
)
status, _ = call(
    "POST",
    "/api/batches",
    {"batch_no": f"D-W2-{suffix}", "color": cw, "stock": 2},
)
check("补充 W 批次 201", status == 201, str(status))
status, corr_ok = call(
    "POST", f"/api/work-orders/{wid_d}/segments/S1/correct", {"colors": [cb]}
)
check("有效更正 200", status == 200 and "rollback" not in corr_ok, str(status))
check("有效更正后仍可解", corr_ok["solvable"] is True)
info = call("GET", f"/api/work-orders/{wid_d}/reservation")[1]
check("有效更正后预留调整", info["events"][-1]["action"] == "adjust")
check(
    "调整后 W 需 2 颗且用整批 D-W2",
    {l["color"]: (l["batch_no"], l["quantity"]) for l in info["reservation"]["lines"]}
    .get(cw)
    == (f"D-W2-{suffix}", 2),
)

# L. 摆不下 / 无缺珠 / 已接预留
status, body_e = call(
    "POST",
    "/api/work-orders",
    {"base_colors": [cr, cg], "segments": [{"label": "X", "colors": [cy]}]},
)
wid_e = body_e["work_order"]["id"]
call("POST", "/api/batches", {"batch_no": f"E-Y-{suffix}", "color": cy, "stock": 9})
status, body = call("POST", f"/api/work-orders/{wid_e}/reservation")
check("摆不下不能预留 409", status == 409, str(status))
status, body_f = call(
    "POST",
    "/api/work-orders",
    {"base_colors": [cr], "segments": [{"label": "S", "colors": [cr]}]},
)
status, res_f = call("POST", f"/api/work-orders/{body_f['work_order']['id']}/reservation")
check("无缺珠空预留 201", status == 201 and res_f["reservation"]["lines"] == [], str(status))

print(f"\n{'='*40}\n失败数: {check.failed}")
sys.exit(1 if check.failed else 0)
