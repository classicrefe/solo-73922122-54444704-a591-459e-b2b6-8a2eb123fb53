"""Domain rules: registration, scheduling, claiming and play reports."""
from __future__ import annotations

import sqlite3
import time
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


# ---------------------------------------------------------------- handover sheets

def _handover_row_view(row) -> dict[str, Any]:
    return {
        "arrangement_id": row["arrangement_id"],
        "arrangement_code": row["arrangement_code"],
        "piece_id": row["piece_id"],
        "report_kind": row["report_kind"],
        # 已裁剪到本段内的实播起止秒（半开区间）
        "actual_start": row["actual_start"],
        "actual_end": row["actual_end"],
        "played_seconds": row["actual_end"] - row["actual_start"],
        "is_full": bool(row["is_full"]),
        "reported_at": row["reported_at"],
    }


def _handover_detail(conn, sheet_no: str,
                     created: Optional[bool] = None) -> dict[str, Any]:
    sheet = conn.execute(
        "SELECT * FROM handover_sheets WHERE sheet_no = ?", (sheet_no,)
    ).fetchone()
    if sheet is None:
        raise HTTPException(404, f"交接单 {sheet_no} 不存在")
    rows = conn.execute(
        "SELECT * FROM handover_rows WHERE sheet_no = ? ORDER BY id",
        (sheet_no,),
    ).fetchall()
    detail: dict[str, Any] = {
        "sheet_no": sheet["sheet_no"],
        "start_sec": sheet["start_sec"],
        "end_sec": sheet["end_sec"],
        "issued_at": sheet["issued_at"],
        "operator": sheet["operator"],
        "is_supplement": bool(sheet["is_supplement"]),
        "parent_sheet_no": sheet["parent_sheet_no"],
        "previous_sheet_no": sheet["previous_sheet_no"],
        "chain_root_no": sheet["chain_root_no"],
        "sequence": sheet["sequence"],
        "row_count": len(rows),
        "rows": [_handover_row_view(r) for r in rows],
    }
    if created is not None:
        detail["created"] = created
    return detail


def _collect_handover_reports(conn, start_sec: int, end_sec: int,
                              chain_root_no: Optional[str]):
    """本段内、尚未进入该续签链、且此刻已落库的回报。

    回报区间与签发时段按半开区间取交集；交集为空的不收。
    事务快照本身就界定了“签发前已落库”：签发提交之后才到的回报
    会留在下一次同段续签时收录。
    """
    return conn.execute(
        """
        SELECT a.id AS arrangement_id, a.code AS arrangement_code,
               a.piece_id, a.report_kind, a.actual_start, a.actual_end,
               a.is_full, a.reported_at
        FROM arrangements a
        WHERE a.report_kind IS NOT NULL
          AND a.actual_start IS NOT NULL
          AND a.actual_end IS NOT NULL
          AND a.actual_start < ?
          AND ? < a.actual_end
          AND NOT EXISTS (
              SELECT 1 FROM handover_rows r
              WHERE r.chain_root_no = ? AND r.arrangement_id = a.id
          )
        ORDER BY a.actual_start, a.id
        """,
        (end_sec, start_sec, chain_root_no),
    ).fetchall()


def _insert_handover_sheet(conn, start_sec: int, end_sec: int,
                           operator: Optional[str], is_supplement: bool,
                           parent_sheet_no: Optional[str],
                           previous_sheet_no: Optional[str],
                           chain_root_no: Optional[str],
                           sequence: int) -> str:
    # 先占自增 id，再据 id 生成稳定单号 H0001...
    tmp_no = "TMP-" + uuid.uuid4().hex
    cur = conn.execute(
        """
        INSERT INTO handover_sheets
            (sheet_no, start_sec, end_sec, issued_at, operator,
             is_supplement, parent_sheet_no, previous_sheet_no,
             chain_root_no, sequence)
        VALUES (?, ?, ?, strftime('%Y-%m-%dT%H:%M:%fZ','now'), ?, ?, ?, ?, ?, ?)
        """,
        (tmp_no, start_sec, end_sec, operator, 1 if is_supplement else 0,
         parent_sheet_no, previous_sheet_no,
         chain_root_no or tmp_no, sequence),
    )
    sheet_id = cur.lastrowid
    sheet_no = f"H{sheet_id:04d}"
    root = chain_root_no if is_supplement else sheet_no
    conn.execute(
        "UPDATE handover_sheets SET sheet_no = ?, chain_root_no = ? "
        "WHERE id = ?", (sheet_no, root, sheet_id))
    return sheet_no


def _insert_handover_rows(conn, sheet_no: str, chain_root_no: str,
                          start_sec: int, end_sec: int,
                          candidates) -> int:
    for r in candidates:
        clipped_start = max(start_sec, r["actual_start"])
        clipped_end = min(end_sec, r["actual_end"])
        if clipped_end <= clipped_start:
            continue
        conn.execute(
            """
            INSERT INTO handover_rows
                (sheet_no, chain_root_no, arrangement_id, arrangement_code,
                 piece_id, actual_start, actual_end, report_kind, is_full,
                 reported_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (sheet_no, chain_root_no, r["arrangement_id"],
             r["arrangement_code"], r["piece_id"], clipped_start, clipped_end,
             r["report_kind"], r["is_full"], r["reported_at"]),
        )
    return conn.execute(
        "SELECT COUNT(*) FROM handover_rows WHERE sheet_no = ?", (sheet_no,)
    ).fetchone()[0]


def issue_handover(start_sec: int, end_sec: int,
                   operator: Optional[str] = None) -> dict[str, Any]:
    """签发交接单：[start_sec, end_sec)。

    - 未签过的时段签发原单（可以为空单）
    - 起止秒与已签单完全相同的视为续签，只收录该续签链里尚未入单的
      回报；有新增才发关联原单的补单，没有新增则不重复发单
    - 其他与已签时段重叠的请求一律退回
    """
    if start_sec < 0 or end_sec <= start_sec:
        raise HTTPException(
            400,
            f"非法交接时段 [{start_sec},{end_sec})，需 start_sec >= 0 且 end_sec > start_sec")

    # 单进程内由 WRITE_LOCK 串行；多进程部署时唯一索引兜底，冲突即重试，
    # 重试会看到已提交的同段单并转为续签/无新增，绝不会重复收录回报。
    for attempt in range(5):
        try:
            return _issue_handover_tx(start_sec, end_sec, operator)
        except sqlite3.IntegrityError:
            if attempt == 4:
                raise HTTPException(
                    409, "同一时段正在并发签发，请稍后重试")
            time.sleep(0.01 * (attempt + 1))
    raise AssertionError("unreachable")


def _issue_handover_tx(start_sec: int, end_sec: int,
                       operator: Optional[str]) -> dict[str, Any]:
    with write_conn() as conn:
        same_period = conn.execute(
            "SELECT * FROM handover_sheets WHERE start_sec = ? AND end_sec = ? "
            "AND is_supplement = 0 ORDER BY id LIMIT 1", (start_sec, end_sec),
        ).fetchone()

        if same_period is None:
            overlap = conn.execute(
                """
                SELECT * FROM handover_sheets
                WHERE start_sec < ? AND ? < end_sec
                ORDER BY id LIMIT 1
                """,
                (end_sec, start_sec),
            ).fetchone()
            if overlap is not None:
                raise HTTPException(
                    409,
                    f"时段 [{start_sec},{end_sec}) 与已签交接单 "
                    f"{overlap['sheet_no']} 的时段 "
                    f"[{overlap['start_sec']},{overlap['end_sec']}) 重叠；"
                    "只有起止秒完全相同才算续签")

        if same_period is not None:
            chain_root = same_period["chain_root_no"]
            latest = conn.execute(
                "SELECT * FROM handover_sheets WHERE chain_root_no = ? "
                "ORDER BY id DESC LIMIT 1", (chain_root,),
            ).fetchone()
            # 续签：只收该链里尚未入单、且此刻已在库的回报
            candidates = _collect_handover_reports(
                conn, start_sec, end_sec, chain_root)
            if not candidates:
                detail = _handover_detail(conn, latest["sheet_no"])
                detail["created"] = False
                detail["new_row_count"] = 0
                detail["note"] = "该时段无新增回报，未发补单；返回最新交接单"
                return detail
            sheet_no = _insert_handover_sheet(
                conn, start_sec, end_sec, operator, True,
                parent_sheet_no=chain_root,
                previous_sheet_no=latest["sheet_no"],
                chain_root_no=chain_root,
                sequence=(latest["sequence"] or 0) + 1,
            )
            _insert_handover_rows(conn, sheet_no, chain_root,
                                  start_sec, end_sec, candidates)
            detail = _handover_detail(conn, sheet_no, created=True)
            detail["new_row_count"] = detail["row_count"]
            return detail

        # 新时段：签发原单（即使没有回报也可为空单）
        sheet_no = _insert_handover_sheet(
            conn, start_sec, end_sec, operator, False,
            parent_sheet_no=None, previous_sheet_no=None,
            chain_root_no=None, sequence=1,
        )
        candidates = _collect_handover_reports(
            conn, start_sec, end_sec, sheet_no)
        _insert_handover_rows(conn, sheet_no, sheet_no,
                              start_sec, end_sec, candidates)
        detail = _handover_detail(conn, sheet_no, created=True)
        detail["new_row_count"] = detail["row_count"]
        return detail


def get_handover(sheet_no: str) -> dict[str, Any]:
    with read_conn() as conn:
        return _handover_detail(conn, sheet_no)


def list_handovers(start_sec: Optional[int] = None,
                   end_sec: Optional[int] = None) -> list[dict[str, Any]]:
    with read_conn() as conn:
        sql = ("SELECT s.*, (SELECT COUNT(*) FROM handover_rows r "
               "WHERE r.sheet_no = s.sheet_no) AS row_count "
               "FROM handover_sheets s")
        clauses, params = [], []
        if start_sec is not None:
            clauses.append("s.start_sec = ?")
            params.append(start_sec)
        if end_sec is not None:
            clauses.append("s.end_sec = ?")
            params.append(end_sec)
        if clauses:
            sql += " WHERE " + " AND ".join(clauses)
        sql += " ORDER BY s.id"
        rows = conn.execute(sql, params).fetchall()
        out = []
        for r in rows:
            d = dict(r)
            d["is_supplement"] = bool(d["is_supplement"])
            out.append(d)
        return out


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
