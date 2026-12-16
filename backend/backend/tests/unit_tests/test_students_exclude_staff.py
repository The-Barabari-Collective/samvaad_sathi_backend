"""Unit tests verifying staff/team members are excluded from student list endpoints."""

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from src.api.routes import analytics_v2


def _capture_sql(stmt) -> str:
    return str(stmt.compile(compile_kwargs={"literal_binds": True}))


@pytest.mark.asyncio
async def test_get_students_table_filters_with_student_only(monkeypatch):
    monkeypatch.setattr(analytics_v2, "get_user_allowed_colleges", AsyncMock(return_value=None))

    executed_stmts = []

    async def fake_execute(stmt):
        executed_stmts.append(stmt)
        res = MagicMock()
        res.scalar.return_value = 0
        scalars = MagicMock()
        scalars.all.return_value = []
        res.scalars.return_value = scalars
        return res

    session = AsyncMock()
    session.execute.side_effect = fake_execute

    result = await analytics_v2.get_students_table(
        page=1,
        limit=20,
        q=None,
        college=None,
        current_user=SimpleNamespace(id=1, is_admin=True, is_super_admin=True),
        session=session,
    )

    assert result.items == []
    sql = _capture_sql(executed_stmts[0])
    assert "team_member" in sql
    assert "status = 'active'" not in sql
    assert '"user".role IS NULL' in sql or "user.role IS NULL" in sql
    assert "is_admin" in sql
    assert "is_super_admin" in sql


@pytest.mark.asyncio
async def test_get_dashboard_recent_students_filters_with_student_only(monkeypatch):
    monkeypatch.setattr(analytics_v2, "get_user_allowed_colleges", AsyncMock(return_value=None))

    executed_stmts = []

    async def fake_execute(stmt):
        executed_stmts.append(stmt)
        res = MagicMock()
        scalars = MagicMock()
        scalars.all.return_value = []
        res.scalars.return_value = scalars
        return res

    session = AsyncMock()
    session.execute.side_effect = fake_execute

    await analytics_v2.get_dashboard_recent_students(
        limit=10,
        current_user=SimpleNamespace(id=1, is_admin=True, is_super_admin=True),
        session=session,
    )

    sql = _capture_sql(executed_stmts[0])
    assert "team_member" in sql
    assert "is_admin" in sql
    assert "is_super_admin" in sql
