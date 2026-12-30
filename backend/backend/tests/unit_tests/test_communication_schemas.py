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
    DEFAULT_STAR_WEIGHTS,
    CommunicationUnitCreateRequest,
    CommunicationUnitUpdateRequest,
    CriterionConfigInput,
    CriterionResponse,
    UnitCriteriaUpdateRequest,
    extract_youtube_video_id,
    resolve_evaluation_type,
    resolve_evaluator_kind,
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


def test_resolve_evaluation_type_and_kind():
    assert resolve_evaluation_type("llm_rubric", {}) == "llm_rubric"
    assert resolve_evaluator_kind("llm_rubric", {}) == "rubric"

    assert resolve_evaluation_type("llm_rubric", {"framework": "star"}) == "llm_star"
    assert resolve_evaluator_kind("llm_rubric", {"framework": "star"}) == "star"

    assert resolve_evaluation_type("llm_rubric", {"framework": "unknown"}) == "unsupported"
    assert resolve_evaluation_type("formula_wpm", {}) == "formula_wpm"
    assert resolve_evaluator_kind("formula_wpm", {}) is None


def test_star_criterion_defaults_and_custom_weights():
    default_star = CriterionConfigInput(
        criterion_key="star_story",
        label="STAR Storytelling",
        method="llm_rubric",
        weight=100,
        config_json={"framework": "star"},
    )
    assert default_star.config_json["framework"] == "star"
    assert default_star.config_json["framework_version"] == 1
    assert default_star.config_json["star_weights"] == DEFAULT_STAR_WEIGHTS

    custom_star = CriterionConfigInput(
        criterion_key="star_story",
        label="STAR Storytelling",
        method="llm_rubric",
        weight=100,
        config_json={
            "framework": "star",
            "starWeights": {"situation": 15, "task": 20, "action": 40, "result": 25},
        },
    )
    assert custom_star.config_json["star_weights"] == {
        "situation": 15.0,
        "task": 20.0,
        "action": 40.0,
        "result": 25.0,
    }

    with pytest.raises(ValidationError):
        CriterionConfigInput(
            criterion_key="star_story",
            label="STAR Storytelling",
            method="llm_rubric",
            weight=100,
            config_json={
                "framework": "star",
                "star_weights": {"situation": 30, "task": 30, "action": 30, "result": 30},
            },
        )

    with pytest.raises(ValidationError):
        CriterionConfigInput(
            criterion_key="star_story",
            label="STAR Storytelling",
            method="llm_rubric",
            weight=100,
            config_json={"framework": "unknown_framework"},
        )

    # Zero is allowed on individual STAR attributes as long as total is 100.
    zero_attr_star = CriterionConfigInput(
        criterion_key="star_story",
        label="STAR Storytelling",
        method="llm_rubric",
        weight=100,
        config_json={
            "framework": "star",
            "star_weights": {"situation": 0, "task": 0, "action": 60, "result": 40},
        },
    )
    assert zero_attr_star.config_json["star_weights"]["situation"] == 0.0

    # Extra unknown keys in star_weights are forbidden.
    with pytest.raises(ValidationError):
        CriterionConfigInput(
            criterion_key="star_story",
            label="STAR Storytelling",
            method="llm_rubric",
            weight=100,
            config_json={
                "framework": "star",
                "star_weights": {
                    "situation": 25,
                    "task": 25,
                    "action": 25,
                    "result": 25,
                    "extra_key": 0,
                },
            },
        )

    # Unsupported framework_version is rejected.
    with pytest.raises(ValidationError):
        CriterionConfigInput(
            criterion_key="star_story",
            label="STAR Storytelling",
            method="llm_rubric",
            weight=100,
            config_json={"framework": "star", "framework_version": 999},
        )


def test_criterion_response_exposes_derived_evaluation_type():
    resp = CriterionResponse(
        id=1,
        criterion_key="star_story",
        label="STAR Storytelling",
        method="llm_rubric",
        weight=50.0,
        rubric_text="",
        config_json={"framework": "star", "star_weights": DEFAULT_STAR_WEIGHTS},
        sort_order=1,
        is_active=True,
    )
    dumped = resp.model_dump(by_alias=True)
    assert dumped["evaluationType"] == "llm_star"
    assert dumped["evaluatorKind"] == "star"


def test_slug_min_length_enforced_after_strip():
    with pytest.raises(ValidationError):
        CommunicationUnitCreateRequest(position=1, slug=" a ", title="Valid Title")


def test_formula_config_json_validation():
    ok_wpm = CriterionConfigInput(
        criterion_key="wpm",
        label="Pace",
        method="formula_wpm",
        weight=50,
        config_json={"ideal_min_wpm": 110, "ideal_max_wpm": 150},
    )
    assert ok_wpm.config_json["ideal_min_wpm"] == 110

    for bad_wpm in (
        {"ideal_min_wpm": 160, "ideal_max_wpm": 120},
        {"ideal_min_wpm": 170},
        {"ideal_min_wpm": "fast"},
        {"ideal_min_wpm": True},
        {"ideal_max_wpm": 0},
        {"ideal_max_wpm": None},
    ):
        with pytest.raises(ValidationError):
            CriterionConfigInput(
                criterion_key="wpm",
                label="Pace",
                method="formula_wpm",
                weight=50,
                config_json=bad_wpm,
            )

    for bad_pacing in (
        {"max_long_pause_sec": 0},
        {"max_long_pause_sec": -1.5},
        {"max_long_pause_sec": "two"},
        {"max_long_pause_sec": False},
    ):
        with pytest.raises(ValidationError):
            CriterionConfigInput(
                criterion_key="pause",
                label="Pauses",
                method="formula_pacing",
                weight=50,
                config_json=bad_pacing,
            )

    for bad_filler in (
        {"filler_terms": "um"},
        {"filler_terms": [123]},
        {"filler_terms": [""]},
        {"filler_terms": None},
    ):
        with pytest.raises(ValidationError):
            CriterionConfigInput(
                criterion_key="fillers",
                label="Fillers",
                method="formula_filler",
                weight=50,
                config_json=bad_filler,
            )


def test_evaluator_version_column_matches_migration_length():
    col = CommunicationCriterionResult.__table__.c.evaluator_version
    assert col.type.length == 32
