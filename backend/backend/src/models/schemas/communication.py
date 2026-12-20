"""Pydantic schemas for the English Communication module."""

import datetime
import re
from typing import Any, Literal
from urllib.parse import parse_qs, urlsplit
from uuid import UUID

import pydantic

from src.models.schemas.base import BaseSchemaModel

UnitStatus = Literal["draft", "published", "archived"]
CriterionMethod = Literal["llm_rubric", "formula_wpm", "formula_pacing", "formula_filler"]
ProgressStatus = Literal[
    "locked", "not_started", "in_progress", "assessment_processing", "completed"
]
AttemptStatus = Literal[
    "started", "audio_uploaded", "submitted", "processing", "scored", "failed"
]

_YOUTUBE_ID_RE = re.compile(r"^[A-Za-z0-9_-]{11}$")
_SLUG_RE = re.compile(r"^[a-z0-9]+(?:-[a-z0-9]+)*$")


def extract_youtube_video_id(raw_value: str | None) -> str | None:
    """Extract and validate an 11-character YouTube video ID from a URL or ID string."""
    if raw_value is None:
        return None
    value = raw_value.strip()
    if not value:
        return None
    if _YOUTUBE_ID_RE.match(value):
        return value

    parsed = urlsplit(value)
    host = (parsed.hostname or "").lower().removeprefix("www.")
    video_id: str | None = None

    if host == "youtu.be":
        video_id = parsed.path.lstrip("/").split("/")[0]
    elif host in {"youtube.com", "m.youtube.com", "youtube-nocookie.com"}:
        if parsed.path == "/watch":
            video_id = parse_qs(parsed.query).get("v", [None])[0]
        elif parsed.path.startswith(("/embed/", "/shorts/", "/live/")):
            parts = [p for p in parsed.path.split("/") if p]
            if len(parts) >= 2:
                video_id = parts[1]

    if not video_id or not _YOUTUBE_ID_RE.match(video_id):
        raise ValueError("Invalid YouTube URL or 11-character video ID.")
    return video_id


class CriterionConfigInput(BaseSchemaModel):
    """Single evaluation criterion configured by a facilitator."""

    criterion_key: str = pydantic.Field(..., min_length=2, max_length=64)
    label: str = pydantic.Field(..., min_length=2, max_length=120)
    method: CriterionMethod
    weight: float = pydantic.Field(..., gt=0, le=100)
    rubric_text: str = ""
    config_json: dict[str, Any] = pydantic.Field(default_factory=dict)
    sort_order: int = pydantic.Field(default=0, ge=0)

    @pydantic.field_validator("rubric_text", mode="before")
    @classmethod
    def _coerce_none_rubric(cls, value: Any) -> Any:
        if value is None:
            return ""
        return value

    @pydantic.field_validator("criterion_key", "label", mode="before")
    @classmethod
    def _strip_required_strings(cls, value: Any) -> Any:
        if isinstance(value, str):
            return value.strip()
        return value


class CriterionResponse(BaseSchemaModel):
    """Persisted evaluation criterion returned to staff."""

    id: int
    criterion_key: str
    label: str
    method: CriterionMethod
    weight: float
    rubric_text: str
    config_json: dict[str, Any]
    sort_order: int
    is_active: bool


class StudentCriterionResponse(BaseSchemaModel):
    """Public evaluation category summary shown to students."""

    criterion_key: str
    label: str
    weight: float


class UnitCriteriaUpdateRequest(BaseSchemaModel):
    """Replace active criteria for a unit; weights must total 100%."""

    criteria: list[CriterionConfigInput] = pydantic.Field(..., min_length=1, max_length=10)

    @pydantic.model_validator(mode="after")
    def _validate_weights_and_keys(self) -> "UnitCriteriaUpdateRequest":
        total_weight = sum(item.weight for item in self.criteria)
        if abs(total_weight - 100.0) > 0.01:
            raise ValueError(f"Criterion weights must total 100% (got {total_weight:.2f}%).")
        keys = [item.criterion_key for item in self.criteria]
        if len(keys) != len(set(keys)):
            raise ValueError("criterion_key values must be unique within a unit.")
        return self


class CommunicationUnitCreateRequest(BaseSchemaModel):
    """Create a new communication unit (position 1..12)."""

    position: int = pydantic.Field(..., ge=1, le=12)
    slug: str = pydantic.Field(..., min_length=2, max_length=100)
    title: str = pydantic.Field(..., min_length=2, max_length=160)
    intro_content: str = ""
    tips_json: list[str] = pydantic.Field(default_factory=list)
    youtube_url_or_id: str | None = None
    video_required: bool = True
    assessment_instructions: str = ""
    min_duration_sec: int = pydantic.Field(default=15, ge=5, le=300)
    max_duration_sec: int = pydantic.Field(default=120, ge=15, le=600)
    passing_percentage: float = pydantic.Field(default=60.0, ge=0, le=100)

    @pydantic.field_validator("title", mode="before")
    @classmethod
    def _strip_title(cls, value: Any) -> Any:
        if isinstance(value, str):
            return value.strip()
        return value

    @pydantic.field_validator("slug")
    @classmethod
    def _validate_slug(cls, value: str) -> str:
        normalized = value.strip().lower()
        if not _SLUG_RE.match(normalized):
            raise ValueError("Slug must contain lowercase letters, numbers, and hyphens only.")
        return normalized

    @pydantic.field_validator("youtube_url_or_id")
    @classmethod
    def _validate_youtube(cls, value: str | None) -> str | None:
        return extract_youtube_video_id(value)

    @pydantic.model_validator(mode="after")
    def _validate_durations(self) -> "CommunicationUnitCreateRequest":
        if self.max_duration_sec < self.min_duration_sec:
            raise ValueError("max_duration_sec must be >= min_duration_sec.")
        return self


_NON_NULLABLE_UPDATE_FIELDS = frozenset(
    {
        "title",
        "intro_content",
        "introContent",
        "tips_json",
        "tipsJson",
        "video_required",
        "videoRequired",
        "assessment_instructions",
        "assessmentInstructions",
        "min_duration_sec",
        "minDurationSec",
        "max_duration_sec",
        "maxDurationSec",
        "passing_percentage",
        "passingPercentage",
        "clear_video",
        "clearVideo",
    }
)


class CommunicationUnitUpdateRequest(BaseSchemaModel):
    """Update unit metadata, intro, YouTube link, or assessment settings."""

    title: str | None = pydantic.Field(default=None, min_length=2, max_length=160)
    intro_content: str | None = None
    tips_json: list[str] | None = None
    youtube_url_or_id: str | None = None
    clear_video: bool = False
    video_required: bool | None = None
    assessment_instructions: str | None = None
    min_duration_sec: int | None = pydantic.Field(default=None, ge=5, le=300)
    max_duration_sec: int | None = pydantic.Field(default=None, ge=15, le=600)
    passing_percentage: float | None = pydantic.Field(default=None, ge=0, le=100)

    @pydantic.model_validator(mode="before")
    @classmethod
    def _reject_explicit_nulls(cls, data: Any) -> Any:
        if isinstance(data, dict):
            for key in _NON_NULLABLE_UPDATE_FIELDS:
                if key in data and data[key] is None:
                    raise ValueError(f"Field '{key}' cannot be null.")
        return data

    @pydantic.field_validator("title", mode="before")
    @classmethod
    def _strip_title(cls, value: Any) -> Any:
        if isinstance(value, str):
            return value.strip()
        return value

    @pydantic.field_validator("youtube_url_or_id")
    @classmethod
    def _validate_youtube(cls, value: str | None) -> str | None:
        return extract_youtube_video_id(value)


class CommunicationUnitStaffResponse(BaseSchemaModel):
    """Full unit representation for facilitator/admin views."""

    id: int
    position: int
    slug: str
    title: str
    intro_content: str
    tips_json: list[str]
    youtube_video_id: str | None
    video_required: bool
    assessment_instructions: str
    min_duration_sec: int
    max_duration_sec: int
    passing_percentage: float
    status: UnitStatus
    criteria: list[CriterionResponse] = pydantic.Field(default_factory=list)
    created_at: datetime.datetime
    updated_at: datetime.datetime
    published_at: datetime.datetime | None = None


class StudentUnitSummaryResponse(BaseSchemaModel):
    """Unit card in the student's 12-unit roadmap."""

    id: int
    position: int
    slug: str
    title: str
    progress_status: ProgressStatus
    lesson_completed: bool
    assessment_passed: bool
    best_score: float | None = None


class StudentUnitDetailResponse(BaseSchemaModel):
    """Unlocked unit detail for student learning and assessment."""

    id: int
    position: int
    slug: str
    title: str
    intro_content: str
    tips_json: list[str]
    youtube_video_id: str | None
    video_required: bool
    assessment_instructions: str
    min_duration_sec: int
    max_duration_sec: int
    passing_percentage: float
    progress_status: ProgressStatus
    lesson_completed: bool
    assessment_passed: bool
    best_score: float | None = None
    criteria: list[StudentCriterionResponse] = pydantic.Field(default_factory=list)
    latest_attempt: "AttemptResultResponse | None" = None


class StudentProgressUpdateRequest(BaseSchemaModel):
    """Mark lesson intro/tips as completed."""

    lesson_completed: bool = True


class StudentProgressResponse(BaseSchemaModel):
    """Updated student progress state for a unit."""

    unit_id: int
    status: ProgressStatus
    lesson_completed: bool
    assessment_passed: bool
    best_score: float | None = None


class AttemptCreateRequest(BaseSchemaModel):
    """Idempotent attempt creation request."""

    client_submission_id: UUID
    content_type: str = "audio/webm"


class AttemptCreateResponse(BaseSchemaModel):
    """Created attempt with presigned S3 upload URL for audio."""

    attempt_id: int
    status: AttemptStatus
    audio_object_key: str
    upload_url: str


class AttemptSubmitRequest(BaseSchemaModel):
    """Submit uploaded audio for asynchronous evaluation."""

    duration_seconds: float | None = pydantic.Field(default=None, gt=0, le=600)


class CriterionResultResponse(BaseSchemaModel):
    """Scored evidence for a single criterion."""

    criterion_key: str
    label: str
    weight_snapshot: float
    score: float
    weighted_score: float
    feedback: str
    raw_value_json: dict[str, Any]


class AttemptResultResponse(BaseSchemaModel):
    """Assessment attempt status and detailed feedback."""

    attempt_id: int
    unit_id: int
    status: AttemptStatus
    failure_code: str | None = None
    transcript: str | None = None
    duration_seconds: float | None = None
    final_score: float | None = None
    passed: bool | None = None
    next_unit_unlocked: bool = False
    criterion_results: list[CriterionResultResponse] = pydantic.Field(default_factory=list)
    created_at: datetime.datetime
    completed_at: datetime.datetime | None = None


class RubricRephraseRequest(BaseSchemaModel):
    """Request to polish a facilitator's rough rubric notes into clear LLM scoring instructions."""

    criterion_label: str = pydantic.Field(..., min_length=1, max_length=120)
    rubric_text: str = pydantic.Field(..., min_length=3, max_length=3000)
    unit_title: str | None = pydantic.Field(default=None, max_length=200)
    assessment_instructions: str | None = pydantic.Field(default=None, max_length=2000)

    @pydantic.field_validator("criterion_label", "rubric_text", mode="before")
    @classmethod
    def _strip_required(cls, v: Any) -> Any:
        if isinstance(v, str):
            return v.strip()
        return v


class RubricRephraseResponse(BaseSchemaModel):
    """Rephrased rubric instructions ready for LLM evaluation."""

    rephrased_rubric: str
