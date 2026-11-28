"""Pydantic request/response models."""
from __future__ import annotations

from typing import Literal, Optional

from pydantic import BaseModel, Field


# ---------- pieces ----------

class PieceIn(BaseModel):
    piece_id: str = Field(..., min_length=1, examples=["P01"])
    duration: int = Field(..., gt=0, description="片长（秒）")
    content: str = Field(..., min_length=1, description="片目内容标识；同号内容须一致")


# ---------- slots ----------

class SlotIn(BaseModel):
    start_sec: int = Field(..., ge=0)
    end_sec: int = Field(..., gt=0)


class SlotsIn(BaseModel):
    slots: list[SlotIn]


# ---------- manual arrangement ----------

class ArrangeIn(BaseModel):
    piece_id: str
    slot_id: int
    kind: Literal["initial", "makeup"] = "initial"


# ---------- claim / report ----------

class FirstReportIn(BaseModel):
    """首播回报：凭播出号。"""
    play_token: str
    piece_id: str
    actual_start: int
    actual_end: int


class MakeupReportIn(BaseModel):
    """补播回报：凭已领的安排号。"""
    arrangement_code: str
    piece_id: str
    actual_start: int
    actual_end: int


# ---------- handover slip ----------

class HandoverIn(BaseModel):
    """签发交接单：值班时段为左闭右开区间 [start_sec, end_sec)。"""
    start_sec: int = Field(..., ge=0, examples=[0])
    end_sec: int = Field(..., gt=0, examples=[28800])
    operator: Optional[str] = Field(
        None, description="值班员（可选，仅随单留存）", examples=["张值班"])
