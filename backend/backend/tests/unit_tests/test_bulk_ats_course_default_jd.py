import datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException

from src.api.routes import bulk_ats as bulk_ats_routes
from src.api.routes.bulk_ats import (
    CreateCourseJDChangeRequestBody,
    ResolveCourseJDChangeRequestBody,
    UpsertCourseDefaultJDBody,
    create_batch,
    create_course_jd_change_request,
    list_course_default_descriptions,
    list_course_jd_change_requests,
    resolve_course_jd_change_request,
    upsert_course_default_description,
)


def _make_user(
    *,
    id: int = 1,
    email: str = "user@example.com",
    name: str = "Test User",
    role: str | None = "program_staff",
    is_admin: bool = False,
    is_super_admin: bool = False,
    bulk_ats_course_ids=None,
):
    return SimpleNamespace(
        id=id,
        email=email,
        name=name,
        role=role,
        is_admin=is_admin,
        is_super_admin=is_super_admin,
        bulk_ats_course_ids=bulk_ats_course_ids,
        bulk_ats_cohort_ids=None,
    )


@pytest.mark.asyncio
async def test_only_team_lead_can_upsert_course_default_jd(monkeypatch):
    member = _make_user(id=2, email="facilitator@example.com")
    monkeypatch.setattr(
        bulk_ats_routes, "_get_led_team_ids", AsyncMock(return_value=[])
    )
    fake_repo = SimpleNamespace(
        get_active_granted_jd_request=AsyncMock(return_value=None)
    )
    monkeypatch.setattr(
        bulk_ats_routes, "BulkATSCRUDRepository", lambda _session: fake_repo
    )

    body = UpsertCourseDefaultJDBody(
        course_name="Full Stack",
        job_description="A" * 60,
        filename="jd.pdf",
    )
    with pytest.raises(HTTPException) as exc:
        await upsert_course_default_description(
            course_id="101",
            payload=body,
            current_user=member,
            session=AsyncMock(),
        )
    assert exc.value.status_code == 403


@pytest.mark.asyncio
async def test_team_lead_can_upsert_and_list_course_default_jd(monkeypatch):
    team_lead = _make_user(id=1, email="lead@example.com", name="Team Lead")
    monkeypatch.setattr(
        bulk_ats_routes, "_get_led_team_ids", AsyncMock(return_value=[10])
    )
    now = datetime.datetime(2026, 12, 19, 10, 0, tzinfo=datetime.timezone.utc)
    saved_record = SimpleNamespace(
        course_id="101",
        course_name="Full Stack",
        job_description="Build production React and FastAPI applications with strong testing.",
        filename="fullstack-jd.pdf",
        updated_by_name="Team Lead",
        updated_by_email="lead@example.com",
        updated_at=now,
    )

    fake_repo = SimpleNamespace(
        upsert_course_default_jd=AsyncMock(return_value=saved_record),
        list_course_default_jds=AsyncMock(return_value=[saved_record]),
    )
    monkeypatch.setattr(
        bulk_ats_routes, "BulkATSCRUDRepository", lambda _session: fake_repo
    )

    res = await upsert_course_default_description(
        course_id="101",
        payload=UpsertCourseDefaultJDBody(
            course_name="Full Stack",
            job_description=saved_record.job_description,
            filename="fullstack-jd.pdf",
        ),
        current_user=team_lead,
        session=AsyncMock(),
    )
    assert res["courseId"] == "101"
    assert res["filename"] == "fullstack-jd.pdf"

    listed = await list_course_default_descriptions(
        current_user=team_lead, session=AsyncMock()
    )
    assert len(listed) == 1
    assert listed[0]["jobDescription"] == saved_record.job_description


@pytest.mark.asyncio
async def test_facilitator_can_request_jd_change_and_only_team_lead_resolves(
    monkeypatch,
):
    facilitator = _make_user(id=2, email="facilitator@example.com", name="Facilitator")
    team_lead = _make_user(id=1, email="lead@example.com", name="Team Lead")
    now = datetime.datetime(2026, 12, 19, 10, 5, tzinfo=datetime.timezone.utc)

    req_record = SimpleNamespace(
        id=55,
        course_id="101",
        course_name="Full Stack",
        requested_by_name="Facilitator",
        requested_by_email="facilitator@example.com",
        reason="Add TypeScript and Next.js requirements",
        proposed_description=None,
        status="pending",
        created_at=now,
        resolved_at=None,
        resolved_by_name=None,
        resolution_note=None,
    )
    resolved_record = SimpleNamespace(
        **{
            **req_record.__dict__,
            "status": "approved",
            "resolved_at": now,
            "resolved_by_name": "Team Lead",
            "resolution_note": "Updated",
        }
    )

    fake_repo = SimpleNamespace(
        create_course_jd_request=AsyncMock(return_value=req_record),
        list_course_jd_requests=AsyncMock(return_value=[req_record]),
        get_course_jd_request=AsyncMock(return_value=req_record),
        resolve_course_jd_request=AsyncMock(return_value=resolved_record),
    )
    monkeypatch.setattr(
        bulk_ats_routes, "BulkATSCRUDRepository", lambda _session: fake_repo
    )

    created = await create_course_jd_change_request(
        course_id="101",
        payload=CreateCourseJDChangeRequestBody(
            course_name="Full Stack",
            reason="Add TypeScript and Next.js requirements",
        ),
        current_user=facilitator,
        session=AsyncMock(),
    )
    assert created["status"] == "pending"
    assert created["requestedByName"] == "Facilitator"

    listed = await list_course_jd_change_requests(
        course_id="101", current_user=facilitator, session=AsyncMock()
    )
    assert len(listed) == 1

    # Facilitator cannot resolve
    monkeypatch.setattr(
        bulk_ats_routes, "_get_led_team_ids", AsyncMock(return_value=[])
    )
    with pytest.raises(HTTPException) as exc:
        await resolve_course_jd_change_request(
            request_id=55,
            payload=ResolveCourseJDChangeRequestBody(status="approved"),
            current_user=facilitator,
            session=AsyncMock(),
        )
    assert exc.value.status_code == 403

    # Team Lead can resolve
    monkeypatch.setattr(
        bulk_ats_routes, "_get_led_team_ids", AsyncMock(return_value=[10])
    )
    resolved = await resolve_course_jd_change_request(
        request_id=55,
        payload=ResolveCourseJDChangeRequestBody(
            status="approved", resolution_note="Updated"
        ),
        current_user=team_lead,
        session=AsyncMock(),
    )
    assert resolved["status"] == "approved"
    assert resolved["resolvedByName"] == "Team Lead"


@pytest.mark.asyncio
async def test_create_batch_enforces_course_default_jd_for_non_team_lead(monkeypatch):
    facilitator = _make_user(
        id=2,
        email="facilitator@example.com",
        name="Facilitator",
        bulk_ats_course_ids=["101"],
    )
    monkeypatch.setattr(
        bulk_ats_routes, "_get_led_team_ids", AsyncMock(return_value=[])
    )
    monkeypatch.setattr(
        bulk_ats_routes,
        "_resolve_course_cohort_names",
        AsyncMock(return_value=("Full Stack", None)),
    )

    default_jd_text = (
        "Default Team Lead JD: Must know Python, FastAPI, React, and PostgreSQL."
    )
    captured = {}

    async def fake_create_batch(**kwargs):
        captured.update(kwargs)
        return SimpleNamespace(
            id=1,
            name=kwargs["name"],
            role_name=kwargs["role_name"],
            status="draft",
            created_at=datetime.datetime.now(datetime.timezone.utc),
            creator_name=kwargs["creator_name"],
            creator_email=kwargs["creator_email"],
            created_by=kwargs["created_by"],
            course_id=kwargs["course_id"],
            cohort_id=kwargs["cohort_id"],
            course_name=kwargs["course_name"],
            cohort_name=kwargs["cohort_name"],
            jd_analysis={},
            retention_until=datetime.datetime.now(datetime.timezone.utc),
            rubric_version=1,
            rubric_snapshot={},
        )

    fake_repo = SimpleNamespace(
        get_course_default_jd=AsyncMock(
            return_value=SimpleNamespace(job_description=default_jd_text)
        ),
        create_batch=fake_create_batch,
        record_audit=AsyncMock(),
    )
    monkeypatch.setattr(
        bulk_ats_routes, "BulkATSCRUDRepository", lambda _session: fake_repo
    )

    await create_batch(
        name="Oct Batch",
        creator_name="Facilitator",
        creator_email="facilitator@example.com",
        role_name="Full Stack",
        role_description="Attempted override by facilitator that should be ignored.",
        evaluation_intent="",
        required_skills="",
        preferred_skills="",
        experience_mode="experienced",
        retention_days=30,
        job_profile_id=None,
        require_project_links=False,
        course_id="101",
        cohort_id=None,
        course_name="Full Stack",
        cohort_name=None,
        current_user=facilitator,
        session=AsyncMock(),
    )

    assert captured["role_description"] == default_jd_text


@pytest.mark.asyncio
async def test_granted_member_can_edit_jd_once_and_consumes_grant(monkeypatch):
    facilitator = _make_user(
        id=2, email="facilitator@example.com", name="Facilitator"
    )
    monkeypatch.setattr(
        bulk_ats_routes, "_get_led_team_ids", AsyncMock(return_value=[])
    )
    monkeypatch.setattr(
        bulk_ats_routes,
        "_get_course_member_recipient_ids",
        AsyncMock(return_value={3, 4}),
    )
    now = datetime.datetime(2026, 12, 19, 11, 25, tzinfo=datetime.timezone.utc)
    grant_record = SimpleNamespace(
        id=77,
        course_id="101",
        course_name="Full Stack",
        requested_by=2,
        status="access_granted",
        resolved_by=1,
        resolved_by_name="Team Lead",
    )
    saved_record = SimpleNamespace(
        course_id="101",
        course_name="Full Stack",
        job_description="Updated JD by granted facilitator with at least 50 characters.",
        filename=None,
        updated_by_name="Facilitator",
        updated_by_email="facilitator@example.com",
        updated_at=now,
    )

    resolve_mock = AsyncMock()
    get_grant_mock = AsyncMock(side_effect=[grant_record, None])
    fake_repo = SimpleNamespace(
        get_active_granted_jd_request=get_grant_mock,
        upsert_course_default_jd=AsyncMock(return_value=saved_record),
        resolve_course_jd_request=resolve_mock,
    )
    monkeypatch.setattr(
        bulk_ats_routes, "BulkATSCRUDRepository", lambda _session: fake_repo
    )

    body = UpsertCourseDefaultJDBody(
        course_name="Full Stack",
        job_description=saved_record.job_description,
    )
    res = await upsert_course_default_description(
        course_id="101",
        payload=body,
        current_user=facilitator,
        session=AsyncMock(),
    )
    assert res["updatedByName"] == "Facilitator"
    resolve_mock.assert_awaited_once()
    assert resolve_mock.await_args.kwargs["status"] == "approved"

    # Second attempt without a new grant is rejected
    with pytest.raises(HTTPException) as exc:
        await upsert_course_default_description(
            course_id="101",
            payload=body,
            current_user=facilitator,
            session=AsyncMock(),
        )
    assert exc.value.status_code == 403


def test_cohort_restricted_member_sees_course_wide_all_batches_run():
    member = _make_user(
        id=2,
        email="lalithaa@gmail.com",
        bulk_ats_course_ids=["1"],
    )
    member.bulk_ats_cohort_ids = [6, 7]

    all_batches_run = SimpleNamespace(course_id="1", cohort_id=None)
    other_cohort_run = SimpleNamespace(course_id="1", cohort_id=99)
    other_course_all_batches = SimpleNamespace(course_id="2", cohort_id=None)

    assert (
        bulk_ats_routes._batch_matches_scope(all_batches_run, ["1"], [6, 7])
        is True
    )
    assert (
        bulk_ats_routes._batch_matches_scope(other_cohort_run, ["1"], [6, 7])
        is False
    )
    assert (
        bulk_ats_routes._batch_matches_scope(
            other_course_all_batches, ["1"], [6, 7]
        )
        is False
    )


@pytest.mark.asyncio
async def test_list_deleted_batches_returns_serialized_items(monkeypatch):
    member = _make_user(
        id=2,
        email="lalithaa@gmail.com",
        bulk_ats_course_ids=["1"],
    )
    member.bulk_ats_cohort_ids = [6, 7]
    now = datetime.datetime(2026, 12, 19, 12, 30, tzinfo=datetime.timezone.utc)
    deleted_batch = SimpleNamespace(
        id=39,
        name="webdevelopment",
        role_name="web development",
        status="draft",
        created_at=now,
        deleted_at=now,
        created_by=1248,
        creator_name="Akshay",
        creator_email="askshayy@gmail.com",
        course_id="1",
        course_name="web development",
        cohort_id=None,
        cohort_name=None,
    )
    fake_repo = SimpleNamespace(list_batches=AsyncMock(return_value=[deleted_batch]))
    monkeypatch.setattr(
        bulk_ats_routes, "BulkATSCRUDRepository", lambda _session: fake_repo
    )
    monkeypatch.setattr(
        bulk_ats_routes,
        "_resolve_course_cohort_names_bulk",
        AsyncMock(return_value=[("web development", None)]),
    )
    monkeypatch.setattr(
        bulk_ats_routes, "_get_led_team_ids", AsyncMock(return_value=[10])
    )

    items = await bulk_ats_routes.list_deleted_batches(
        current_user=member, session=AsyncMock()
    )
    assert len(items) == 1
    assert items[0]["id"] == 39
    assert items[0]["name"] == "webdevelopment"
    assert items[0]["createdBy"]["name"] == "Akshay"


@pytest.mark.asyncio
async def test_only_admin_super_admin_or_team_lead_can_delete_or_restore(
    monkeypatch,
):
    facilitator = _make_user(id=2, email="lalithaa@gmail.com")
    monkeypatch.setattr(
        bulk_ats_routes, "_get_led_team_ids", AsyncMock(return_value=[])
    )

    with pytest.raises(HTTPException) as exc1:
        await bulk_ats_routes.delete_batch(
            batch_id=39, current_user=facilitator, session=AsyncMock()
        )
    assert exc1.value.status_code == 403

    with pytest.raises(HTTPException) as exc2:
        await bulk_ats_routes.restore_batch(
            batch_id=39, current_user=facilitator, session=AsyncMock()
        )
    assert exc2.value.status_code == 403

    with pytest.raises(HTTPException) as exc3:
        await bulk_ats_routes.list_deleted_batches(
            current_user=facilitator, session=AsyncMock()
        )
    assert exc3.value.status_code == 403


@pytest.mark.asyncio
async def test_upsert_course_default_jd_preserves_skills_and_filename_when_omitted(monkeypatch):
    lead = _make_user(id=2, email="lead@example.com", name="Lead")
    existing = SimpleNamespace(
        course_id="1",
        course_name="Full Stack",
        job_description="Old description " * 5,
        filename="old-jd.pdf",
        required_skills=["Python", "SQL"],
        preferred_skills=["FastAPI"],
        updated_by_name="Lead",
        updated_by_email="lead@example.com",
        updated_at=datetime.datetime(2026, 12, 20, tzinfo=datetime.timezone.utc),
    )

    async def fake_upsert(**kwargs):
        if kwargs.get("update_filename", True):
            existing.filename = kwargs["filename"]
        if kwargs.get("required_skills") is not None:
            existing.required_skills = kwargs["required_skills"]
        if kwargs.get("preferred_skills") is not None:
            existing.preferred_skills = kwargs["preferred_skills"]
        existing.job_description = kwargs["job_description"]
        return existing

    repo = SimpleNamespace(
        get_course_default_jd=AsyncMock(return_value=existing),
        upsert_course_default_jd=AsyncMock(side_effect=fake_upsert),
    )
    monkeypatch.setattr(bulk_ats_routes, "BulkATSCRUDRepository", lambda _s: repo)
    monkeypatch.setattr(bulk_ats_routes, "_is_team_lead_for_jd", AsyncMock(return_value=True))
    monkeypatch.setattr(bulk_ats_routes, "_get_course_member_recipient_ids", AsyncMock(return_value=set()))
    monkeypatch.setattr(bulk_ats_routes, "_emit_jd_notifications", AsyncMock())

    body = UpsertCourseDefaultJDBody.model_validate(
        {"jobDescription": "Updated JD text from approved request " * 3}
    )
    res = await upsert_course_default_description(
        course_id="1",
        payload=body,
        current_user=lead,
        session=SimpleNamespace(),
    )
    assert res["requiredSkills"] == ["Python", "SQL"]
    assert res["preferredSkills"] == ["FastAPI"]
    assert res["filename"] == "old-jd.pdf"


@pytest.mark.asyncio
async def test_super_admin_custom_jd_is_not_overwritten_on_create_batch(monkeypatch):
    super_admin = _make_user(
        id=99,
        email="super@example.com",
        name="Super Admin",
        role="super_admin",
        is_admin=True,
        is_super_admin=True,
    )
    default_jd = SimpleNamespace(
        course_id="1",
        job_description="Course default JD " * 6,
        required_skills=["Python"],
        preferred_skills=[],
    )
    captured: dict = {}

    async def fake_create_batch(**kwargs):
        captured.update(kwargs)
        return SimpleNamespace(
            id=501,
            name=kwargs["name"],
            role_name=kwargs["role_name"],
            status="draft",
            created_at=datetime.datetime.now(datetime.timezone.utc),
            creator_name=kwargs["creator_name"],
            creator_email=kwargs["creator_email"],
            created_by=kwargs["created_by"],
            course_id=kwargs["course_id"],
            cohort_id=kwargs["cohort_id"],
            course_name=kwargs["course_name"],
            cohort_name=kwargs["cohort_name"],
            jd_analysis={},
            retention_until=datetime.datetime.now(datetime.timezone.utc),
            rubric_version=1,
            rubric_snapshot={},
        )

    repo = SimpleNamespace(
        get_course_default_jd=AsyncMock(return_value=default_jd),
        create_batch=fake_create_batch,
        record_audit=AsyncMock(),
    )
    monkeypatch.setattr(bulk_ats_routes, "BulkATSCRUDRepository", lambda _s: repo)
    monkeypatch.setattr(bulk_ats_routes, "_get_led_team_ids", AsyncMock(return_value=set()))
    monkeypatch.setattr(
        bulk_ats_routes,
        "_resolve_course_cohort_names",
        AsyncMock(return_value=("Full Stack", None)),
    )

    custom_jd = "Super admin custom JD for this specific batch " * 3
    res = await bulk_ats_routes.create_batch(
        name="Custom Batch",
        role_name="Backend",
        creator_name="Super Admin",
        creator_email="super@example.com",
        role_description=custom_jd,
        evaluation_intent="",
        required_skills="Python",
        preferred_skills="",
        experience_mode="experienced",
        retention_days=30,
        job_profile_id=None,
        require_project_links=None,
        course_id="1",
        cohort_id=None,
        course_name=None,
        cohort_name=None,
        current_user=super_admin,
        session=SimpleNamespace(),
    )
    assert res["id"] == 501
    assert captured["role_description"] == custom_jd.strip()


@pytest.mark.asyncio
async def test_deleted_batch_blocked_in_authorized_helpers_and_handoff_load(monkeypatch):
    from src.api.routes import bulk_ats_handoff

    admin = _make_user(id=1, role="admin")
    deleted_batch = SimpleNamespace(
        id=99,
        course_id="1",
        cohort_id=None,
        created_by=1,
        deleted_at=datetime.datetime(2026, 12, 20, tzinfo=datetime.timezone.utc),
    )
    deleted_candidate = SimpleNamespace(id=501, batch_id=99, batch=deleted_batch)
    repo = SimpleNamespace(
        get_batch=AsyncMock(return_value=deleted_batch),
        get_candidate=AsyncMock(return_value=deleted_candidate),
    )

    with pytest.raises(HTTPException) as exc1:
        await bulk_ats_routes._get_authorized_batch(
            repo, batch_id=99, current_user=admin
        )
    assert exc1.value.status_code == 404

    # Restore / hard-delete path with allow_deleted=True still works
    assert (
        await bulk_ats_routes._get_authorized_batch(
            repo, batch_id=99, current_user=admin, allow_deleted=True
        )
        is deleted_batch
    )

    with pytest.raises(HTTPException) as exc2:
        await bulk_ats_routes._get_authorized_candidate(
            repo, candidate_id=501, current_user=admin
        )
    assert exc2.value.status_code == 404

    class _ScalarsResult:
        def __init__(self, items):
            self._items = items

        def scalars(self):
            return self._items

    monkeypatch.setattr(
        bulk_ats_handoff,
        "_resolve_user_bulk_ats_scope",
        AsyncMock(return_value=([], [], set())),
    )
    fake_session = SimpleNamespace(
        execute=AsyncMock(
            side_effect=[
                _ScalarsResult([SimpleNamespace(id=501, batch_id=99)]),
                _ScalarsResult([deleted_batch]),
            ]
        )
    )
    with pytest.raises(HTTPException) as exc3:
        await bulk_ats_handoff.load(fake_session, [501], admin)
    assert exc3.value.status_code == 404


@pytest.mark.asyncio
async def test_resolve_course_jd_request_rejects_non_pending_and_out_of_scope(monkeypatch):
    lead = _make_user(
        id=20,
        role="recruiter",
        bulk_ats_course_ids=["1"],
    )
    monkeypatch.setattr(
        bulk_ats_routes, "_require_team_lead_for_jd", AsyncMock(return_value=None)
    )
    monkeypatch.setattr(
        bulk_ats_routes,
        "_resolve_user_bulk_ats_scope",
        AsyncMock(return_value=(["1"], [], set())),
    )

    already_resolved = SimpleNamespace(
        id=11,
        course_id="1",
        status="approved",
        requested_by=5,
    )
    repo_resolved = SimpleNamespace(
        get_course_jd_request=AsyncMock(return_value=already_resolved),
        resolve_course_jd_request=AsyncMock(),
    )
    monkeypatch.setattr(
        bulk_ats_routes, "BulkATSCRUDRepository", lambda _s: repo_resolved
    )

    with pytest.raises(HTTPException) as exc1:
        await bulk_ats_routes.resolve_course_jd_change_request(
            request_id=11,
            payload=bulk_ats_routes.ResolveCourseJDChangeRequestBody(status="rejected"),
            current_user=lead,
            session=SimpleNamespace(),
        )
    assert exc1.value.status_code == 409
    repo_resolved.resolve_course_jd_request.assert_not_awaited()

    other_course_pending = SimpleNamespace(
        id=12,
        course_id="2",
        status="pending",
        requested_by=5,
    )
    repo_other = SimpleNamespace(
        get_course_jd_request=AsyncMock(return_value=other_course_pending),
        resolve_course_jd_request=AsyncMock(),
    )
    monkeypatch.setattr(
        bulk_ats_routes, "BulkATSCRUDRepository", lambda _s: repo_other
    )
    with pytest.raises(HTTPException) as exc2:
        await bulk_ats_routes.resolve_course_jd_change_request(
            request_id=12,
            payload=bulk_ats_routes.ResolveCourseJDChangeRequestBody(status="approved"),
            current_user=lead,
            session=SimpleNamespace(),
        )
    assert exc2.value.status_code == 403
    repo_other.resolve_course_jd_request.assert_not_awaited()
