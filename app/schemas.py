"""Pydantic 响应/请求模型（/docs 文档与响应结构）。"""
from __future__ import annotations

from pydantic import BaseModel, Field


class CuePairModel(BaseModel):
    primary: int = Field(..., description="主录同拍采样号（从 0 起，严格递增）")
    backup: int = Field(..., description="备录同拍采样号（从 0 起，严格递增）")


class GapModel(BaseModel):
    start: int = Field(..., ge=0, description="缺样区间起点（含）")
    end: int = Field(..., ge=1, description="缺样区间终点（不含）")


class RangeOut(BaseModel):
    start: int
    end: int
    count: int


class SegmentOut(RangeOut):
    values: list[int] = Field(..., description="取自备录并经插值、四舍五入后的 PCM16 采样值")


class JobOut(BaseModel):
    job_id: str
    created_at: float
    updated_at: float
    version: int
    status: str
    primary_total: int
    backup_total: int
    cues: list[CuePairModel]
    gaps: list[GapModel]
    delivered: dict | None = None


class PreviewOut(BaseModel):
    job_id: str
    version: int
    can_deliver: bool
    fill_count: int
    token: str = Field(..., description="在途交片令牌；记录更正或服务重启后立即失效")
    segments: list[SegmentOut]
    unfillable: list[RangeOut] = Field(..., description="主录上补不齐的区间；非空时整单退回")
    message: str


class DeliverOut(BaseModel):
    job_id: str
    repair_id: str
    version: int
    fill_count: int
    delivered_at: float
    download_url: str
    edit_download_url: str = Field(..., description="剪辑版下载地址（含补片区域标记）")


class RepairMetaOut(BaseModel):
    repair_id: str
    job_id: str
    source_version: int
    delivered_at: float
    primary_total: int
    backup_total: int
    fill_count: int
    cues: list[CuePairModel]
    gaps: list[GapModel]
    segments: list[SegmentOut]
    download_url: str
    edit_download_url: str = Field(..., description="剪辑版下载地址（含补片区域标记）")


class HealthOut(BaseModel):
    status: str
    jobs: int
