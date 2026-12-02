"""HTTP 请求/响应模型（Pydantic v2）。"""

from __future__ import annotations

from typing import Optional

from pydantic import BaseModel, Field, model_validator

from . import config


class ProjectorIn(BaseModel):
    machine_no: int = Field(ge=1, le=100_000, description="投影机机号（现场编号）")
    lo: int = Field(description="可调整数档位下限（含）")
    hi: int = Field(description="可调整数档位上限（含）")

    @model_validator(mode="after")
    def _check(self) -> "ProjectorIn":
        if self.lo > self.hi:
            raise ValueError(f"档位范围非法：lo={self.lo} > hi={self.hi}")
        return self


class ProjectorsBulkIn(BaseModel):
    projectors: list[ProjectorIn] = Field(
        min_length=1, max_length=config.MAX_PROJECTORS,
        description=f"至多 {config.MAX_PROJECTORS} 台投影机",
    )


class SeamIn(BaseModel):
    a: int = Field(ge=1, le=100_000, description="第一台机号")
    b: int = Field(ge=1, le=100_000, description="第二台机号")
    dmin: int = Field(description="允许档位差闭区间下端：x_b - x_a >= dmin")
    dmax: int = Field(description="允许档位差闭区间上端：x_b - x_a <= dmax")

    @model_validator(mode="after")
    def _check(self) -> "SeamIn":
        if self.dmin > self.dmax:
            raise ValueError(f"差值闭区间非法：dmin={self.dmin} > dmax={self.dmax}")
        if self.a == self.b:
            raise ValueError("接缝两端必须是两台不同机号")
        return self


class SeamsBulkIn(BaseModel):
    seams: list[SeamIn] = Field(min_length=1, max_length=10_000)


class DispatchIn(BaseModel):
    machine_no: int = Field(ge=1, le=100_000, description="领单机号")
    current_level: int = Field(description="技师上报的当前档位（整数，可为范围外，求解器会夹取）")


class CompleteIn(BaseModel):
    machine_no: Optional[int] = Field(default=None, ge=1, le=100_000)
    note: Optional[str] = Field(default=None, max_length=500)


class CorrectionIn(BaseModel):
    dmin: int = Field(description="更正后的差值闭区间下端")
    dmax: int = Field(description="更正后的差值闭区间上端")
    a: Optional[int] = Field(default=None, ge=1, le=100_000, description="可选：更正第一台机号（需与 b 同时给出）")
    b: Optional[int] = Field(default=None, ge=1, le=100_000, description="可选：更正第二台机号（需与 a 同时给出）")
    reason: Optional[str] = Field(default=None, max_length=500)

    @model_validator(mode="after")
    def _check(self) -> "CorrectionIn":
        if self.dmin > self.dmax:
            raise ValueError(f"更正区间非法：dmin={self.dmin} > dmax={self.dmax}")
        if (self.a is None) != (self.b is None):
            raise ValueError("更正机号时 a 与 b 必须同时提供")
        if self.a is not None and self.a == self.b:
            raise ValueError("更正后接缝两端不能是同一机号")
        return self


class ResetIn(BaseModel):
    confirm: bool = Field(default=False, description="必须为 true 才执行清空")


class MeasurementIn(BaseModel):
    machine_no: int = Field(ge=1, le=100_000, description="实测档位对应的机号")
    level: int = Field(description="现场实测档位（整数；临时调暗后的当前档，可为范围外读数）")


class MeasurementsBulkIn(BaseModel):
    readings: list[MeasurementIn] = Field(
        min_length=1, max_length=config.MAX_PROJECTORS,
        description="全场实测档位读数（按机号 upsert，重复机号以最后一条为准）",
    )


class LinkageCheckIn(BaseModel):
    readings: Optional[list[MeasurementIn]] = Field(
        default=None, max_length=config.MAX_PROJECTORS,
        description="可选：随核查一并提交的全场实测档位（先 upsert 为最新现场读数，再核查）",
    )
    measurements: Optional[dict[str, int]] = Field(
        default=None,
        description="可选：实测档位字典 {\"机号\": 档位}，与 readings 等价（readings 优先）",
    )
    console_ids: Optional[list[str]] = Field(
        default=None, max_length=16,
        description="可选：只对比这些控台 id（main/backup）；缺省对比配置中的全部控台",
    )
    capacity_overrides: Optional[dict[str, int]] = Field(
        default=None,
        description="可选：临时覆盖控台单次容量，如 {\"backup\": 8}，用于在 /docs 对比不同容量",
    )
    note: Optional[str] = Field(default=None, max_length=500, description="核查备注（随核查号留痕）")

    @model_validator(mode="after")
    def _check_capacity(self) -> "LinkageCheckIn":
        if self.capacity_overrides:
            for cid, cap in self.capacity_overrides.items():
                if not isinstance(cid, str) or not (1 <= int(cap) <= config.MAX_PROJECTORS):
                    raise ValueError(
                        f"控台容量覆盖非法：{cid}={cap}，容量须为 1..{config.MAX_PROJECTORS} 的整数"
                    )
        if self.console_ids:
            if len(set(self.console_ids)) != len(self.console_ids):
                raise ValueError("console_ids 不能重复")
        if self.measurements is not None:
            for no, level in self.measurements.items():
                if not (1 <= int(no) <= 100_000):
                    raise ValueError(f"实测字典机号非法：{no}")
                if not isinstance(level, int):
                    raise ValueError(f"实测档位必须是整数：机号 {no}")
        return self
