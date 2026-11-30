"""Pydantic request/response models."""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, Field, field_validator, model_validator


class MeasureIn(BaseModel):
    id: str = Field(min_length=1, max_length=200)
    label: str | None = Field(default=None, max_length=200)


class SectionIn(BaseModel):
    number: int = Field(ge=1, strict=True)
    start_measure: str = Field(min_length=1, max_length=200)
    end_measure: str = Field(min_length=1, max_length=200)
    passes: int = Field(default=2, ge=1, le=4, strict=True)
    label: str | None = Field(default=None, max_length=200)


class ScoreIn(BaseModel):
    title: str = Field(min_length=1, max_length=300)
    measures: list[MeasureIn] = Field(min_length=1)
    sections: list[SectionIn] = Field(default_factory=list)

    @field_validator("title")
    @classmethod
    def _strip_title(cls, value: str) -> str:
        stripped = value.strip()
        if not stripped:
            raise ValueError("标题不能为空")
        return stripped


class ScoreOut(BaseModel):
    score_id: str
    title: str
    current_revision: int
    created_at: str
    updated_at: str
    definition: dict[str, Any]
    sections: list[dict[str, Any]]
    revisions: list[dict[str, Any]]
    active_annotations: int
    removed_annotations: int


class ScoreSummary(BaseModel):
    score_id: str
    title: str
    current_revision: int
    created_at: str
    updated_at: str
    active_annotations: int
    removed_annotations: int


class AnnotationPass(BaseModel):
    number: int = Field(ge=1)
    pass_: int = Field(alias="pass", ge=1, le=4)

    model_config = {"populate_by_name": True}


class AnnotationIn(BaseModel):
    text: str = Field(min_length=1, max_length=4000)
    occurrence_id: str | None = Field(default=None, max_length=2000)
    measure_id: str | None = Field(default=None, max_length=200)
    passes: list[AnnotationPass] | None = None
    step_index: int | None = Field(
        default=None,
        ge=1,
        description=(
            "旧顺序（base_revision）中的第几步，1 起。"
            "提供时以该版本谱解析，再核对同一次经过在当前谱中是否仍存在。"
        ),
    )

    @field_validator("text")
    @classmethod
    def _strip_text(cls, value: str) -> str:
        stripped = value.strip()
        if not stripped:
            raise ValueError("批注内容不能为空")
        return stripped

    @model_validator(mode="after")
    def _reference_present(self) -> "AnnotationIn":
        if self.occurrence_id is not None:
            return self
        if self.step_index is not None:
            if self.measure_id is not None or self.passes is not None:
                raise ValueError("step_index 不能与 measure_id/passes 同时使用")
            return self
        if self.measure_id is None or self.passes is None:
            raise ValueError(
                "必须提供 occurrence_id、step_index，或同时提供 measure_id 与 passes"
            )
        if len(self.passes) > 2:
            raise ValueError("嵌套链最多两层")
        return self


class AnnotationBatchIn(BaseModel):
    base_revision: int | None = Field(default=None, ge=1)
    annotations: list[AnnotationIn] = Field(min_length=1)


class RemovedAnnotationOut(BaseModel):
    id: str
    annotation_id: str
    occurrence_id: str
    measure_id: str
    text: str
    removed_revision: int
    reason: str
    removed_at: str


class AnnotationOut(BaseModel):
    id: str
    occurrence_id: str
    measure_id: str
    text: str
    base_revision: int | None
    created_revision: int
    created_at: str
    updated_at: str
    occurrence: dict[str, Any] | None = None


class AcceptedAnnotation(BaseModel):
    index: int
    occurrence_id: str
    action: Literal["created", "updated"]
    annotation: AnnotationOut


class RejectedAnnotation(BaseModel):
    index: int
    occurrence_id: str | None = None
    measure_id: str | None = None
    step_index: int | None = None
    reason: str


class SubmissionOut(BaseModel):
    submission_id: str
    score_id: str
    base_revision: int | None
    applied_revision: int
    accepted_count: int
    rejected_count: int
    all_rejected: bool
    accepted: list[AcceptedAnnotation]
    rejected: list[RejectedAnnotation]


class PerformanceOut(BaseModel):
    score_id: str
    revision: int
    is_current: bool
    total_steps: int
    sections: list[dict[str, Any]]
    steps: list[dict[str, Any]]


class RescoreOut(BaseModel):
    score_id: str
    revision: int
    previous_revision: int
    changed: bool
    title: str | None = None
    total_steps: int
    kept_annotations: list[AnnotationOut]
    removed_annotations: list[RemovedAnnotationOut]


class ErrorBody(BaseModel):
    detail: Any
    errors: list[dict[str, Any]] | None = None


# ------------------------------------------------------------- legato practice


class LegatoSegmentIn(BaseModel):
    start_step: int = Field(
        ge=1,
        description="连奏段首步，在当前谱版本展开顺序中的步号（1 起）",
    )
    end_step: int = Field(
        ge=1,
        description="连奏段尾步，在当前谱版本展开顺序中的步号（1 起，含本步）",
    )
    note: str | None = Field(default=None, max_length=1000)

    @model_validator(mode="after")
    def _order_ok(self) -> "LegatoSegmentIn":
        if self.start_step > self.end_step:
            raise ValueError("start_step 不能晚于 end_step（首尾倒置）")
        return self


class LegatoSegmentOut(BaseModel):
    id: str
    score_id: str
    revision: int
    start_step: int
    end_step: int
    start_occurrence_id: str
    end_occurrence_id: str
    note: str | None = None
    created_at: str


class PracticeRunIn(BaseModel):
    revision: int = Field(
        ge=1,
        description="本次实练实际使用的谱版本",
    )
    first_step: int = Field(ge=1, description="实际走过的首步步号（1 起）")
    last_step: int = Field(ge=1, description="实际走过的尾步步号（1 起，含本步）")
    stop_after_step: int | None = Field(
        default=None,
        ge=1,
        description="可事后补记：在哪一步之后喊停；不填表示全程未喊停",
    )
    note: str | None = Field(default=None, max_length=1000)

    @model_validator(mode="after")
    def _order_ok(self) -> "PracticeRunIn":
        if self.first_step > self.last_step:
            raise ValueError("first_step 不能晚于 last_step")
        return self


class PracticeRunStopIn(BaseModel):
    stop_after_step: int | None = Field(
        description="在哪一步之后喊停；传 null 清除喊停记录，视为全程未喊停"
    )


class PracticeRunOut(BaseModel):
    id: str
    score_id: str
    run_number: int
    revision: int
    first_step: int
    last_step: int
    stop_after_step: int | None = None
    note: str | None = None
    created_at: str
    updated_at: str
