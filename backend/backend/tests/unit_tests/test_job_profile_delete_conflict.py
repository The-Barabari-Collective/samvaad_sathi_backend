"""Unit tests for job profile delete conflict handling."""

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import fastapi
import pytest
from sqlalchemy.exc import IntegrityError

from src.api.routes.job_profiles_v2 import delete_job_profile
from src.repository.crud.job_profile import JobProfileCRUDRepository, JobProfileInUseError


@pytest.mark.asyncio
async def test_repo_delete_raises_clear_error_from_precheck(monkeypatch):
    session = AsyncMock()
    select_profile_result = MagicMock()
    select_profile_result.scalar_one_or_none.return_value = SimpleNamespace(id=50)
    session.execute.return_value = select_profile_result

    repo = JobProfileCRUDRepository(async_session=session)
    monkeypatch.setattr(
        repo,
        "_delete_blocking_reasons",
        AsyncMock(return_value=["assessment assignments", "learning plans"]),
    )

    with pytest.raises(JobProfileInUseError) as exc:
        await repo.delete(job_profile_id=50)

    session.delete.assert_not_awaited()
    assert "assessment assignments, learning plans" in str(exc.value)


@pytest.mark.asyncio
async def test_repo_delete_rolls_back_and_raises_on_integrity_error(monkeypatch):
    session = AsyncMock()
    select_profile_result = MagicMock()
    select_profile_result.scalar_one_or_none.return_value = SimpleNamespace(id=50)
    session.execute.return_value = select_profile_result
    session.commit.side_effect = IntegrityError("DELETE", {}, Exception("fk"))

    repo = JobProfileCRUDRepository(async_session=session)
    monkeypatch.setattr(repo, "_delete_blocking_reasons", AsyncMock(return_value=[]))

    with pytest.raises(JobProfileInUseError) as exc:
        await repo.delete(job_profile_id=50)

    session.rollback.assert_awaited_once()
    assert "still referenced by existing records" in str(exc.value)


@pytest.mark.asyncio
async def test_delete_job_profile_returns_409_on_in_use_error():
    repo = MagicMock()
    repo.async_session = None
    repo.get_by_id = AsyncMock(return_value=SimpleNamespace(id=50, category="it"))
    repo.delete = AsyncMock(
        side_effect=JobProfileInUseError(
            "Cannot delete this role because it is currently used by assessment assignments. Remove those references first."
        )
    )

    with pytest.raises(fastapi.HTTPException) as exc:
        await delete_job_profile(
            job_profile_id=50,
            current_user=SimpleNamespace(id=1),
            job_profile_repo=repo,
        )

    assert exc.value.status_code == 409
    assert "assessment assignments" in exc.value.detail
