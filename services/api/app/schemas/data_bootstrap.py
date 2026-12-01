"""单地块一键补数下发的请求与响应。"""

from __future__ import annotations

from datetime import date
from typing import Literal

from pydantic import BaseModel, Field


class LandDataBootstrapRequest(BaseModel):
    """调用方只需选择起始时间；结束时间缺省为当前（Asia/Shanghai）。"""

    start: str = Field(..., description="起始日期或 ISO 时间")
    end: str | None = Field(None, description="结束日期或 ISO 时间，缺省为现在")


class DataBootstrapSideResult(BaseModel):
    status: Literal["queued", "skipped", "failed"]
    reason: str | None = None
    job_ids: list[str] = Field(default_factory=list)
    work_item_ids: list[str] = Field(default_factory=list)
    task_ids: list[str] = Field(default_factory=list)
    note: str | None = None


class LandDataBootstrapResponse(BaseModel):
    land_id: str
    start: date
    end: date
    timezone: str = "Asia/Shanghai"
    request_job_id: str
    satellite: DataBootstrapSideResult
    weather: DataBootstrapSideResult
    soil: DataBootstrapSideResult
    risk: DataBootstrapSideResult
