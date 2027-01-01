import datetime as dt
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest

from src.commands.backfill_sampark_interview_scores import (
    InterviewScoreItem,
    run as run_backfill,
)
from src.api.routes.placement_score_cards import _require_placement_reader, list_placement_score_cards
from src.services import barabari_integration as bi


def test_extract_ai_assessment_scores():
    report_json = {
        "scoreSummary": {
            "knowledgeCompetence": {"percentage": 80},
            "speechAndStructure": {"percentage": 70},
        }
    }
    assert bi.extract_ai_assessment_scores(report_json) == (75, 80, 70)
    assert bi.extract_ai_assessment_scores({}) == (None, None, None)


def test_extract_human_scorecard_pct_answers_and_criteria_fallback():
    card_7 = SimpleNamespace(
        scale=7,
        answers=[{"score": 7}, {"score": 5}, {"score": None}],
        criteria=[{"score": 1}],
    )
    assert bi.extract_human_scorecard_pct(card_7) == 86  # 6/7 = 85.7 -> 86

    card_criteria = SimpleNamespace(
        scale=5,
        answers=[],
        criteria=[{"score": 4}, {"score": 5}],
    )
    assert bi.extract_human_scorecard_pct(card_criteria) == 90  # 4.5/5 = 90
    assert bi.extract_human_scorecard_pct(None) is None


async def test_enqueue_ai_interview_score_skips_mock_interviews(monkeypatch):
    enqueued = AsyncMock(return_value=True)
    monkeypatch.setattr("src.worker.queue.enqueue_job", enqueued)

    mock_interview = SimpleNamespace(
        id=10,
        user_id=1,
        interview_mode="mock",
        track="Backend",
        job_profile_id=None,
        completed_at=dt.datetime(2026, 12, 20, tzinfo=dt.timezone.utc),
    )
    ok = await bi.enqueue_ai_interview_score(
        AsyncMock(),
        mock_interview,
        {"scoreSummary": {"knowledgeCompetence": {"percentage": 80}, "speechAndStructure": {"percentage": 80}}},
        student_unique_id="STU-1",
    )
    assert ok is False
    enqueued.assert_not_awaited()


async def test_enqueue_ai_interview_score_enqueues_assessment(monkeypatch):
    enqueued = AsyncMock(return_value=True)
    monkeypatch.setattr("src.worker.queue.enqueue_job", enqueued)
    monkeypatch.setattr(bi.settings, "SAMPARK_INTERVIEW_SCORE_CALLBACK_ENABLED", True)

    assessment = SimpleNamespace(
        id=42,
        user_id=1,
        interview_mode="assessment",
        track="Full Stack",
        job_profile_id=None,
        completed_at=dt.datetime(2026, 12, 20, tzinfo=dt.timezone.utc),
    )
    ok = await bi.enqueue_ai_interview_score(
        AsyncMock(),
        assessment,
        {"scoreSummary": {"knowledgeCompetence": {"percentage": 84}, "speechAndStructure": {"percentage": 76}}},
        student_unique_id="STU-42",
    )
    assert ok is True
    enqueued.assert_awaited_once()
    args, kwargs = enqueued.call_args
    assert args == ("submit_interview_score_task",)
    assert kwargs["student_id"] == "STU-42"
    assert kwargs["interview_id"] == 42
    assert kwargs["interview_mode"] == "assessment"
    assert kwargs["overall_score"] == 80
    assert kwargs["knowledge_score"] == 84
    assert kwargs["speech_score"] == 76
    assert kwargs["target_role"] == "Full Stack"


async def test_enqueue_human_interview_score_requires_release(monkeypatch):
    enqueued = AsyncMock(return_value=True)
    monkeypatch.setattr("src.worker.queue.enqueue_job", enqueued)
    monkeypatch.setattr(bi.settings, "SAMPARK_INTERVIEW_SCORE_CALLBACK_ENABLED", True)

    unreleased = SimpleNamespace(
        id=7,
        student_id=1,
        result_released_at=None,
        ends_at=dt.datetime(2026, 12, 20, tzinfo=dt.timezone.utc),
        role_name="QA Engineer",
        title="QA Round",
        result="selected",
    )
    assert await bi.enqueue_human_interview_score(AsyncMock(), unreleased, student_unique_id="STU-7") is False
    enqueued.assert_not_awaited()

    released = SimpleNamespace(
        id=7,
        student_id=1,
        result_released_at=dt.datetime(2026, 12, 20, tzinfo=dt.timezone.utc),
        ends_at=dt.datetime(2026, 12, 20, tzinfo=dt.timezone.utc),
        role_name="QA Engineer",
        title="QA Round",
        result="selected",
    )
    card = SimpleNamespace(scale=5, answers=[{"score": 4}, {"score": 4}], criteria=[])
    assert await bi.enqueue_human_interview_score(AsyncMock(), released, card, student_unique_id="STU-7") is True
    _, kwargs = enqueued.call_args
    assert kwargs["interview_mode"] == "human"
    assert kwargs["overall_score"] == 80
    assert kwargs["result"] == "selected"
    assert kwargs["target_role"] == "QA Engineer"


async def test_submit_interview_score_to_barabari_http_contract(monkeypatch):
    captured = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["url"] = str(request.url)
        captured["headers"] = dict(request.headers)
        captured["body"] = request.read().decode("utf-8")
        return httpx.Response(200, json={"ok": True})

    transport = httpx.MockTransport(handler)
    orig_client = httpx.AsyncClient

    def client_factory(*args, **kwargs):
        kwargs["transport"] = transport
        return orig_client(*args, **kwargs)

    monkeypatch.setattr(bi.httpx, "AsyncClient", client_factory)
    monkeypatch.setattr(bi.settings, "SAMPARK_INTERVIEW_SCORE_CALLBACK_ENABLED", True)
    monkeypatch.setattr(bi.settings, "SAMPARK_SAATHI_BASE_URL", "https://sampark.test")
    monkeypatch.setattr(bi.settings, "SAMPARK_SAATHI_API_KEY", "secret-key")

    await bi.submit_interview_score_to_barabari(
        student_id="STU-9",
        interview_id=9,
        interview_mode="assessment",
        overall_score=88,
        knowledge_score=90,
        speech_score=86,
        target_role="Backend",
        request_id="req-9",
        event_id="evt-9",
    )
    assert captured["url"] == "https://sampark.test/samvaad-saathi/v1/interview-score"
    assert captured["headers"]["samvaad-saathi-api-key"] == "secret-key"
    assert captured["headers"]["requestid"] == "req-9"
    assert '"studentUniqueId":"STU-9"' in captured["body"] or '"studentUniqueId": "STU-9"' in captured["body"]


async def test_submit_interview_score_to_barabari_4xx_is_permanent(monkeypatch):
    transport = httpx.MockTransport(lambda _req: httpx.Response(404, json={"error": "not found"}))
    orig_client = httpx.AsyncClient

    def client_factory(*args, **kwargs):
        kwargs["transport"] = transport
        return orig_client(*args, **kwargs)

    monkeypatch.setattr(bi.httpx, "AsyncClient", client_factory)
    monkeypatch.setattr(bi.settings, "SAMPARK_INTERVIEW_SCORE_CALLBACK_ENABLED", True)
    monkeypatch.setattr(bi.settings, "SAMPARK_SAATHI_BASE_URL", "https://sampark.test")
    monkeypatch.setattr(bi.settings, "SAMPARK_SAATHI_API_KEY", "secret-key")

    with pytest.raises(bi.PermanentCallbackError):
        await bi.submit_interview_score_to_barabari(
            student_id="STU-404",
            interview_id=1,
            interview_mode="human",
            overall_score=75,
            request_id="req-404",
        )


async def test_backfill_run_counts_sent_and_refused():
    items = [
        InterviewScoreItem("STU-1", 1, "assessment", 80),
        InterviewScoreItem("STU-2", 2, "human", 70, result="selected"),
    ]

    async def post(item: InterviewScoreItem, _req: str) -> None:
        if item.student_id == "STU-2":
            raise bi.PermanentCallbackError("404")

    report = await run_backfill(items, post, dry_run=False, per_second=0)
    assert report.total_found == 2
    assert report.sent == 1
    assert report.refused == 1
    assert report.failed == 0


async def test_placement_score_cards_access_and_aggregation(monkeypatch):
    import fastapi

    non_placement = SimpleNamespace(id=99, role="student", _token_role="student", is_admin=False)
    monkeypatch.setattr("src.api.routes.placement_score_cards.is_admin_user", lambda _u: False)
    monkeypatch.setattr(
        "src.api.routes.placement_score_cards.who_is",
        AsyncMock(return_value=SimpleNamespace(program=True, placement=False)),
    )
    with pytest.raises(fastapi.HTTPException) as exc:
        await _require_placement_reader(non_placement, AsyncMock())
    assert exc.value.status_code == 403

    placement_user = SimpleNamespace(id=5, role="placement_com", _token_role="placement_com", is_admin=False)
    await _require_placement_reader(placement_user, AsyncMock())

    student = SimpleNamespace(
        id=101,
        student_id="STU-101",
        name="Asha",
        email="asha@example.com",
        university="State Univ",
        degree="B.Tech",
        target_position="Backend Engineer",
    )
    ai_interview = SimpleNamespace(
        id=501,
        user_id=101,
        interview_mode="assessment",
        difficulty="intermediate",
        track="Backend",
        completed_at=dt.datetime(2026, 12, 19, tzinfo=dt.timezone.utc),
        created_at=dt.datetime(2026, 12, 19, tzinfo=dt.timezone.utc),
    )
    ai_report = {
        "scoreSummary": {
            "knowledgeCompetence": {
                "score": 21,
                "maxScore": 25,
                "percentage": 84,
                "criteria": {"accuracy": 4, "depth": 4, "relevance": 5},
            },
            "speechAndStructure": {
                "score": 15,
                "maxScore": 20,
                "percentage": 76,
                "criteria": {"fluency": 4, "structure": 4, "pacing": 3, "grammar": 4},
            },
        }
    }
    human_row = SimpleNamespace(
        id=601,
        student_id=101,
        result="selected",
        role_name="Backend Intern",
        title="Backend Round",
        result_released_at=dt.datetime(2026, 12, 20, tzinfo=dt.timezone.utc),
        ends_at=dt.datetime(2026, 12, 20, tzinfo=dt.timezone.utc),
    )
    human_card = SimpleNamespace(scale=5, answers=[{"score": 5}, {"score": 4}], criteria=[])
    resume_row = SimpleNamespace(
        id=701,
        analysis_result={"atsScore": 70},
        target_role="Backend Engineer",
        created_at=dt.datetime(2026, 12, 18, tzinfo=dt.timezone.utc),
    )

    class _Scalars:
        def __init__(self, rows):
            self._rows = rows

        def all(self):
            return self._rows

    class _Scalars:
        def __init__(self, rows):
            self._rows = rows

        def all(self):
            return self._rows

    class _Result:
        def __init__(self, rows):
            self._rows = rows

        def all(self):
            return self._rows

        def scalars(self):
            return _Scalars(self._rows)

        def scalars(self):
            return _Scalars(self._rows)

    placement_row = SimpleNamespace(
        student_id=101,
        course_id="12",
        course_name="Full Stack Web",
        batch_name="Batch 14",
    )

    session = AsyncMock()
    session.execute = AsyncMock(
        side_effect=[
            _Result([(ai_interview, student, ai_report, "Backend Engineer")]),
            _Result([(human_row, student, human_card)]),
            _Result([(resume_row, student)]),
            _Result([placement_row]),
            _Result([]),
        ]
    )
    response = fastapi.Response()
    payload = await list_placement_score_cards(
        response=response,
        search=None,
        mode="all",
        min_score=None,
        sort="highest",
        page=1,
        page_size=25,
        user=placement_user,
        session=session,
    )
    assert payload["summary"] == {
        "totalStudents": 1,
        "withAssessment": 1,
        "withHuman": 1,
        "withResume": 1,
        "highPerformers": 1,
    }
    item = payload["items"][0]
    assert item["aiScore"] == 80
    assert item["humanScore"] == 90
    assert item["resumeScore"] == 70
    assert item["samvaadScore"] == 77  # 30% of 80 (24) + 20% of 90 (18) + 50% of 70 (35)
    assert item["samvaadScoreComplete"] is True
    assert item["bestScore"] == 77
    assert item["latestAssessment"]["overallScore"] == 80
    assert item["latestAssessment"]["level"] == "intermediate"
    assert item["latestAssessment"]["studentReport"]["scoreSummary"]["speechAndStructure"]["criteria"]["fluency"] == 4
    assert len(item["assessments"]) == 1
    assert item["latestHuman"]["overallScore"] == 90
    assert item["latestHuman"]["result"] == "selected"
    assert len(item["humanInterviews"]) == 1
    assert item["latestResume"]["score"] == 70
    assert item["courses"] == ["Full Stack Web"]
    assert item["batches"] == ["Batch 14"]


async def test_pr205_interview_score_disabled_by_default_and_slow_job_registered(monkeypatch):
    from src.worker.queue import SLOW_JOBS

    assert "submit_interview_score_task" in SLOW_JOBS

    enqueued = AsyncMock(return_value=True)
    monkeypatch.setattr("src.worker.queue.enqueue_job", enqueued)
    monkeypatch.setattr(bi.settings, "SAMPARK_INTERVIEW_SCORE_CALLBACK_ENABLED", False)

    assessment = SimpleNamespace(
        id=42,
        user_id=1,
        interview_mode="assessment",
        track="Full Stack",
        job_profile_id=None,
        completed_at=dt.datetime(2026, 12, 20, tzinfo=dt.timezone.utc),
    )
    ok = await bi.enqueue_ai_interview_score(
        AsyncMock(),
        assessment,
        {"scoreSummary": {"knowledgeCompetence": {"percentage": 84}, "speechAndStructure": {"percentage": 76}}},
        student_unique_id="STU-42",
    )
    assert ok is False
    enqueued.assert_not_awaited()


async def test_pr205_program_team_lead_rejected_and_incomplete_scores_handled(monkeypatch):
    import fastapi

    program_lead = SimpleNamespace(id=88, role="team lead", _token_role="team lead", is_admin=False)
    monkeypatch.setattr("src.api.routes.placement_score_cards.is_admin_user", lambda _u: False)
    monkeypatch.setattr(
        "src.api.routes.placement_score_cards.who_is",
        AsyncMock(return_value=SimpleNamespace(program=True, placement=False)),
    )
    with pytest.raises(fastapi.HTTPException) as exc:
        await _require_placement_reader(program_lead, AsyncMock())
    assert exc.value.status_code == 403

    placement_user = SimpleNamespace(id=5, role="placement_com", _token_role="placement_com", is_admin=False)

    # Student 1: resume=100 only (samvaadScore=50, incomplete); Student 2: all 3 at 80 (complete)
    s_incomplete = SimpleNamespace(
        id=201,
        student_id="STU-201",
        name="Bala",
        email="bala@example.com",
        university="Univ",
        degree="B.Tech",
        target_position="Backend",
    )
    s_complete = SimpleNamespace(
        id=202,
        student_id="STU-202",
        name="Chitra",
        email="chitra@example.com",
        university="Univ",
        degree="B.Tech",
        target_position="Backend",
    )
    ai_interview = SimpleNamespace(
        id=502,
        user_id=202,
        interview_mode="assessment",
        difficulty="intermediate",
        track="Backend",
        completed_at=dt.datetime(2026, 12, 19, tzinfo=dt.timezone.utc),
        created_at=dt.datetime(2026, 12, 19, tzinfo=dt.timezone.utc),
    )
    ai_report = {
        "scoreSummary": {
            "knowledgeCompetence": {"percentage": 80, "criteria": {}},
            "speechAndStructure": {"percentage": 80, "criteria": {}},
        }
    }
    human_row = SimpleNamespace(
        id=602,
        student_id=202,
        result="selected",
        role_name="Backend",
        title="Round",
        result_released_at=dt.datetime(2026, 12, 20, tzinfo=dt.timezone.utc),
        ends_at=dt.datetime(2026, 12, 20, tzinfo=dt.timezone.utc),
    )
    human_card = SimpleNamespace(scale=5, answers=[{"score": 4}], criteria=[])
    resume_incomplete = SimpleNamespace(
        id=701,
        analysis_result={"atsScore": 100},
        target_role="Backend",
        created_at=dt.datetime(2026, 12, 18, tzinfo=dt.timezone.utc),
    )
    resume_complete = SimpleNamespace(
        id=702,
        analysis_result={"atsScore": 80},
        target_role="Backend",
        created_at=dt.datetime(2026, 12, 18, tzinfo=dt.timezone.utc),
    )

    class _Scalars:
        def __init__(self, rows):
            self._rows = rows

        def all(self):
            return self._rows

    class _Result:
        def __init__(self, rows):
            self._rows = rows

        def all(self):
            return self._rows

        def scalars(self):
            return _Scalars(self._rows)

    session = AsyncMock()
    session.execute = AsyncMock(
        side_effect=[
            _Result([(ai_interview, s_complete, ai_report, "Backend")]),
            _Result([(human_row, s_complete, human_card)]),
            _Result([(resume_incomplete, s_incomplete), (resume_complete, s_complete)]),
            _Result([]),
            _Result([]),
        ]
    )

    payload = await list_placement_score_cards(
        response=fastapi.Response(),
        search=None,
        mode="all",
        min_score=None,
        sort="highest",
        page=1,
        page_size=25,
        include_reports=False,
        user=placement_user,
        session=session,
    )
    assert payload["summary"]["highPerformers"] == 1
    assert [i["studentId"] for i in payload["items"]] == [202, 201]
    assert payload["items"][0]["latestAssessment"]["studentReport"] is None
