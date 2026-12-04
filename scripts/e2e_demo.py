"""针对运行中服务的端到端回归脚本：python scripts/e2e_demo.py"""
import json
import sys
import urllib.error
import urllib.request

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

print(f"\n{'='*40}\n失败数: {check.failed}")
sys.exit(1 if check.failed else 0)
