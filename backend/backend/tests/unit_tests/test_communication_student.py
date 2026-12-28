"""Unit tests for student English Communication APIs and evaluation pipeline."""

import asyncio
import datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock

import fastapi
import pytest
from fastapi.testclient import TestClient

from src.api.dependencies.auth import get_current_user
from src.api.dependencies.session import get_async_session
from src.api.endpoints import router as api_router
from src.api.routes import communication as student_comm_module
from src.api.routes.communication import router as student_comm_router
from src.models.db.communication import (
    CommunicationAssessmentAttempt,
    CommunicationCriterionResult,
    CommunicationUnit,
    CommunicationUnitProgress,
)
from src.repository.crud.communication import CommunicationCRUDRepository
from src.services import communication_evaluator as evaluator_module
from src.services.communication_evaluator import (
    TransientEvaluationError,
    evaluate_attempt_pipeline,
    evaluate_fillers,
    evaluate_llm_star_criterion,
    evaluate_pacing,
    evaluate_wpm,
)


def _build_student_client():
    app = fastapi.FastAPI()
    app.include_router(student_comm_router)
    app.dependency_overrides[get_current_user] = lambda: SimpleNamespace(id=55, role="student")
    app.dependency_overrides[get_async_session] = lambda: SimpleNamespace()
    return TestClient(app)


def test_student_communication_routes_mounted():
    paths = {route.path for route in api_router.routes}
    assert "/v2/communication/units" in paths
    assert "/v2/communication/units/{slug}" in paths
    assert "/v2/communication/attempts/{attempt_id}/submit" in paths


def test_deterministic_evaluators():
    score_wpm, raw_wpm, _ = evaluate_wpm(65, 30.0)
    assert raw_wpm["wpm"] == 130.0
    assert score_wpm == 100.0

    words = [
        {"word": "Hello", "start": 0.0, "end": 0.4},
        {"word": "my", "start": 0.5, "end": 0.7},
        {"word": "name", "start": 0.8, "end": 1.1},
        {"word": "is", "start": 4.0, "end": 4.2},
        {"word": "Asha", "start": 4.3, "end": 4.8},
    ]
    score_pace, raw_pace, _ = evaluate_pacing(words, 5.0, {"max_long_pause_sec": 2.0})
    assert raw_pace["long_pause_count"] == 1
    assert raw_pace["longest_pause_sec"] == 2.9
    assert 0 <= score_pace <= 100

    score_fill, raw_fill, _ = evaluate_fillers(
        "Um hello I am uh Asha and actually I study CS", 30.0
    )
    assert raw_fill["total_fillers"] == 3
    assert score_fill < 100.0

    # Normal usage of "like" and "so" must not be penalized by defaults.
    score_clean, raw_clean, _ = evaluate_fillers(
        "I would like to introduce myself so that we can talk.", 30.0
    )
    assert raw_clean["total_fillers"] == 0
    assert score_clean == 100.0

    # Short speech segment (< 5s span) and None timestamps must not penalize or crash.
    short_words = [
        {"word": "Hello", "start": 0.0, "end": 0.4},
        {"word": "broken", "start": None, "end": 0.5},
        {"word": "world", "start": 0.6, "end": 1.2},
    ]
    short_score, short_raw, short_fb = evaluate_pacing(short_words, 8.0)
    assert short_raw["ideal_pace_pct"] == 70.0
    assert short_score == 82.0
    assert "Smooth" in short_fb

    # 5.0s span with IEEE-754 rounding (0.3 -> 5.3) where 5-s windows execute 0 times
    # must also fall back to 70.0 instead of 0.0.
    boundary_words = [
        {"word": "Start", "start": 0.3, "end": 0.7},
        {"word": "mid", "start": 2.0, "end": 2.4},
        {"word": "here", "start": 3.5, "end": 3.9},
        {"word": "End", "start": 4.9, "end": 5.3},
    ]
    boundary_score, boundary_raw, _ = evaluate_pacing(boundary_words, 5.3)
    assert boundary_raw["ideal_pace_pct"] == 70.0
    assert boundary_score == 82.0


def test_get_locked_unit_returns_403_unit_locked(monkeypatch):
    unit2 = SimpleNamespace(id=2, position=2, slug="my-world", title="My World")
    monkeypatch.setattr(
        CommunicationCRUDRepository,
        "get_published_unit_by_slug_for_student",
        AsyncMock(return_value=(unit2, [], None, False)),
    )
    client = _build_student_client()
    resp = client.get("/v2/communication/units/my-world")
    assert resp.status_code == 403
    assert resp.json()["detail"]["code"] == "UNIT_LOCKED"


def test_student_unit_detail_hides_internal_rubric_fields(monkeypatch):
    unit1 = SimpleNamespace(
        id=1,
        position=1,
        slug="who-am-i",
        title="Who Am I?",
        intro_content="Intro",
        tips_json=["Tip 1"],
        youtube_video_id="dQw4w9WgXcQ",
        video_required=True,
        assessment_instructions="Speak clearly.",
        min_duration_sec=15,
        max_duration_sec=120,
        passing_percentage=60.0,
    )
    crit = SimpleNamespace(
        id=99,
        criterion_key="verbal_self_intro",
        label="Verbal & Self-Intro",
        method="llm_rubric",
        weight=35.0,
        rubric_text="SECRET INTERNAL PROMPT",
        config_json={"internal": True},
        sort_order=1,
        is_active=True,
    )
    monkeypatch.setattr(
        CommunicationCRUDRepository,
        "get_published_unit_by_slug_for_student",
        AsyncMock(return_value=(unit1, [crit], None, True)),
    )
    monkeypatch.setattr(
        CommunicationCRUDRepository,
        "get_latest_attempt_for_student_unit",
        AsyncMock(return_value=None),
    )
    client = _build_student_client()
    resp = client.get("/v2/communication/units/who-am-i")
    assert resp.status_code == 200
    c_json = resp.json()["criteria"][0]
    assert set(c_json.keys()) == {"criterionKey", "label", "weight"}


def test_list_units_shows_unit1_available_and_unit2_locked(monkeypatch):
    u1 = SimpleNamespace(id=1, position=1, slug="who-am-i", title="Who Am I?")
    u2 = SimpleNamespace(id=2, position=2, slug="my-world", title="My World")
    monkeypatch.setattr(
        CommunicationCRUDRepository,
        "list_published_units_for_student",
        AsyncMock(return_value=[(u1, None), (u2, None)]),
    )
    client = _build_student_client()
    resp = client.get("/v2/communication/units")
    assert resp.status_code == 200
    data = resp.json()
    assert data[0]["progressStatus"] == "not_started"
    assert data[1]["progressStatus"] == "locked"


def test_submit_returns_503_on_redis_outage_and_reenqueues_on_retry(monkeypatch):
    now = datetime.datetime.now(datetime.timezone.utc)
    attempt = CommunicationAssessmentAttempt(
        id=15,
        student_id=55,
        unit_id=1,
        client_submission_id="sub-15",
        status="submitted",
        criteria_snapshot_json={"unit_config": {}, "criteria": []},
        created_at=now,
    )
    monkeypatch.setattr(
        CommunicationCRUDRepository,
        "get_attempt_for_student",
        AsyncMock(return_value=(attempt, [], False)),
    )
    enqueue_mock = AsyncMock(return_value=None)
    monkeypatch.setattr(student_comm_module, "enqueue_job", enqueue_mock)

    client = _build_student_client()
    resp1 = client.post("/v2/communication/attempts/15/submit", json={})
    assert resp1.status_code == 503

    enqueue_mock.return_value = "communication-attempt-15"
    resp2 = client.post("/v2/communication/attempts/15/submit", json={})
    assert resp2.status_code == 200
    enqueue_mock.assert_awaited_with(
        "evaluate_communication_attempt_task",
        attempt_id=15,
        _job_id="communication-attempt-15",
    )


def test_evaluate_pipeline_skips_when_already_claimed():
    class _UnclaimedSession:
        async def execute(self, _stmt):
            return SimpleNamespace(scalar_one_or_none=lambda: None)

        async def rollback(self):
            return None

    asyncio.run(evaluate_attempt_pipeline(_UnclaimedSession(), 99))  # type: ignore[arg-type]


def test_evaluate_pipeline_retries_on_stt_error_then_marks_transcription_error():
    now = datetime.datetime.now(datetime.timezone.utc)
    attempt = CommunicationAssessmentAttempt(
        id=10,
        student_id=55,
        unit_id=1,
        client_submission_id="sub-1",
        audio_object_key="communication/55/unit-1/sub-1.webm",
        status="submitted",
        criteria_snapshot_json=[
            {
                "id": 1,
                "criterion_key": "wpm",
                "label": "WPM",
                "method": "formula_wpm",
                "weight": 100.0,
                "config_json": {},
            }
        ],
        created_at=now,
    )
    unit = CommunicationUnit(
        id=1, position=1, slug="who-am-i", title="Who Am I?", passing_percentage=60.0, assessment_instructions="Intro"
    )

    class _FakeSession:
        def __init__(self):
            self.calls = 0

        async def execute(self, _stmt):
            self.calls += 1
            if self.calls in {1, 4}:  # claim attempt
                return SimpleNamespace(scalar_one_or_none=lambda: attempt.id)
            if self.calls in {2, 5, 7}:  # load attempt / refresh
                return SimpleNamespace(scalar_one_or_none=lambda: attempt)
            if self.calls in {3, 6}:  # load unit
                return SimpleNamespace(scalar_one_or_none=lambda: unit)
            return SimpleNamespace(scalar_one_or_none=lambda: None)

        async def commit(self):
            return None

        async def rollback(self):
            return None

    session = _FakeSession()

    async def _fake_audio(_key):
        return b"audio"

    async def _fake_stt_err(_bytes, _name, language="en"):
        return None, "OpenAI rate limit", 10, "whisper-1"

    with pytest.raises(TransientEvaluationError):
        asyncio.run(
            evaluate_attempt_pipeline(
                session,  # type: ignore[arg-type]
                10,
                job_try=1,
                max_tries=2,
                audio_loader=_fake_audio,
                transcriber=_fake_stt_err,
            )
        )

    asyncio.run(
        evaluate_attempt_pipeline(
            session,  # type: ignore[arg-type]
            10,
            job_try=2,
            max_tries=2,
            audio_loader=_fake_audio,
            transcriber=_fake_stt_err,
        )
    )
    assert attempt.status == "failed"
    assert attempt.failure_code == "TRANSCRIPTION_ERROR"


def test_evaluate_pipeline_enforces_authoritative_duration_and_lesson_completion():
    now = datetime.datetime.now(datetime.timezone.utc)
    snapshot = {
        "unit_config": {
            "assessment_instructions": "Snapshotted instructions",
            "passing_percentage": 60.0,
            "min_duration_sec": 15,
            "max_duration_sec": 120,
        },
        "criteria": [
            {"id": 1, "criterion_key": "verbal_self_intro", "label": "Verbal", "method": "llm_rubric", "weight": 35.0, "rubric_text": "", "config_json": {}},
            {"id": 2, "criterion_key": "confidence", "label": "Confidence", "method": "llm_rubric", "weight": 20.0, "rubric_text": "", "config_json": {}},
            {"id": 3, "criterion_key": "wpm", "label": "WPM", "method": "formula_wpm", "weight": 15.0, "rubric_text": "", "config_json": {}},
            {"id": 4, "criterion_key": "pause_control", "label": "Pacing", "method": "formula_pacing", "weight": 15.0, "rubric_text": "", "config_json": {}},
            {"id": 5, "criterion_key": "filler_words", "label": "Fillers", "method": "formula_filler", "weight": 15.0, "rubric_text": "", "config_json": {}},
        ],
    }
    attempt = CommunicationAssessmentAttempt(
        id=11,
        student_id=55,
        unit_id=1,
        client_submission_id="sub-2",
        audio_object_key="communication/55/unit-1/sub-2.webm",
        duration_seconds=999.0,  # tampered client duration should be ignored
        status="submitted",
        criteria_snapshot_json=snapshot,
        created_at=now,
    )
    unit1 = CommunicationUnit(
        id=1, position=1, slug="who-am-i", title="Who Am I?", passing_percentage=99.0, assessment_instructions="Edited"
    )
    # lesson_completed=False must prevent Unit 2 unlock even if assessment passes
    prog1 = CommunicationUnitProgress(
        id=100, student_id=55, unit_id=1, status="assessment_processing", lesson_completed=False
    )

    class _FakeSession:
        def __init__(self):
            self.added = []
            self.calls = 0

        def add(self, obj):
            self.added.append(obj)

        async def execute(self, _stmt):
            self.calls += 1
            mapping = {
                1: attempt.id,  # atomic claim
                2: attempt,
                3: unit1,
                4: prog1,
            }
            val = mapping.get(self.calls)
            return SimpleNamespace(scalar_one_or_none=lambda v=val: v)

        async def commit(self):
            return None

        async def rollback(self):
            return None

    session = _FakeSession()

    async def _fake_audio(_key):
        return b"audio"

    words = [{"word": f"w{i}", "start": i * 0.45, "end": i * 0.45 + 0.35} for i in range(64)]

    async def _fake_stt(_bytes, _name, language="en"):
        return {"text": "Hello my name is Asha and I study computer science " * 5, "words": words, "duration": 30.0}, None, 10, "whisper-1"

    async def _fake_llm(**_kwargs):
        return 80.0, {"evidence_quotes": ["Hello my name is Asha"]}, "Clear and confident.", "gpt-4o-mini"

    asyncio.run(
        evaluate_attempt_pipeline(
            session,  # type: ignore[arg-type]
            11,
            audio_loader=_fake_audio,
            transcriber=_fake_stt,
            llm_evaluator=_fake_llm,
        )
    )

    assert attempt.status == "scored"
    assert attempt.duration_seconds == 30.0
    assert attempt.passed is True  # used snapshotted 60.0, not live 99.0
    assert prog1.assessment_passed is True
    assert prog1.status == "in_progress"  # NOT completed because lesson_completed is False
    crit_results = [x for x in session.added if isinstance(x, CommunicationCriterionResult)]
    assert len(crit_results) == 5
    unlocked_u2 = [x for x in session.added if isinstance(x, CommunicationUnitProgress) and x.unit_id == 2]
    assert len(unlocked_u2) == 0


def test_evaluate_llm_star_criterion_aggregates_weighted_scores(monkeypatch):
    fake_output = SimpleNamespace(
        situation=SimpleNamespace(
            score=80.0,
            feedback="Clear context.",
            evidence_quotes=["In my internship", "hallucinated quote never spoken"],
        ),
        task=SimpleNamespace(
            score=70.0,
            feedback="Task stated.",
            evidence_quotes=["I had to fix latency"],
        ),
        action=SimpleNamespace(
            score=90.0,
            feedback="Strong action details.",
            evidence_quotes=["I profiled queries", "and added indexes", "third quote dropped"],
        ),
        result=SimpleNamespace(
            score=60.0,
            feedback="Result could be quantified.",
            evidence_quotes=["It became faster"],
        ),
        overall_feedback="Good STAR structure overall; quantify the final outcome.",
    )
    monkeypatch.setattr(
        evaluator_module,
        "structured_output",
        AsyncMock(return_value=(fake_output, None, 150, "gpt-4o-mini")),
    )

    transcript = (
        "In my internship I had to fix latency on our main API. "
        "I profiled queries and added indexes to the database. "
        "It became faster for all users."
    )
    score, raw, feedback, model_name = asyncio.run(
        evaluate_llm_star_criterion(
            criterion_label="STAR Storytelling",
            rubric_text="",
            assessment_instructions="Describe a challenge you solved.",
            transcript=transcript,
            delivery_stats={"word_count": 60, "duration_seconds": 30.0},
            config_json={
                "framework": "star",
                "framework_version": 1,
                "star_weights": {"situation": 10.0, "task": 20.0, "action": 40.0, "result": 30.0},
            },
        )
    )

    # Expected: 80*0.10 + 70*0.20 + 90*0.40 + 60*0.30 = 8 + 14 + 36 + 18 = 76.0
    assert score == 76.0
    assert model_name == "gpt-4o-mini"
    assert "Good STAR structure" in feedback
    assert raw["framework"] == "star"
    assert raw["framework_version"] == 1
    assert raw["prompt_version"] == "star-v1"
    assert raw["model"] == "gpt-4o-mini"
    assert raw["star_weights"] == {"situation": 10.0, "task": 20.0, "action": 40.0, "result": 30.0}
    assert raw["star_breakdown"]["action"]["weighted_score"] == 36.0
    # Unverified quote filtered out; action capped at 2 verified quotes.
    assert raw["star_breakdown"]["situation"]["evidence_quotes"] == ["In my internship"]
    assert raw["star_breakdown"]["action"]["evidence_quotes"] == ["I profiled queries", "and added indexes"]
    assert raw["star_breakdown"]["result"]["evidence_quotes"] == ["It became faster"]


def test_evaluate_llm_star_criterion_raises_transient_on_failure(monkeypatch):
    monkeypatch.setattr(
        evaluator_module,
        "structured_output",
        AsyncMock(return_value=(None, "timeout", 0, "gpt-4o-mini")),
    )

    with pytest.raises(TransientEvaluationError) as exc_info:
        asyncio.run(
            evaluate_llm_star_criterion(
                criterion_label="STAR Storytelling",
                rubric_text="",
                assessment_instructions="Describe a challenge.",
                transcript="Some transcript.",
                delivery_stats={},
                config_json={"framework": "star"},
            )
        )
    assert exc_info.value.code == "LLM_UNAVAILABLE"


def test_evaluate_pipeline_with_llm_star_criterion_and_response_mapping():
    now = datetime.datetime.now(datetime.timezone.utc)
    star_cfg = {
        "framework": "star",
        "framework_version": 1,
        "star_weights": {"situation": 20.0, "task": 20.0, "action": 40.0, "result": 20.0},
    }
    snapshot = {
        "unit_config": {
            "assessment_instructions": "Share a STAR story.",
            "passing_percentage": 60.0,
            "min_duration_sec": 15,
            "max_duration_sec": 120,
        },
        "criteria": [
            {
                "id": 10,
                "criterion_key": "star_story",
                "label": "STAR Storytelling",
                "method": "llm_rubric",
                "weight": 100.0,
                "rubric_text": "",
                "config_json": star_cfg,
            }
        ],
    }
    attempt = CommunicationAssessmentAttempt(
        id=21,
        student_id=55,
        unit_id=1,
        client_submission_id="sub-star-1",
        audio_object_key="communication/55/unit-1/sub-star-1.webm",
        duration_seconds=30.0,
        status="submitted",
        criteria_snapshot_json=snapshot,
        created_at=now,
    )
    unit1 = CommunicationUnit(
        id=1, position=1, slug="star-unit", title="STAR Unit", passing_percentage=60.0, assessment_instructions="Share a STAR story."
    )
    prog1 = CommunicationUnitProgress(
        id=101, student_id=55, unit_id=1, status="assessment_processing", lesson_completed=True
    )

    class _FakeSession:
        def __init__(self):
            self.added = []
            self.calls = 0

        def add(self, obj):
            self.added.append(obj)

        async def execute(self, _stmt):
            self.calls += 1
            mapping = {1: attempt.id, 2: attempt, 3: unit1, 4: prog1, 5: None}
            val = mapping.get(self.calls)
            return SimpleNamespace(scalar_one_or_none=lambda v=val: v)

        async def commit(self):
            return None

        async def rollback(self):
            return None

    session = _FakeSession()
    words = [{"word": f"w{i}", "start": i * 0.45, "end": i * 0.45 + 0.35} for i in range(60)]

    async def _fake_audio(_key):
        return b"audio"

    async def _fake_stt(_bytes, _name, language="en"):
        return {"text": "My situation was... " * 10, "words": words, "duration": 30.0}, None, 10, "whisper-1"

    async def _fake_star(**kwargs):
        assert kwargs["config_json"] == star_cfg
        return (
            85.0,
            {"framework": "star", "star_weights": star_cfg["star_weights"], "star_breakdown": {}},
            "Strong STAR response.",
            "gpt-4o-mini",
        )

    asyncio.run(
        evaluate_attempt_pipeline(
            session,  # type: ignore[arg-type]
            21,
            audio_loader=_fake_audio,
            transcriber=_fake_stt,
            star_evaluator=_fake_star,
        )
    )

    assert attempt.status == "scored"
    assert attempt.final_score == 85.0
    assert attempt.passed is True
    crit_results = [x for x in session.added if isinstance(x, CommunicationCriterionResult)]
    assert len(crit_results) == 1

    resp = student_comm_module._build_attempt_response(attempt, crit_results, False)
    dumped = resp.model_dump(by_alias=True)
    assert dumped["criterionResults"][0]["evaluationType"] == "llm_star"
    assert dumped["criterionResults"][0]["evaluatorKind"] == "star"


@pytest.mark.parametrize(
    ("criterion_entry", "expected_failure_code"),
    [
        (
            {
                "id": 10,
                "criterion_key": "star_story",
                "label": "STAR",
                "method": "llm_rubric",
                "weight": 100.0,
                "config_json": {
                    "framework": "star",
                    "framework_version": 1,
                    "star_weights": {"situation": 50, "task": 50, "action": 50, "result": 50},
                },
            },
            "INVALID_CRITERION_CONFIG",
        ),
        (
            {
                "id": 10,
                "criterion_key": "star_story",
                "label": "STAR",
                "method": "llm_rubric",
                "weight": 100.0,
                "config_json": {"framework": "star", "framework_version": 999},
            },
            "INVALID_CRITERION_CONFIG",
        ),
        (
            {
                "id": 10,
                "criterion_key": "other_ai",
                "label": "Other",
                "method": "llm_rubric",
                "weight": 100.0,
                "config_json": {"framework": "prep"},
            },
            "UNSUPPORTED_CRITERION_METHOD",
        ),
        (
            {
                "id": 10,
                "criterion_key": "legacy_method",
                "label": "Unknown",
                "method": "unknown_method",
                "weight": 100.0,
                "config_json": {},
            },
            "UNSUPPORTED_CRITERION_METHOD",
        ),
    ],
)
def test_evaluate_pipeline_fails_permanently_on_invalid_snapshot_config(
    criterion_entry, expected_failure_code
):
    now = datetime.datetime.now(datetime.timezone.utc)
    snapshot = {
        "unit_config": {
            "assessment_instructions": "Share a story.",
            "passing_percentage": 60.0,
            "min_duration_sec": 15,
            "max_duration_sec": 120,
        },
        "criteria": [criterion_entry],
    }
    attempt = CommunicationAssessmentAttempt(
        id=31,
        student_id=55,
        unit_id=1,
        client_submission_id="sub-bad-cfg",
        audio_object_key="communication/55/unit-1/sub-bad-cfg.webm",
        duration_seconds=30.0,
        status="submitted",
        criteria_snapshot_json=snapshot,
        created_at=now,
    )
    unit1 = CommunicationUnit(
        id=1, position=1, slug="star-unit", title="STAR Unit", passing_percentage=60.0, assessment_instructions="Share a story."
    )

    class _FakeSession:
        def __init__(self):
            self.calls = 0

        async def execute(self, _stmt):
            self.calls += 1
            mapping = {1: attempt.id, 2: attempt, 3: unit1, 4: attempt}
            val = mapping.get(self.calls)
            return SimpleNamespace(scalar_one_or_none=lambda v=val: v)

        async def commit(self):
            return None

        async def rollback(self):
            return None

    session = _FakeSession()
    audio_called = False
    stt_called = False

    async def _fake_audio(_key):
        nonlocal audio_called
        audio_called = True
        return b"audio"

    async def _fake_stt(_bytes, _name, language="en"):
        nonlocal stt_called
        stt_called = True
        return {"text": "My situation was... ", "words": [], "duration": 30.0}, None, 10, "whisper-1"

    asyncio.run(
        evaluate_attempt_pipeline(
            session,  # type: ignore[arg-type]
            31,
            audio_loader=_fake_audio,
            transcriber=_fake_stt,
        )
    )

    assert attempt.status == "failed"
    assert attempt.failure_code == expected_failure_code
    assert audio_called is False
    assert stt_called is False


def test_build_attempt_response_handles_missing_snapshot_metadata():
    now = datetime.datetime.now(datetime.timezone.utc)
    attempt = CommunicationAssessmentAttempt(
        id=41,
        student_id=55,
        unit_id=1,
        client_submission_id="sub-legacy",
        status="scored",
        final_score=90.0,
        passed=True,
        criteria_snapshot_json=[],  # missing metadata
        created_at=now,
        completed_at=now,
    )
    result_row = CommunicationCriterionResult(
        attempt_id=41,
        criterion_id=999,
        criterion_key="wpm",
        weight_snapshot=15.0,
        raw_value_json={"wpm": 130.0},
        score=100.0,
        weighted_score=15.0,
        feedback="Good pace.",
        evaluator_version="v1",
    )
    resp = student_comm_module._build_attempt_response(attempt, [result_row], False)
    dumped = resp.model_dump(by_alias=True)
    assert dumped["criterionResults"][0]["evaluationType"] is None
    assert dumped["criterionResults"][0]["evaluatorKind"] is None


def test_submit_treats_existing_dedup_job_as_enqueued(monkeypatch):
    now = datetime.datetime.now(datetime.timezone.utc)
    submitted_attempt = CommunicationAssessmentAttempt(
        id=42,
        student_id=55,
        unit_id=1,
        client_submission_id="sub-42",
        status="submitted",
        criteria_snapshot_json={"unit_config": {}, "criteria": []},
        created_at=now,
    )
    monkeypatch.setattr(
        CommunicationCRUDRepository,
        "get_attempt_for_student",
        AsyncMock(return_value=(submitted_attempt, [], False)),
    )
    monkeypatch.setattr(student_comm_module, "enqueue_job", AsyncMock(return_value=None))
    monkeypatch.setattr(
        student_comm_module,
        "get_job_status",
        AsyncMock(return_value={"status": "queued"}),
    )

    client = _build_student_client()
    resp_queued = client.post("/v2/communication/attempts/42/submit", json={})
    assert resp_queued.status_code == 200
    assert resp_queued.json()["status"] == "submitted"

    monkeypatch.setattr(
        student_comm_module,
        "get_job_status",
        AsyncMock(return_value={"status": "not_found"}),
    )
    resp_missing = client.post("/v2/communication/attempts/42/submit", json={})
    assert resp_missing.status_code == 503

    # Stale "complete" result key while DB row is still "submitted" clears and re-enqueues.
    clear_mock = AsyncMock(return_value=True)
    enqueue_mock = AsyncMock(side_effect=[None, "communication-attempt-42"])
    monkeypatch.setattr(student_comm_module, "clear_completed_job", clear_mock)
    monkeypatch.setattr(student_comm_module, "enqueue_job", enqueue_mock)
    monkeypatch.setattr(
        student_comm_module,
        "get_job_status",
        AsyncMock(return_value={"status": "complete"}),
    )
    resp_stale_complete = client.post("/v2/communication/attempts/42/submit", json={})
    assert resp_stale_complete.status_code == 200
    clear_mock.assert_awaited_once_with("communication-attempt-42")
    assert enqueue_mock.await_count == 2


def test_submit_does_not_requeue_when_stalled_processing_loses_race_and_revert_keeps_progress(monkeypatch):
    now = datetime.datetime.now(datetime.timezone.utc)
    processing_attempt = CommunicationAssessmentAttempt(
        id=102,
        student_id=55,
        unit_id=1,
        client_submission_id="sub-102",
        status="processing",
        criteria_snapshot_json={"unit_config": {}, "criteria": []},
        created_at=now,
    )
    scored_attempt = CommunicationAssessmentAttempt(
        id=102,
        student_id=55,
        unit_id=1,
        client_submission_id="sub-102",
        status="scored",
        final_score=88.0,
        passed=True,
        criteria_snapshot_json={"unit_config": {}, "criteria": []},
        created_at=now,
    )
    get_mock = AsyncMock(
        side_effect=[
            (processing_attempt, [], False),
            (scored_attempt, [], False),
        ]
    )
    monkeypatch.setattr(CommunicationCRUDRepository, "get_attempt_for_student", get_mock)
    monkeypatch.setattr(student_comm_module, "get_job_status", AsyncMock(return_value={"status": "not_found"}))
    monkeypatch.setattr(
        CommunicationCRUDRepository,
        "requeue_stalled_processing_attempt",
        AsyncMock(return_value=(scored_attempt, False)),
    )
    enqueue_mock = AsyncMock()
    monkeypatch.setattr(student_comm_module, "enqueue_job", enqueue_mock)

    client = _build_student_client()
    resp = client.post("/v2/communication/attempts/102/submit", json={})
    assert resp.status_code == 200
    assert resp.json()["status"] == "scored"
    enqueue_mock.assert_not_awaited()
    assert get_mock.await_args_list[0].kwargs == {}

    # Reverting a stalled "processing" attempt must keep unit progress in assessment_processing.
    executed_stmts = []

    class _RevertSession:
        async def execute(self, stmt):
            executed_stmts.append(stmt)
            return SimpleNamespace(scalar_one_or_none=lambda: 102)

        async def commit(self):
            return None

        async def refresh(self, _obj):
            return None

    repo = CommunicationCRUDRepository(_RevertSession())  # type: ignore[arg-type]
    asyncio.run(
        repo.revert_attempt_submission(
            processing_attempt, previous_status="processing", previous_duration=None
        )
    )
    assert len(executed_stmts) == 1

    executed_stmts.clear()
    asyncio.run(
        repo.revert_attempt_submission(
            processing_attempt, previous_status="started", previous_duration=None
        )
    )
    assert len(executed_stmts) == 2


def test_submit_does_not_overwrite_processing_when_claim_loses_race(monkeypatch):
    now = datetime.datetime.now(datetime.timezone.utc)
    started_attempt = CommunicationAssessmentAttempt(
        id=77,
        student_id=55,
        unit_id=1,
        client_submission_id="sub-77",
        status="started",
        criteria_snapshot_json={"unit_config": {}, "criteria": []},
        created_at=now,
    )
    processing_attempt = CommunicationAssessmentAttempt(
        id=77,
        student_id=55,
        unit_id=1,
        client_submission_id="sub-77",
        status="processing",
        criteria_snapshot_json={"unit_config": {}, "criteria": []},
        created_at=now,
    )
    get_mock = AsyncMock(
        side_effect=[
            (started_attempt, [], False),
            (processing_attempt, [], False),
        ]
    )
    monkeypatch.setattr(CommunicationCRUDRepository, "get_attempt_for_student", get_mock)
    monkeypatch.setattr(
        CommunicationCRUDRepository,
        "mark_attempt_submitted",
        AsyncMock(return_value=(processing_attempt, False)),
    )
    enqueue_mock = AsyncMock()
    monkeypatch.setattr(student_comm_module, "enqueue_job", enqueue_mock)

    client = _build_student_client()
    resp = client.post("/v2/communication/attempts/77/submit", json={"durationSeconds": 25})
    assert resp.status_code == 200
    assert resp.json()["status"] == "processing"
    enqueue_mock.assert_not_awaited()


def test_mark_attempt_submitted_refuses_to_overwrite_processing():
    attempt = CommunicationAssessmentAttempt(
        id=88,
        student_id=55,
        unit_id=1,
        client_submission_id="sub-88",
        status="processing",
        criteria_snapshot_json=[],
    )

    class _FakeSession:
        async def execute(self, _stmt):
            return SimpleNamespace(scalar_one_or_none=lambda: None)

        async def rollback(self):
            return None

        async def refresh(self, _obj):
            return None

        async def commit(self):
            raise AssertionError("commit should not be called when claim fails")

    repo = CommunicationCRUDRepository(_FakeSession())  # type: ignore[arg-type]
    updated, transitioned = asyncio.run(
        repo.mark_attempt_submitted(attempt, duration_seconds=20.0)
    )
    assert transitioned is False
    assert updated.status == "processing"


def test_next_unit_unlocked_after_lesson_completion_and_position_gaps():
    now = datetime.datetime.now(datetime.timezone.utc)
    unit1 = CommunicationUnit(id=1, position=1, slug="u1", title="U1", status="published")
    unit3 = CommunicationUnit(id=3, position=3, slug="u3", title="U3", status="published")
    prog1 = CommunicationUnitProgress(
        id=1,
        student_id=55,
        unit_id=1,
        status="in_progress",
        lesson_completed=False,
        assessment_passed=True,
    )
    added = []

    class _MarkLessonSession:
        def __init__(self):
            self.calls = 0

        def add(self, obj):
            added.append(obj)

        async def execute(self, _stmt):
            self.calls += 1
            mapping = {1: prog1, 2: unit3, 3: None}
            val = mapping.get(self.calls)
            return SimpleNamespace(scalar_one_or_none=lambda v=val: v)

        async def commit(self):
            return None

        async def refresh(self, _obj):
            return None

    repo = CommunicationCRUDRepository(_MarkLessonSession())  # type: ignore[arg-type]
    res_prog = asyncio.run(repo.mark_lesson_completed(55, unit1))
    assert res_prog.status == "completed"
    assert len(added) == 1
    assert added[0].unit_id == 3
    assert added[0].status == "not_started"

    # Also verify get_attempt_for_student falls back to is_unit_unlocked_for_student
    # when next_prog is missing and resolves next published unit across position gaps.
    attempt = CommunicationAssessmentAttempt(
        id=91,
        student_id=55,
        unit_id=1,
        client_submission_id="sub-91",
        status="scored",
        passed=True,
        created_at=now,
    )

    class _GetAttemptSession:
        def __init__(self):
            self.calls = 0

        async def execute(self, _stmt):
            self.calls += 1
            if self.calls == 1:
                return SimpleNamespace(scalar_one_or_none=lambda: attempt)
            if self.calls == 2:
                return SimpleNamespace(scalars=lambda: SimpleNamespace(all=lambda: []))
            mapping = {
                3: unit1,
                4: unit3,
                5: None,   # next_prog missing
                6: unit1,  # is_unit_unlocked_for_student(unit3) -> prev_unit
                7: prog1,  # prev_prog.status == "completed"
            }
            val = mapping.get(self.calls)
            return SimpleNamespace(scalar_one_or_none=lambda v=val: v)

    repo2 = CommunicationCRUDRepository(_GetAttemptSession())  # type: ignore[arg-type]
    found = asyncio.run(repo2.get_attempt_for_student(91, 55))
    assert found is not None
    assert found[2] is True


def test_download_audio_bytes_maps_s3_not_found_to_permanent_error(monkeypatch):
    from botocore.exceptions import ClientError
    from src.services.communication_evaluator import PermanentEvaluationError, download_audio_bytes

    class _FakeS3:
        def head_object(self, **_kw):
            raise ClientError(
                {"Error": {"Code": "404", "Message": "Not Found"}, "ResponseMetadata": {"HTTPStatusCode": 404}},
                "HeadObject",
            )

    monkeypatch.setattr(
        evaluator_module,
        "load_storage_configuration",
        lambda: SimpleNamespace(bucket="test-bucket", client_options={}),
    )
    monkeypatch.setattr(evaluator_module.boto3, "client", lambda *_a, **_kw: _FakeS3())

    with pytest.raises(PermanentEvaluationError) as exc_info:
        asyncio.run(download_audio_bytes("missing/audio.webm"))
    assert exc_info.value.code == "AUDIO_NOT_FOUND"


def test_evaluate_llm_criterion_verifies_quotes_and_star_none_fallback(monkeypatch):
    fake_llm_out = SimpleNamespace(
        score=88.0,
        feedback="Good clear speech.",
        evidence_quotes=["Hello my name is Asha", "made up quote", "I study engineering", "extra quote"],
    )
    monkeypatch.setattr(
        evaluator_module,
        "structured_output",
        AsyncMock(return_value=(fake_llm_out, None, 100, "gpt-4o-mini")),
    )
    score, raw, _fb, _model = asyncio.run(
        evaluator_module.evaluate_llm_criterion(
            criterion_label="Self-Intro",
            rubric_text="Introduce yourself.",
            assessment_instructions="Speak about yourself.",
            transcript="Hello my name is Asha and I study engineering in Pune.",
            delivery_stats={},
        )
    )
    assert score == 88.0
    assert raw["evidence_quotes"] == ["Hello my name is Asha", "I study engineering"]

    # Passing star_evaluator=None to evaluate_attempt_pipeline must fall back cleanly.
    now = datetime.datetime.now(datetime.timezone.utc)
    long_model_id = "ft:gpt-4o-mini-2024-07-18:barabari:communication-eval:1234567890"
    attempt = CommunicationAssessmentAttempt(
        id=95,
        student_id=55,
        unit_id=1,
        client_submission_id="sub-star-none",
        audio_object_key="communication/55/unit-1/sub-star-none.webm",
        duration_seconds=30.0,
        status="submitted",
        criteria_snapshot_json={
            "unit_config": {"assessment_instructions": "STAR", "passing_percentage": 60.0, "min_duration_sec": 15, "max_duration_sec": 120},
            "criteria": [
                {
                    "id": 10,
                    "criterion_key": "star_story",
                    "label": "STAR",
                    "method": "llm_rubric",
                    "weight": 100.0,
                    "rubric_text": "",
                    "config_json": {"framework": "star", "framework_version": 1},
                }
            ],
        },
        created_at=now,
    )
    unit1 = CommunicationUnit(id=1, position=1, slug="u1", title="U1", passing_percentage=60.0)
    prog1 = CommunicationUnitProgress(id=1, student_id=55, unit_id=1, status="assessment_processing", lesson_completed=True)

    class _FakeSession:
        def __init__(self):
            self.added = []
            self.calls = 0

        def add(self, obj):
            self.added.append(obj)

        async def execute(self, _stmt):
            self.calls += 1
            mapping = {1: attempt.id, 2: attempt, 3: unit1, 4: prog1, 5: None}
            val = mapping.get(self.calls)
            return SimpleNamespace(scalar_one_or_none=lambda v=val: v)

        async def commit(self):
            return None

        async def rollback(self):
            return None

    fake_star_out = SimpleNamespace(
        situation=SimpleNamespace(score=80.0, feedback="Good situation.", evidence_quotes=[]),
        task=SimpleNamespace(score=80.0, feedback="Good task.", evidence_quotes=[]),
        action=SimpleNamespace(score=80.0, feedback="Good action.", evidence_quotes=[]),
        result=SimpleNamespace(score=80.0, feedback="Good result.", evidence_quotes=[]),
        overall_feedback="Solid STAR story.",
    )
    monkeypatch.setattr(
        evaluator_module,
        "structured_output",
        AsyncMock(return_value=(fake_star_out, None, 120, long_model_id)),
    )
    monkeypatch.setitem(
        evaluator_module.LLM_EVALUATORS,
        ("star", 1),
        evaluator_module.evaluate_llm_star_criterion,
    )

    session = _FakeSession()
    words = [{"word": f"w{i}", "start": i * 0.45, "end": i * 0.45 + 0.35} for i in range(60)]
    asyncio.run(
        evaluate_attempt_pipeline(
            session,  # type: ignore[arg-type]
            95,
            audio_loader=AsyncMock(return_value=b"audio"),
            transcriber=AsyncMock(return_value=({"text": "My story " * 15, "words": words, "duration": 30.0}, None, 10, "whisper-1")),
            star_evaluator=None,
        )
    )
    assert attempt.status == "scored"
    crit_results = [x for x in session.added if isinstance(x, CommunicationCriterionResult)]
    assert len(crit_results) == 1
    assert crit_results[0].evaluator_version == long_model_id[:32]


def test_create_attempt_rejects_cross_unit_submission_id_and_finalized_upload_url(monkeypatch):
    unit2 = SimpleNamespace(id=2, position=2, slug="my-world", title="My World")
    monkeypatch.setattr(
        CommunicationCRUDRepository,
        "get_published_unit_by_slug_for_student",
        AsyncMock(return_value=(unit2, [], None, True)),
    )

    # 1) Cross-unit client_submission_id returns 409.
    existing_other_unit = CommunicationAssessmentAttempt(
        id=12, student_id=55, unit_id=1, client_submission_id="11111111-1111-1111-1111-111111111111", status="started"
    )

    class _FakeRepoSession:
        async def execute(self, _stmt):
            return SimpleNamespace(scalar_one_or_none=lambda: existing_other_unit)

    repo = CommunicationCRUDRepository(_FakeRepoSession())  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="different unit"):
        asyncio.run(
            repo.create_or_get_attempt(
                student_id=55,
                unit=unit2,  # type: ignore[arg-type]
                criteria=[],
                client_submission_id="11111111-1111-1111-1111-111111111111",
                audio_object_key="k",
            )
        )

    # 2) Existing scored attempt does not issue a fresh presigned upload URL.
    scored_attempt = CommunicationAssessmentAttempt(
        id=13,
        student_id=55,
        unit_id=2,
        client_submission_id="22222222-2222-2222-2222-222222222222",
        audio_object_key="k",
        status="scored",
    )
    monkeypatch.setattr(
        CommunicationCRUDRepository,
        "create_or_get_attempt",
        AsyncMock(return_value=scored_attempt),
    )
    presign_mock = AsyncMock()
    monkeypatch.setattr(student_comm_module, "create_presigned_audio_upload_url", presign_mock)

    client = _build_student_client()
    resp = client.post(
        "/v2/communication/units/my-world/attempts",
        json={
            "clientSubmissionId": "22222222-2222-2222-2222-222222222222",
            "contentType": "audio/webm",
        },
    )
    assert resp.status_code == 409
    presign_mock.assert_not_called()


def test_short_speech_preserves_avg_wpm_for_pacing_practice_and_interview_analysis():
    from src.services.pace_analysis import calculate_pace_metrics, provide_pace_feedback

    short_words = [
        {"word": "Hello", "start": 0.0, "end": 0.4},
        {"word": "my", "start": 0.5, "end": 0.8},
        {"word": "name", "start": 0.9, "end": 1.2},
        {"word": "is", "start": 1.3, "end": 1.5},
        {"word": "Asha", "start": 1.6, "end": 2.0},
    ]
    metrics = calculate_pace_metrics(short_words)
    assert metrics is not None
    assert metrics["avg_wpm"] == 150.0
    assert "window_count" not in metrics

    feedback_res = provide_pace_feedback({"words": short_words})
    assert isinstance(feedback_res, dict)
    assert feedback_res["wpm"] == 150.0
    assert "feedback" in feedback_res


def test_mark_lesson_completed_recovers_from_concurrent_insert_integrity_error():
    from sqlalchemy.exc import IntegrityError

    unit1 = CommunicationUnit(id=1, position=1, slug="u1", title="U1", status="published")
    unit2 = CommunicationUnit(id=2, position=2, slug="u2", title="U2", status="published")
    winner_prog = CommunicationUnitProgress(
        id=10,
        student_id=55,
        unit_id=1,
        status="in_progress",
        lesson_completed=False,
        assessment_passed=True,
    )
    added = []

    class _RaceSession:
        def __init__(self):
            self.exec_calls = 0
            self.commit_calls = 0
            self.rolled_back = False

        def add(self, obj):
            added.append(obj)

        async def execute(self, _stmt):
            self.exec_calls += 1
            if self.exec_calls == 1:
                return SimpleNamespace(scalar_one_or_none=lambda: None)
            if self.exec_calls == 2:
                return SimpleNamespace(scalar_one=lambda: winner_prog)
            if self.exec_calls == 3:
                return SimpleNamespace(scalar_one_or_none=lambda: unit2)
            return SimpleNamespace(scalar_one_or_none=lambda: None)

        async def commit(self):
            self.commit_calls += 1
            if self.commit_calls == 1:
                raise IntegrityError("INSERT", {}, Exception("duplicate key"))

        async def rollback(self):
            self.rolled_back = True

        async def refresh(self, _obj):
            return None

    session = _RaceSession()
    repo = CommunicationCRUDRepository(session)  # type: ignore[arg-type]
    prog = asyncio.run(repo.mark_lesson_completed(55, unit1))

    assert session.rolled_back is True
    assert session.commit_calls == 2
    assert prog is winner_prog
    assert prog.lesson_completed is True
    assert prog.status == "completed"
    assert any(
        isinstance(obj, CommunicationUnitProgress) and obj.unit_id == 2 and obj.status == "not_started"
        for obj in added
    )


def test_submit_recovers_stalled_processing_attempt_when_job_missing_or_finished(monkeypatch):
    now = datetime.datetime.now(datetime.timezone.utc)
    processing_attempt = CommunicationAssessmentAttempt(
        id=101,
        student_id=55,
        unit_id=1,
        client_submission_id="sub-101",
        status="processing",
        criteria_snapshot_json={"unit_config": {}, "criteria": []},
        created_at=now,
    )
    requeued_attempt = CommunicationAssessmentAttempt(
        id=101,
        student_id=55,
        unit_id=1,
        client_submission_id="sub-101",
        status="submitted",
        criteria_snapshot_json={"unit_config": {}, "criteria": []},
        created_at=now,
    )
    monkeypatch.setattr(
        CommunicationCRUDRepository,
        "get_attempt_for_student",
        AsyncMock(return_value=(processing_attempt, [], False)),
    )

    # 1) Active job in Redis -> stays processing, does not re-enqueue.
    requeue_mock = AsyncMock(return_value=(requeued_attempt, True))
    monkeypatch.setattr(
        CommunicationCRUDRepository, "requeue_stalled_processing_attempt", requeue_mock
    )
    monkeypatch.setattr(
        student_comm_module, "get_job_status", AsyncMock(return_value={"status": "in_progress"})
    )
    clear_mock = AsyncMock(return_value=True)
    monkeypatch.setattr(student_comm_module, "clear_completed_job", clear_mock)
    enqueue_mock = AsyncMock(return_value="communication-attempt-101")
    monkeypatch.setattr(student_comm_module, "enqueue_job", enqueue_mock)

    client = _build_student_client()
    resp_active = client.post("/v2/communication/attempts/101/submit", json={})
    assert resp_active.status_code == 200
    assert resp_active.json()["status"] == "processing"
    requeue_mock.assert_not_awaited()
    enqueue_mock.assert_not_awaited()

    # 2) Missing job in Redis ("not_found") -> resets to submitted and re-enqueues.
    monkeypatch.setattr(
        student_comm_module, "get_job_status", AsyncMock(return_value={"status": "not_found"})
    )
    resp_missing = client.post("/v2/communication/attempts/101/submit", json={})
    assert resp_missing.status_code == 200
    assert resp_missing.json()["status"] == "submitted"
    requeue_mock.assert_awaited_once()
    clear_mock.assert_not_awaited()
    enqueue_mock.assert_awaited_with(
        "evaluate_communication_attempt_task",
        attempt_id=101,
        _job_id="communication-attempt-101",
    )

    # 3) Stale failed/complete result key -> clears result key, resets, and re-enqueues.
    requeue_mock.reset_mock()
    enqueue_mock.reset_mock()
    monkeypatch.setattr(
        student_comm_module, "get_job_status", AsyncMock(return_value={"status": "failed"})
    )
    resp_failed_job = client.post("/v2/communication/attempts/101/submit", json={})
    assert resp_failed_job.status_code == 200
    assert resp_failed_job.json()["status"] == "submitted"
    clear_mock.assert_awaited_once_with("communication-attempt-101")
    requeue_mock.assert_awaited_once()
    enqueue_mock.assert_awaited_once()


def test_create_or_get_attempt_recovers_when_concurrent_progress_insert_wins():
    from sqlalchemy.exc import IntegrityError

    unit1 = CommunicationUnit(
        id=1,
        position=1,
        slug="who-am-i",
        title="Who Am I?",
        assessment_instructions="Speak clearly.",
        passing_percentage=60.0,
        min_duration_sec=15,
        max_duration_sec=120,
    )
    added = []

    class _ConcurrentFirstAttemptSession:
        def __init__(self):
            self.exec_calls = 0
            self.commit_calls = 0
            self.rolled_back = False

        def add(self, obj):
            added.append(obj)

        async def execute(self, _stmt):
            self.exec_calls += 1
            # 1: initial attempt check -> None
            # 2: progress check -> None
            # 3: post-IntegrityError attempt check -> None (different submission_id won progress insert)
            return SimpleNamespace(scalar_one_or_none=lambda: None)

        async def commit(self):
            self.commit_calls += 1
            if self.commit_calls == 1:
                raise IntegrityError("INSERT", {}, Exception("uq_communication_progress_student_unit"))

        async def rollback(self):
            self.rolled_back = True

        async def refresh(self, _obj):
            return None

    session = _ConcurrentFirstAttemptSession()
    repo = CommunicationCRUDRepository(session)  # type: ignore[arg-type]
    attempt = asyncio.run(
        repo.create_or_get_attempt(
            student_id=55,
            unit=unit1,
            criteria=[],
            client_submission_id="33333333-3333-3333-3333-333333333333",
            audio_object_key="communication/55/unit-1/3333.webm",
        )
    )
    assert session.rolled_back is True
    assert session.commit_calls == 2
    assert attempt.client_submission_id == "33333333-3333-3333-3333-333333333333"
    assert attempt.unit_id == 1
    assert sum(1 for obj in added if isinstance(obj, CommunicationUnitProgress)) == 1
    assert sum(1 for obj in added if isinstance(obj, CommunicationAssessmentAttempt)) == 2


def test_evaluate_pipeline_releases_db_session_before_slow_io():
    now = datetime.datetime.now(datetime.timezone.utc)
    snapshot = {
        "unit_config": {
            "assessment_instructions": "Introduce yourself.",
            "passing_percentage": 60.0,
            "min_duration_sec": 15,
            "max_duration_sec": 120,
        },
        "criteria": [
            {
                "id": 3,
                "criterion_key": "wpm",
                "label": "WPM",
                "method": "formula_wpm",
                "weight": 100.0,
                "rubric_text": "",
                "config_json": {},
            }
        ],
    }
    attempt = CommunicationAssessmentAttempt(
        id=77,
        student_id=55,
        unit_id=1,
        client_submission_id="sub-77",
        audio_object_key="communication/55/unit-1/sub-77.webm",
        status="submitted",
        criteria_snapshot_json=snapshot,
        created_at=now,
    )
    unit1 = CommunicationUnit(
        id=1, position=1, slug="u1", title="U1", passing_percentage=60.0, assessment_instructions="Intro"
    )
    prog1 = CommunicationUnitProgress(
        id=201, student_id=55, unit_id=1, status="assessment_processing", lesson_completed=True
    )

    events = []
    sessions = []

    class _ShortSession:
        def __init__(self, idx: int):
            self.idx = idx
            self.calls = 0
            self.closed = False
            self.committed = False
            self.added = []

        def add(self, obj):
            self.added.append(obj)

        async def execute(self, _stmt):
            self.calls += 1
            if self.idx == 1:
                mapping = {1: attempt.id, 2: attempt, 3: unit1}
                val = mapping.get(self.calls)
                return SimpleNamespace(scalar_one_or_none=lambda v=val: v)
            mapping = {1: attempt, 2: prog1, 3: None}
            val = mapping.get(self.calls)
            return SimpleNamespace(scalar_one_or_none=lambda v=val: v)

        async def commit(self):
            self.committed = True
            events.append(f"s{self.idx}_commit")

        async def rollback(self):
            events.append(f"s{self.idx}_rollback")

        async def close(self):
            self.closed = True
            events.append(f"s{self.idx}_close")

    def _factory():
        s = _ShortSession(len(sessions) + 1)
        sessions.append(s)
        events.append(f"s{s.idx}_open")
        return s  # type: ignore[return-value]

    async def _fake_audio(_key):
        events.append("audio")
        assert sessions[0].committed is True
        assert sessions[0].closed is True
        assert len(sessions) == 1
        return b"audio"

    words = [{"word": f"w{i}", "start": i * 0.45, "end": i * 0.45 + 0.35} for i in range(60)]

    async def _fake_stt(_bytes, _name, language="en"):
        events.append("stt")
        assert len(sessions) == 1
        return {"text": "hello " * 60, "words": words, "duration": 30.0}, None, 10, "whisper-1"

    asyncio.run(
        evaluate_attempt_pipeline(
            None,
            77,
            session_factory=_factory,
            audio_loader=_fake_audio,
            transcriber=_fake_stt,
        )
    )

    assert len(sessions) == 2
    assert sessions[0].closed is True
    assert sessions[1].committed is True
    assert sessions[1].closed is True
    assert attempt.status == "scored"
    assert events.index("s1_close") < events.index("audio") < events.index("stt") < events.index("s2_open")


def test_is_unit_unlocked_keeps_started_or_completed_unit_open_when_earlier_unit_published():
    unit2 = CommunicationUnit(id=2, position=2, slug="u2", title="U2", status="published")
    unit3 = CommunicationUnit(id=3, position=3, slug="u3", title="U3", status="published")

    for existing_status in ("completed", "in_progress", "not_started"):
        unit3_prog = CommunicationUnitProgress(
            id=30, student_id=55, unit_id=3, status=existing_status
        )

        class _UnlockedSession:
            def __init__(self, target_prog):
                self.calls = 0
                self.target_prog = target_prog

            async def execute(self, _stmt):
                self.calls += 1
                mapping = {
                    1: unit2,             # prev_unit (newly published Unit 2)
                    2: None,              # prev_prog (not yet started/completed)
                    3: self.target_prog,  # existing progress on Unit 3
                }
                val = mapping.get(self.calls)
                return SimpleNamespace(scalar_one_or_none=lambda v=val: v)

        repo = CommunicationCRUDRepository(_UnlockedSession(unit3_prog))  # type: ignore[arg-type]
        assert asyncio.run(repo.is_unit_unlocked_for_student(55, unit3)) is True

    # Without prior progress (or explicitly locked), Unit 3 remains locked until Unit 2 completes.
    for locked_prog in (None, CommunicationUnitProgress(id=31, student_id=55, unit_id=3, status="locked")):
        class _LockedSession:
            def __init__(self, target_prog):
                self.calls = 0
                self.target_prog = target_prog

            async def execute(self, _stmt):
                self.calls += 1
                mapping = {1: unit2, 2: None, 3: self.target_prog}
                val = mapping.get(self.calls)
                return SimpleNamespace(scalar_one_or_none=lambda v=val: v)

        repo_locked = CommunicationCRUDRepository(_LockedSession(locked_prog))  # type: ignore[arg-type]
        assert asyncio.run(repo_locked.is_unit_unlocked_for_student(55, unit3)) is False


def test_concurrent_integrity_error_recovery_does_not_access_expired_unit_after_rollback():
    from sqlalchemy.exc import IntegrityError

    class _ExpireOnRollbackUnit:
        def __init__(self):
            self.expired = False
            self.assessment_instructions = "Speak clearly."
            self.passing_percentage = 60.0
            self.min_duration_sec = 15
            self.max_duration_sec = 120

        @property
        def id(self):
            if self.expired:
                raise RuntimeError("unit.id accessed after rollback")
            return 1

        @property
        def position(self):
            if self.expired:
                raise RuntimeError("unit.position accessed after rollback")
            return 1

    guarded_unit = _ExpireOnRollbackUnit()
    winner_prog = CommunicationUnitProgress(
        id=10,
        student_id=55,
        unit_id=1,
        status="in_progress",
        lesson_completed=False,
        assessment_passed=True,
    )

    class _ExpiringLessonSession:
        def __init__(self):
            self.exec_calls = 0
            self.commit_calls = 0

        def add(self, _obj):
            return None

        async def execute(self, _stmt):
            self.exec_calls += 1
            if self.exec_calls == 1:
                return SimpleNamespace(scalar_one_or_none=lambda: None)
            if self.exec_calls == 2:
                return SimpleNamespace(scalar_one=lambda: winner_prog)
            return SimpleNamespace(scalar_one_or_none=lambda: None)

        async def commit(self):
            self.commit_calls += 1
            if self.commit_calls == 1:
                raise IntegrityError("INSERT", {}, Exception("duplicate key"))

        async def rollback(self):
            guarded_unit.expired = True

        async def refresh(self, _obj):
            return None

    repo_lesson = CommunicationCRUDRepository(_ExpiringLessonSession())  # type: ignore[arg-type]
    prog = asyncio.run(repo_lesson.mark_lesson_completed(55, guarded_unit))  # type: ignore[arg-type]
    assert prog.lesson_completed is True

    guarded_unit.expired = False

    class _ExpiringAttemptSession:
        def __init__(self):
            self.commit_calls = 0

        def add(self, _obj):
            return None

        async def execute(self, _stmt):
            return SimpleNamespace(scalar_one_or_none=lambda: None)

        async def commit(self):
            self.commit_calls += 1
            if self.commit_calls == 1:
                raise IntegrityError("INSERT", {}, Exception("uq_communication_progress_student_unit"))

        async def rollback(self):
            guarded_unit.expired = True

        async def refresh(self, _obj):
            return None

    repo_attempt = CommunicationCRUDRepository(_ExpiringAttemptSession())  # type: ignore[arg-type]
    attempt = asyncio.run(
        repo_attempt.create_or_get_attempt(
            student_id=55,
            unit=guarded_unit,  # type: ignore[arg-type]
            criteria=[],
            client_submission_id="44444444-4444-4444-4444-444444444444",
            audio_object_key="communication/55/unit-1/4444.webm",
        )
    )
    assert attempt.unit_id == 1


def test_evaluate_pipeline_marks_attempt_failed_on_timeout_budget():
    now = datetime.datetime.now(datetime.timezone.utc)
    snapshot = {
        "unit_config": {
            "assessment_instructions": "Introduce yourself.",
            "passing_percentage": 60.0,
            "min_duration_sec": 15,
            "max_duration_sec": 120,
        },
        "criteria": [
            {
                "id": 1,
                "criterion_key": "verbal",
                "label": "Verbal",
                "method": "llm_rubric",
                "weight": 100.0,
                "rubric_text": "Speak clearly.",
                "config_json": {},
            }
        ],
    }
    attempt = CommunicationAssessmentAttempt(
        id=88,
        student_id=55,
        unit_id=1,
        client_submission_id="sub-88",
        audio_object_key="communication/55/unit-1/sub-88.webm",
        status="submitted",
        criteria_snapshot_json=snapshot,
        created_at=now,
    )
    unit1 = CommunicationUnit(
        id=1, position=1, slug="u1", title="U1", passing_percentage=60.0, assessment_instructions="Intro"
    )

    class _TimeoutSession:
        def __init__(self, idx: int):
            self.idx = idx
            self.calls = 0

        async def execute(self, _stmt):
            self.calls += 1
            if self.idx in {1, 2}:  # claim sessions
                mapping = {1: attempt.id, 2: attempt, 3: unit1}
                val = mapping.get(self.calls)
                return SimpleNamespace(scalar_one_or_none=lambda v=val: v)
            return SimpleNamespace(scalar_one_or_none=lambda: attempt)

        async def commit(self):
            return None

        async def rollback(self):
            return None

        async def close(self):
            return None

    created = []

    def _factory():
        s = _TimeoutSession(len(created) + 1)
        created.append(s)
        return s  # type: ignore[return-value]

    async def _fake_audio(_key):
        return b"audio"

    words = [{"word": f"w{i}", "start": i * 0.45, "end": i * 0.45 + 0.35} for i in range(60)]

    async def _fake_stt(_bytes, _name, language="en"):
        return {"text": "hello " * 60, "words": words, "duration": 30.0}, None, 10, "whisper-1"

    async def _slow_llm(**_kwargs):
        await asyncio.sleep(0.3)
        return 80.0, {}, "Good", "gpt-4o-mini"

    with pytest.raises(TransientEvaluationError) as exc_info:
        asyncio.run(
            evaluate_attempt_pipeline(
                None,
                88,
                session_factory=_factory,
                job_try=1,
                max_tries=2,
                pipeline_timeout=0.05,
                audio_loader=_fake_audio,
                transcriber=_fake_stt,
                llm_evaluator=_slow_llm,
            )
        )
    assert exc_info.value.code == "EVALUATION_TIMEOUT"

    asyncio.run(
        evaluate_attempt_pipeline(
            None,
            88,
            session_factory=_factory,
            job_try=2,
            max_tries=2,
            pipeline_timeout=0.05,
            audio_loader=_fake_audio,
            transcriber=_fake_stt,
            llm_evaluator=_slow_llm,
        )
    )
    assert attempt.status == "failed"
    assert attempt.failure_code == "EVALUATION_TIMEOUT"


def test_evaluate_llm_evaluators_use_bounded_timeout_and_retries(monkeypatch):
    from src.services.communication_evaluator import (
        COMMUNICATION_LLM_MAX_RETRIES,
        COMMUNICATION_LLM_TIMEOUT_SECONDS,
        evaluate_llm_criterion,
    )

    captured_kwargs = []
    fake_rubric = SimpleNamespace(score=82.0, feedback="Clear speech.", evidence_quotes=["hello"])

    async def _fake_structured(*_args, **kwargs):
        captured_kwargs.append(kwargs)
        return fake_rubric, None, 50, "gpt-4o-mini"

    monkeypatch.setattr(evaluator_module, "structured_output", _fake_structured)
    asyncio.run(
        evaluate_llm_criterion(
            criterion_label="Verbal",
            rubric_text="Speak clearly.",
            assessment_instructions="Intro",
            transcript="hello world",
            delivery_stats={},
        )
    )
    assert captured_kwargs[-1]["timeout"] == COMMUNICATION_LLM_TIMEOUT_SECONDS
    assert captured_kwargs[-1]["max_retries"] == COMMUNICATION_LLM_MAX_RETRIES


@pytest.mark.rate_limited
def test_student_communication_ai_routes_enforce_rate_limits(monkeypatch):
    from src.api.dependencies import rate_limit as rate_limit_module

    class _OverLimitRedis:
        async def incr(self, _key: str) -> int:
            return 61

        async def expire(self, _key: str, _seconds: int) -> None:
            return None

    monkeypatch.setattr(rate_limit_module.async_redis, "client", _OverLimitRedis())
    client = _build_student_client()

    resp_attempt = client.post(
        "/v2/communication/units/who-am-i/attempts",
        json={
            "clientSubmissionId": "55555555-5555-5555-5555-555555555555",
            "contentType": "audio/webm",
        },
    )
    assert resp_attempt.status_code == 429

    resp_submit = client.post("/v2/communication/attempts/15/submit", json={})
    assert resp_submit.status_code == 429


def test_create_attempt_issues_presigned_post_with_size_limit(monkeypatch):
    from unittest.mock import MagicMock
    from src.services.communication_evaluator import (
        MAX_AUDIO_BYTES,
        create_presigned_audio_upload_url,
    )

    fake_client = MagicMock()
    fake_client.generate_presigned_post.return_value = {
        "url": "https://bucket.s3.ap-south-1.amazonaws.com",
        "fields": {
            "key": "Samvaad-Saathi/communication/55/unit-2/sub.webm",
            "Content-Type": "audio/webm",
            "policy": "encoded-policy",
            "x-amz-signature": "sig",
        },
    }
    monkeypatch.setattr(
        evaluator_module,
        "load_storage_configuration",
        lambda: SimpleNamespace(bucket="bucket", client_options={"region_name": "ap-south-1"}),
    )
    monkeypatch.setattr(evaluator_module.boto3, "client", lambda *_a, **_kw: fake_client)

    presigned = create_presigned_audio_upload_url(
        "Samvaad-Saathi/communication/55/unit-2/sub.webm", content_type="audio/webm"
    )
    assert presigned["url"] == "https://bucket.s3.ap-south-1.amazonaws.com"
    call_kwargs = fake_client.generate_presigned_post.call_args.kwargs
    assert ["content-length-range", 1, MAX_AUDIO_BYTES] in call_kwargs["Conditions"]
    assert {"Content-Type": "audio/webm"} in call_kwargs["Conditions"]

    unit2 = SimpleNamespace(id=2, position=2, slug="my-world", title="My World")
    monkeypatch.setattr(
        CommunicationCRUDRepository,
        "get_published_unit_by_slug_for_student",
        AsyncMock(return_value=(unit2, [], None, True)),
    )
    monkeypatch.setattr(
        CommunicationCRUDRepository,
        "create_or_get_attempt",
        AsyncMock(
            return_value=CommunicationAssessmentAttempt(
                id=14,
                student_id=55,
                unit_id=2,
                client_submission_id="66666666-6666-6666-6666-666666666666",
                audio_object_key="Samvaad-Saathi/communication/55/unit-2/6666.webm",
                status="started",
            )
        ),
    )
    monkeypatch.setattr(
        student_comm_module,
        "create_presigned_audio_upload_url",
        lambda *_a, **_kw: presigned,
    )

    client = _build_student_client()
    resp = client.post(
        "/v2/communication/units/my-world/attempts",
        json={
            "clientSubmissionId": "66666666-6666-6666-6666-666666666666",
            "contentType": "audio/webm",
        },
    )
    assert resp.status_code == 201
    body = resp.json()
    assert body["uploadUrl"] == "https://bucket.s3.ap-south-1.amazonaws.com"
    assert body["uploadFields"]["policy"] == "encoded-policy"
    assert body["maxAudioBytes"] == MAX_AUDIO_BYTES
