import types
from unittest.mock import AsyncMock

import fastapi
import pytest

from src.api.dependencies.admin import (
    calculate_user_permissions,
    get_user_allowed_domains,
    verify_domain_access,
)
from src.services.mappings import parse_assigned_domains


def test_parse_assigned_domains_handles_multi_legacy_and_empty():
    assert parse_assigned_domains("IT, Design, Sales") == ["it", "design", "sales"]
    assert parse_assigned_domains("  it , sales , IT ") == ["it", "sales"]
    assert parse_assigned_domains("program") == []
    assert parse_assigned_domains(None) == []
    assert parse_assigned_domains("") == []


def test_calculate_user_permissions_domain_scoping():
    sr_user = types.SimpleNamespace(id=10, role="staff", is_admin=False, is_super_admin=False)
    jr_user = types.SimpleNamespace(id=11, role="staff", is_admin=False, is_super_admin=False)
    lead_user = types.SimpleNamespace(id=12, role="staff", is_admin=False, is_super_admin=False)
    legacy_user = types.SimpleNamespace(id=13, role="staff", is_admin=False, is_super_admin=False)

    team = types.SimpleNamespace(name="Program Team")
    sr_member = types.SimpleNamespace(access_role="Sr Facilitator", domain="IT, Design, Sales", colleges=None, purposes=None)
    jr_member = types.SimpleNamespace(access_role="Jr Facilitator", domain="IT, Sales", colleges=["MIT"], purposes=None)
    lead_member = types.SimpleNamespace(access_role="Team Lead", domain="IT", colleges=None, purposes=None)
    legacy_member = types.SimpleNamespace(access_role="Sr Facilitator", domain="program", colleges=None, purposes=None)

    assert calculate_user_permissions(sr_user, [(sr_member, team)])["domains"] == ["it", "design", "sales"]
    assert calculate_user_permissions(jr_user, [(jr_member, team)])["domains"] == ["it", "sales"]
    assert calculate_user_permissions(lead_user, [(lead_member, team)])["domains"] is None
    assert calculate_user_permissions(legacy_user, [(legacy_member, team)])["domains"] is None


@pytest.mark.asyncio
async def test_get_user_allowed_domains_and_verify_domain_access(monkeypatch):
    sr_user = types.SimpleNamespace(id=20, role="staff", is_admin=False, is_super_admin=False)
    team = types.SimpleNamespace(name="Program Team")
    sr_member = types.SimpleNamespace(access_role="Senior Facilitator", domain="IT, Design, Sales", colleges=None, purposes=None)

    monkeypatch.setattr(
        "src.api.dependencies.admin.get_user_active_memberships",
        AsyncMock(return_value=[(sr_member, team)]),
    )

    allowed = await get_user_allowed_domains(sr_user, session=object())
    assert allowed == {"it", "design", "sales"}

    # Allowed domain passes (case-insensitive)
    await verify_domain_access(sr_user, "Design", session=object())
    await verify_domain_access(sr_user, "it", session=object())

    # Unassigned domain raises 403
    with pytest.raises(fastapi.HTTPException) as exc_info:
        await verify_domain_access(sr_user, "marketing", session=object())
    assert exc_info.value.status_code == 403


@pytest.mark.asyncio
async def test_can_view_unpublished_job_profiles_for_team_lead_vs_student(monkeypatch):
    from src.api.dependencies.admin import can_view_unpublished_job_profiles

    lead_user = types.SimpleNamespace(id=30, role="staff", is_admin=False, is_super_admin=False)
    student_user = types.SimpleNamespace(id=31, role="student", is_admin=False, is_super_admin=False)
    team = types.SimpleNamespace(name="Program Team")
    lead_member = types.SimpleNamespace(access_role="Team Lead", domain=None, colleges=None, purposes=None)

    async def fake_memberships(uid, _session):
        return [(lead_member, team)] if uid == 30 else []

    monkeypatch.setattr("src.api.dependencies.admin.get_user_active_memberships", fake_memberships)

    assert await can_view_unpublished_job_profiles(lead_user, session=object()) is True
    assert await can_view_unpublished_job_profiles(student_user, session=object()) is False

