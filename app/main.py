"""FastAPI application: 社区电台漏播补排系统."""
from __future__ import annotations

from typing import Literal, Optional

from fastapi import FastAPI, Query

from . import service
from .db import init_db
from .models import (ArrangeIn, FirstReportIn, MakeupReportIn,
                     PieceIn, SlotsIn)

app = FastAPI(
    title="社区电台漏播补排系统",
    description=(
        "登记应播片目与可用空档，安排领播/回报，并支持漏播后的自动补排。\n\n"
        "- 首播回报凭**播出号**（领播时发放）\n"
        "- 补播回报凭已领的**安排号**\n"
        "- 同一安排只接受一次回报，改报/重报拒收\n"
        "- 一次连续播足片长才算完播；报短后原空档仍占用、片可再排\n"
        "- 补排可替换**未领**安排，每档一条，短片优先、最佳适配"
    ),
    version="1.0.0",
)


@app.on_event("startup")
def _startup() -> None:
    init_db()


@app.get("/health", tags=["系统"])
def health() -> dict[str, str]:
    return {"status": "ok"}


# ---------- 登记 ----------

@app.post("/pieces", status_code=201, tags=["登记"])
def register_piece(body: PieceIn):
    """登记当天应播片。同号同内容只记一次；改片长/内容拒收。"""
    return service.register_piece(body.piece_id, body.duration, body.content)


@app.post("/slots", status_code=201, tags=["登记"])
def register_slots(body: SlotsIn):
    """登记互不重叠的可用空档（半开区间 [start, end)，单位秒）。"""
    return service.register_slots([(s.start_sec, s.end_sec) for s in body.slots])


# ---------- 排期 ----------

@app.post("/schedule/initial", tags=["排期"])
def initial_schedule():
    """初排：把未完播且未排的片放进当前空挡，不动已有安排。"""
    return service.run_initial_schedule()


@app.post("/schedule/makeup", tags=["排期"])
def makeup_schedule():
    """补排：可替换未领安排，让最多的未完播短片各占一个装得下的档。"""
    return service.run_makeup_schedule()


@app.post("/arrangements", status_code=201, tags=["排期"])
def manual_arrange(body: ArrangeIn):
    """手工把一条片排进某个空档。"""
    return service.manual_arrange(body.piece_id, body.slot_id, body.kind)


# ---------- 领播 / 回报 ----------

@app.post("/arrangements/{code}/claim", tags=["领播与回报"])
def claim(code: str):
    """播出机按安排号领播，返回播出号；首播凭播出号回报。"""
    return service.claim(code)


@app.post("/reports/first", tags=["领播与回报"])
def first_report(body: FirstReportIn):
    """首播回报（凭播出号）。完播则撤掉同片未领安排并腾出空档。"""
    return service.first_report(body.play_token, body.piece_id,
                                body.actual_start, body.actual_end)


@app.post("/reports/makeup", tags=["领播与回报"])
def makeup_report(body: MakeupReportIn):
    """补播回报（凭已领的安排号）。报短后原空档仍算已用，片可再排。"""
    return service.makeup_report(body.arrangement_code, body.piece_id,
                                 body.actual_start, body.actual_end)


# ---------- 查询（重启后可查，继续领播、回报） ----------

@app.get("/pieces", tags=["查询"])
def get_pieces():
    return service.list_pieces()


@app.get("/pieces/incomplete", tags=["查询"])
def get_incomplete_pieces():
    """未完播的片号清单。"""
    return service.incomplete_pieces()


@app.get("/slots", tags=["查询"])
def get_slots():
    return service.list_slots()


@app.get("/arrangements", tags=["查询"])
def get_arrangements(
    status: Optional[Literal["pending", "claimed", "reported",
                             "cancelled", "invalid"]] = Query(
        None, description="按状态过滤"),
):
    return service.list_arrangements(status)
