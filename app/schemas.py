"""请求/响应模型与入参校验。"""

from __future__ import annotations

import re
from typing import Optional

from pydantic import BaseModel, Field, field_validator

MAX_BASE = 80
MAX_SEGMENTS = 8
MAX_LABEL_LEN = 32
MAX_COLOR_LEN = 16

_LABEL_RE = re.compile(r"^\S+$")


def _check_color(color: str) -> str:
    color = (color or "").strip()
    if not color:
        raise ValueError("珠色不能为空")
    if len(color) > MAX_COLOR_LEN:
        raise ValueError(f"珠色长度不能超过 {MAX_COLOR_LEN} 个字符")
    return color


def _check_colors(colors: list[str]) -> list[str]:
    if not isinstance(colors, list) or not colors:
        raise ValueError("珠色列表不能为空")
    normalized = [_check_color(c) for c in colors]
    return normalized


class SegmentIn(BaseModel):
    label: str = Field(..., description="珠段编号，工单内唯一")
    colors: list[str] = Field(..., description="从记号端起的珠色序列")

    @field_validator("label")
    @classmethod
    def _label(cls, v: str) -> str:
        v = (v or "").strip()
        if not v:
            raise ValueError("珠段编号不能为空")
        if len(v) > MAX_LABEL_LEN:
            raise ValueError(f"珠段编号长度不能超过 {MAX_LABEL_LEN} 个字符")
        if not _LABEL_RE.match(v):
            raise ValueError("珠段编号不能包含空白字符")
        return v

    @field_validator("colors")
    @classmethod
    def _colors(cls, v: list[str]) -> list[str]:
        return _check_colors(v)


class WorkOrderIn(BaseModel):
    base_colors: list[str] = Field(
        ..., description="从扣头起的原串珠色，最多 80 颗"
    )
    segments: list[SegmentIn] = Field(
        default_factory=list, description="珠段，最多 8 个"
    )

    @field_validator("base_colors")
    @classmethod
    def _base(cls, v: list[str]) -> list[str]:
        if not isinstance(v, list) or not v:
            raise ValueError("原串珠色不能为空")
        if len(v) > MAX_BASE:
            raise ValueError(f"原串最多 {MAX_BASE} 颗")
        return [_check_color(c) for c in v]

    @field_validator("segments")
    @classmethod
    def _segments(cls, v: list[SegmentIn]) -> list[SegmentIn]:
        if len(v) > MAX_SEGMENTS:
            raise ValueError(f"珠段最多 {MAX_SEGMENTS} 个")
        labels = [s.label for s in v]
        if len(set(labels)) != len(labels):
            raise ValueError("珠段编号不能重复")
        return v


class CorrectIn(BaseModel):
    colors: Optional[list[str]] = Field(
        default=None, description="更正后的珠色；为 null 且 remove=true 时移除"
    )
    remove: bool = Field(default=False, description="是否移除该未接珠段")

    @field_validator("colors")
    @classmethod
    def _colors(cls, v: Optional[list[str]]) -> Optional[list[str]]:
        if v is None:
            return None
        return _check_colors(v)


class RegisterIn(BaseModel):
    labels: Optional[list[str]] = Field(
        default=None,
        description="要登记接回的珠段编号；为空时登记当前全部推荐珠段",
    )


class BatchIn(BaseModel):
    batch_no: str = Field(..., description="珠料批号，全局唯一")
    color: str = Field(..., description="该批珠色，单一颜色")
    stock: int = Field(..., ge=0, description="实存颗数，不能为负")

    @field_validator("batch_no")
    @classmethod
    def _batch_no(cls, v: str) -> str:
        v = (v or "").strip()
        if not v:
            raise ValueError("批号不能为空")
        if len(v) > MAX_LABEL_LEN:
            raise ValueError(f"批号长度不能超过 {MAX_LABEL_LEN} 个字符")
        if not _LABEL_RE.match(v):
            raise ValueError("批号不能包含空白字符")
        return v

    @field_validator("color")
    @classmethod
    def _color(cls, v: str) -> str:
        return _check_color(v)
