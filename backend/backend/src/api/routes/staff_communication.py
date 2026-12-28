"""Staff/facilitator authoring and publishing endpoints for English Communication."""

from __future__ import annotations

import fastapi
import pydantic

from src.api.dependencies.admin import get_current_creator_user
from src.api.dependencies.rate_limit import rate_limiter
from src.api.dependencies.repository import get_repository
from src.models.db.communication import CommunicationUnit, CommunicationUnitCriterion
from src.models.schemas.communication import (
    CommunicationUnitCreateRequest,
    CommunicationUnitStaffResponse,
    CommunicationUnitUpdateRequest,
    CriterionResponse,
    RubricRephraseRequest,
    RubricRephraseResponse,
    UnitCriteriaUpdateRequest,
)
from src.repository.crud.communication import CommunicationCRUDRepository
from src.services.llm import structured_output

router = fastapi.APIRouter(
    prefix="/v2/staff/communication",
    tags=["staff-communication"],
)


def _to_staff_response(
    unit: CommunicationUnit, criteria: list[CommunicationUnitCriterion]
) -> CommunicationUnitStaffResponse:
    return CommunicationUnitStaffResponse(
        id=unit.id,
        position=unit.position,
        slug=unit.slug,
        title=unit.title,
        intro_content=unit.intro_content,
        tips_json=list(unit.tips_json or []),
        youtube_video_id=unit.youtube_video_id,
        video_required=unit.video_required,
        assessment_instructions=unit.assessment_instructions,
        min_duration_sec=unit.min_duration_sec,
        max_duration_sec=unit.max_duration_sec,
        passing_percentage=unit.passing_percentage,
        status=unit.status,  # type: ignore[arg-type]
        criteria=[
            CriterionResponse(
                id=c.id,
                criterion_key=c.criterion_key,
                label=c.label,
                method=c.method,  # type: ignore[arg-type]
                weight=c.weight,
                rubric_text=c.rubric_text,
                config_json=dict(c.config_json or {}),
                sort_order=c.sort_order,
                is_active=c.is_active,
            )
            for c in criteria
        ],
        created_at=unit.created_at,
        updated_at=unit.updated_at,
        published_at=unit.published_at,
    )


@router.get("/units", response_model=list[CommunicationUnitStaffResponse])
async def list_communication_units(
    current_user=fastapi.Depends(get_current_creator_user),
    repo: CommunicationCRUDRepository = fastapi.Depends(
        get_repository(repo_type=CommunicationCRUDRepository)
    ),
):
    del current_user
    rows = await repo.list_units()
    return [_to_staff_response(unit, criteria) for unit, criteria in rows]


@router.post("/units", response_model=CommunicationUnitStaffResponse, status_code=201)
async def create_communication_unit(
    payload: CommunicationUnitCreateRequest,
    current_user=fastapi.Depends(get_current_creator_user),
    repo: CommunicationCRUDRepository = fastapi.Depends(
        get_repository(repo_type=CommunicationCRUDRepository)
    ),
):
    conflict = await repo.find_conflict(position=payload.position, slug=payload.slug)
    if conflict:
        raise fastapi.HTTPException(status_code=409, detail=conflict)

    try:
        unit, criteria = await repo.create_unit(
            payload, created_by=getattr(current_user, "id", None)
        )
    except ValueError as exc:
        raise fastapi.HTTPException(status_code=409, detail=str(exc)) from exc
    return _to_staff_response(unit, criteria)


@router.get("/units/{unit_id}", response_model=CommunicationUnitStaffResponse)
async def get_communication_unit(
    unit_id: int,
    current_user=fastapi.Depends(get_current_creator_user),
    repo: CommunicationCRUDRepository = fastapi.Depends(
        get_repository(repo_type=CommunicationCRUDRepository)
    ),
):
    del current_user
    row = await repo.get_unit_with_criteria(unit_id)
    if row is None:
        raise fastapi.HTTPException(status_code=404, detail="Communication unit not found.")
    return _to_staff_response(*row)


@router.put("/units/{unit_id}", response_model=CommunicationUnitStaffResponse)
async def update_communication_unit(
    unit_id: int,
    payload: CommunicationUnitUpdateRequest,
    current_user=fastapi.Depends(get_current_creator_user),
    repo: CommunicationCRUDRepository = fastapi.Depends(
        get_repository(repo_type=CommunicationCRUDRepository)
    ),
):
    del current_user
    row = await repo.get_unit_with_criteria(unit_id, for_update=True)
    if row is None:
        raise fastapi.HTTPException(status_code=404, detail="Communication unit not found.")
    unit, criteria = row
    try:
        updated = await repo.update_unit(unit, payload, criteria=criteria)
    except ValueError as exc:
        raise fastapi.HTTPException(status_code=422, detail=str(exc)) from exc
    return _to_staff_response(updated, criteria)


@router.put("/units/{unit_id}/criteria", response_model=list[CriterionResponse])
async def update_unit_criteria(
    unit_id: int,
    payload: UnitCriteriaUpdateRequest,
    current_user=fastapi.Depends(get_current_creator_user),
    repo: CommunicationCRUDRepository = fastapi.Depends(
        get_repository(repo_type=CommunicationCRUDRepository)
    ),
):
    del current_user
    row = await repo.get_unit_with_criteria(unit_id)
    if row is None:
        raise fastapi.HTTPException(status_code=404, detail="Communication unit not found.")
    saved = await repo.replace_criteria(unit_id, payload.criteria)
    return [
        CriterionResponse(
            id=c.id,
            criterion_key=c.criterion_key,
            label=c.label,
            method=c.method,  # type: ignore[arg-type]
            weight=c.weight,
            rubric_text=c.rubric_text,
            config_json=dict(c.config_json or {}),
            sort_order=c.sort_order,
            is_active=c.is_active,
        )
        for c in saved
    ]


@router.post("/units/{unit_id}/publish", response_model=CommunicationUnitStaffResponse)
async def publish_communication_unit(
    unit_id: int,
    current_user=fastapi.Depends(get_current_creator_user),
    repo: CommunicationCRUDRepository = fastapi.Depends(
        get_repository(repo_type=CommunicationCRUDRepository)
    ),
):
    del current_user
    row = await repo.get_unit_with_criteria(unit_id, for_update=True)
    if row is None:
        raise fastapi.HTTPException(status_code=404, detail="Communication unit not found.")
    unit, criteria = row
    errors = repo.validate_publishable(unit, criteria)
    if errors:
        raise fastapi.HTTPException(status_code=422, detail=errors)
    published = await repo.publish_unit(unit)
    return _to_staff_response(published, criteria)


@router.post("/units/{unit_id}/archive", response_model=CommunicationUnitStaffResponse)
async def archive_communication_unit(
    unit_id: int,
    current_user=fastapi.Depends(get_current_creator_user),
    repo: CommunicationCRUDRepository = fastapi.Depends(
        get_repository(repo_type=CommunicationCRUDRepository)
    ),
):
    del current_user
    row = await repo.get_unit_with_criteria(unit_id)
    if row is None:
        raise fastapi.HTTPException(status_code=404, detail="Communication unit not found.")
    unit, criteria = row
    archived = await repo.archive_unit(unit)
    return _to_staff_response(archived, criteria)


class _RephrasedRubricOutput(pydantic.BaseModel):
    rephrased_rubric: str = pydantic.Field(
        validation_alias=pydantic.AliasChoices(
            "rephrased_rubric", "scoring_instructions", "rubric", "text"
        )
    )


@router.post(
    "/rubric/rephrase",
    response_model=RubricRephraseResponse,
    dependencies=[
        fastapi.Depends(
            rate_limiter(
                key_prefix="staff:communication_rubric_rephrase",
                limit=60,
                window_seconds=3600,
            )
        )
    ],
)
async def rephrase_rubric_with_ai(
    payload: RubricRephraseRequest,
    current_user=fastapi.Depends(get_current_creator_user),
):
    del current_user

    system_prompt = (
        "You are an expert English communication curriculum designer. "
        "Rewrite the facilitator's rough rubric notes into clear, concise, objective scoring "
        "instructions for an AI evaluator that scores a student's spoken transcript (0-100). "
        "Keep it to 2-4 crisp sentences covering what earns a high score (80-100), "
        "a passing score (60-79), and what loses points. "
        'Return ONLY a valid JSON object with a single key "rephrased_rubric" (string).'
    )
    user_content = {
        "criterion_label": payload.criterion_label,
        "unit_title": payload.unit_title,
        "assessment_instructions": payload.assessment_instructions,
        "facilitator_draft_rubric": payload.rubric_text,
    }
    try:
        result, _err, _tokens, _model = await structured_output(
            _RephrasedRubricOutput,
            system_prompt=system_prompt,
            user_content=user_content,
            temperature=0.2,
            max_tokens=450,
            timeout=30.0,
            max_retries=1,
        )
    except Exception as exc:
        raise fastapi.HTTPException(
            status_code=503,
            detail="AI rubric rephrasing is temporarily unavailable.",
        ) from exc

    rephrased = result.rephrased_rubric.strip() if result else ""
    if not rephrased:
        raise fastapi.HTTPException(
            status_code=503,
            detail="AI rubric rephrasing did not return usable text. Please try again.",
        )
    return RubricRephraseResponse(rephrased_rubric=rephrased)
