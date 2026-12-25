"""Unit tests for staff English Communication authoring and publishing APIs."""

import datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock

import fastapi
from fastapi.testclient import TestClient

from src.api.dependencies.admin import get_current_creator_user
from src.api.dependencies.session import get_async_session
from src.api.endpoints import router as api_router
from src.api.routes.staff_communication import router as staff_comm_router
from src.repository.crud.communication import CommunicationCRUDRepository


def _make_unit(**overrides):
    now = datetime.datetime.now(datetime.timezone.utc)
    defaults = {
        "id": 1,
        "position": 1,
        "slug": "who-am-i",
        "title": "Who Am I?",
        "intro_content": "Introduce yourself clearly.",
        "tips_json": ["State your name and background."],
        "youtube_video_id": "dQw4w9WgXcQ",
        "video_required": True,
        "assessment_instructions": "Speak for 30-90 seconds about yourself.",
        "min_duration_sec": 15,
        "max_duration_sec": 120,
        "passing_percentage": 60.0,
        "status": "draft",
        "created_at": now,
        "updated_at": now,
        "published_at": None,
    }
    defaults.update(overrides)
    return SimpleNamespace(**defaults)


def _make_criterion(cid: int, key: str, weight: float, method: str = "llm_rubric"):
    return SimpleNamespace(
        id=cid,
        criterion_key=key,
        label=key.replace("_", " ").title(),
        method=method,
        weight=weight,
        rubric_text="",
        config_json={},
        sort_order=cid,
        is_active=True,
    )


def _build_test_client():
    app = fastapi.FastAPI()
    app.include_router(staff_comm_router)
    app.dependency_overrides[get_current_creator_user] = lambda: SimpleNamespace(id=99, role="admin")
    app.dependency_overrides[get_async_session] = lambda: SimpleNamespace()
    return TestClient(app)


def test_staff_communication_router_mounted_on_main_api():
    paths = {route.path for route in api_router.routes}
    assert "/v2/staff/communication/units" in paths
    assert "/v2/staff/communication/units/{unit_id}/publish" in paths


def test_validate_publishable_checks_all_requirements():
    incomplete = _make_unit(
        intro_content="  ", tips_json=["   "], youtube_video_id=None, assessment_instructions=""
    )
    errors = CommunicationCRUDRepository.validate_publishable(incomplete, [])
    assert len(errors) == 5

    bad_weights = [_make_criterion(1, "verbal_self_intro", 50.0)]
    errors_w = CommunicationCRUDRepository.validate_publishable(_make_unit(), bad_weights)
    assert any("100%" in e for e in errors_w)

    valid_criteria = [
        _make_criterion(1, "verbal_self_intro", 35.0),
        _make_criterion(2, "confidence", 20.0),
        _make_criterion(3, "wpm", 15.0, "formula_wpm"),
        _make_criterion(4, "pause_control", 15.0, "formula_pacing"),
        _make_criterion(5, "filler_words", 15.0, "formula_filler"),
    ]
    assert CommunicationCRUDRepository.validate_publishable(_make_unit(), valid_criteria) == []


def test_create_unit_conflict_returns_409(monkeypatch):
    monkeypatch.setattr(
        CommunicationCRUDRepository,
        "find_conflict",
        AsyncMock(return_value="A unit already exists at position 1."),
    )
    client = _build_test_client()
    resp = client.post(
        "/v2/staff/communication/units",
        json={"position": 1, "slug": "who-am-i", "title": "Who Am I?"},
    )
    assert resp.status_code == 409


def test_publish_unit_returns_422_when_incomplete(monkeypatch):
    incomplete_unit = _make_unit(intro_content="")
    monkeypatch.setattr(
        CommunicationCRUDRepository,
        "get_unit_with_criteria",
        AsyncMock(return_value=(incomplete_unit, [])),
    )
    client = _build_test_client()
    resp = client.post("/v2/staff/communication/units/1/publish")
    assert resp.status_code == 422
    assert len(resp.json()["detail"]) >= 1


def test_publish_unit_succeeds_when_valid(monkeypatch):
    draft_unit = _make_unit()
    published_unit = _make_unit(status="published", published_at=datetime.datetime.now(datetime.timezone.utc))
    criteria = [
        _make_criterion(1, "verbal_self_intro", 60.0),
        _make_criterion(2, "confidence", 40.0),
    ]
    monkeypatch.setattr(
        CommunicationCRUDRepository,
        "get_unit_with_criteria",
        AsyncMock(return_value=(draft_unit, criteria)),
    )
    monkeypatch.setattr(
        CommunicationCRUDRepository,
        "publish_unit",
        AsyncMock(return_value=published_unit),
    )
    client = _build_test_client()
    resp = client.post("/v2/staff/communication/units/1/publish")
    assert resp.status_code == 200
    assert resp.json()["status"] == "published"
    assert len(resp.json()["criteria"]) == 2


def test_update_unit_clears_video_and_returns_updated_payload(monkeypatch):
    unit = _make_unit()
    updated_unit = _make_unit(youtube_video_id=None)
    monkeypatch.setattr(
        CommunicationCRUDRepository,
        "get_unit_with_criteria",
        AsyncMock(return_value=(unit, [])),
    )
    monkeypatch.setattr(
        CommunicationCRUDRepository,
        "update_unit",
        AsyncMock(return_value=updated_unit),
    )
    client = _build_test_client()
    resp = client.put("/v2/staff/communication/units/1", json={"clear_video": True})
    assert resp.status_code == 200
    assert resp.json()["youtubeVideoId"] is None


def test_update_published_unit_cannot_clear_required_video():
    import asyncio
    from src.models.schemas.communication import CommunicationUnitUpdateRequest

    published = _make_unit(status="published", video_required=True)
    criteria = [_make_criterion(1, "verbal_self_intro", 100.0)]
    fake_session = SimpleNamespace(rollback=AsyncMock(), commit=AsyncMock(), refresh=AsyncMock())
    repo = CommunicationCRUDRepository(fake_session)  # type: ignore[arg-type]

    async def _run():
        await repo.update_unit(
            published,
            CommunicationUnitUpdateRequest(clear_video=True),
            criteria=criteria,
        )

    import pytest
    with pytest.raises(ValueError, match="YouTube video is required"):
        asyncio.run(_run())
    fake_session.rollback.assert_awaited_once()
    fake_session.commit.assert_not_awaited()


def test_find_conflict_handles_multiple_matching_rows():
    import asyncio

    row_pos = SimpleNamespace(position=1, slug="other-slug")
    row_slug = SimpleNamespace(position=2, slug="who-am-i")
    fake_result = SimpleNamespace(scalars=lambda: SimpleNamespace(all=lambda: [row_pos, row_slug]))
    fake_session = SimpleNamespace(execute=AsyncMock(return_value=fake_result))
    repo = CommunicationCRUDRepository(fake_session)  # type: ignore[arg-type]

    conflict = asyncio.run(repo.find_conflict(position=1, slug="who-am-i"))
    assert conflict == "A unit already exists at position 1."


def test_create_unit_does_not_auto_seed_criteria():
    import asyncio
    from src.models.schemas.communication import CommunicationUnitCreateRequest

    added = []
    fake_session = SimpleNamespace(
        add=lambda row: added.append(row),
        flush=AsyncMock(),
        commit=AsyncMock(),
        refresh=AsyncMock(),
    )
    repo = CommunicationCRUDRepository(fake_session)  # type: ignore[arg-type]
    payload = CommunicationUnitCreateRequest(
        position=1,
        slug="unit-1",
        title="Who Am I?",
        intro_content="Intro content",
        tips_json=["Tip 1"],
        assessment_instructions="Introduce yourself clearly.",
    )

    _unit, criteria = asyncio.run(repo.create_unit(payload, created_by=1))
    assert criteria == []
    assert len(added) == 1


def test_rephrase_rubric_with_ai_endpoint(monkeypatch):
    from src.api.routes import staff_communication as routes_mod

    fake_out = SimpleNamespace(
        rephrased_rubric="Score 80-100 if the student states name, background, and goals clearly."
    )
    monkeypatch.setattr(
        routes_mod,
        "structured_output",
        AsyncMock(return_value=(fake_out, "{}", {}, "gpt-4o-mini")),
    )
    client = _build_test_client()
    resp = client.post(
        "/v2/staff/communication/rubric/rephrase",
        json={
            "criterionLabel": "Self-Introduction",
            "rubricText": "check if student tells name and college clearly",
        },
    )
    assert resp.status_code == 200
    assert "rephrasedRubric" in resp.json()
    assert "80-100" in resp.json()["rephrasedRubric"]


def test_rephrase_rubric_accepts_alternate_keys_and_returns_503_on_failure(monkeypatch):
    from src.api.routes import staff_communication as routes_mod

    validated = routes_mod._RephrasedRubricOutput.model_validate(
        {"scoring_instructions": "Score 80-100 for clear introduction."}
    )
    assert validated.rephrased_rubric == "Score 80-100 for clear introduction."

    monkeypatch.setattr(
        routes_mod,
        "structured_output",
        AsyncMock(return_value=(None, "validation error", 10, "deepseek-v4-flash")),
    )
    client = _build_test_client()
    resp = client.post(
        "/v2/staff/communication/rubric/rephrase",
        json={
            "criterionLabel": "Self-Introduction",
            "rubricText": "check name and college",
        },
    )
    assert resp.status_code == 503
