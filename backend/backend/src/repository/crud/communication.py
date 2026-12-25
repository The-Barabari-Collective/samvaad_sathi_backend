"""CRUD repository for English Communication units and evaluation criteria."""

from __future__ import annotations

import datetime
from typing import Sequence

import sqlalchemy as sa
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from src.models.db.communication import (
    CommunicationAssessmentAttempt,
    CommunicationCriterionResult,
    CommunicationUnit,
    CommunicationUnitCriterion,
    CommunicationUnitProgress,
)
from src.models.schemas.communication import (
    CommunicationUnitCreateRequest,
    CommunicationUnitUpdateRequest,
    CriterionConfigInput,
)
from src.repository.crud.base import BaseCRUDRepository

UNIT_1_DEFAULT_CRITERIA: tuple[dict, ...] = (
    {
        "criterion_key": "verbal_self_intro",
        "label": "Self-Introduction & Verbal Communication",
        "method": "llm_rubric",
        "weight": 35.0,
        "rubric_text": (
            "Evaluate whether the student clearly introduces their name, educational or "
            "personal background, and key skills/interests using understandable sentences."
        ),
        "config_json": {},
        "sort_order": 1,
    },
    {
        "criterion_key": "confidence",
        "label": "Confidence",
        "method": "llm_rubric",
        "weight": 20.0,
        "rubric_text": (
            "Evaluate communication confidence based on direct, assertive phrasing and "
            "steady speech delivery metrics (low hesitation and controlled pace)."
        ),
        "config_json": {},
        "sort_order": 2,
    },
    {
        "criterion_key": "wpm",
        "label": "Speaking Pace (WPM)",
        "method": "formula_wpm",
        "weight": 15.0,
        "rubric_text": "",
        "config_json": {"ideal_min_wpm": 110, "ideal_max_wpm": 150},
        "sort_order": 3,
    },
    {
        "criterion_key": "pause_control",
        "label": "Pause Control",
        "method": "formula_pacing",
        "weight": 15.0,
        "rubric_text": "",
        "config_json": {"max_long_pause_sec": 2.0},
        "sort_order": 4,
    },
    {
        "criterion_key": "filler_words",
        "label": "Filler Words",
        "method": "formula_filler",
        "weight": 15.0,
        "rubric_text": "",
        "config_json": {"filler_terms": ["um", "uh", "you know", "actually"]},
        "sort_order": 5,
    },
)


class CommunicationCRUDRepository(BaseCRUDRepository):
    """Database operations for English Communication authoring and publishing."""

    def __init__(self, async_session: AsyncSession):
        super().__init__(async_session)

    async def list_units(self) -> list[tuple[CommunicationUnit, list[CommunicationUnitCriterion]]]:
        stmt = sa.select(CommunicationUnit).order_by(CommunicationUnit.position.asc())
        units = list((await self.async_session.execute(stmt)).scalars().all())
        if not units:
            return []

        unit_ids = [u.id for u in units]
        crit_stmt = (
            sa.select(CommunicationUnitCriterion)
            .where(
                CommunicationUnitCriterion.unit_id.in_(unit_ids),
                CommunicationUnitCriterion.is_active.is_(True),
            )
            .order_by(CommunicationUnitCriterion.sort_order.asc(), CommunicationUnitCriterion.id.asc())
        )
        criteria = (await self.async_session.execute(crit_stmt)).scalars().all()
        by_unit: dict[int, list[CommunicationUnitCriterion]] = {uid: [] for uid in unit_ids}
        for c in criteria:
            by_unit[c.unit_id].append(c)
        return [(u, by_unit[u.id]) for u in units]

    async def get_unit_with_criteria(
        self, unit_id: int, *, for_update: bool = False
    ) -> tuple[CommunicationUnit, list[CommunicationUnitCriterion]] | None:
        stmt = sa.select(CommunicationUnit).where(CommunicationUnit.id == unit_id)
        if for_update:
            stmt = stmt.with_for_update()
        unit = (await self.async_session.execute(stmt)).scalar_one_or_none()
        if unit is None:
            return None

        crit_stmt = (
            sa.select(CommunicationUnitCriterion)
            .where(
                CommunicationUnitCriterion.unit_id == unit_id,
                CommunicationUnitCriterion.is_active.is_(True),
            )
            .order_by(CommunicationUnitCriterion.sort_order.asc(), CommunicationUnitCriterion.id.asc())
        )
        criteria = list((await self.async_session.execute(crit_stmt)).scalars().all())
        return unit, criteria

    async def find_conflict(self, *, position: int, slug: str) -> str | None:
        stmt = sa.select(CommunicationUnit).where(
            sa.or_(CommunicationUnit.position == position, CommunicationUnit.slug == slug)
        )
        existing_rows = (await self.async_session.execute(stmt)).scalars().all()
        if not existing_rows:
            return None
        for existing in existing_rows:
            if existing.position == position:
                return f"A unit already exists at position {position}."
        return f"A unit with slug '{slug}' already exists."

    async def create_unit(
        self,
        payload: CommunicationUnitCreateRequest,
        *,
        created_by: int | None,
        seed_unit_1_defaults: bool = False,
    ) -> tuple[CommunicationUnit, list[CommunicationUnitCriterion]]:
        unit = CommunicationUnit(
            position=payload.position,
            slug=payload.slug,
            title=payload.title.strip(),
            intro_content=payload.intro_content,
            tips_json=payload.tips_json,
            youtube_video_id=payload.youtube_url_or_id,
            video_required=payload.video_required,
            assessment_instructions=payload.assessment_instructions,
            min_duration_sec=payload.min_duration_sec,
            max_duration_sec=payload.max_duration_sec,
            passing_percentage=payload.passing_percentage,
            status="draft",
            created_by=created_by,
        )
        self.async_session.add(unit)
        await self.async_session.flush()

        criteria: list[CommunicationUnitCriterion] = []
        if seed_unit_1_defaults and payload.position == 1:
            for item in UNIT_1_DEFAULT_CRITERIA:
                row = CommunicationUnitCriterion(unit_id=unit.id, is_active=True, **item)
                self.async_session.add(row)
                criteria.append(row)

        try:
            await self.async_session.commit()
        except IntegrityError as exc:
            await self.async_session.rollback()
            raise ValueError(
                f"A unit at position {payload.position} or slug '{payload.slug}' already exists."
            ) from exc
        await self.async_session.refresh(unit)
        for row in criteria:
            await self.async_session.refresh(row)
        return unit, criteria

    async def update_unit(
        self,
        unit: CommunicationUnit,
        payload: CommunicationUnitUpdateRequest,
        *,
        criteria: Sequence[CommunicationUnitCriterion] = (),
    ) -> CommunicationUnit:
        data = payload.model_dump(exclude_unset=True)
        clear_video = bool(data.pop("clear_video", False))
        youtube_id = data.pop("youtube_url_or_id", None)

        for field, value in data.items():
            if value is None:
                raise ValueError(f"Field '{field}' cannot be null.")
            setattr(unit, field, value.strip() if isinstance(value, str) and field == "title" else value)

        if clear_video:
            unit.youtube_video_id = None
        elif "youtube_url_or_id" in payload.model_fields_set:
            unit.youtube_video_id = youtube_id

        if unit.max_duration_sec < unit.min_duration_sec:
            await self.async_session.rollback()
            raise ValueError("max_duration_sec must be >= min_duration_sec.")

        if unit.status == "published":
            errors = self.validate_publishable(unit, criteria)
            if errors:
                await self.async_session.rollback()
                raise ValueError("; ".join(errors))

        await self.async_session.commit()
        await self.async_session.refresh(unit)
        return unit

    async def replace_criteria(
        self,
        unit_id: int,
        criteria_inputs: Sequence[CriterionConfigInput],
    ) -> list[CommunicationUnitCriterion]:
        # Lock parent unit row to serialize concurrent criteria replacements.
        unit = (
            await self.async_session.execute(
                sa.select(CommunicationUnit)
                .where(CommunicationUnit.id == unit_id)
                .with_for_update()
            )
        ).scalar_one_or_none()
        if unit is None:
            raise LookupError("Communication unit not found.")

        # Soft-archive existing active criteria so historical attempts keep their FK references.
        await self.async_session.execute(
            sa.update(CommunicationUnitCriterion)
            .where(
                CommunicationUnitCriterion.unit_id == unit_id,
                CommunicationUnitCriterion.is_active.is_(True),
            )
            .values(is_active=False)
        )

        new_rows: list[CommunicationUnitCriterion] = []
        for idx, item in enumerate(criteria_inputs, start=1):
            row = CommunicationUnitCriterion(
                unit_id=unit_id,
                criterion_key=item.criterion_key.strip(),
                label=item.label.strip(),
                method=item.method,
                weight=item.weight,
                rubric_text=item.rubric_text,
                config_json=item.config_json,
                sort_order=item.sort_order or idx,
                is_active=True,
            )
            self.async_session.add(row)
            new_rows.append(row)

        await self.async_session.commit()
        for row in new_rows:
            await self.async_session.refresh(row)
        return new_rows

    @staticmethod
    def validate_publishable(
        unit: CommunicationUnit, criteria: Sequence[CommunicationUnitCriterion]
    ) -> list[str]:
        errors: list[str] = []
        if not (unit.intro_content or "").strip():
            errors.append("Lesson introduction content is required before publishing.")
        non_empty_tips = [t for t in (unit.tips_json or []) if isinstance(t, str) and t.strip()]
        if not non_empty_tips:
            errors.append("At least one non-empty tip or example is required before publishing.")
        if unit.video_required and not unit.youtube_video_id:
            errors.append("A valid YouTube video is required when video_required is enabled.")
        if not (unit.assessment_instructions or "").strip():
            errors.append("Assessment instructions are required before publishing.")
        if not criteria:
            errors.append("At least one active evaluation criterion is required.")
        else:
            total_weight = sum(c.weight for c in criteria)
            if abs(total_weight - 100.0) > 0.01:
                errors.append(f"Active criterion weights must total 100% (currently {total_weight:.2f}%).")
        return errors

    async def publish_unit(self, unit: CommunicationUnit) -> CommunicationUnit:
        unit.status = "published"
        if unit.published_at is None:
            unit.published_at = datetime.datetime.now(datetime.timezone.utc)
        await self.async_session.commit()
        await self.async_session.refresh(unit)
        return unit

    async def archive_unit(self, unit: CommunicationUnit) -> CommunicationUnit:
        unit.status = "archived"
        await self.async_session.commit()
        await self.async_session.refresh(unit)
        return unit

    # ── Student Runtime & Sequential Progression ────────────────────────────────

    async def list_published_units_for_student(
        self, student_id: int
    ) -> list[tuple[CommunicationUnit, CommunicationUnitProgress | None]]:
        units = list(
            (
                await self.async_session.execute(
                    sa.select(CommunicationUnit)
                    .where(CommunicationUnit.status == "published")
                    .order_by(CommunicationUnit.position.asc())
                )
            )
            .scalars()
            .all()
        )
        if not units:
            return []

        unit_ids = [u.id for u in units]
        progs = (
            await self.async_session.execute(
                sa.select(CommunicationUnitProgress).where(
                    CommunicationUnitProgress.student_id == student_id,
                    CommunicationUnitProgress.unit_id.in_(unit_ids),
                )
            )
        ).scalars().all()
        by_unit = {p.unit_id: p for p in progs}
        return [(u, by_unit.get(u.id)) for u in units]

    async def is_unit_unlocked_for_student(
        self, student_id: int, unit: CommunicationUnit
    ) -> bool:
        if unit.position == 1:
            return True
        prev_unit = (
            await self.async_session.execute(
                sa.select(CommunicationUnit)
                .where(
                    CommunicationUnit.position < unit.position,
                    CommunicationUnit.status == "published",
                )
                .order_by(CommunicationUnit.position.desc())
                .limit(1)
            )
        ).scalar_one_or_none()
        if prev_unit is None:
            return True
        prev_prog = (
            await self.async_session.execute(
                sa.select(CommunicationUnitProgress).where(
                    CommunicationUnitProgress.student_id == student_id,
                    CommunicationUnitProgress.unit_id == prev_unit.id,
                )
            )
        ).scalar_one_or_none()
        return prev_prog is not None and prev_prog.status == "completed"

    async def get_published_unit_by_slug_for_student(
        self, student_id: int, slug: str
    ) -> tuple[
        CommunicationUnit,
        list[CommunicationUnitCriterion],
        CommunicationUnitProgress | None,
        bool,
    ] | None:
        unit = (
            await self.async_session.execute(
                sa.select(CommunicationUnit).where(
                    CommunicationUnit.slug == slug,
                    CommunicationUnit.status == "published",
                )
            )
        ).scalar_one_or_none()
        if unit is None:
            return None

        unlocked = await self.is_unit_unlocked_for_student(student_id, unit)
        if not unlocked:
            return unit, [], None, False

        crit_stmt = (
            sa.select(CommunicationUnitCriterion)
            .where(
                CommunicationUnitCriterion.unit_id == unit.id,
                CommunicationUnitCriterion.is_active.is_(True),
            )
            .order_by(CommunicationUnitCriterion.sort_order.asc(), CommunicationUnitCriterion.id.asc())
        )
        criteria = list((await self.async_session.execute(crit_stmt)).scalars().all())
        prog = (
            await self.async_session.execute(
                sa.select(CommunicationUnitProgress).where(
                    CommunicationUnitProgress.student_id == student_id,
                    CommunicationUnitProgress.unit_id == unit.id,
                )
            )
        ).scalar_one_or_none()
        return unit, criteria, prog, True

    @staticmethod
    async def ensure_next_unit_unlocked(
        session: AsyncSession,
        *,
        student_id: int,
        unit_position: int,
        now: datetime.datetime,
    ) -> None:
        """Create or unlock the progress row for the next published unit after unit_position."""
        next_unit = (
            await session.execute(
                sa.select(CommunicationUnit)
                .where(
                    CommunicationUnit.position > unit_position,
                    CommunicationUnit.status == "published",
                )
                .order_by(CommunicationUnit.position.asc())
                .limit(1)
            )
        ).scalar_one_or_none()
        if next_unit is None:
            return
        next_prog = (
            await session.execute(
                sa.select(CommunicationUnitProgress).where(
                    CommunicationUnitProgress.student_id == student_id,
                    CommunicationUnitProgress.unit_id == next_unit.id,
                )
            )
        ).scalar_one_or_none()
        if next_prog is None:
            session.add(
                CommunicationUnitProgress(
                    student_id=student_id,
                    unit_id=next_unit.id,
                    status="not_started",
                    unlocked_at=now,
                )
            )
        elif next_prog.status == "locked":
            next_prog.status = "not_started"
            next_prog.unlocked_at = next_prog.unlocked_at or now

    async def _apply_lesson_completed(
        self,
        prog: CommunicationUnitProgress,
        *,
        unit_position: int,
        now: datetime.datetime,
    ) -> None:
        prog.lesson_completed = True
        if prog.status in {"locked", "not_started"}:
            prog.status = "in_progress"
            prog.unlocked_at = prog.unlocked_at or now
        if prog.assessment_passed and prog.lesson_completed:
            prog.status = "completed"
            prog.completed_at = prog.completed_at or now
            await self.ensure_next_unit_unlocked(
                self.async_session,
                student_id=prog.student_id,
                unit_position=unit_position,
                now=now,
            )

    async def mark_lesson_completed(
        self, student_id: int, unit: CommunicationUnit
    ) -> CommunicationUnitProgress:
        now = datetime.datetime.now(datetime.timezone.utc)
        stmt = (
            sa.select(CommunicationUnitProgress)
            .where(
                CommunicationUnitProgress.student_id == student_id,
                CommunicationUnitProgress.unit_id == unit.id,
            )
            .with_for_update()
        )
        prog = (await self.async_session.execute(stmt)).scalar_one_or_none()

        if prog is None:
            prog = CommunicationUnitProgress(
                student_id=student_id,
                unit_id=unit.id,
                status="in_progress",
                lesson_completed=True,
                unlocked_at=now,
            )
            self.async_session.add(prog)
        else:
            await self._apply_lesson_completed(
                prog, unit_position=unit.position, now=now
            )

        try:
            await self.async_session.commit()
        except IntegrityError:
            await self.async_session.rollback()
            prog = (await self.async_session.execute(stmt)).scalar_one()
            await self._apply_lesson_completed(
                prog, unit_position=unit.position, now=now
            )
            await self.async_session.commit()
        await self.async_session.refresh(prog)
        return prog

    async def _get_attempt_by_submission_id(
        self,
        *,
        student_id: int,
        unit_id: int,
        client_submission_id: str,
    ) -> CommunicationAssessmentAttempt | None:
        existing = (
            await self.async_session.execute(
                sa.select(CommunicationAssessmentAttempt).where(
                    CommunicationAssessmentAttempt.student_id == student_id,
                    CommunicationAssessmentAttempt.client_submission_id == client_submission_id,
                )
            )
        ).scalar_one_or_none()
        if existing is not None and existing.unit_id != unit_id:
            raise ValueError("client_submission_id has already been used for a different unit.")
        return existing

    async def create_or_get_attempt(
        self,
        *,
        student_id: int,
        unit: CommunicationUnit,
        criteria: Sequence[CommunicationUnitCriterion],
        client_submission_id: str,
        audio_object_key: str,
    ) -> CommunicationAssessmentAttempt:
        existing = await self._get_attempt_by_submission_id(
            student_id=student_id,
            unit_id=unit.id,
            client_submission_id=client_submission_id,
        )
        if existing is not None:
            return existing

        now = datetime.datetime.now(datetime.timezone.utc)
        prog = (
            await self.async_session.execute(
                sa.select(CommunicationUnitProgress).where(
                    CommunicationUnitProgress.student_id == student_id,
                    CommunicationUnitProgress.unit_id == unit.id,
                )
            )
        ).scalar_one_or_none()
        if prog is None:
            self.async_session.add(
                CommunicationUnitProgress(
                    student_id=student_id,
                    unit_id=unit.id,
                    status="in_progress",
                    lesson_completed=False,
                    unlocked_at=now,
                )
            )

        snapshot = {
            "unit_config": {
                "assessment_instructions": unit.assessment_instructions,
                "passing_percentage": unit.passing_percentage,
                "min_duration_sec": unit.min_duration_sec,
                "max_duration_sec": unit.max_duration_sec,
            },
            "criteria": [
                {
                    "id": c.id,
                    "criterion_key": c.criterion_key,
                    "label": c.label,
                    "method": c.method,
                    "weight": c.weight,
                    "rubric_text": c.rubric_text,
                    "config_json": dict(c.config_json or {}),
                }
                for c in criteria
            ],
        }

        def _build_attempt() -> CommunicationAssessmentAttempt:
            return CommunicationAssessmentAttempt(
                student_id=student_id,
                unit_id=unit.id,
                client_submission_id=client_submission_id,
                audio_object_key=audio_object_key,
                status="started",
                criteria_snapshot_json=snapshot,
            )

        attempt = _build_attempt()
        self.async_session.add(attempt)
        try:
            await self.async_session.commit()
        except IntegrityError:
            await self.async_session.rollback()
            existing = await self._get_attempt_by_submission_id(
                student_id=student_id,
                unit_id=unit.id,
                client_submission_id=client_submission_id,
            )
            if existing is not None:
                return existing

            # The conflict came from a concurrent first-time CommunicationUnitProgress
            # insert; retry inserting only the attempt row.
            attempt = _build_attempt()
            self.async_session.add(attempt)
            try:
                await self.async_session.commit()
            except IntegrityError:
                await self.async_session.rollback()
                existing = await self._get_attempt_by_submission_id(
                    student_id=student_id,
                    unit_id=unit.id,
                    client_submission_id=client_submission_id,
                )
                if existing is not None:
                    return existing
                raise
        await self.async_session.refresh(attempt)
        return attempt

    async def get_latest_attempt_for_student_unit(
        self, student_id: int, unit_id: int
    ) -> tuple[
        CommunicationAssessmentAttempt,
        list[CommunicationCriterionResult],
        bool,
    ] | None:
        attempt = (
            await self.async_session.execute(
                sa.select(CommunicationAssessmentAttempt)
                .where(
                    CommunicationAssessmentAttempt.student_id == student_id,
                    CommunicationAssessmentAttempt.unit_id == unit_id,
                    CommunicationAssessmentAttempt.status.in_(
                        ("submitted", "processing", "scored", "failed")
                    ),
                )
                .order_by(CommunicationAssessmentAttempt.id.desc())
                .limit(1)
            )
        ).scalar_one_or_none()
        if attempt is None:
            return None
        return await self.get_attempt_for_student(attempt.id, student_id)

    async def get_attempt_for_student(
        self, attempt_id: int, student_id: int
    ) -> tuple[
        CommunicationAssessmentAttempt,
        list[CommunicationCriterionResult],
        bool,
    ] | None:
        stmt = sa.select(CommunicationAssessmentAttempt).where(
            CommunicationAssessmentAttempt.id == attempt_id,
            CommunicationAssessmentAttempt.student_id == student_id,
        )
        attempt = (await self.async_session.execute(stmt)).scalar_one_or_none()
        if attempt is None:
            return None

        results = list(
            (
                await self.async_session.execute(
                    sa.select(CommunicationCriterionResult)
                    .where(CommunicationCriterionResult.attempt_id == attempt.id)
                    .order_by(CommunicationCriterionResult.id.asc())
                )
            )
            .scalars()
            .all()
        )

        next_unlocked = False
        if attempt.passed:
            unit = (
                await self.async_session.execute(
                    sa.select(CommunicationUnit).where(CommunicationUnit.id == attempt.unit_id)
                )
            ).scalar_one_or_none()
            if unit is not None:
                next_unit = (
                    await self.async_session.execute(
                        sa.select(CommunicationUnit)
                        .where(
                            CommunicationUnit.position > unit.position,
                            CommunicationUnit.status == "published",
                        )
                        .order_by(CommunicationUnit.position.asc())
                        .limit(1)
                    )
                ).scalar_one_or_none()
                if next_unit is not None:
                    next_prog = (
                        await self.async_session.execute(
                            sa.select(CommunicationUnitProgress).where(
                                CommunicationUnitProgress.student_id == student_id,
                                CommunicationUnitProgress.unit_id == next_unit.id,
                            )
                        )
                    ).scalar_one_or_none()
                    if next_prog is not None:
                        next_unlocked = next_prog.status != "locked"
                    else:
                        next_unlocked = await self.is_unit_unlocked_for_student(
                            student_id, next_unit
                        )

        return attempt, results, next_unlocked

    async def _transition_attempt_to_submitted(
        self,
        attempt: CommunicationAssessmentAttempt,
        *,
        allowed_statuses: tuple[str, ...],
        duration_seconds: float | None = None,
    ) -> tuple[CommunicationAssessmentAttempt, bool]:
        values: dict[str, object] = {"status": "submitted"}
        if duration_seconds is not None:
            values["duration_seconds"] = duration_seconds
        claimed_id = (
            await self.async_session.execute(
                sa.update(CommunicationAssessmentAttempt)
                .where(
                    CommunicationAssessmentAttempt.id == attempt.id,
                    CommunicationAssessmentAttempt.status.in_(allowed_statuses),
                )
                .values(**values)
                .returning(CommunicationAssessmentAttempt.id)
            )
        ).scalar_one_or_none()
        if claimed_id is None:
            await self.async_session.rollback()
            await self.async_session.refresh(attempt)
            return attempt, False

        await self.async_session.execute(
            sa.update(CommunicationUnitProgress)
            .where(
                CommunicationUnitProgress.student_id == attempt.student_id,
                CommunicationUnitProgress.unit_id == attempt.unit_id,
                CommunicationUnitProgress.status != "completed",
            )
            .values(status="assessment_processing")
        )
        await self.async_session.commit()
        await self.async_session.refresh(attempt)
        return attempt, True

    async def mark_attempt_submitted(
        self,
        attempt: CommunicationAssessmentAttempt,
        *,
        duration_seconds: float | None,
    ) -> tuple[CommunicationAssessmentAttempt, bool]:
        return await self._transition_attempt_to_submitted(
            attempt,
            allowed_statuses=("started", "audio_uploaded"),
            duration_seconds=duration_seconds,
        )

    async def requeue_stalled_processing_attempt(
        self, attempt: CommunicationAssessmentAttempt
    ) -> tuple[CommunicationAssessmentAttempt, bool]:
        return await self._transition_attempt_to_submitted(
            attempt,
            allowed_statuses=("processing",),
        )

    async def revert_attempt_submission(
        self,
        attempt: CommunicationAssessmentAttempt,
        *,
        previous_status: str,
        previous_duration: float | None,
    ) -> None:
        reverted_id = (
            await self.async_session.execute(
                sa.update(CommunicationAssessmentAttempt)
                .where(
                    CommunicationAssessmentAttempt.id == attempt.id,
                    CommunicationAssessmentAttempt.status == "submitted",
                )
                .values(status=previous_status, duration_seconds=previous_duration)
                .returning(CommunicationAssessmentAttempt.id)
            )
        ).scalar_one_or_none()
        if reverted_id is None:
            await self.async_session.rollback()
            await self.async_session.refresh(attempt)
            return

        if previous_status != "processing":
            await self.async_session.execute(
                sa.update(CommunicationUnitProgress)
                .where(
                    CommunicationUnitProgress.student_id == attempt.student_id,
                    CommunicationUnitProgress.unit_id == attempt.unit_id,
                    CommunicationUnitProgress.status == "assessment_processing",
                )
                .values(status="in_progress")
            )
        await self.async_session.commit()
        await self.async_session.refresh(attempt)
