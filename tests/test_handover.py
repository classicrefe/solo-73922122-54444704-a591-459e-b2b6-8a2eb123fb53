"""播出交接单专项验证：归单、续签补单、并发与持久化。

运行：.venv/bin/python -I tests/test_handover.py
"""
from __future__ import annotations

import os
import sys
import tempfile
import threading

_tmp = tempfile.mkdtemp(prefix="radio-test-handover-")
os.environ["RADIO_DB_PATH"] = os.path.join(_tmp, "test.db")
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from fastapi.testclient import TestClient  # noqa: E402

from app.main import app  # noqa: E402
from app.db import init_db  # noqa: E402

init_db()
c = TestClient(app)
PASS = FAIL = 0


def check(name, cond, detail=""):
    global PASS, FAIL
    if cond:
        PASS += 1
        print(f"  PASS  {name}")
    else:
        FAIL += 1
        print(f"  FAIL  {name}  {detail}")


def post(path, payload=None, expect=None):
    r = c.post(path, json=payload if payload is not None else {})
    if expect is not None:
        assert r.status_code == expect, f"{path} -> {r.status_code} {r.text}"
    else:
        assert 200 <= r.status_code < 300, f"{path} -> {r.status_code} {r.text}"
    return r.json()


def get(path, expect=200):
    r = c.get(path)
    assert r.status_code == expect, f"{path} -> {r.status_code} {r.text}"
    return r.json()


def make_report(piece_id, duration, slot_span, play_span):
    """登记片/档 -> 手工排 -> 领播 -> 首播回报，返回 (安排号, 回报体)。"""
    post("/pieces", {"piece_id": piece_id, "duration": duration,
                     "content": piece_id})
    slots = post("/slots", {"slots": [{"start_sec": slot_span[0],
                                       "end_sec": slot_span[1]}]})
    arr = post("/arrangements", {"piece_id": piece_id,
                                 "slot_id": slots[0]["slot_id"],
                                 "kind": "initial"})
    token = post(f"/arrangements/{arr['arrangement_code']}/claim")["play_token"]
    rep = post("/reports/first", {
        "play_token": token, "piece_id": piece_id,
        "actual_start": play_span[0], "actual_end": play_span[1]})
    return arr["arrangement_code"], rep


def as_makeup(piece_id, duration, slot_span, play_span):
    """首播报短取得 makeup 安排，再走补播回报。"""
    post("/pieces", {"piece_id": piece_id, "duration": duration,
                     "content": piece_id})
    slots = post("/slots", {"slots": [{"start_sec": slot_span[0],
                                       "end_sec": slot_span[1]}]})
    arr = post("/arrangements", {"piece_id": piece_id,
                                 "slot_id": slots[0]["slot_id"],
                                 "kind": "makeup"})
    post(f"/arrangements/{arr['arrangement_code']}/claim")
    rep = post("/reports/makeup", {
        "arrangement_code": arr["arrangement_code"], "piece_id": piece_id,
        "actual_start": play_span[0], "actual_end": play_span[1]})
    return arr["arrangement_code"], rep


print("== 1. 原单可以为空；时段左闭右开 ==")
empty = post("/handovers", {"start_sec": 0, "end_sec": 100,
                            "operator": "值班甲"}, 201)
check("空时段也能签原单", empty["row_count"] == 0 and empty["created"] is True,
      empty)
check("单号形如 H0001", empty["sheet_no"].startswith("H"), empty)
check("原单 sequence=1 且非补单",
      empty["sequence"] == 1 and empty["is_supplement"] is False)
h_empty = get(f"/handovers/{empty['sheet_no']}")
check("凭单号可查原单", h_empty["rows"] == [] and h_empty["operator"] == "值班甲")

r = c.post("/handovers", json={"start_sec": 100, "end_sec": 100})
check("零长度时段拒收(400)", r.status_code == 400, r.text)
r = c.post("/handovers", json={"start_sec": -1, "end_sec": 10})
check("负起始秒拒收(422)", r.status_code == 422, r.text)

print("== 2. 首播与补播按实播时间入单，报短也记 ==")
a1, _ = make_report("P01", 60, (100, 200), (100, 160))     # 首播完播
a2, _ = as_makeup("P02", 60, (200, 300), (200, 230))       # 补播报短
a3, _ = make_report("P03", 60, (300, 400), (300, 360))     # 首播完播，留给后段
sheet1 = post("/handovers", {"start_sec": 100, "end_sec": 300,
                             "operator": "值班乙"}, 201)
check("本段收齐 2 条（首播+补播）", sheet1["row_count"] == 2, sheet1)
by_code = {row["arrangement_code"]: row for row in sheet1["rows"]}
check("首播行含安排号/片号/实播起止",
      by_code[a1]["piece_id"] == "P01"
      and by_code[a1]["actual_start"] == 100
      and by_code[a1]["actual_end"] == 160, by_code.get(a1))
check("补播报短也入单",
      by_code[a2]["report_kind"] == "makeup"
      and by_code[a2]["is_full"] is False
      and by_code[a2]["actual_end"] - by_code[a2]["actual_start"] == 30,
      by_code.get(a2))
check("相邻后段安排 300 起未混入", a3 not in by_code, by_code)

print("== 3. 重叠时段退回；相邻半开区间可签 ==")
for label, (s, e) in {
    "部分重叠": (250, 350),
    "完全包含": (50, 350),
    "被包含": (150, 200),
    "同起点不同终点": (100, 301),
}.items():
    rr = c.post("/handovers", json={"start_sec": s, "end_sec": e})
    check(f"{label}拒收(409)", rr.status_code == 409,
          f"{rr.status_code} {rr.text}")
adjacent = post("/handovers", {"start_sec": 300, "end_sec": 400}, 201)
check("相邻半开区间 [300,400) 可签", adjacent["row_count"] == 1
      and adjacent["rows"][0]["arrangement_code"] == a3, adjacent)

print("== 4. 同起止秒才算续签；无新增不发补单 ==")
again = c.post("/handovers", json={"start_sec": 100, "end_sec": 300})
check("同段无新增返回 200", again.status_code == 200, again.text)
again_body = again.json()
check("无新增不新建补单",
      again_body["created"] is False and again_body["sheet_no"]
      == sheet1["sheet_no"], again_body)
check("无新增 new_row_count=0", again_body["new_row_count"] == 0)
all_sheets = get("/handovers?start_sec=100&end_sec=300")
check("该段仍只有 1 张单", len(all_sheets) == 1, all_sheets)

print("== 5. 签发后才到的回报：续签补单只收新增 ==")
a4, _ = make_report("P04", 10, (400, 500), (120, 130))  # 落在首段内
late = post("/handovers", {"start_sec": 100, "end_sec": 300,
                           "operator": "值班丙"}, 201)
check("有新增才发补单", late["created"] is True and late["is_supplement"], late)
check("补单关联原单号", late["parent_sheet_no"] == sheet1["sheet_no"], late)
check("补单收且仅收 1 条新增", late["row_count"] == 1
      and late["rows"][0]["arrangement_code"] == a4, late)
check("补单 sequence=2", late["sequence"] == 2, late)
old = get(f"/handovers/{sheet1['sheet_no']}")
check("原单明细不被后续回报改写", old["row_count"] == 2, old)

a5, _ = make_report("P05", 10, (500, 600), (290, 310))  # 跨 300 边界
late2 = post("/handovers", {"start_sec": 100, "end_sec": 300}, 201)
check("第二次续签仍关联原单",
      late2["parent_sheet_no"] == sheet1["sheet_no"], late2)
check("第二次续签 previous 指向上一张补单",
      late2["previous_sheet_no"] == late["sheet_no"], late2)
check("第二次续签 sequence=3 且只收跨段新回报",
      late2["sequence"] == 3 and late2["row_count"] == 1
      and late2["rows"][0]["arrangement_code"] == a5, late2)
check("跨段回报按本段裁剪止秒", late2["rows"][0]["actual_start"] == 290
      and late2["rows"][0]["actual_end"] == 300, late2["rows"][0])
# 相邻段签发时收同一条跨段回报的右半段
adj2 = post("/handovers", {"start_sec": 300, "end_sec": 400}, 201)
check("相邻段收到跨段回报右半段",
      adj2["row_count"] == 1 and adj2["rows"][0]["arrangement_code"] == a5
      and adj2["rows"][0]["actual_start"] == 300
      and adj2["rows"][0]["actual_end"] == 310, adj2)
check("跨段回报在相邻段是补单",
      adj2["is_supplement"] is True
      and adj2["parent_sheet_no"] == adjacent["sheet_no"], adj2)

print("== 6. 同一时段并发签发不重复收录 ==")
a6, _ = make_report("P06", 10, (600, 700), (650, 660))
results = []


def issue_same_period():
    r = c.post("/handovers", json={"start_sec": 600, "end_sec": 1000})
    results.append((r.status_code, r.json().get("sheet_no")))


threads = [threading.Thread(target=issue_same_period) for _ in range(8)]
for th in threads:
    th.start()
for th in threads:
    th.join()
codes = [code for code, _ in results]
check("并发签发均成功（首次 201，其余无新增 200）",
      codes.count(201) == 1 and codes.count(200) == 7, results)
sheet_nos = {no for _, no in results}
check("并发只产生一张原单", len(sheet_nos) == 1, sheet_nos)
only = get(f"/handovers/{next(iter(sheet_nos))}")
check("并发单只收录一份回报", only["row_count"] == 1
      and only["rows"][0]["arrangement_code"] == a6, only)
chain = get("/handovers?start_sec=600&end_sec=1000")
check("并发后该段仍只有一张单", len(chain) == 1, chain)

print("== 7. 整理明细时仍可回报：签发后才到者留待续签 ==")
a7, _ = make_report("P07", 10, (1100, 1200), (1150, 1160))
# 先在签发事务之外落一条，再签发；签发成功后立刻再落一条（模拟迟到）
a8, _ = make_report("P08", 10, (1200, 1300), (1210, 1220))
first = post("/handovers", {"start_sec": 1100, "end_sec": 1300}, 201)
check("签发收齐此刻已落库的 2 条", first["row_count"] == 2
      and {r["arrangement_code"] for r in first["rows"]} == {a7, a8}, first)
a9, _ = make_report("P09", 10, (1300, 1400), (1250, 1260))
still = get(f"/handovers/{first['sheet_no']}")
check("签发后到达的回报不改已签明细", still["row_count"] == 2, still)
retry = post("/handovers", {"start_sec": 1100, "end_sec": 1300}, 201)
check("迟到回报在续签中补入",
      retry["row_count"] == 1
      and retry["rows"][0]["arrangement_code"] == a9
      and retry["parent_sheet_no"] == first["sheet_no"], retry)

print("== 8. 重启后按单号原样可查 ==")
# 重新初始化服务层连接（同一 SQLite 文件），模拟进程重启
from app import service as svc  # noqa: E402
import app.db as dbmod  # noqa: E402
dbmod.init_db()
restarted = svc.get_handover(retry["sheet_no"])
check("重启后补单明细原样",
      restarted["rows"] == retry["rows"]
      and restarted["sheet_no"] == retry["sheet_no"]
      and restarted["parent_sheet_no"] == first["sheet_no"], restarted)
restarted_first = svc.get_handover(first["sheet_no"])
check("重启后原单明细原样", restarted_first["rows"] == first["rows"],
      restarted_first)
check("重启后仍可继续续签",
      svc.issue_handover(1100, 1300)["created"] is False)

print("== 9. 整理明细时并发送达的回报不丢不重 ==")
# 预先备好 24 条落在 [2000,2400) 内的待回报安排
reporters = []
for i in range(24):
    pid = f"R{i:02d}"
    post("/pieces", {"piece_id": pid, "duration": 5, "content": pid})
    sid = post("/slots", {"slots": [
        {"start_sec": 2000 + i * 10, "end_sec": 2000 + i * 10 + 8}]})[0]["slot_id"]
    arr = post("/arrangements", {"piece_id": pid, "slot_id": sid,
                                 "kind": "initial"})
    tok = post(f"/arrangements/{arr['arrangement_code']}/claim")["play_token"]
    reporters.append((arr["arrangement_code"], pid, tok,
                      2000 + i * 10, 2000 + i * 10 + 5))

issue_results = []


def issue_loop():
    for _ in range(6):
        r = c.post("/handovers", json={"start_sec": 2000, "end_sec": 2400})
        issue_results.append(r.status_code)
        issue_results.append(r.json().get("sheet_no"))


def report_one(item):
    code, pid, tok, a, b = item
    c.post("/reports/first", json={"play_token": tok, "piece_id": pid,
                                   "actual_start": a, "actual_end": b})


threads = [threading.Thread(target=issue_loop) for _ in range(4)]
threads += [threading.Thread(target=report_one, args=(it,))
            for it in reporters]
for th in threads:
    th.start()
for th in threads:
    th.join()
# 收尾：把并发结束后才落库的回报补进续签
post("/handovers", {"start_sec": 2000, "end_sec": 2400})
chain_sheets = get("/handovers?start_sec=2000&end_sec=2400")
all_arr_ids = []
for s in chain_sheets:
    detail = get(f"/handovers/{s['sheet_no']}")
    all_arr_ids += [r["arrangement_code"] for r in detail["rows"]]
check("并发回报全部入单且不重复", sorted(all_arr_ids)
      == sorted(code for code, *_ in reporters),
      (len(all_arr_ids), len(set(all_arr_ids))))
check("并发签发全程无失败", all(code in (200, 201)
      for code in issue_results[::2]), issue_results)
check("该段续签链只有一张原单",
      sum(1 for s in chain_sheets if not s["is_supplement"]) == 1,
      chain_sheets)

print("== 10. /docs 与 OpenAPI 暴露交接单接口 ==")
openapi = get("/openapi.json")
check("OpenAPI 含 POST /handovers", "/handovers" in openapi["paths"])
check("OpenAPI 含 GET /handovers/{sheet_no}",
      "/handovers/{sheet_no}" in openapi["paths"])
check("/docs 可打开", c.get("/docs").status_code == 200)

print()
print(f"结果：{PASS} 通过, {FAIL} 失败")
sys.exit(1 if FAIL else 0)
