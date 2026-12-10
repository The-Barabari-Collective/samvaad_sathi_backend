"""Practice template authoring and listing endpoints (ported selectively from staging)."""

import fastapi

from src.api.dependencies.admin import (
    JUNIOR_ROLES,
    LEAD_ROLES,
    get_current_creator_user,
    get_user_active_memberships,
    is_admin_user,
    normalize_role,
)
from src.api.dependencies.repository import get_repository
from src.api.routes.job_profiles_v2 import (
    add_job_profile_question_v2,
    create_job_profile,
    delete_job_profile_question_v2,
    submit_job_profile,
    update_job_profile_review,
)
from src.models.schemas.job_profile import (
    JobProfileAddQuestionRequest,
    JobProfileAddQuestionResponse,
    JobProfileAdminReviewRequest,
    JobProfileDeleteQuestionResponse,
    JobProfileListResponse,
    JobProfileResponse,
    JobProfileStatus,
    JobProfileSubmitResponse,
    PracticeTemplateCreate,
    PracticeTemplateUpdate,
)
from src.repository.crud.job_profile import JobProfileCRUDRepository

router = fastapi.APIRouter(prefix="/v2", tags=["job-profiles-v2"])


async def _resolve_effective_category(current_user, session, requested_category: str | None = None) -> str | None:
    """Scope facilitators with an assigned team domain to that domain."""
    if isinstance(current_user, dict):
        user_id = current_user.get("id")
        user_role = normalize_role(current_user.get("role", ""))
        is_admin = current_user.get("is_admin", False)
        is_lead = user_role in LEAD_ROLES
    else:
        user_id = getattr(current_user, "id", None)
        user_role = normalize_role(
            getattr(current_user, "_token_role", "") or getattr(current_user, "role", "")
        )
        is_admin = is_admin_user(current_user)
        is_lead = user_role in LEAD_ROLES
    if is_admin or is_lead:
        return requested_category
    facilitator_roles = JUNIOR_ROLES | {"sr facilitator", "senior facilitator", "facilitator"}
    user_domain = None
    is_facilitator = user_role in facilitator_roles
    if session is not None and user_id is not None:
        try:
            memberships = await get_user_active_memberships(user_id, session)
            for item in memberships:
                member = item[0] if isinstance(item, (tuple, list)) or hasattr(item, "__getitem__") else item
                m_role = normalize_role(getattr(member, "access_role", "") or getattr(member, "role", ""))
                if m_role in LEAD_ROLES:
                    return requested_category
                if m_role in facilitator_roles:
                    is_facilitator = True
                m_domain = getattr(member, "domain", None)
                if m_domain and isinstance(m_domain, str) and m_domain.strip():
                    user_domain = m_domain.strip()
        except Exception:
            pass
    if is_facilitator and user_domain:
        return user_domain
    return requested_category


async def _practice_template(repo: JobProfileCRUDRepository, profile_id: int, *, editable: bool = False):
    profile = await repo.get_practice_for_update(profile_id, editable=editable)
    if profile is None:
        raise fastapi.HTTPException(404, "Practice template not found")
    return profile


@router.post("/practice-templates", response_model=JobProfileResponse, status_code=201)
async def create_practice_template(
    payload: PracticeTemplateCreate,
    current_user=fastapi.Depends(get_current_creator_user),
    job_profile_repo: JobProfileCRUDRepository = fastapi.Depends(
        get_repository(repo_type=JobProfileCRUDRepository)
    ),
):
    return await create_job_profile(payload, current_user, job_profile_repo)


@router.put("/practice-templates/{profile_id}", response_model=JobProfileResponse)
async def update_practice_template(
    profile_id: int,
    payload: PracticeTemplateUpdate,
    current_user=fastapi.Depends(get_current_creator_user),
    job_profile_repo: JobProfileCRUDRepository = fastapi.Depends(
        get_repository(repo_type=JobProfileCRUDRepository)
    ),
):
    await _practice_template(job_profile_repo, profile_id, editable=True)
    profile = await job_profile_repo.update_profile(
        profile_id,
        payload.model_dump(exclude_unset=True),
        expected_interview_mode="practice",
    )
    return JobProfileResponse.model_validate(profile)


@router.post(
    "/practice-templates/{profile_id}/questions",
    response_model=JobProfileAddQuestionResponse,
    status_code=201,
)
async def add_practice_question(
    profile_id: int,
    payload: JobProfileAddQuestionRequest,
    current_user=fastapi.Depends(get_current_creator_user),
    job_profile_repo: JobProfileCRUDRepository = fastapi.Depends(
        get_repository(repo_type=JobProfileCRUDRepository)
    ),
):
    await _practice_template(job_profile_repo, profile_id, editable=True)
    questions = await job_profile_repo.get_job_profile_questions(
        job_profile_id=profile_id
    )
    normalized = " ".join(payload.question.split()).casefold()
    if any(
        q.level == payload.level
        and " ".join(q.question_text.split()).casefold() == normalized
        for q in questions
    ):
        raise fastapi.HTTPException(409, "This question already exists at this level.")
    return await add_job_profile_question_v2(
        profile_id, payload, current_user, job_profile_repo
    )


@router.post(
    "/practice-templates/{profile_id}/submit", response_model=JobProfileSubmitResponse
)
async def submit_practice_template(
    profile_id: int,
    current_user=fastapi.Depends(get_current_creator_user),
    job_profile_repo: JobProfileCRUDRepository = fastapi.Depends(
        get_repository(repo_type=JobProfileCRUDRepository)
    ),
):
    profile = await _practice_template(job_profile_repo, profile_id, editable=True)
    from src.services.interview_question_plan import unique_questions

    questions = await job_profile_repo.get_job_profile_questions(
        job_profile_id=profile_id
    )
    required = profile.questions_per_interview or 5
    if not any(
        len(unique_questions(q for q in questions if q.level == level)) >= required
        for level in (1, 2, 3, 4)
    ):
        raise fastapi.HTTPException(
            409, f"Add {required} unique questions at one level before review."
        )
    return await submit_job_profile(profile_id, current_user, job_profile_repo)


@router.patch(
    "/practice-templates/{profile_id}/review", response_model=JobProfileResponse
)
async def review_practice_template(
    profile_id: int,
    payload: JobProfileAdminReviewRequest,
    current_user=fastapi.Depends(get_current_creator_user),
    job_profile_repo: JobProfileCRUDRepository = fastapi.Depends(
        get_repository(repo_type=JobProfileCRUDRepository)
    ),
):
    profile = await _practice_template(job_profile_repo, profile_id)
    if profile.status != JobProfileStatus.UNDER_REVIEW:
        raise fastapi.HTTPException(
            409, "Submit this practice template for review first."
        )
    if payload.status not in (
        JobProfileStatus.PUBLISHED,
        JobProfileStatus.CHANGES_REQUESTED,
    ):
        raise fastapi.HTTPException(422, "Choose published or changes_requested.")
    if (
        payload.status == JobProfileStatus.CHANGES_REQUESTED
        and not (payload.adminComment or "").strip()
    ):
        raise fastapi.HTTPException(422, "Explain the requested changes.")
    return await update_job_profile_review(
        profile_id, payload, current_user, job_profile_repo
    )


@router.get("/practice-templates", response_model=JobProfileListResponse)
async def list_practice_templates(
    limit: int = fastapi.Query(100, ge=1, le=200),
    offset: int = fastapi.Query(0, ge=0, le=1_000_000),
    q: str | None = fastapi.Query(None, max_length=100, description="Name contains"),
    status: JobProfileStatus | None = fastapi.Query(
        None, description="Only templates in this status"
    ),
    category: str | None = fastapi.Query(
        None, max_length=50, description="Only this domain/category"
    ),
    current_user=fastapi.Depends(get_current_creator_user),
    job_profile_repo: JobProfileCRUDRepository = fastapi.Depends(
        get_repository(repo_type=JobProfileCRUDRepository)
    ),
):
    effective_category = (
        await _resolve_effective_category(
            current_user=current_user,
            session=job_profile_repo.async_session,
            requested_category=category,
        )
        if category and category != "all"
        else None
    )
    profiles = await job_profile_repo.list_profiles(
        category=effective_category,
        limit=limit,
        offset=offset,
        is_admin=True,
        interview_mode="practice",
        search=q,
        status=status,
    )
    total = await job_profile_repo.count_profiles(
        category=effective_category,
        is_admin=True,
        interview_mode="practice",
        search=q,
        status=status,
    )
    status_counts = await job_profile_repo.status_counts(
        category=effective_category, is_admin=True, interview_mode="practice", search=q
    )
    return JobProfileListResponse(
        items=profiles, total=total, status_counts=status_counts
    )


@router.delete(
    "/practice-templates/{profile_id}/questions/{question_id}",
    response_model=JobProfileDeleteQuestionResponse,
)
async def delete_practice_question(
    profile_id: int,
    question_id: int,
    current_user=fastapi.Depends(get_current_creator_user),
    job_profile_repo: JobProfileCRUDRepository = fastapi.Depends(
        get_repository(repo_type=JobProfileCRUDRepository)
    ),
):
    await _practice_template(job_profile_repo, profile_id, editable=True)
    question = await job_profile_repo.get_question_by_id(question_id=question_id)
    if question is None or question.job_profile_id != profile_id:
        raise fastapi.HTTPException(404, "Practice question not found")
    return await delete_job_profile_question_v2(
        question_id, current_user, job_profile_repo
    )


@router.get("/practice-templates/{profile_id}", response_model=JobProfileResponse)
async def get_practice_template(
    profile_id: int,
    current_user=fastapi.Depends(get_current_creator_user),
    job_profile_repo: JobProfileCRUDRepository = fastapi.Depends(
        get_repository(repo_type=JobProfileCRUDRepository)
    ),
):
    profile = await job_profile_repo.get_by_id(job_profile_id=profile_id)
    if profile is None or profile.interview_mode != "practice":
        raise fastapi.HTTPException(404, "Practice template not found")
    return JobProfileResponse.model_validate(profile)


@router.post(
    "/practice-templates/{profile_id}/clone",
    response_model=JobProfileResponse,
    status_code=201,
)
async def clone_practice_template(
    profile_id: int,
    current_user=fastapi.Depends(get_current_creator_user),
    job_profile_repo: JobProfileCRUDRepository = fastapi.Depends(
        get_repository(repo_type=JobProfileCRUDRepository)
    ),
):
    return JobProfileResponse.model_validate(
        await job_profile_repo.clone_profile(
            profile_id, user_id=current_user.id, purpose="practice"
        )
    )
