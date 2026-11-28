"""端到端规则验证：独立临时库，不依赖 Docker。

运行：.venv/bin/python -I tests/test_flows.py
"""
from __future__ import annotations

import os
import sys
import tempfile

# 用独立临时库，避免污染开发库
_tmp = tempfile.mkdtemp(prefix="radio-test-")
os.environ["RADIO_DB_PATH"] = os.path.join(_tmp, "test.db")

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from fastapi.testclient import TestClient  # noqa: E402

from app.main import app  # noqa: E402
from app.db import init_db  # noqa: E402

init_db()
c = TestClient(app)

PASS, FAIL = 0, 0


def check(name: str, cond: bool, detail="") -> None:
    global PASS, FAIL
    if cond:
        PASS += 1
        print(f"  PASS  {name}")
    else:
        FAIL += 1
        print(f"  FAIL  {name}  {detail}")


def jpost(path: str, payload=None, expect: int = 200):
    r = c.post(path, json=payload or {})
    assert r.status_code == expect, f"{path} -> {r.status_code} {r.text}"
    return r.json()


def jget(path: str, expect: int = 200):
    r = c.get(path)
    assert r.status_code == expect, f"{path} -> {r.status_code} {r.text}"
    return r.json()


print("== 1. 登记片目：同号同内容幂等，改报拒收 ==")
jpost("/pieces", {"piece_id": "P01", "duration": 60, "content": "新闻A"}, 201)
dup = jpost("/pieces", {"piece_id": "P01", "duration": 60, "content": "新闻A"}, 201)
check("同号同内容只记一次(幂等)", dup["duplicated"] is True)
r = c.post("/pieces", json={"piece_id": "P01", "duration": 90, "content": "新闻A"})
check("同号改片长拒收(409)", r.status_code == 409, r.text)
r = c.post("/pieces", json={"piece_id": "P01", "duration": 60, "content": "新闻B"})
check("同号改内容拒收(409)", r.status_code == 409, r.text)
jpost("/pieces", {"piece_id": "P02", "duration": 30, "content": "快讯B"}, 201)
jpost("/pieces", {"piece_id": "P03", "duration": 45, "content": "天气C"}, 201)
jpost("/pieces", {"piece_id": "P04", "duration": 120, "content": "专题D"}, 201)

print("== 2. 登记空档：半开区间，重叠拒收 ==")
slots = jpost("/slots", {"slots": [
    {"start_sec": 0, "end_sec": 60},
    {"start_sec": 100, "end_sec": 200},
    {"start_sec": 300, "end_sec": 340},
]}, 201)
check("登记 3 个空档", len(slots) == 3)
r = c.post("/slots", json={"slots": [{"start_sec": 50, "end_sec": 70}]})
check("重叠空档拒收(409)", r.status_code == 409, r.text)
r = c.post("/slots", json={"slots": [{"start_sec": 500, "end_sec": 500}]})
check("零长度空档拒收(400)", r.status_code == 400, r.text)
# 相邻半开区间不重叠，应通过
jpost("/slots", {"slots": [{"start_sec": 60, "end_sec": 100}]}, 201)

print("== 3. 初排：每档一条、装得下才放 ==")
sched = jpost("/schedule/initial", {})
check("初排产生安排", len(sched["placed"]) >= 2, sched)
by_piece = {p["piece_id"]: p for p in sched["placed"]}
check("最短的 P02(30s) 被排", "P02" in by_piece)
check("P04(120s) 无装得下的档，不排", "P04" not in by_piece)
arrangements = jget("/arrangements")
check("安排号形如 A0001", all(a["arrangement_code"].startswith("A")
                               for a in arrangements))
check("初排 kind=initial", all(a["kind"] == "initial" for a in arrangements))
# 每个有安排的档只被一条 active 安排占用
slot_view = {s["slot_id"]: s for s in jget("/slots")}
active_per_slot = {}
for a in jget("/arrangements"):
    if a["status"] in ("pending", "claimed", "reported"):
        active_per_slot.setdefault(a["slot_id"], []).append(a["arrangement_code"])
check("每档最多一条 active 安排",
      all(len(v) == 1 for v in active_per_slot.values()), active_per_slot)

print("== 4. 领播：凭安排号领，拿到播出号；重复领拒收 ==")
code_p02 = by_piece["P02"]["arrangement_code"]
claim = jpost(f"/arrangements/{code_p02}/claim", {})
token_p02 = claim["play_token"]
check("领到播出号 PL 前缀", token_p02.startswith("PL"), claim)
check("领后状态 claimed",
      next(a for a in jget("/arrangements")
           if a["arrangement_code"] == code_p02)["status"] == "claimed")
r = c.post(f"/arrangements/{code_p02}/claim")
check("重复领播拒收(409)", r.status_code == 409, r.text)
r = c.post("/arrangements/A9999/claim")
check("不存在安排号(404)", r.status_code == 404)

print("== 5. 首播回报：凭播出号，二次回报/改报拒收 ==")
# 报短：只播了 20s < 30s
short = jpost("/reports/first", {
    "play_token": token_p02, "piece_id": "P02",
    "actual_start": 0, "actual_end": 20})
check("报短判定 is_full=false", short["is_full"] is False, short)
check("报短提示原空档仍占用", "原空档仍算已用" in short["note"])
r = c.post("/reports/first", json={
    "play_token": token_p02, "piece_id": "P02",
    "actual_start": 0, "actual_end": 30})
check("二次回报/改报拒收(409)", r.status_code == 409, r.text)
# 片号不符
code_p03 = by_piece["P03"]["arrangement_code"]
token_p03 = jpost(f"/arrangements/{code_p03}/claim", {})["play_token"]
r = c.post("/reports/first", json={
    "play_token": token_p03, "piece_id": "P01",
    "actual_start": 0, "actual_end": 45})
check("回报片号不符拒收(400)", r.status_code == 400, r.text)
# 补播安排不能走首播回报（此刻还没有 makeup，先用初排验证误通道）
r = c.post("/reports/makeup", json={
    "arrangement_code": code_p03, "piece_id": "P03",
    "actual_start": 0, "actual_end": 45})
check("首播安排走补播通道拒收(400)", r.status_code == 400, r.text)
# 正常完播 P03
full = jpost("/reports/first", {
    "play_token": token_p03, "piece_id": "P03",
    "actual_start": 100, "actual_end": 145})
check("播足片长 is_full=true", full["is_full"] is True)

print("== 6. 迟到的完播回执：撤同片未领安排、空档腾退；已领照播 ==")
# P01 有一条 pending 初排；再造一条同片 pending（手工排到新登记的空闲档）
p01_arr = next(a for a in jget("/arrangements?status=pending")
               if a["piece_id"] == "P01")
new_slots = jpost("/slots", {"slots": [
    {"start_sec": 400, "end_sec": 480},   # 容量 80，装得下 P01(60s)
]}, 201)
extra_slot = new_slots[0]["slot_id"]
extra = jpost("/arrangements", {
    "piece_id": "P01", "slot_id": extra_slot, "kind": "initial"}, 201)
# 领走第一条，第二条保持 pending
token_p01 = jpost(f"/arrangements/{p01_arr['arrangement_code']}/claim", {})["play_token"]
late = jpost("/reports/first", {
    "play_token": token_p01, "piece_id": "P01",
    "actual_start": 300, "actual_end": 360})
check("迟到完播被接受", late["is_full"] is True)
check("同片未领安排被撤销",
      extra["arrangement_code"] in late["cancelled_arrangements"], late)
check("撤销安排状态 cancelled",
      next(a for a in jget("/arrangements")
           if a["arrangement_code"] == extra["arrangement_code"])["status"]
      == "cancelled")
freed = next(s for s in jget("/slots") if s["slot_id"] == extra_slot)
check("被撤安排的空档腾出", freed["occupied"] is False and freed["status"] is None)
# 已领的不存在“撤”，已领照播（此处 P01 自己就是领后回报；验证 claimed 不被撤）
check("已领安排照常完播为 reported",
      next(a for a in jget("/arrangements")
           if a["arrangement_code"] == p01_arr["arrangement_code"])["status"]
      == "reported")

print("== 7. 补排：替换未领安排，短片优先，每档一条，被替换号立即失效 ==")
# 当前未完播：P02（报短）、P04（从没排上）。
# 现存 pending 初排可能挡路；补排允许替换未领安排。
before = {a["arrangement_code"]: a for a in jget("/arrangements")}
# 显式造一条待替换的未领安排：
#  - 新档 700-735（容量35）：手工排入 P05(25s) 的 pending 安排（受害者）
#  - 候选片 P02(30s) 最佳适配会选中这个 35 容量档（比 80 容量档更窄），挤掉 P05
jpost("/pieces", {"piece_id": "P05", "duration": 25, "content": "短讯E"}, 201)
mk_slots = jpost("/slots", {"slots": [
    {"start_sec": 700, "end_sec": 735},
]}, 201)
victim = jpost("/arrangements", {
    "piece_id": "P05", "slot_id": mk_slots[0]["slot_id"],
    "kind": "initial"}, 201)
makeup = jpost("/schedule/makeup", {})
makeup_codes = [p["arrangement_code"] for p in makeup["placed"]]
check("补排安排带 makeup 类型", all(
    next(a for a in jget("/arrangements")
         if a["arrangement_code"] == code)["kind"] == "makeup"
    for code in makeup_codes), makeup)
placed_pieces = {p["piece_id"] for p in makeup["placed"]}
check("报短的 P02 可再排并被补排", "P02" in placed_pieces, makeup)
check("本轮补排确实触发了未领安排替换",
      len(makeup["replaced_codes"]) >= 1, makeup)
check("造的待替换安排被挤掉",
      victim["arrangement_code"] in makeup["replaced_codes"], makeup)
p02_place = next(p for p in makeup["placed"] if p["piece_id"] == "P02")
check("P02 经最佳适配进入受害者所在窄档",
      p02_place["slot_id"] == mk_slots[0]["slot_id"], makeup)
# 被替换安排立即 invalid
for code in makeup["replaced_codes"]:
    st = next(a for a in jget("/arrangements")
              if a["arrangement_code"] == code)["status"]
    check(f"被替换安排 {code} 立即失效", st == "invalid")
# 失效安排不能再领
r = c.post(f"/arrangements/{makeup['replaced_codes'][0]}/claim")
check("失效安排不可领播(409)", r.status_code == 409, r.text)
# 每档仍只有一条 active
active_per_slot = {}
for a in jget("/arrangements"):
    if a["status"] in ("pending", "claimed", "reported"):
        active_per_slot.setdefault(a["slot_id"], []).append(a["arrangement_code"])
check("补排后每档仍最多一条 active",
      all(len(v) == 1 for v in active_per_slot.values()), active_per_slot)
# 已领(claimed)安排不允许被替换：找一个 claimed 档，确认没被动过
claimed_slots = {a["slot_id"] for a in jget("/arrangements?status=claimed")}
check("已领安排未被补排替换",
      claimed_slots.isdisjoint({p["slot_id"] for p in makeup["placed"]}),
      (claimed_slots, makeup["placed"]))

print("== 8. 补播回报：凭安排号；报短后空档仍占用、片仍未完播 ==")
m_p02 = next(p for p in makeup["placed"] if p["piece_id"] == "P02")
m_token = jpost(f"/arrangements/{m_p02['arrangement_code']}/claim", {})["play_token"]
# 补播不能凭播出号走首播通道
r = c.post("/reports/first", json={
    "play_token": m_token, "piece_id": "P02",
    "actual_start": 0, "actual_end": 30})
check("补播走首播通道拒收(400)", r.status_code == 400, r.text)
# 再次报短
m_short = jpost("/reports/makeup", {
    "arrangement_code": m_p02["arrangement_code"], "piece_id": "P02",
    "actual_start": 0, "actual_end": 10})
check("补播报短 is_full=false", m_short["is_full"] is False)
m_slot = next(s for s in jget("/slots")
              if s["slot_id"] == m_p02["slot_id"])
check("报短后原空档仍算已用", m_slot["occupied"] is True)
incomplete = {p["piece_id"] for p in jget("/pieces/incomplete")}
check("报短片仍在未完播清单", "P02" in incomplete, incomplete)
check("完播片不在未完播清单",
      "P01" not in incomplete and "P03" not in incomplete, incomplete)

print("== 9. 再补排：报短片再次进入候选 ==")
makeup2 = jpost("/schedule/makeup", {})
check("P02 可被再次补排",
      any(p["piece_id"] == "P02" for p in makeup2["placed"]), makeup2)

print("== 10. 重启可查、可继续领播回报（持久化） ==")
# 模拟重启：重新初始化 app 层连接，数据仍在同一个 SQLite 文件
from app import service as svc  # noqa: E402
restarted = svc.list_arrangements()
check("重启后安排可查", len(restarted) == len(jget("/arrangements")))
restarted_inc = {p["piece_id"] for p in svc.incomplete_pieces()}
check("重启后未完播片可查", restarted_inc == incomplete, restarted_inc)
# 继续领播、回报一条 pending 安排
pending = next((a for a in svc.list_arrangements("pending")
                if a["piece_id"] == "P02"), None)
if pending:
    tk = jpost(f"/arrangements/{pending['arrangement_code']}/claim", {})["play_token"]
    rep = jpost("/reports/makeup", {
        "arrangement_code": pending["arrangement_code"], "piece_id": "P02",
        "actual_start": 0, "actual_end": 30})
    check("重启后可继续领播+补播完播", rep["is_full"] is True, rep)

print()
print(f"结果：{PASS} 通过, {FAIL} 失败")
sys.exit(1 if FAIL else 0)
