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
from src.services.communication_evaluator import (
    TransientEvaluationError,
    evaluate_attempt_pipeline,
    evaluate_fillers,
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
        "Um hello I am uh Asha and like I study CS", 30.0
    )
    assert raw_fill["total_fillers"] == 3
    assert score_fill < 100.0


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
        criteria_snapshot_json=[],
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
