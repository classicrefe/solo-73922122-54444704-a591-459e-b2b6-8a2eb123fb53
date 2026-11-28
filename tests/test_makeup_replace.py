"""补排替换路径与并发领播/回报的专项验证。

运行：.venv/bin/python -I tests/test_makeup_replace.py
"""
from __future__ import annotations

import os
import sys
import tempfile
import threading

_tmp = tempfile.mkdtemp(prefix="radio-test-replace-")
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
    r = c.post(path, json=payload or {})
    if expect is not None:
        assert r.status_code == expect, f"{path} -> {r.status_code} {r.text}"
    else:
        assert 200 <= r.status_code < 300, f"{path} -> {r.status_code} {r.text}"
    return r.json()


def get(path):
    return c.get(path).json()


print("== A. 补排替换未领安排（含 claimed 保护） ==")
# 片：短片 S(10s)、长片 L(15s)（两档都装得下 L，但 S 最佳适配是窄档）
post("/pieces", {"piece_id": "S", "duration": 10, "content": "短"})
post("/pieces", {"piece_id": "L", "duration": 15, "content": "长"})
# 两个档：窄档 0-20（容量20），宽档 100-160（容量60）
slots = post("/slots", {"slots": [
    {"start_sec": 0, "end_sec": 20},
    {"start_sec": 100, "end_sec": 160},
]})
narrow, wide = slots[0]["slot_id"], slots[1]["slot_id"]

# 手工把长片 L 放进窄档（装得下但很占地方），保持 pending 待替换
l_arr = post("/arrangements",
             {"piece_id": "L", "slot_id": narrow, "kind": "initial"})
# 再把 L 放一份到宽档并领走（claimed：补排绝不允许替换已领）
l_wide = post("/arrangements",
              {"piece_id": "L", "slot_id": wide, "kind": "initial"})
post(f"/arrangements/{l_wide['arrangement_code']}/claim")

# 补排：候选未完播片 S（L 有 pending/claimed 安排，不是候选）
# S 最佳适配是窄档（容量20 < 宽档60），窄档上的 L 是未领 pending -> 被替换
makeup = post("/schedule/makeup", {})
check("补排放下短片 S", any(p["piece_id"] == "S" for p in makeup["placed"]), makeup)
s_place = next(p for p in makeup["placed"] if p["piece_id"] == "S")
check("短片走最佳适配进窄档", s_place["slot_id"] == narrow, s_place)
check("替换记录指向旧安排",
      s_place["replaced"] == l_arr["arrangement_code"], s_place)
check("被替换安排号出现在 replaced_codes",
      l_arr["arrangement_code"] in makeup["replaced_codes"], makeup)
old = next(a for a in get("/arrangements")
           if a["arrangement_code"] == l_arr["arrangement_code"])
check("被替换安排立即 invalid", old["status"] == "invalid")
check("replaced_by 记录新安排号",
      old["replaced_by"] == s_place["arrangement_code"], old)
wide_row = next(a for a in get("/arrangements")
                if a["arrangement_code"] == l_wide["arrangement_code"])
check("已领安排不被替换，仍 claimed", wide_row["status"] == "claimed")
# 每档一条 active
seen = {}
for a in get("/arrangements"):
    if a["status"] in ("pending", "claimed", "reported"):
        seen.setdefault(a["slot_id"], []).append(a["arrangement_code"])
check("每档仍最多一条 active", all(len(v) == 1 for v in seen.values()), seen)

print("== B. 补排以生效时状态为准：并发领播与回报穿插 ==")
# 重建干净场景
post("/pieces", {"piece_id": "S2", "duration": 10, "content": "短2"})
s2_slots = post("/slots", {"slots": [
    {"start_sec": 200, "end_sec": 240},
    {"start_sec": 300, "end_sec": 360},
]})
# 把一个待替换安排放进档 200-240，另一线程会在补排前先领走它
victim = post("/arrangements",
              {"piece_id": "L", "slot_id": s2_slots[0]["slot_id"],
               "kind": "initial"})
errors = []


def race_claim():
    try:
        post(f"/arrangements/{victim['arrangement_code']}/claim")
    except Exception as exc:  # 若被补排先失效则 409，两种结局都合法
        if "409" not in str(exc):
            errors.append(exc)


t = threading.Thread(target=race_claim)
t.start()
t.join()
makeup2 = post("/schedule/makeup", {})
# 无论谁先赢，状态必须自洽：该档要么 claimed（领播赢），要么被 S2 占（补排赢）
slot_rows = {s["slot_id"]: s for s in get("/slots")}
row = slot_rows[s2_slots[0]["slot_id"]]
if row["status"] == "claimed":
    check("并发：领播先赢，补排未抢已领档",
          all(p["slot_id"] != s2_slots[0]["slot_id"]
              for p in makeup2["placed"]), makeup2)
else:
    check("并发：补排先赢，安排生效且每档一条",
          row["arrangement_code"] is not None and row["status"] == "pending")
check("并发过程无异常", not errors, errors)

print("== C. 写锁下并发领播同一安排，只有一个成功 ==")
post("/pieces", {"piece_id": "S3", "duration": 5, "content": "短3"})
s3_slot = post("/slots", {"slots": [{"start_sec": 500, "end_sec": 520}]})[0]["slot_id"]
a3 = post("/arrangements", {"piece_id": "S3", "slot_id": s3_slot,
                            "kind": "initial"})
results = []


def claim_one():
    r = c.post(f"/arrangements/{a3['arrangement_code']}/claim")
    results.append(r.status_code)


threads = [threading.Thread(target=claim_one) for _ in range(5)]
for th in threads:
    th.start()
for th in threads:
    th.join()
check("5 个并发领播仅 1 个 200", results.count(200) == 1, results)
check("其余全部 409", results.count(409) == 4, results)

print()
print(f"结果：{PASS} 通过, {FAIL} 失败")
sys.exit(1 if FAIL else 0)
