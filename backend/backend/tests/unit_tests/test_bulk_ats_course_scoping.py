import datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException

from src.api.routes import bulk_ats as bulk_ats_routes
from src.api.routes.bulk_ats import (
    SetBulkATSRoleBody,
    _get_authorized_batch,
    _get_authorized_candidate,
    create_batch,
    get_batch,
    get_bulk_ats_self,
    list_batches,
    list_bulk_ats_staff,
    set_bulk_ats_staff_role,
)


def _make_user(
    *,
    id: int = 1,
    email: str = "user@example.com",
    name: str = "Test User",
    role: str | None = "recruiter",
    is_admin: bool = False,
    is_super_admin: bool = False,
    bulk_ats_course_ids=None,
    bulk_ats_cohort_ids=None,
):
    return SimpleNamespace(
        id=id,
        email=email,
        name=name,
        role=role,
        is_admin=is_admin,
        is_super_admin=is_super_admin,
        bulk_ats_course_ids=bulk_ats_course_ids,
        bulk_ats_cohort_ids=bulk_ats_cohort_ids,
    )


def _make_batch(
    *,
    id: int = 10,
    name: str = "Batch 10",
    role_name: str = "Backend Engineer",
    course_id: str | None = "1",
    cohort_id: int | None = 10,
    course_name: str | None = "Full Stack",
    cohort_name: str | None = "Batch A",
    created_by: int = 999,
):
    now = datetime.datetime(2026, 12, 13, 12, 0, tzinfo=datetime.timezone.utc)
    return SimpleNamespace(
        id=id,
        name=name,
        role_name=role_name,
        role_description="Build APIs",
        evaluation_intent=None,
        required_skills=["Python"],
        preferred_skills=[],
        experience_mode="experienced",
        jd_analysis={"level": "strong", "warnings": [], "riskyCriteria": []},
        rubric_version=1,
        rubric_snapshot={},
        retention_until=now + datetime.timedelta(days=30),
        status="completed",
        opportunity_id=None,
        course_id=course_id,
        cohort_id=cohort_id,
        course_name=course_name,
        cohort_name=cohort_name,
        created_by=created_by,
        creator_name="Admin",
        creator_email="admin@example.com",
        creator=None,
        created_at=now,
    )


@pytest.mark.asyncio
async def test_bulk_ats_me_returns_allowed_course_and_cohort_ids():
    admin = _make_user(is_admin=True, role="admin", bulk_ats_course_ids=["1"], bulk_ats_cohort_ids=[10])
    admin_me = await get_bulk_ats_self(current_user=admin)
    assert admin_me["isAdmin"] is True
    assert admin_me["isSuperAdmin"] is False
    assert admin_me["allowedCourseIds"] == []
    assert admin_me["allowedCohortIds"] == []

    staff = _make_user(
        id=2,
        role="recruiter",
        bulk_ats_course_ids=["1", "2"],
        bulk_ats_cohort_ids=[10, 11],
    )
    staff_me = await get_bulk_ats_self(current_user=staff)
    assert staff_me["isAdmin"] is False
    assert staff_me["allowedCourseIds"] == ["1", "2"]
    assert staff_me["allowedCohortIds"] == [10, 11]


@pytest.mark.asyncio
async def test_admin_staff_endpoints_accept_camel_and_snake_case_and_return_scope(monkeypatch):
    admin = _make_user(id=1, email="admin@example.com", role="admin", is_admin=True)
    target_user = _make_user(
        id=5,
        email="staff@example.com",
        name="Staff Member",
        role="recruiter",
        bulk_ats_course_ids=["1", "2"],
        bulk_ats_cohort_ids=[10, 11],
    )

    fake_repo = SimpleNamespace(
        get_user_by_email=AsyncMock(return_value=target_user),
        set_bulk_ats_role=AsyncMock(return_value=target_user),
        list_bulk_ats_staff=AsyncMock(return_value=[target_user]),
    )
    monkeypatch.setattr(bulk_ats_routes, "UserCRUDRepository", lambda async_session: fake_repo)

    camel_payload = SetBulkATSRoleBody.model_validate(
        {
            "email": "staff@example.com",
            "role": "recruiter",
            "courseIds": ["1", "2"],
            "cohortIds": [10, 11],
        }
    )
    res_camel = await set_bulk_ats_staff_role(camel_payload, current_user=admin, session=None)
    assert res_camel["courseIds"] == ["1", "2"]
    assert res_camel["cohortIds"] == [10, 11]
    assert res_camel["isAdmin"] is False
    assert res_camel["isSuperAdmin"] is False
    fake_repo.set_bulk_ats_role.assert_awaited_with(
        email="staff@example.com",
        role="recruiter",
        course_ids=["1", "2"],
        cohort_ids=[10, 11],
    )

    snake_payload = SetBulkATSRoleBody.model_validate(
        {
            "email": "staff@example.com",
            "role": "program_staff",
            "course_ids": ["3"],
            "cohort_ids": [20],
        }
    )
    await set_bulk_ats_staff_role(snake_payload, current_user=admin, session=None)
    fake_repo.set_bulk_ats_role.assert_awaited_with(
        email="staff@example.com",
        role="program_staff",
        course_ids=["3"],
        cohort_ids=[20],
    )

    staff_list = await list_bulk_ats_staff(current_user=admin, session=None)
    assert staff_list == [
        {
            "email": "staff@example.com",
            "name": "Staff Member",
            "role": "recruiter",
            "isAdmin": False,
            "isSuperAdmin": False,
            "courseIds": ["1", "2"],
            "cohortIds": [10, 11],
        }
    ]


@pytest.mark.asyncio
async def test_create_batch_enforces_scope_for_restricted_staff(monkeypatch):
    created_batch = _make_batch(id=42, course_id="1", cohort_id=10, course_name="Course 1", cohort_name="Batch 10")
    fake_repo = SimpleNamespace(
        create_batch=AsyncMock(return_value=created_batch),
        record_audit=AsyncMock(return_value=None),
    )
    monkeypatch.setattr(bulk_ats_routes, "BulkATSCRUDRepository", lambda _session: fake_repo)
    monkeypatch.setattr(
        bulk_ats_routes,
        "_resolve_course_cohort_names",
        AsyncMock(return_value=("Course 1", "Batch 10")),
    )

    restricted = _make_user(
        id=7,
        role="recruiter",
        bulk_ats_course_ids=["1"],
        bulk_ats_cohort_ids=[10],
    )

    # Disallowed cohort -> 403
    with pytest.raises(HTTPException) as exc_info:
        await create_batch(
            name="Run 1",
            creator_name="",
            creator_email="",
            role_name="Engineer",
            role_description="Build backend APIs with Python and FastAPI",
            evaluation_intent="",
            required_skills="Python",
            preferred_skills="",
            experience_mode="experienced",
            retention_days=30,
            job_profile_id=None,
            require_project_links=None,
            course_id="1",
            cohort_id=99,
            course_name=None,
            cohort_name=None,
            current_user=restricted,
            session=None,
        )
    assert exc_info.value.status_code == 403

    # Allowed cohort & course -> 201 payload with course/cohort metadata
    res = await create_batch(
        name="Run 1",
        creator_name="",
        creator_email="",
        role_name="Engineer",
        role_description="Build backend APIs with Python and FastAPI",
        evaluation_intent="",
        required_skills="Python",
        preferred_skills="",
        experience_mode="experienced",
        retention_days=30,
        job_profile_id=None,
        require_project_links=None,
        course_id="1",
        cohort_id=10,
        course_name=None,
        cohort_name=None,
        current_user=restricted,
        session=None,
    )
    assert res["courseId"] == "1"
    assert res["cohortId"] == 10
    assert res["courseName"] == "Course 1"
    assert res["cohortName"] == "Batch 10"


@pytest.mark.asyncio
async def test_restricted_staff_sees_admin_batches_in_scope_and_gets_403_outside_scope(monkeypatch):
    admin_batch_in_scope = _make_batch(id=1, course_id="1", cohort_id=10, created_by=999)
    admin_batch_out_of_scope = _make_batch(id=2, course_id="2", cohort_id=20, created_by=999)

    restricted = _make_user(
        id=7,
        role="placement_staff",
        bulk_ats_course_ids=["1"],
        bulk_ats_cohort_ids=[10],
    )

    repo = SimpleNamespace(
        get_batch=AsyncMock(
            side_effect=lambda bid: admin_batch_in_scope if bid == 1 else admin_batch_out_of_scope
        ),
        get_candidate=AsyncMock(
            return_value=SimpleNamespace(id=55, batch=admin_batch_out_of_scope)
        ),
        refresh_batch_status=AsyncMock(return_value="completed"),
        count_candidates=AsyncMock(return_value=0),
        list_batches=AsyncMock(return_value=[admin_batch_in_scope]),
        decision_counts=AsyncMock(return_value={1: {"total": 0}}),
    )
    monkeypatch.setattr(bulk_ats_routes, "BulkATSCRUDRepository", lambda _session: repo)

    # list_batches passes allowed_cohort_ids & allowed_course_ids and filters
    listed = await list_batches(
        current_user=restricted,
        session=None,
        course_id="1",
        cohort_id=10,
    )
    repo.list_batches.assert_awaited_once_with(
        created_by=None,
        visible_to=None,
        course_id="1",
        cohort_id=10,
        allowed_course_ids=["1"],
        allowed_cohort_ids=[10],
        limit=50,
        offset=0,
    )
    assert len(listed) == 1
    assert listed[0]["courseId"] == "1"
    assert listed[0]["cohortId"] == 10
    assert listed[0]["courseName"] == "Full Stack"
    assert listed[0]["cohortName"] == "Batch A"

    # In-scope admin-created batch is accessible
    detail = await get_batch(batch_id=1, current_user=restricted, session=None)
    assert detail["id"] == 1
    assert detail["courseId"] == "1"
    assert detail["cohortId"] == 10

    # Out-of-scope batch returns 403 Forbidden
    with pytest.raises(HTTPException) as batch_exc:
        await _get_authorized_batch(repo, batch_id=2, current_user=restricted)
    assert batch_exc.value.status_code == 403

    # Out-of-scope candidate returns 403 Forbidden
    with pytest.raises(HTTPException) as cand_exc:
        await _get_authorized_candidate(repo, candidate_id=55, current_user=restricted)
    assert cand_exc.value.status_code == 403


@pytest.mark.asyncio
async def test_restricted_staff_with_course_only_scope_matches_by_course():
    batch_same_course = _make_batch(id=3, course_id="2", cohort_id=99, created_by=999)
    batch_other_course = _make_batch(id=4, course_id="3", cohort_id=10, created_by=999)
    course_only_staff = _make_user(
        id=8,
        role="recruiter",
        bulk_ats_course_ids=["2"],
        bulk_ats_cohort_ids=[],
    )
    repo = SimpleNamespace(
        get_batch=AsyncMock(
            side_effect=lambda bid: batch_same_course if bid == 3 else batch_other_course
        )
    )

    assert await _get_authorized_batch(repo, batch_id=3, current_user=course_only_staff) is batch_same_course
    with pytest.raises(HTTPException) as exc_info:
        await _get_authorized_batch(repo, batch_id=4, current_user=course_only_staff)
    assert exc_info.value.status_code == 403


@pytest.mark.asyncio
async def test_unrestricted_program_staff_can_access_batches(monkeypatch):
    admin_batch = _make_batch(id=10, course_id="5", cohort_id=50, created_by=999)
    program_staff = _make_user(
        id=9,
        role="program_staff",
        bulk_ats_course_ids=None,
        bulk_ats_cohort_ids=None,
    )
    repo = SimpleNamespace(
        get_batch=AsyncMock(return_value=admin_batch),
        list_batches=AsyncMock(return_value=[admin_batch]),
        decision_counts=AsyncMock(return_value={10: {"total": 0}}),
    )
    monkeypatch.setattr(bulk_ats_routes, "BulkATSCRUDRepository", lambda _session: repo)

    assert await _get_authorized_batch(repo, batch_id=10, current_user=program_staff) is admin_batch

    listed = await list_batches(current_user=program_staff, session=None)
    repo.list_batches.assert_awaited_once_with(
        created_by=None,
        visible_to=None,
        course_id=None,
        cohort_id=None,
        allowed_course_ids=None,
        allowed_cohort_ids=None,
        limit=50,
        offset=0,
    )
    assert len(listed) == 1
    assert listed[0]["id"] == 10


@pytest.mark.asyncio
async def test_team_lead_can_manage_only_led_team_members(monkeypatch):
    lead = _make_user(id=20, email="lead@example.com", role=None, is_admin=False)
    in_team_user = _make_user(id=21, email="member@example.com", name="Member", role="program_staff")
    outsider_user = _make_user(id=22, email="outsider@example.com", name="Outsider", role="recruiter")
    admin_target = _make_user(id=23, email="boss@example.com", name="Boss", role="admin", is_admin=True)

    fake_repo = SimpleNamespace(
        list_bulk_ats_staff=AsyncMock(return_value=[in_team_user, outsider_user]),
        get_user_by_email=AsyncMock(
            side_effect=lambda email: {
                "member@example.com": in_team_user,
                "outsider@example.com": outsider_user,
                "boss@example.com": admin_target,
            }[email]
        ),
        set_bulk_ats_role=AsyncMock(return_value=in_team_user),
    )
    monkeypatch.setattr(bulk_ats_routes, "UserCRUDRepository", lambda async_session=None: fake_repo)
    monkeypatch.setattr(bulk_ats_routes, "_get_led_team_ids", AsyncMock(return_value={7}))
    monkeypatch.setattr(
        bulk_ats_routes,
        "_get_led_team_member_emails",
        AsyncMock(return_value={"member@example.com"}),
    )

    staff = await list_bulk_ats_staff(current_user=lead, session=None)
    assert [s["email"] for s in staff] == ["member@example.com"]

    payload = SetBulkATSRoleBody.model_validate(
        {"email": "member@example.com", "role": "program_staff", "courseIds": ["1"]}
    )
    res = await set_bulk_ats_staff_role(payload, current_user=lead, session=None)
    assert res["email"] == "member@example.com"

    outsider_payload = SetBulkATSRoleBody.model_validate(
        {"email": "outsider@example.com", "role": "recruiter"}
    )
    with pytest.raises(HTTPException) as exc_outsider:
        await set_bulk_ats_staff_role(outsider_payload, current_user=lead, session=None)
    assert exc_outsider.value.status_code == 403

    admin_payload = SetBulkATSRoleBody.model_validate(
        {"email": "boss@example.com", "role": None}
    )
    with pytest.raises(HTTPException) as exc_admin:
        await set_bulk_ats_staff_role(admin_payload, current_user=lead, session=None)
    assert exc_admin.value.status_code == 403


@pytest.mark.asyncio
async def test_per_course_batch_scoping_allows_all_batches_in_other_selected_course(monkeypatch):
    # Course "1" has NO specific batch selected -> all batches in Course "1" allowed.
    # Course "2" has batch 20 selected -> only batch 20 allowed in Course "2".
    staff = _make_user(
        id=30,
        role="recruiter",
        bulk_ats_course_ids=["1", "2"],
        bulk_ats_cohort_ids=[20],
    )
    batch_course1_with_cohort = _make_batch(id=101, course_id="1", cohort_id=11, created_by=999)
    batch_course2_allowed = _make_batch(id=102, course_id="2", cohort_id=20, created_by=999)
    batch_course2_blocked = _make_batch(id=103, course_id="2", cohort_id=21, created_by=999)

    monkeypatch.setattr(
        bulk_ats_routes,
        "_resolve_cohort_course_map",
        AsyncMock(return_value={20: "2"}),
    )

    repo = SimpleNamespace(
        session=SimpleNamespace(),
        get_batch=AsyncMock(
            side_effect=lambda bid: {
                101: batch_course1_with_cohort,
                102: batch_course2_allowed,
                103: batch_course2_blocked,
            }[bid]
        ),
        list_batches=AsyncMock(return_value=[batch_course1_with_cohort, batch_course2_allowed]),
        decision_counts=AsyncMock(return_value={101: {"total": 0}, 102: {"total": 0}}),
    )
    monkeypatch.setattr(bulk_ats_routes, "BulkATSCRUDRepository", lambda _session: repo)

    assert await _get_authorized_batch(repo, batch_id=101, current_user=staff) is batch_course1_with_cohort
    assert await _get_authorized_batch(repo, batch_id=102, current_user=staff) is batch_course2_allowed
    with pytest.raises(HTTPException) as exc:
        await _get_authorized_batch(repo, batch_id=103, current_user=staff)
    assert exc.value.status_code == 403

    listed = await list_batches(current_user=staff, session=repo.session)
    assert [b["id"] for b in listed] == [101, 102]
    repo.list_batches.assert_awaited_once_with(
        created_by=None,
        visible_to=None,
        course_id=None,
        cohort_id=None,
        allowed_course_ids=["1", "2"],
        allowed_cohort_ids=[20],
        all_batches_course_ids=["1"],
        limit=50,
        offset=0,
    )


@pytest.mark.asyncio
async def test_people_and_access_course_fallback_enforced_in_backend(monkeypatch):
    from src.services import course_access

    staff = _make_user(
        id=31,
        role="recruiter",
        bulk_ats_course_ids=None,
        bulk_ats_cohort_ids=None,
    )
    allowed_batch = _make_batch(id=201, course_id="7", cohort_id=70, created_by=999)
    blocked_batch = _make_batch(id=202, course_id="8", cohort_id=80, created_by=999)

    monkeypatch.setattr(
        course_access,
        "grants_for",
        AsyncMock(return_value=[SimpleNamespace(course_ids={"7"}, colleges=None)]),
    )
    fake_session = SimpleNamespace(execute=AsyncMock())
    repo = SimpleNamespace(
        session=fake_session,
        get_batch=AsyncMock(
            side_effect=lambda bid: allowed_batch if bid == 201 else blocked_batch
        ),
        list_batches=AsyncMock(return_value=[allowed_batch]),
        decision_counts=AsyncMock(return_value={201: {"total": 0}}),
    )
    monkeypatch.setattr(bulk_ats_routes, "BulkATSCRUDRepository", lambda _session: repo)

    assert await _get_authorized_batch(repo, batch_id=201, current_user=staff) is allowed_batch
    with pytest.raises(HTTPException) as exc:
        await _get_authorized_batch(repo, batch_id=202, current_user=staff)
    assert exc.value.status_code == 403

    listed = await list_batches(current_user=staff, session=fake_session)
    assert [b["id"] for b in listed] == [201]
    repo.list_batches.assert_awaited_once_with(
        created_by=None,
        visible_to=None,
        course_id=None,
        cohort_id=None,
        allowed_course_ids=["7"],
        allowed_cohort_ids=[],
        limit=50,
        offset=0,
    )


@pytest.mark.asyncio
async def test_handoff_load_enforces_course_and_batch_scope(monkeypatch):
    from src.api.routes import bulk_ats_handoff

    staff = _make_user(
        id=41,
        role="recruiter",
        bulk_ats_course_ids=["1"],
        bulk_ats_cohort_ids=[10],
    )
    in_scope_batch = _make_batch(id=101, course_id="1", cohort_id=10)
    out_of_scope_batch = _make_batch(id=102, course_id="2", cohort_id=20)
    c1 = SimpleNamespace(id=1001, batch_id=101)
    c2 = SimpleNamespace(id=1002, batch_id=102)

    class _ScalarsResult:
        def __init__(self, items):
            self._items = items

        def scalars(self):
            return self._items

    monkeypatch.setattr(
        bulk_ats_handoff,
        "_resolve_user_bulk_ats_scope",
        AsyncMock(return_value=(["1"], [10], set())),
    )

    # Out-of-scope candidate -> 403
    fake_session_blocked = SimpleNamespace(
        execute=AsyncMock(
            side_effect=[
                _ScalarsResult([c2]),
                _ScalarsResult([out_of_scope_batch]),
            ]
        )
    )
    with pytest.raises(HTTPException) as exc:
        await bulk_ats_handoff.load(fake_session_blocked, [1002], staff)
    assert exc.value.status_code == 403

    # In-scope candidate -> succeeds
    fake_session_ok = SimpleNamespace(
        execute=AsyncMock(
            side_effect=[
                _ScalarsResult([c1]),
                _ScalarsResult([in_scope_batch]),
            ]
        )
    )
    loaded = await bulk_ats_handoff.load(fake_session_ok, [1001], staff)
    assert loaded == [c1]


def test_courses_with_all_batches_fails_closed_when_any_batch_unmatched():
    # Batch 7 (courseA) is missing from cohort_course_map while batch 8 (courseB) is present.
    # Must fail closed and return [] so courseA does not open in full.
    all_batches = bulk_ats_routes._courses_with_all_batches(
        allowed_course_ids=["courseA", "courseB"],
        allowed_cohort_ids=[7, 8],
        cohort_course_map={8: "courseB"},
    )
    assert all_batches == []

    other_batch_in_course_a = _make_batch(id=301, course_id="courseA", cohort_id=99)
    chosen_batch_in_course_a = _make_batch(id=302, course_id="courseA", cohort_id=7)
    assert (
        bulk_ats_routes._batch_matches_scope(
            other_batch_in_course_a,
            allowed_course_ids=["courseA", "courseB"],
            allowed_cohort_ids=[7, 8],
            all_batches_course_ids=all_batches,
        )
        is False
    )
    assert (
        bulk_ats_routes._batch_matches_scope(
            chosen_batch_in_course_a,
            allowed_course_ids=["courseA", "courseB"],
            allowed_cohort_ids=[7, 8],
            all_batches_course_ids=all_batches,
        )
        is True
    )

    # When every chosen batch is matched, courses with no chosen batch remain open in full.
    assert bulk_ats_routes._courses_with_all_batches(
        allowed_course_ids=["courseA", "courseB"],
        allowed_cohort_ids=[8],
        cohort_course_map={8: "courseB"},
    ) == ["courseA"]
