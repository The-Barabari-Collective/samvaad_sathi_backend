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
