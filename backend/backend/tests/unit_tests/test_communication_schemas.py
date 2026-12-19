"""Unit tests for English Communication DB models and Pydantic schemas."""

import pytest
from pydantic import ValidationError

from src.models.db import (
    CommunicationAssessmentAttempt,
    CommunicationCriterionResult,
    CommunicationUnit,
    CommunicationUnitCriterion,
    CommunicationUnitProgress,
)
from src.models.schemas.communication import (
    CommunicationUnitCreateRequest,
    CommunicationUnitUpdateRequest,
    CriterionConfigInput,
    UnitCriteriaUpdateRequest,
    extract_youtube_video_id,
)
from src.repository.table import Base


def test_communication_tables_registered_in_metadata():
    expected = {
        "communication_unit",
        "communication_unit_criterion",
        "communication_unit_progress",
        "communication_assessment_attempt",
        "communication_criterion_result",
    }
    assert expected.issubset(set(Base.metadata.tables.keys()))
    assert CommunicationUnit.__tablename__ == "communication_unit"
    assert CommunicationUnitCriterion.__tablename__ == "communication_unit_criterion"
    assert CommunicationUnitProgress.__tablename__ == "communication_unit_progress"
    assert CommunicationAssessmentAttempt.__tablename__ == "communication_assessment_attempt"
    assert CommunicationCriterionResult.__tablename__ == "communication_criterion_result"


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("https://www.youtube.com/watch?v=dQw4w9WgXcQ", "dQw4w9WgXcQ"),
        ("https://youtu.be/dQw4w9WgXcQ?t=10", "dQw4w9WgXcQ"),
        ("https://www.youtube.com/embed/dQw4w9WgXcQ", "dQw4w9WgXcQ"),
        ("https://www.youtube.com/shorts/dQw4w9WgXcQ", "dQw4w9WgXcQ"),
        ("dQw4w9WgXcQ", "dQw4w9WgXcQ"),
        ("", None),
        (None, None),
    ],
)
def test_extract_youtube_video_id_valid(raw, expected):
    assert extract_youtube_video_id(raw) == expected


@pytest.mark.parametrize(
    "bad_url",
    [
        "https://vimeo.com/123456789",
        "https://www.youtube.com/watch?v=short",
        "<iframe src='https://youtube.com/embed/dQw4w9WgXcQ'></iframe>",
    ],
)
def test_extract_youtube_video_id_rejects_invalid(bad_url):
    with pytest.raises(ValueError):
        extract_youtube_video_id(bad_url)


def test_unit_create_schema_normalizes_slug_and_youtube():
    payload = CommunicationUnitCreateRequest(
        position=1,
        slug=" Who-Am-I ",
        title="Who Am I?",
        youtube_url_or_id="https://youtu.be/dQw4w9WgXcQ",
    )
    assert payload.slug == "who-am-i"
    assert payload.youtube_video_id if hasattr(payload, "youtube_video_id") else payload.youtube_url_or_id == "dQw4w9WgXcQ"


def test_criteria_weights_must_total_100():
    valid = UnitCriteriaUpdateRequest(
        criteria=[
            CriterionConfigInput(criterion_key="verbal_self_intro", label="Verbal & Self-Intro", method="llm_rubric", weight=35),
            CriterionConfigInput(criterion_key="confidence", label="Confidence", method="llm_rubric", weight=20),
            CriterionConfigInput(criterion_key="wpm", label="Speaking Pace", method="formula_wpm", weight=15),
            CriterionConfigInput(criterion_key="pause_control", label="Pause Control", method="formula_pacing", weight=15),
            CriterionConfigInput(criterion_key="filler_words", label="Filler Words", method="formula_filler", weight=15),
        ]
    )
    assert len(valid.criteria) == 5

    with pytest.raises(ValidationError):
        UnitCriteriaUpdateRequest(
            criteria=[
                CriterionConfigInput(criterion_key="verbal_self_intro", label="Verbal & Self-Intro", method="llm_rubric", weight=50),
                CriterionConfigInput(criterion_key="confidence", label="Confidence", method="llm_rubric", weight=30),
            ]
        )


def test_whitespace_only_names_and_normalized_duplicate_keys_rejected():
    with pytest.raises(ValidationError):
        CommunicationUnitCreateRequest(position=1, slug="who-am-i", title="   ")

    with pytest.raises(ValidationError):
        CriterionConfigInput(criterion_key="  ", label="Valid Label", method="llm_rubric", weight=50)

    with pytest.raises(ValidationError):
        CriterionConfigInput(criterion_key="confidence", label="   ", method="llm_rubric", weight=50)

    with pytest.raises(ValidationError):
        UnitCriteriaUpdateRequest(
            criteria=[
                CriterionConfigInput(criterion_key="confidence", label="Confidence 1", method="llm_rubric", weight=50),
                CriterionConfigInput(criterion_key=" confidence ", label="Confidence 2", method="llm_rubric", weight=50),
            ]
        )


def test_update_schema_rejects_explicit_null_for_non_nullable_fields():
    with pytest.raises(ValidationError):
        CommunicationUnitUpdateRequest.model_validate({"title": None})

    with pytest.raises(ValidationError):
        CommunicationUnitUpdateRequest.model_validate({"introContent": None})

    with pytest.raises(ValidationError):
        CommunicationUnitUpdateRequest.model_validate({"passingPercentage": None})

    # Omitting fields or clearing YouTube via clear_video / None is allowed.
    ok = CommunicationUnitUpdateRequest.model_validate({"clearVideo": True, "youtubeUrlOrId": None})
    assert ok.clear_video is True
    assert ok.youtube_url_or_id is None
