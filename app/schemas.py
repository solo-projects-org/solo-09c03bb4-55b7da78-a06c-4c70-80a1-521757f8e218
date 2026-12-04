"""Request/response schemas for the switching API."""

from __future__ import annotations

from datetime import date
from typing import Any

from pydantic import BaseModel, Field, field_validator

from .timeutil import parse_clock


class LoopIn(BaseModel):
    code: str = Field(min_length=1, max_length=64, pattern=r"^[A-Za-z0-9_\-]+$")
    name: str | None = Field(default=None, max_length=200)


class FieldIn(BaseModel):
    code: str = Field(min_length=1, max_length=64, pattern=r"^[A-Za-z0-9_\-]+$")
    name: str = Field(min_length=1, max_length=200)
    arrival_utc: str = Field(description="次日最迟入仓时刻 UTC，HH:MM 或 HH:MM:SS")
    loop_codes: list[str] = Field(min_length=1)

    @field_validator("arrival_utc")
    @classmethod
    def _check_clock(cls, value: str) -> str:
        parse_clock(value)
        return value


class MetricIn(BaseModel):
    code: str = Field(min_length=1, max_length=64, pattern=r"^[A-Za-z0-9_\-]+$")
    name: str = Field(min_length=1, max_length=200)
    deadline_utc: str = Field(description="指标截止时刻 UTC，HH:MM 或 HH:MM:SS")
    loop_codes: list[str] = Field(min_length=1)

    @field_validator("deadline_utc")
    @classmethod
    def _check_clock(cls, value: str) -> str:
        parse_clock(value)
        return value


class SwitchRequestIn(BaseModel):
    field_ids: list[str] = Field(min_length=1, max_length=500)
    note: str | None = Field(default=None, max_length=500)
    biz_date: date | None = Field(default=None, description="业务日期(UTC)，仅用于渲染绝对时刻；核定结论只取决于 UTC 时钟")


class SwitchPreviewIn(BaseModel):
    field_ids: list[str] = Field(min_length=1, max_length=500)
    biz_date: date | None = None


class VerifyFormulaIn(BaseModel):
    loop_values: dict[str, Any] = Field(description="回路编号 -> 当天净电量（整数/小数字符串/分数串）")
    version: int | None = None
    metric_code: str | None = None


class VerifyMaterialPrepareIn(BaseModel):
    version: int | None = Field(default=None, ge=1, description="供数版本；省略则准备全部已发布版本")
    metric_code: str | None = Field(
        default=None,
        min_length=1,
        max_length=64,
        pattern=r"^[A-Za-z0-9_\-]+$",
        description="仅准备该版本下的单个指标；省略则整版全部指标",
    )


class RandomCheckIn(BaseModel):
    iterations: int = Field(default=200, ge=1, le=10000)
    seed: int = 20261204
    spread: int = Field(default=50, ge=0, le=10_000_000)
    version: int | None = None
