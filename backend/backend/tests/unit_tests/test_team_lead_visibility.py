"""Unit tests for Team Lead visibility of People, Teams, and Team-scoped Courses."""

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from src.api.routes import course_workspace
from src.services.workspace_access import workspace_sections


def _team_lead_me(**overrides):
    base = {
        "is_admin": False,
        "is_super_admin": False,
        "is_team_lead": True,
        "membership_roles": ["Team Lead"],
        "access_role": "Team Lead",
        "course_limited": False,
        "can_create_roles": True,
        "can_access_dashboard": True,
        "can_access_students": True,
        "can_access_colleges": True,
        "can_access_interviews": True,
        "can_access_practice_interview": True,
        "can_access_ats": True,
        "can_use_bulk_ats": False,
    }
    base.update(overrides)
    return base


def test_team_lead_workspace_sections_include_people_teams_and_course_batches():
    sections = workspace_sections(_team_lead_me(), None)
    assert "people" in sections
    assert "teams" in sections
    assert "course-batches" in sections


@pytest.mark.parametrize(
    "overrides",
    [
        {"is_team_lead": False, "membership_roles": ["Jr Facilitator"], "access_role": "Jr Facilitator"},
        {"is_team_lead": True, "membership_roles": ["Creator"], "access_role": "Creator"},
        {"is_team_lead": False, "membership_roles": ["Team Member"], "access_role": "Team Member"},
    ],
)
def test_non_lead_roles_do_not_get_team_settings_sections(overrides):
    sections = workspace_sections(_team_lead_me(**overrides), None)
    assert "people" not in sections
    assert "teams" not in sections
    assert "course-batches" not in sections


@pytest.mark.asyncio
async def test_my_course_scope_returns_team_course_ids_for_team_lead(monkeypatch):
    from src.services import course_access

    lead_user = SimpleNamespace(id=10, is_admin=False, is_super_admin=False, role="Team Lead")
    lead_member = SimpleNamespace(team_id=7, course_ids=["101"], colleges=None, access_role="Team Lead")

    mock_memberships = AsyncMock(return_value=[(lead_member, None)])
    monkeypatch.setattr(course_workspace, "get_user_active_memberships", mock_memberships)
    monkeypatch.setattr(course_access, "get_user_active_memberships", mock_memberships)
    monkeypatch.setattr(course_workspace, "is_admin_user", lambda u: False)

    scalar_result = MagicMock()
    scalar_result.all.return_value = [["101", "102"], ["103", " "], None]
    execute_result = MagicMock()
    execute_result.scalars.return_value = scalar_result

    session = AsyncMock()
    session.execute.return_value = execute_result

    res = await course_workspace.my_course_scope(current_user=lead_user, session=session)

    assert res["global_access"] is False
    assert res["course_ids"] == ["101"]
    assert res["team_course_ids"] == ["101", "102", "103"]
