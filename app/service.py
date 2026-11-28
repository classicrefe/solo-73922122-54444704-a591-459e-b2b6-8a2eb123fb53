"""Domain rules: registration, scheduling, claiming and play reports."""
from __future__ import annotations

import uuid
from typing import Any, Optional

from fastapi import HTTPException

from .db import read_conn, write_conn

ACTIVE_STATUSES = ("pending", "claimed", "reported")  # 仍占空档的安排状态


# ---------------------------------------------------------------- helpers

def _row_to_arrangement(row) -> dict[str, Any]:
    return {
        "arrangement_code": row["code"],
        "piece_id": row["piece_id"],
        "slot_id": row["slot_id"],
        "kind": row["kind"],
        "status": row["status"],
        "play_token": row["play_token"],
        "report_kind": row["report_kind"],
        "actual_start": row["actual_start"],
        "actual_end": row["actual_end"],
        "is_full": None if row["is_full"] is None else bool(row["is_full"]),
        "replaced_by": row["replaced_by"],
        "created_at": row["created_at"],
        "reported_at": row["reported_at"],
    }


def _get_piece(conn, piece_id: str):
    row = conn.execute(
        "SELECT * FROM pieces WHERE piece_id = ?", (piece_id,)
    ).fetchone()
    if row is None:
        raise HTTPException(404, f"片号 {piece_id} 未登记")
    return row


def _get_slot(conn, slot_id: int):
    row = conn.execute("SELECT * FROM slots WHERE id = ?", (slot_id,)).fetchone()
    if row is None:
        raise HTTPException(404, f"空档 {slot_id} 不存在")
    return row


def _slot_active_arrangement(conn, slot_id: int):
    return conn.execute(
        "SELECT * FROM arrangements WHERE slot_id = ? AND status IN (?, ?, ?)",
        (slot_id, *ACTIVE_STATUSES),
    ).fetchone()


def _new_play_token(conn) -> str:
    while True:
        token = "PL" + uuid.uuid4().hex[:12]
        if conn.execute(
            "SELECT 1 FROM arrangements WHERE play_token = ?", (token,)
        ).fetchone() is None:
            return token


# ---------------------------------------------------------------- registration

def register_piece(piece_id: str, duration: int, content: str) -> dict[str, Any]:
    with write_conn() as conn:
        existing = conn.execute(
            "SELECT * FROM pieces WHERE piece_id = ?", (piece_id,)
        ).fetchone()
        if existing is not None:
            # 同号同内容只记一次（幂等）；改内容/片长一律拒收
            if existing["content"] != content or existing["duration"] != duration:
                raise HTTPException(
                    409,
                    f"片号 {piece_id} 已登记且内容/片长不同，改报拒收",
                )
            return {"piece_id": piece_id, "duration": duration,
                    "content": content, "duplicated": True}
        conn.execute(
            "INSERT INTO pieces (piece_id, duration, content) VALUES (?, ?, ?)",
            (piece_id, duration, content),
        )
        return {"piece_id": piece_id, "duration": duration,
                "content": content, "duplicated": False}


def register_slots(slots: list[tuple[int, int]]) -> list[dict[str, Any]]:
    created: list[dict[str, Any]] = []
    with write_conn() as conn:
        existing = conn.execute(
            "SELECT start_sec, end_sec FROM slots"
        ).fetchall()
        # 半开区间 [start, end) 互不重叠；新旧一起校验
        intervals = [(r["start_sec"], r["end_sec"]) for r in existing]
        for start_sec, end_sec in slots:
            if end_sec <= start_sec:
                raise HTTPException(400, f"非法空档 [{start_sec},{end_sec})")
            for s, e in intervals:
                if start_sec < e and s < end_sec:
                    raise HTTPException(
                        409,
                        f"空档 [{start_sec},{end_sec}) 与已登记空档 [{s},{e}) 重叠",
                    )
            cur = conn.execute(
                "INSERT INTO slots (start_sec, end_sec) VALUES (?, ?)",
                (start_sec, end_sec),
            )
            intervals.append((start_sec, end_sec))
            created.append({"slot_id": cur.lastrowid,
                            "start_sec": start_sec, "end_sec": end_sec})
    return created


# ---------------------------------------------------------------- scheduling

def _candidate_pieces(conn):
    """未完播、且没有 pending/claimed 安排的片（报短后的片可再排）。"""
    return conn.execute(
        """
        SELECT p.* FROM pieces p
        WHERE NOT EXISTS (
            SELECT 1 FROM arrangements a
            WHERE a.piece_id = p.piece_id AND a.is_full = 1
        )
        AND NOT EXISTS (
            SELECT 1 FROM arrangements a
            WHERE a.piece_id = p.piece_id AND a.status IN ('pending','claimed')
        )
        ORDER BY p.duration ASC, p.piece_id ASC
        """
    ).fetchall()


def _schedule(conn, kind: str, allow_replace: bool) -> dict[str, Any]:
    pieces = _candidate_pieces(conn)

    free_slots: list = []
    replaceable: dict[int, Any] = {}  # slot_id -> 现存 pending 安排行
    for slot in conn.execute("SELECT * FROM slots ORDER BY id").fetchall():
        active = conn.execute(
            "SELECT * FROM arrangements WHERE slot_id = ? AND status IN (?, ?, ?)",
            (slot["id"], *ACTIVE_STATUSES),
        ).fetchall()
        if not active:
            free_slots.append(slot)
        elif (allow_replace and len(active) == 1
              and active[0]["status"] == "pending"):
            replaceable[slot["id"]] = active[0]

    # 可选档池：空挡 + 仅被未领安排占用的档；短片优先，最佳适配（最小能装下的档）
    pool = {s["id"]: s for s in free_slots}
    pool.update({sid: conn.execute("SELECT * FROM slots WHERE id = ?",
                                   (sid,)).fetchone()
                 for sid in replaceable})
    available = set(pool.keys())
    placed: list[dict[str, Any]] = []
    replaced_codes: list[str] = []
    replaced_by: dict[str, str] = {}

    for piece in pieces:
        fits = [sid for sid in available
                if pool[sid]["end_sec"] - pool[sid]["start_sec"]
                >= piece["duration"]]
        if not fits:
            continue
        # 最佳适配：容量最小（同宽按 slot_id 稳定排序）
        chosen = min(fits, key=lambda sid: (
            pool[sid]["end_sec"] - pool[sid]["start_sec"], sid))
        available.discard(chosen)

        old = replaceable.get(chosen)
        if old is not None:
            replaced_codes.append(old["code"])

        arr_id = conn.execute(
            "INSERT INTO arrangements (code, piece_id, slot_id, kind) "
            "VALUES ('A' || printf('%04d', ?), ?, ?, ?)",
            (_next_arrangement_id(conn), piece["piece_id"], chosen, kind),
        ).lastrowid
        code = f"A{arr_id:04d}"
        conn.execute("UPDATE arrangements SET code = ? WHERE id = ?",
                     (code, arr_id))
        if old is not None:
            replaced_by[old["code"]] = code
        placed.append({"arrangement_code": code,
                       "piece_id": piece["piece_id"],
                       "slot_id": chosen,
                       "replaced": old["code"] if old else None})

    # 被替换的未领安排立即失效（新安排已建好，这里统一置 invalid）
    for old_code, new_code in replaced_by.items():
        conn.execute(
            "UPDATE arrangements SET status = 'invalid', replaced_by = ? "
            "WHERE code = ? AND status = 'pending'",
            (new_code, old_code),
        )
    return {"kind": kind, "placed": placed,
            "replaced_codes": replaced_codes}


def _next_arrangement_id(conn) -> int:
    return (conn.execute(
        "SELECT COALESCE(MAX(id), 0) + 1 FROM arrangements").fetchone()[0])


def run_initial_schedule() -> dict[str, Any]:
    with write_conn() as conn:
        return _schedule(conn, kind="initial", allow_replace=False)


def run_makeup_schedule() -> dict[str, Any]:
    with write_conn() as conn:
        return _schedule(conn, kind="makeup", allow_replace=True)


def manual_arrange(piece_id: str, slot_id: int, kind: str) -> dict[str, Any]:
    with write_conn() as conn:
        piece = _get_piece(conn, piece_id)
        _get_slot(conn, slot_id)
        if conn.execute(
            "SELECT 1 FROM arrangements WHERE piece_id = ? AND is_full = 1",
            (piece_id,),
        ).fetchone():
            raise HTTPException(409, f"片 {piece_id} 已完播，无需再排")
        # 手工排期允许同片并存多条未领安排（备份档）：完播回执到达时
        # 未领的会被撤销、已领的照播。自动初排/补排仍保持一片一档。
        active = _slot_active_arrangement(conn, slot_id)
        if active is not None:
            raise HTTPException(
                409, f"空档 {slot_id} 已被安排 {active['code']} 占用")
        if (conn.execute(
                "SELECT end_sec - start_sec FROM slots WHERE id = ?",
                (slot_id,)).fetchone()[0] < piece["duration"]):
            raise HTTPException(409, f"空档 {slot_id} 装不下片 {piece_id}")
        arr_id = conn.execute(
            "INSERT INTO arrangements (code, piece_id, slot_id, kind) "
            "VALUES ('A' || printf('%04d', ?), ?, ?, ?)",
            (_next_arrangement_id(conn), piece_id, slot_id, kind),
        ).lastrowid
        code = f"A{arr_id:04d}"
        conn.execute("UPDATE arrangements SET code = ? WHERE id = ?",
                     (code, arr_id))
        row = conn.execute("SELECT * FROM arrangements WHERE id = ?",
                           (arr_id,)).fetchone()
        return _row_to_arrangement(row)


# ---------------------------------------------------------------- claim / report

def claim(code: str) -> dict[str, Any]:
    with write_conn() as conn:
        row = conn.execute(
            "SELECT * FROM arrangements WHERE code = ?", (code,)).fetchone()
        if row is None:
            raise HTTPException(404, f"安排号 {code} 不存在")
        if row["status"] != "pending":
            raise HTTPException(
                409, f"安排 {code} 当前状态 {row['status']}，不可领播")
        token = _new_play_token(conn)
        conn.execute(
            "UPDATE arrangements SET status = 'claimed', play_token = ? "
            "WHERE id = ?", (token, row["id"]))
        return {"arrangement_code": code, "play_token": token,
                "piece_id": row["piece_id"], "slot_id": row["slot_id"],
                "kind": row["kind"]}


def _apply_report(conn, row, report_kind: str, piece_id: str,
                  actual_start: int, actual_end: int) -> dict[str, Any]:
    if piece_id != row["piece_id"]:
        raise HTTPException(
            400, f"回报片号 {piece_id} 与安排 {row['code']} 的片号 "
                 f"{row['piece_id']} 不符")
    if actual_end <= actual_start:
        raise HTTPException(400, "实际结束秒必须大于起始秒")
    if row["report_kind"] is not None:
        # 同安排只记一次，改报/重报一律拒收
        raise HTTPException(409, f"安排 {row['code']} 已回报，改报拒收")

    piece = _get_piece(conn, piece_id)
    is_full = (actual_end - actual_start) >= piece["duration"]
    conn.execute(
        "UPDATE arrangements SET status = 'reported', report_kind = ?, "
        "actual_start = ?, actual_end = ?, is_full = ?, "
        "reported_at = strftime('%Y-%m-%dT%H:%M:%fZ','now') WHERE id = ?",
        (report_kind, actual_start, actual_end, 1 if is_full else 0,
         row["id"]),
    )

    cancelled_codes: list[str] = []
    if is_full:
        # 完播回执（哪怕迟到）：撤掉同片所有未领安排，腾出空档；已领照播
        others = conn.execute(
            "SELECT code FROM arrangements WHERE piece_id = ? "
            "AND status = 'pending' AND id <> ?",
            (piece_id, row["id"])).fetchall()
        for other in others:
            conn.execute(
                "UPDATE arrangements SET status = 'cancelled' WHERE code = ?",
                (other["code"],))
            cancelled_codes.append(other["code"])

    return {
        "arrangement_code": row["code"],
        "play_token": row["play_token"],
        "piece_id": piece_id,
        "report_kind": report_kind,
        "actual_start": actual_start,
        "actual_end": actual_end,
        "played_duration": actual_end - actual_start,
        "required_duration": piece["duration"],
        "is_full": is_full,
        "cancelled_arrangements": cancelled_codes,
        "note": "完播" if is_full else "报短：原空档仍算已用，该片可再排",
    }


def first_report(play_token: str, piece_id: str,
                 actual_start: int, actual_end: int) -> dict[str, Any]:
    with write_conn() as conn:
        row = conn.execute(
            "SELECT * FROM arrangements WHERE play_token = ?",
            (play_token,)).fetchone()
        if row is None:
            raise HTTPException(404, f"播出号 {play_token} 不存在")
        if row["kind"] != "initial":
            raise HTTPException(
                400, f"安排 {row['code']} 是补播，请走补播回报（凭安排号）")
        if row["status"] != "claimed":
            raise HTTPException(
                409, f"安排 {row['code']} 当前状态 {row['status']}，无法回报")
        return _apply_report(conn, row, "first", piece_id,
                             actual_start, actual_end)


def makeup_report(arrangement_code: str, piece_id: str,
                  actual_start: int, actual_end: int) -> dict[str, Any]:
    with write_conn() as conn:
        row = conn.execute(
            "SELECT * FROM arrangements WHERE code = ?",
            (arrangement_code,)).fetchone()
        if row is None:
            raise HTTPException(404, f"安排号 {arrangement_code} 不存在")
        if row["kind"] != "makeup":
            raise HTTPException(
                400, f"安排 {arrangement_code} 是首播安排，请走首播回报（凭播出号）")
        if row["status"] != "claimed":
            raise HTTPException(
                409, f"安排 {arrangement_code} 当前状态 {row['status']}，无法回报")
        return _apply_report(conn, row, "makeup", piece_id,
                             actual_start, actual_end)


# ---------------------------------------------------------------- queries

def list_pieces() -> list[dict[str, Any]]:
    with read_conn() as conn:
        return [dict(r) for r in conn.execute(
            "SELECT * FROM pieces ORDER BY piece_id").fetchall()]


def incomplete_pieces() -> list[dict[str, Any]]:
    with read_conn() as conn:
        rows = conn.execute(
            """
            SELECT p.piece_id, p.duration, p.content,
                   GROUP_CONCAT(a.code) AS arrangement_codes
            FROM pieces p
            LEFT JOIN arrangements a
              ON a.piece_id = p.piece_id AND a.is_full = 1
            WHERE a.id IS NULL
            GROUP BY p.piece_id
            ORDER BY p.duration ASC, p.piece_id
            """
        ).fetchall()
        out = []
        for r in rows:
            d = dict(r)
            d["arrangement_codes"] = (d["arrangement_codes"] or "").split(",") \
                if d["arrangement_codes"] else []
            out.append(d)
        return out


def list_slots() -> list[dict[str, Any]]:
    with read_conn() as conn:
        rows = conn.execute(
            """
            SELECT s.id AS slot_id, s.start_sec, s.end_sec,
                   a.code AS arrangement_code, a.piece_id, a.status, a.kind
            FROM slots s
            LEFT JOIN arrangements a
              ON a.slot_id = s.id AND a.status IN ('pending','claimed','reported')
            ORDER BY s.id
            """
        ).fetchall()
        out = []
        for r in rows:
            d = dict(r)
            d["occupied"] = d["arrangement_code"] is not None
            out.append(d)
        return out


def list_arrangements(status: Optional[str] = None) -> list[dict[str, Any]]:
    with read_conn() as conn:
        if status:
            rows = conn.execute(
                "SELECT * FROM arrangements WHERE status = ? ORDER BY id",
                (status,)).fetchall()
        else:
            rows = conn.execute(
                "SELECT * FROM arrangements ORDER BY id").fetchall()
        return [_row_to_arrangement(r) for r in rows]
