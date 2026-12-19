"""CRUD repository for English Communication units and evaluation criteria."""

from __future__ import annotations

import datetime
from typing import Sequence

import sqlalchemy as sa
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from src.models.db.communication import (
    CommunicationUnit,
    CommunicationUnitCriterion,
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
        "config_json": {"filler_terms": ["um", "uh", "like", "you know", "actually"]},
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
        seed_unit_1_defaults: bool = True,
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
