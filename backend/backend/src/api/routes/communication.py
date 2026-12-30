"""Student learning, video, and audio assessment endpoints for English Communication."""

from __future__ import annotations

import fastapi

from src.api.dependencies.auth import get_current_user
from src.api.dependencies.rate_limit import student_action_limit
from src.api.dependencies.repository import get_repository
from src.models.schemas.communication import (
    AttemptCreateRequest,
    AttemptCreateResponse,
    AttemptResultResponse,
    AttemptSubmitRequest,
    CriterionResultResponse,
    StudentCriterionResponse,
    StudentProgressResponse,
    StudentProgressUpdateRequest,
    StudentUnitDetailResponse,
    StudentUnitSummaryResponse,
    resolve_evaluation_type,
    resolve_evaluator_kind,
)
from src.repository.crud.communication import CommunicationCRUDRepository
from src.services.communication_evaluator import (
    MAX_AUDIO_BYTES,
    create_presigned_audio_upload_url,
)
from src.worker.queue import clear_completed_job, enqueue_job, get_job_status

router = fastapi.APIRouter(prefix="/v2/communication", tags=["communication"])

_ALLOWED_AUDIO_TYPES = {
    "audio/webm": "webm",
    "audio/wav": "wav",
    "audio/x-wav": "wav",
    "audio/mpeg": "mp3",
    "audio/mp4": "m4a",
    "audio/ogg": "ogg",
}


def _build_attempt_response(attempt, results, next_unlocked: bool) -> AttemptResultResponse:
    raw_snap = attempt.criteria_snapshot_json
    criteria_list = (
        raw_snap.get("criteria", []) if isinstance(raw_snap, dict) else (raw_snap or [])
    )
    meta_by_id = {
        int(c["id"]): c
        for c in criteria_list
        if isinstance(c, dict) and "id" in c
    }

    criterion_results: list[CriterionResultResponse] = []
    for r in results:
        meta = meta_by_id.get(r.criterion_id)
        if isinstance(meta, dict):
            label = str(meta.get("label") or meta.get("criterion_key") or r.criterion_key)
            raw_method = meta.get("method")
            cfg = meta.get("config_json") if isinstance(meta.get("config_json"), dict) else {}
            if isinstance(raw_method, str) and raw_method:
                resolved_type = resolve_evaluation_type(raw_method, cfg)
                eval_type = None if resolved_type == "unsupported" else resolved_type
                eval_kind = resolve_evaluator_kind(raw_method, cfg)
            else:
                eval_type = None
                eval_kind = None
        else:
            label = r.criterion_key
            eval_type = None
            eval_kind = None

        criterion_results.append(
            CriterionResultResponse(
                criterion_key=r.criterion_key,
                label=label,
                evaluation_type=eval_type,
                evaluator_kind=eval_kind,
                weight_snapshot=r.weight_snapshot,
                score=r.score,
                weighted_score=r.weighted_score,
                feedback=r.feedback,
                raw_value_json=dict(r.raw_value_json or {}),
            )
        )

    return AttemptResultResponse(
        attempt_id=attempt.id,
        unit_id=attempt.unit_id,
        status=attempt.status,
        failure_code=attempt.failure_code,
        transcript=attempt.transcript,
        duration_seconds=attempt.duration_seconds,
        final_score=attempt.final_score,
        passed=attempt.passed,
        next_unit_unlocked=next_unlocked,
        criterion_results=criterion_results,
        created_at=attempt.created_at,
        completed_at=attempt.completed_at,
    )


@router.get("/units", response_model=list[StudentUnitSummaryResponse])
async def list_student_units(
    current_user=fastapi.Depends(get_current_user),
    repo: CommunicationCRUDRepository = fastapi.Depends(
        get_repository(repo_type=CommunicationCRUDRepository)
    ),
):
    rows = await repo.list_published_units_for_student(current_user.id)
    summaries: list[StudentUnitSummaryResponse] = []
    prev_completed = True  # Unit 1 has no prerequisite.

    for unit, prog in rows:
        if prog is not None:
            status = prog.status
            lesson_completed = prog.lesson_completed
            assessment_passed = prog.assessment_passed
            best_score = prog.best_score
        else:
            status = "not_started" if (unit.position == 1 or prev_completed) else "locked"
            lesson_completed = False
            assessment_passed = False
            best_score = None

        summaries.append(
            StudentUnitSummaryResponse(
                id=unit.id,
                position=unit.position,
                slug=unit.slug,
                title=unit.title,
                progress_status=status,  # type: ignore[arg-type]
                lesson_completed=lesson_completed,
                assessment_passed=assessment_passed,
                best_score=best_score,
            )
        )
        prev_completed = status == "completed"

    return summaries


@router.get("/units/{slug}", response_model=StudentUnitDetailResponse)
async def get_student_unit(
    slug: str,
    current_user=fastapi.Depends(get_current_user),
    repo: CommunicationCRUDRepository = fastapi.Depends(
        get_repository(repo_type=CommunicationCRUDRepository)
    ),
):
    found = await repo.get_published_unit_by_slug_for_student(current_user.id, slug)
    if found is None:
        raise fastapi.HTTPException(status_code=404, detail="Communication unit not found.")
    unit, criteria, prog, unlocked = found
    if not unlocked:
        raise fastapi.HTTPException(
            status_code=403,
            detail={"code": "UNIT_LOCKED", "message": "Complete the previous unit to unlock this unit."},
        )

    latest = await repo.get_latest_attempt_for_student_unit(current_user.id, unit.id)
    latest_resp = _build_attempt_response(*latest) if latest is not None else None

    return StudentUnitDetailResponse(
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
        progress_status=(prog.status if prog else "not_started"),  # type: ignore[arg-type]
        lesson_completed=prog.lesson_completed if prog else False,
        assessment_passed=prog.assessment_passed if prog else False,
        best_score=prog.best_score if prog else None,
        criteria=[
            StudentCriterionResponse(
                criterion_key=c.criterion_key,
                label=c.label,
                weight=c.weight,
            )
            for c in criteria
        ],
        latest_attempt=latest_resp,
    )


@router.post("/units/{slug}/progress", response_model=StudentProgressResponse)
async def update_student_progress(
    slug: str,
    payload: StudentProgressUpdateRequest,
    current_user=fastapi.Depends(get_current_user),
    repo: CommunicationCRUDRepository = fastapi.Depends(
        get_repository(repo_type=CommunicationCRUDRepository)
    ),
):
    found = await repo.get_published_unit_by_slug_for_student(current_user.id, slug)
    if found is None:
        raise fastapi.HTTPException(status_code=404, detail="Communication unit not found.")
    unit, _criteria, _prog, unlocked = found
    if not unlocked:
        raise fastapi.HTTPException(
            status_code=403,
            detail={"code": "UNIT_LOCKED", "message": "Complete the previous unit first."},
        )
    if not payload.lesson_completed:
        raise fastapi.HTTPException(status_code=422, detail="lesson_completed must be true.")

    prog = await repo.mark_lesson_completed(current_user.id, unit)
    return StudentProgressResponse(
        unit_id=prog.unit_id,
        status=prog.status,  # type: ignore[arg-type]
        lesson_completed=prog.lesson_completed,
        assessment_passed=prog.assessment_passed,
        best_score=prog.best_score,
    )


@router.post(
    "/units/{slug}/attempts",
    response_model=AttemptCreateResponse,
    status_code=201,
    dependencies=[fastapi.Depends(student_action_limit("communication_attempt", limit=60))],
)
async def create_assessment_attempt(
    slug: str,
    payload: AttemptCreateRequest,
    current_user=fastapi.Depends(get_current_user),
    repo: CommunicationCRUDRepository = fastapi.Depends(
        get_repository(repo_type=CommunicationCRUDRepository)
    ),
):
    ext = _ALLOWED_AUDIO_TYPES.get(payload.content_type.lower())
    if not ext:
        raise fastapi.HTTPException(status_code=422, detail="Unsupported audio content_type.")

    found = await repo.get_published_unit_by_slug_for_student(current_user.id, slug)
    if found is None:
        raise fastapi.HTTPException(status_code=404, detail="Communication unit not found.")
    unit, criteria, _prog, unlocked = found
    if not unlocked:
        raise fastapi.HTTPException(
            status_code=403,
            detail={"code": "UNIT_LOCKED", "message": "Complete the previous unit first."},
        )

    submission_id = str(payload.client_submission_id)
    object_key = f"Samvaad-Saathi/communication/{current_user.id}/unit-{unit.id}/{submission_id}.{ext}"
    try:
        attempt = await repo.create_or_get_attempt(
            student_id=current_user.id,
            unit=unit,
            criteria=criteria,
            client_submission_id=submission_id,
            audio_object_key=object_key,
        )
    except ValueError as exc:
        raise fastapi.HTTPException(status_code=409, detail=str(exc)) from exc
    if attempt.status not in {"started", "audio_uploaded"}:
        raise fastapi.HTTPException(
            status_code=409,
            detail=f"Cannot upload audio for an attempt in '{attempt.status}' status.",
        )
    presigned = create_presigned_audio_upload_url(
        attempt.audio_object_key or object_key, content_type=payload.content_type
    )
    return AttemptCreateResponse(
        attempt_id=attempt.id,
        status=attempt.status,  # type: ignore[arg-type]
        audio_object_key=attempt.audio_object_key or object_key,
        upload_url=str(presigned["url"]),
        upload_fields={
            str(k): str(v) for k, v in dict(presigned.get("fields") or {}).items()
        },
        max_audio_bytes=MAX_AUDIO_BYTES,
    )


@router.post(
    "/attempts/{attempt_id}/submit",
    response_model=AttemptResultResponse,
    dependencies=[fastapi.Depends(student_action_limit("communication_submit", limit=60))],
)
async def submit_assessment_attempt(
    attempt_id: int,
    payload: AttemptSubmitRequest,
    current_user=fastapi.Depends(get_current_user),
    repo: CommunicationCRUDRepository = fastapi.Depends(
        get_repository(repo_type=CommunicationCRUDRepository)
    ),
):
    found = await repo.get_attempt_for_student(attempt_id, current_user.id)
    if found is None:
        raise fastapi.HTTPException(status_code=404, detail="Assessment attempt not found.")
    attempt, results, next_unlocked = found

    if attempt.status == "scored":
        return _build_attempt_response(attempt, results, next_unlocked)

    if attempt.status == "failed":
        raise fastapi.HTTPException(
            status_code=409,
            detail="This attempt has failed. Please start a new recording attempt.",
        )

    job_key = f"communication-attempt-{attempt.id}"
    previous_status = attempt.status
    previous_duration = attempt.duration_seconds
    transitioned = False

    if attempt.status == "processing":
        job_info = await get_job_status(job_key)
        job_state = job_info.get("status")
        if job_state not in {"not_found", "failed", "complete"}:
            return _build_attempt_response(attempt, results, next_unlocked)
        if job_state in {"failed", "complete"}:
            await clear_completed_job(job_key)
        attempt, transitioned = await repo.requeue_stalled_processing_attempt(attempt)
    elif attempt.status in {"started", "audio_uploaded"}:
        attempt, transitioned = await repo.mark_attempt_submitted(
            attempt, duration_seconds=payload.duration_seconds
        )

    if previous_status != "submitted" and not transitioned:
        if attempt.status == "failed":
            raise fastapi.HTTPException(
                status_code=409,
                detail="This attempt has failed. Please start a new recording attempt.",
            )
        if attempt.status != "submitted":
            refreshed = await repo.get_attempt_for_student(attempt.id, current_user.id)
            if refreshed is not None:
                return _build_attempt_response(*refreshed)
            return _build_attempt_response(attempt, results, next_unlocked)

    job_id = await enqueue_job(
        "evaluate_communication_attempt_task",
        attempt_id=attempt.id,
        _job_id=job_key,
    )
    if job_id is None:
        job_info = await get_job_status(job_key)
        job_state = job_info.get("status")
        if job_state in {"queued", "in_progress", "deferred"}:
            job_id = job_key
        elif job_state in {"failed", "complete"}:
            await clear_completed_job(job_key)
            job_id = await enqueue_job(
                "evaluate_communication_attempt_task",
                attempt_id=attempt.id,
                _job_id=job_key,
            )
    if job_id is None:
        if transitioned:
            await repo.revert_attempt_submission(
                attempt,
                previous_status=previous_status,
                previous_duration=previous_duration,
            )
        raise fastapi.HTTPException(
            status_code=503,
            detail="Evaluation queue is temporarily unavailable. Please retry submitting.",
        )
    return _build_attempt_response(
        attempt,
        [] if transitioned else results,
        False if transitioned else next_unlocked,
    )


@router.get("/attempts/{attempt_id}", response_model=AttemptResultResponse)
async def get_assessment_attempt(
    attempt_id: int,
    current_user=fastapi.Depends(get_current_user),
    repo: CommunicationCRUDRepository = fastapi.Depends(
        get_repository(repo_type=CommunicationCRUDRepository)
    ),
):
    found = await repo.get_attempt_for_student(attempt_id, current_user.id)
    if found is None:
        raise fastapi.HTTPException(status_code=404, detail="Assessment attempt not found.")
    return _build_attempt_response(*found)
