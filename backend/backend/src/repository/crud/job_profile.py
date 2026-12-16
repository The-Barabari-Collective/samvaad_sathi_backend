from src.models.db import JobProfileQuestion
from typing import List, Optional, Sequence
import sqlalchemy
from sqlalchemy import select, func
from src.models.db.job_profile import JobProfile, JobProfileStatus
from src.repository.crud.base import BaseCRUDRepository
from src.services.interview_eligibility import LEVEL_TO_DIFFICULTY


def _difficulty_for_level(level: int) -> str:
    """Derive the difficulty label from the level, never trust a supplied one.

    `job_profile_question` carries both `level` (int) and `difficulty` (str) for
    the same fact, with no constraint tying them together. Everything that
    serves an interview filters on `level`, while facilitator-facing views show
    `difficulty` - so a row where they disagree means a facilitator believes
    they published at one level while students sit the questions at another.
    The manual add-question endpoint validated the level but passed the
    difficulty straight through, which made that reachable.

    Deriving here puts the invariant below every writer, so no caller can create
    a row where the two disagree.
    """
    try:
        return LEVEL_TO_DIFFICULTY[level]
    except KeyError:
        raise ValueError(
            f"Invalid question level {level!r}; expected one of {sorted(LEVEL_TO_DIFFICULTY)}"
        ) from None


class JobProfileInUseError(Exception):
    """Raised when a job profile cannot be deleted because other records reference it."""


def _apply_domain_scope(stmt, allowed_domains: Optional[Sequence[str] | set[str]]):
    if allowed_domains is None:
        return stmt
    clean = [d.strip().lower() for d in allowed_domains if d and d.strip()]
    if not clean:
        return stmt.where(sqlalchemy.false())
    return stmt.where(func.lower(JobProfile.category).in_(clean))


class JobProfileCRUDRepository(BaseCRUDRepository):
    # --- feature/roles-page-api methods ---
    async def get_summary(
        self,
        *,
        allowed_domains: Optional[Sequence[str] | set[str]] = None,
    ) -> dict:
        """
        Returns a summary count of job profiles based on their status in the database.
        """
        total_stmt = _apply_domain_scope(select(func.count()).select_from(JobProfile), allowed_domains)
        total_count = (await self.async_session.execute(total_stmt)).scalar() or 0
        
        pending_stmt = _apply_domain_scope(
            select(func.count()).select_from(JobProfile).where(JobProfile.status == JobProfileStatus.UNDER_REVIEW),
            allowed_domains,
        )
        pending_count = (await self.async_session.execute(pending_stmt)).scalar() or 0

        approved_stmt = _apply_domain_scope(
            select(func.count()).select_from(JobProfile).where(JobProfile.status == JobProfileStatus.PUBLISHED),
            allowed_domains,
        )
        approved_count = (await self.async_session.execute(approved_stmt)).scalar() or 0

        rejected_stmt = _apply_domain_scope(
            select(func.count()).select_from(JobProfile).where(JobProfile.status == JobProfileStatus.CHANGES_REQUESTED),
            allowed_domains,
        )
        rejected_count = (await self.async_session.execute(rejected_stmt)).scalar() or 0

        return {
            "totalRoles": total_count,
            "pendingReview": pending_count,
            "approved": approved_count,
            "rejected": rejected_count
        }

    async def list_profiles(
        self,
        *,
        category: Optional[str] = None,
        allowed_domains: Optional[Sequence[str] | set[str]] = None,
        limit: Optional[int] = None,
        offset: int = 0,
        is_admin: bool = False,
        interview_mode: Optional[str] = None,
        search: Optional[str] = None,
        status: Optional[JobProfileStatus] = None,
    ) -> List[JobProfile]:
        from sqlalchemy.orm import selectinload
        query = select(JobProfile).options(selectinload(JobProfile.questions)).order_by(JobProfile.created_at.desc())
        
        if not is_admin:
            query = query.where(JobProfile.status == JobProfileStatus.PUBLISHED)
        if status is not None and not hasattr(status, "default"):
            query = query.where(JobProfile.status == status)
        query = _apply_domain_scope(query, allowed_domains)
        if category and category.strip().lower() != "all":
            query = query.where(func.lower(JobProfile.category) == category.strip().lower())
        if interview_mode:
            query = query.where(JobProfile.interview_mode == interview_mode)
        if search and not hasattr(search, "default") and search.strip():
            query = query.where(JobProfile.job_name.ilike(f"%{search.strip()}%"))
        if offset:
            query = query.offset(offset)
        if limit is not None:
            query = query.limit(limit)
        result = await self.async_session.execute(query)
        return list(result.scalars().all())

    async def count_profiles(
        self,
        *,
        category: Optional[str] = None,
        allowed_domains: Optional[Sequence[str] | set[str]] = None,
        is_admin: bool = False,
        interview_mode: Optional[str] = None,
        search: Optional[str] = None,
        status: Optional[JobProfileStatus] = None,
    ) -> int:
        query = select(func.count(JobProfile.id))
        if not is_admin:
            query = query.where(JobProfile.status == JobProfileStatus.PUBLISHED)
        if status is not None and not hasattr(status, "default"):
            query = query.where(JobProfile.status == status)
        query = _apply_domain_scope(query, allowed_domains)
        if category and category.strip().lower() != "all":
            query = query.where(func.lower(JobProfile.category) == category.strip().lower())
        if interview_mode:
            query = query.where(JobProfile.interview_mode == interview_mode)
        if search and not hasattr(search, "default") and search.strip():
            query = query.where(JobProfile.job_name.ilike(f"%{search.strip()}%"))
        return int((await self.async_session.execute(query)).scalar() or 0)

    async def status_counts(
        self,
        *,
        category: Optional[str] = None,
        allowed_domains: Optional[Sequence[str] | set[str]] = None,
        is_admin: bool = False,
        interview_mode: Optional[str] = None,
        search: Optional[str] = None,
    ) -> dict[str, int]:
        query = select(JobProfile.status, func.count(JobProfile.id)).group_by(JobProfile.status)
        if not is_admin:
            query = query.where(JobProfile.status == JobProfileStatus.PUBLISHED)
        query = _apply_domain_scope(query, allowed_domains)
        if category and category.strip().lower() != "all":
            query = query.where(func.lower(JobProfile.category) == category.strip().lower())
        if interview_mode:
            query = query.where(JobProfile.interview_mode == interview_mode)
        if search and not hasattr(search, "default") and search.strip():
            query = query.where(JobProfile.job_name.ilike(f"%{search.strip()}%"))
        rows = (await self.async_session.execute(query)).all()
        counts = {member.value: 0 for member in JobProfileStatus}
        for row_status, number in rows:
            counts[getattr(row_status, "value", str(row_status))] = int(number)
        return counts

    async def get_practice_for_update(
        self, profile_id: int, *, editable: bool = False
    ) -> Optional[JobProfile]:
        import datetime
        import fastapi

        result = await self.async_session.execute(
            select(JobProfile)
            .where(JobProfile.id == profile_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        profile = result.scalar_one_or_none()
        if profile is not None and profile.interview_mode != "practice":
            raise fastapi.HTTPException(
                409,
                "This is an assessment. Use the assessment creator; existing purpose cannot be changed here.",
            )
        if profile is not None and editable and (
            profile.status == JobProfileStatus.PUBLISHED
            or isinstance(getattr(profile, "published_at", None), datetime.datetime)
        ):
            raise fastapi.HTTPException(
                409,
                "Published content is immutable. Create a new draft copy to make changes.",
            )
        return profile

    async def clone_profile(self, profile_id: int, *, user_id: int, purpose: str):
        import copy
        import fastapi
        from sqlalchemy.orm import selectinload

        result = await self.async_session.execute(
            select(JobProfile)
            .options(selectinload(JobProfile.questions))
            .where(JobProfile.id == profile_id)
            .with_for_update()
        )
        profile = result.scalar_one_or_none()
        if profile is None:
            raise fastapi.HTTPException(404, "Template not found")
        if profile.interview_mode != purpose:
            raise fastapi.HTTPException(409, "A new version must keep its original purpose.")
        fields = (
            "job_name", "job_description", "company_name", "experience_level",
            "skills", "additional_context", "category", "employment_type",
            "interview_mode", "questions_per_interview", "authoring_mode", "course_ids",
        )
        draft = JobProfile(
            **{field: copy.deepcopy(getattr(profile, field)) for field in fields},
            parent_profile_id=profile.id,
            status=JobProfileStatus.DRAFT,
            created_by=user_id,
        )
        self.async_session.add(draft)
        await self.async_session.flush()
        qfields = (
            "question_text", "level", "difficulty", "question_type", "is_ai_generated",
            "keywords", "concepts_covered", "expected_answer", "example_output", "audio_url",
        )
        for q in profile.questions:
            self.async_session.add(
                JobProfileQuestion(
                    job_profile_id=draft.id,
                    **{field: copy.deepcopy(getattr(q, field)) for field in qfields},
                )
            )
        await self.async_session.commit()
        return await self.get_by_id(job_profile_id=draft.id)

    async def create_profile(
        self,
        job_name: str,
        job_description: Optional[str] = None,
        company_name: Optional[str] = None,
        experience_level: Optional[str] = None,
        skills: Optional[List[str]] = None,
        additional_context: Optional[str] = None,
        category: Optional[str] = None,
        employment_type: Optional[str] = None,
        interview_mode: str = "assessment",
        created_by: Optional[int] = None,
    ) -> JobProfile:
        new_profile = JobProfile(
            job_name=job_name,
            job_description=job_description or "",
            company_name=company_name,
            experience_level=experience_level,
            skills=skills,
            additional_context=additional_context,
            category=category,
            employment_type=employment_type,
            interview_mode=interview_mode,
            status=JobProfileStatus.DRAFT,
            created_by=created_by,
        )
        self.async_session.add(new_profile)
        await self.async_session.commit()
        await self.async_session.refresh(new_profile)
        return new_profile


    async def update_profile(self, profile_id: int, update_data: dict) -> Optional[JobProfile]:
        profile = await self.get_by_id(job_profile_id=profile_id)
        if not profile:
            return None
            
        for key, value in update_data.items():
            if hasattr(profile, key):
                setattr(profile, key, value)
                
        self.async_session.add(profile)
        await self.async_session.commit()
        await self.async_session.refresh(profile)
        return profile

    async def get_recent_activity(self, limit: int = 5) -> List[dict]:
        """
        Derives recent activity from JobProfile records.
        Returns the latest 'limit' profiles formatted as activity.
        """
        query = select(JobProfile).order_by(JobProfile.created_at.desc()).limit(limit)
        result = await self.async_session.execute(query)
        profiles = result.scalars().all()
        
        activities = []
        for p in profiles:
            activities.append({
                "id": p.id,
                "title": p.job_name,
                "action": "created",
                "message": f"Role '{p.job_name}' was created",
                "createdAt": p.created_at
            })
        return activities

    # --- upstream/master methods ---
    async def create(
        self,
        *,
        job_name: str,
        job_description: str,
        company_name: str | None,
        experience_level: str | None,
        skills: list[str] | None,
        additional_context: str | None,
        created_by: int | None,
    ) -> JobProfile:
        profile = JobProfile(
            job_name=job_name,
            job_description=job_description,
            company_name=company_name,
            experience_level=experience_level,
            skills=skills,
            additional_context=additional_context,
            created_by=created_by,
            status=JobProfileStatus.DRAFT,
        )
        self.async_session.add(profile)
        await self.async_session.commit()
        await self.async_session.refresh(profile)
        return profile

    async def list_all(self, *, limit: int = 1000) -> list[JobProfile]:
        from sqlalchemy.orm import selectinload
        stmt = sqlalchemy.select(JobProfile).options(selectinload(JobProfile.questions)).order_by(JobProfile.id.desc()).limit(limit)
        query = await self.async_session.execute(statement=stmt)
        return list(query.scalars().all())

    async def get_by_id(self, *, job_profile_id: int) -> JobProfile | None:
        from sqlalchemy.orm import selectinload
        stmt = sqlalchemy.select(JobProfile).options(selectinload(JobProfile.questions)).where(JobProfile.id == job_profile_id)
        query = await self.async_session.execute(statement=stmt)
        return query.scalar_one_or_none()

    async def update_review_status(self, profile_id: int, status: JobProfileStatus | None, admin_comment: str | None) -> JobProfile | None:
        from sqlalchemy.orm import selectinload
        stmt = sqlalchemy.select(JobProfile).options(selectinload(JobProfile.questions)).where(JobProfile.id == profile_id)
        query = await self.async_session.execute(statement=stmt)
        profile = query.scalar_one_or_none()
        if not profile:
            return None
            
        # Both fields are optional so this stays a true partial update: omitting one must
        # leave the stored value alone. Without the admin_comment guard, publishing a role
        # without re-sending the comment wipes the concerns an admin recorded earlier.
        # Passing an empty string is still how a caller clears it.
        if status is not None:
            profile.status = status
        if admin_comment is not None:
            profile.admin_comment = admin_comment
        await self.async_session.commit()
        await self.async_session.refresh(profile)
        return profile

    async def _delete_blocking_reasons(self, job_profile_id: int) -> list[str]:
        from src.models.db.assessment_assignment import AssessmentAssignment
        from src.models.db.learning_plan import LearningPlanStep
        from src.models.db.mock_assignment import MockAssignment

        checks = (
            (AssessmentAssignment, AssessmentAssignment.job_profile_id, "assessment assignments"),
            (MockAssignment, MockAssignment.job_profile_id, "mock assignments"),
            (LearningPlanStep, LearningPlanStep.job_profile_id, "learning plans"),
            (JobProfile, JobProfile.parent_profile_id, "newer versions of this role"),
        )
        reasons: list[str] = []
        for model, column, label in checks:
            try:
                stmt = sqlalchemy.select(model.id).where(column == job_profile_id).limit(1)
                row = (await self.async_session.execute(stmt)).first()
                if row is not None:
                    reasons.append(label)
            except Exception:
                await self.async_session.rollback()
        return reasons

    async def delete(self, *, job_profile_id: int) -> bool:
        from sqlalchemy.exc import IntegrityError

        stmt = sqlalchemy.select(JobProfile).where(JobProfile.id == job_profile_id)
        query = await self.async_session.execute(statement=stmt)
        profile = query.scalar_one_or_none()
        if profile is None:
            return False

        reasons = await self._delete_blocking_reasons(job_profile_id)
        if reasons:
            raise JobProfileInUseError(self._format_in_use_message(reasons))

        try:
            await self.async_session.delete(profile)
            await self.async_session.commit()
        except IntegrityError as exc:
            await self.async_session.rollback()
            reasons = await self._delete_blocking_reasons(job_profile_id)
            raise JobProfileInUseError(self._format_in_use_message(reasons)) from exc
        return True

    @staticmethod
    def _format_in_use_message(reasons: list[str]) -> str:
        if reasons:
            return (
                f"Cannot delete this role because it is currently used by "
                f"{', '.join(reasons)}. Remove those references first."
            )
        return "Cannot delete this role because it is still referenced by existing records."

    async def create_job_profile_questions(self, questions: list[dict]) -> list[JobProfileQuestion]:
        from src.models.db.job_profile_question import JobProfileQuestion
        db_objs = []
        for q in questions:
            obj = JobProfileQuestion(
                job_profile_id=q["job_profile_id"],
                question_text=q["question_text"],
                level=q["level"],
                difficulty=_difficulty_for_level(q["level"]),
                question_type=q.get("question_type", "theoretical"),
                is_ai_generated=q.get("is_ai_generated", True),
                keywords=q.get("keywords") or [],
                concepts_covered=q.get("concepts_covered") or [],
                expected_answer=q.get("expected_answer"),
                example_output=q.get("example_output"),
            )
            self.async_session.add(obj)
            db_objs.append(obj)
        await self.async_session.commit()
        for obj in db_objs:
            await self.async_session.refresh(obj)
        return db_objs

    async def get_job_profile_questions(self, job_profile_id: int) -> list[JobProfileQuestion]:
        from src.models.db.job_profile_question import JobProfileQuestion
        stmt = (
            sqlalchemy.select(JobProfileQuestion)
            .where(JobProfileQuestion.job_profile_id == job_profile_id)
            .order_by(JobProfileQuestion.level.asc(), JobProfileQuestion.created_at.asc())
        )
        query = await self.async_session.execute(statement=stmt)
        return list(query.scalars().all())

    async def add_job_profile_question(
        self,
        *,
        job_profile_id: int,
        question_text: str,
        level: int,
        difficulty: str | None = None,
        question_type: str = "theoretical",
        is_ai_generated: bool = False,
        keywords: list[str] | None = None,
        concepts_covered: list[str] | None = None,
        expected_answer: str | None = None,
        example_output: str | None = None
    ) -> JobProfileQuestion:
        """`difficulty` is accepted for call compatibility but always derived.

        See _difficulty_for_level: the two columns describe the same thing, and
        a caller-supplied difficulty could disagree with the level everything
        else filters on.
        """
        from src.models.db.job_profile_question import JobProfileQuestion
        obj = JobProfileQuestion(
            job_profile_id=job_profile_id,
            question_text=question_text,
            level=level,
            difficulty=_difficulty_for_level(level),
            question_type=question_type,
            is_ai_generated=is_ai_generated,
            keywords=keywords or [],
            concepts_covered=concepts_covered or [],
            expected_answer=expected_answer,
            example_output=example_output
        )
        self.async_session.add(obj)
        await self.async_session.commit()
        await self.async_session.refresh(obj)
        return obj


    async def get_question_by_id(self, question_id: int) -> Optional[JobProfileQuestion]:
        from src.models.db.job_profile_question import JobProfileQuestion
        stmt = sqlalchemy.select(JobProfileQuestion).where(JobProfileQuestion.id == question_id)
        query = await self.async_session.execute(statement=stmt)
        return query.scalar_one_or_none()

    async def update_job_profile_question(self, question: JobProfileQuestion, update_data: dict) -> JobProfileQuestion:
        for key, value in update_data.items():
            if hasattr(question, key):
                setattr(question, key, value)
        self.async_session.add(question)
        await self.async_session.commit()
        await self.async_session.refresh(question)
        return question

    async def delete_job_profile_question(self, question: JobProfileQuestion) -> None:
        await self.async_session.delete(question)
        await self.async_session.commit()

    async def delete_all_job_profile_questions(self, job_profile_id: int) -> int:
        """Delete every question for a profile. Returns the number deleted."""
        from src.models.db.job_profile_question import JobProfileQuestion as JPQ
        stmt = sqlalchemy.delete(JPQ).where(JPQ.job_profile_id == job_profile_id)
        result = await self.async_session.execute(stmt)
        await self.async_session.commit()
        return result.rowcount

    async def submit_profile(self, *, job_profile_id: int) -> Optional[JobProfile]:
        import datetime
        profile = await self.get_by_id(job_profile_id=job_profile_id)
        if not profile:
            return None
        
        profile.status = JobProfileStatus.UNDER_REVIEW
        profile.submitted_at = datetime.datetime.now(datetime.timezone.utc)
        self.async_session.add(profile)
        await self.async_session.commit()
        await self.async_session.refresh(profile)
        return profile






