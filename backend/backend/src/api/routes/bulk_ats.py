from __future__ import annotations

"""Bulk ATS: screen many resumes against one role profile at once.

Backend-level RBAC (see get_current_bulk_ats_user) keeps this unavailable to
students regardless of UI - every route here depends on it, not on
get_current_user alone. This is screening *assistance*: nothing here
rejects or auto-advances a candidate: it only scores and flags for a human
reviewer (needs_review).
"""

import hashlib
import logging
import datetime
import re
import secrets
from typing import Literal, Optional
from urllib.parse import quote, urlparse

import fastapi
import pydantic
import sqlalchemy as sa
from fastapi import UploadFile, File, Form, Depends, HTTPException
from sqlalchemy.ext.asyncio import AsyncSession as SQLAlchemyAsyncSession

from src.api.dependencies.admin import (
    get_current_admin_user,
    get_current_bulk_ats_user,
    is_admin_user,
    is_super_admin_user,
    is_bulk_ats_user,
    get_user_active_memberships,
    calculate_user_permissions,
    normalize_role,
)
from src.api.dependencies.rate_limit import hybrid_rate_limiter
from src.api.dependencies.session import get_async_session
from src.config.manager import settings
from src.models.db.bulk_ats import (
    BulkATSBatch,
    BulkATSCandidate,
    BulkATSCourseDefaultJD,
    BulkATSCourseJDChangeRequest,
    BulkATSHandoffStatus,
)
from src.models.db.notification import Notification
from src.models.db.user import User
from src.repository.crud.bulk_ats import (
    BulkATSCRUDRepository,
    _feedback_request_is_active,
)
from src.repository.crud.user import UserCRUDRepository
from src.services.ai_resume.parser_service import inspect_resume_upload
from src.services.ai_resume.bulk.jd_quality import analyze_job_description
from src.services.ai_resume.bulk.malware_scan import scan_document
from src.services.ai_resume.bulk.google_drive_oauth import (
    build_authorization_request,
    configuration_errors as drive_oauth_configuration_errors,
    decode_state,
    encrypt_refresh_token,
    exchange_authorization_code,
    is_configured as drive_oauth_is_configured,
    revoke_refresh_token,
)
from src.services.s3_service import (
    upload_bulk_ats_resume_to_s3,
    delete_bulk_ats_resumes_from_s3,
    generate_bulk_ats_resume_presigned_url,
)
from src.services.email.bulk_ats_emails import build_student_feedback_email
from src.services.email.sender import send_email
from src.worker.queue import enqueue_job
from src.utilities.exceptions.database import EntityDoesNotExist

logger = logging.getLogger(__name__)

router = fastapi.APIRouter(prefix="/bulk-ats", tags=["bulk-ats"])

_ALLOWED_EXCEL_CONTENT_TYPES = {
    "text/csv",
    "application/vnd.ms-excel",
    "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
}

FeedbackAudience = Literal["student", "team"]


class GenerateFeedbackBody(pydantic.BaseModel):
    audience: FeedbackAudience
    regenerate: bool = False


class GenerateBatchFeedbackBody(GenerateFeedbackBody):
    candidate_ids: list[int] | None = pydantic.Field(default=None, max_length=100)


class MergeCandidateBody(pydantic.BaseModel):
    canonical_candidate_id: int


class UpdateRubricBody(pydantic.BaseModel):
    role_description: str = pydantic.Field(default="", max_length=12000)
    evaluation_intent: str = pydantic.Field(default="", max_length=2000)
    required_skills: list[str] = pydantic.Field(default_factory=list, max_length=100)
    preferred_skills: list[str] = pydantic.Field(default_factory=list, max_length=100)
    experience_mode: Literal["fresher", "experienced"] = "experienced"


class SendStudentFeedbackEmailBody(pydantic.BaseModel):
    candidate_ids: list[int] | None = pydantic.Field(default=None, max_length=100)
    custom_notes: str | None = pydantic.Field(default=None, max_length=2000)


def _drive_oauth_redirect(*, status: str, detail: str | None = None):
    base = settings.GOOGLE_DRIVE_OAUTH_FRONTEND_RETURN_URL or "/bulk-ats"
    separator = "&" if "?" in base else "?"
    target = f"{base}{separator}drive={quote(status)}"
    if detail:
        target += f"&reason={quote(detail[:240])}"
    response = fastapi.responses.RedirectResponse(target, status_code=303)
    response.delete_cookie(
        "bulk_ats_drive_oauth_state",
        path=f"{settings.API_PREFIX}/bulk-ats/google-drive",
    )
    return response


def _cell_text(value: object) -> str:
    """Normalize CSV/XLSX cells before validation.

    openpyxl returns numeric candidate IDs as ints/floats; calling ``strip``
    directly on those values used to abort the whole import.
    """
    if value is None:
        return ""
    if isinstance(value, float) and value.is_integer():
        return str(int(value))
    return str(value).strip()


def _parse_skills(value: str) -> list[str]:
    """Parse a recruiter-entered comma/newline list without duplicate noise."""
    skills: list[str] = []
    seen: set[str] = set()
    for raw_skill in value.replace("\n", ",").split(","):
        skill = raw_skill.strip()
        key = skill.casefold()
        if not skill or key in seen:
            continue
        if len(skill) > 100:
            raise HTTPException(
                status_code=400, detail="Each skill must be at most 100 characters"
            )
        seen.add(key)
        skills.append(skill)
    if len(skills) > 100:
        raise HTTPException(
            status_code=400, detail="At most 100 skills may be supplied"
        )
    return skills


def _parse_resume_urls(value: str) -> list[dict]:
    """Convert a newline-separated paste into the existing import row shape."""
    rows: list[dict] = []
    for line in value.splitlines():
        resume_url = line.strip()
        if resume_url:
            rows.append({"resume_url": resume_url, "source": "pasted_link"})
    return rows


def _require_role_rubric(
    *,
    job_profile_id: int | None,
    role_description: str,
    required_skills: list[str],
) -> None:
    """Reject batches that cannot produce an evidence-based role-fit score."""
    if job_profile_id is None and len(role_description) < 50 and not required_skills:
        raise HTTPException(
            status_code=400,
            detail=(
                "Add a job description of at least 50 characters or at least "
                "one required skill so candidates can be evaluated against a "
                "real role rubric"
            ),
        )


async def _mark_queue_failure(
    repo: BulkATSCRUDRepository,
    *,
    candidate_id: int,
    batch_id: int,
) -> None:
    await repo.update_candidate_status(
        candidate_id,
        "failed",
        error_message="Background processing is unavailable. Rerun this candidate after the worker recovers.",
    )
    await repo.refresh_batch_status(batch_id)


def _feedback_states(report: dict | None) -> dict:
    shareable = (report or {}).get("shareableFeedback") or {}
    if not isinstance(shareable, dict):
        shareable = {}
    states: dict[str, str | None] = {}
    for audience in ("student", "team"):
        state = shareable.get(audience)
        if not isinstance(state, dict):
            states[audience] = None
            continue
        status = state.get("status")
        if status in {"queued", "generating"} and not _feedback_request_is_active(
            state
        ):
            # Do not make clients poll forever when a worker stopped without
            # writing a terminal state. A new request can safely reserve this
            # stale artifact because begin_feedback_request uses the same rule.
            states[audience] = "failed"
        else:
            states[audience] = status
    return states


def _format_feedback_copy(
    *,
    candidate: BulkATSCandidate,
    audience: FeedbackAudience,
    role_name: str,
    content: dict,
) -> str:
    """Create a paste-ready artifact without asking the model for PII."""

    name = candidate.candidate_name or "Candidate"
    lines = [name, f"Resume feedback for: {role_name}"]
    if audience == "team" and candidate.final_score is not None:
        lines.append(f"ATS score: {candidate.final_score:.2f}/100")
    lines.extend(["", str(content.get("summary") or "").strip()])
    sections = (
        ("Strengths", content.get("strengths") or []),
        (
            "Improvements" if audience == "student" else "Gaps to validate",
            content.get("improvements") or [],
        ),
        ("Next steps", content.get("nextSteps") or []),
        ("Interview focus", content.get("interviewFocus") or []),
    )
    for heading, items in sections:
        if not isinstance(items, list):
            continue
        clean_items = [str(item).strip() for item in items if str(item).strip()]
        if not clean_items:
            continue
        lines.extend(["", f"{heading}:"])
        lines.extend(f"- {item}" for item in clean_items)
    return "\n".join(line for line in lines if line is not None).strip()


def _candidate_summary(c: BulkATSCandidate) -> dict:
    """Compact row for the bulk table - no long-form feedback, per spec."""
    return {
        "id": c.id,
        "candidateName": c.candidate_name,
        "emailOrCandidateId": c.email_or_candidate_id,
        "finalScore": c.final_score,
        "scoreBand": c.score_band,
        "status": c.status,
        "needsReview": c.needs_review,
        "warnings": c.warnings or [],
        "confidenceScore": c.confidence_score,
        "scoreLowerBound": c.score_lower_bound,
        "scoreUpperBound": c.score_upper_bound,
        "reviewerDecision": c.reviewer_decision,
        "interviewOutcome": c.interview_outcome,
        "reviewerNotesPreview": (c.reviewer_notes or "").strip()[:240],
        "hasReviewerNotes": bool((c.reviewer_notes or "").strip()),
        "assignedReviewerId": c.assigned_reviewer_id,
        "feedbackStatus": _feedback_states(c.deterministic_report),
        "handoffStatus": getattr(c, "handoff_status", "screened") or "screened",
        "programReadinessScore": getattr(c, "program_readiness_score", None),
        "programFeedbackNotes": getattr(c, "program_feedback_notes", None),
        "programReviewedBy": getattr(c, "program_reviewed_by", None),
        "programReviewedAt": (
            c.program_reviewed_at.isoformat()
            if getattr(c, "program_reviewed_at", None)
            else None
        ),
        "placementNotes": getattr(c, "placement_notes", None),
        "placementAssignedCompanies": getattr(c, "placement_assigned_companies", None) or [],
        "hasResumeFile": bool(getattr(c, "s3_key", None)),
    }


def _candidate_detail(c: BulkATSCandidate) -> dict:
    parsed_resume = c.parsed_resume_json or {}
    raw_skills = (
        parsed_resume.get("skills", []) if isinstance(parsed_resume, dict) else []
    )
    extracted_skills = [
        skill.strip()
        for skill in raw_skills
        if isinstance(skill, str) and skill.strip()
    ]
    # Keep the scored project report immutable. The résumé text below lets the
    # client show the actual project claims beside the saved scoring factors,
    # including for candidates screened before this response field existed.
    parsed_projects = []
    parsed_education = []
    if isinstance(parsed_resume, dict):
        raw_projects = parsed_resume.get("projects")
        for project in (raw_projects if isinstance(raw_projects, list) else [])[:20]:
            if not isinstance(project, dict):
                continue
            raw_highlights = project.get("highlights") or []
            parsed_projects.append(
                {
                    "title": str(project.get("title") or project.get("projectName") or "")[:200],
                    "description": str(project.get("description") or "")[:1500],
                    "highlights": [str(item)[:500] for item in raw_highlights[:5]]
                    if isinstance(raw_highlights, list)
                    else [],
                }
            )
        raw_education = parsed_resume.get("education")
        for edu in (raw_education if isinstance(raw_education, list) else [])[:20]:
            if not isinstance(edu, dict):
                continue
            grade_val = (
                edu.get("grade")
                or edu.get("cgpa")
                or edu.get("gpa")
                or edu.get("cpi")
                or edu.get("percentage")
                or edu.get("marks")
            )
            parsed_education.append(
                {
                    "institution": str(edu.get("institution") or "")[:200],
                    "degree": str(edu.get("degree") or "")[:200],
                    "field": str(edu.get("field") or "")[:150],
                    "duration": str(edu.get("duration") or "")[:100],
                    "grade": str(grade_val or "")[:50],
                }
            )
    return {
        **_candidate_summary(c),
        "originalFilename": c.original_filename,
        "resumeUrl": c.resume_url,
        "roleName": c.batch.role_name if c.batch is not None else None,
        "errorMessage": c.error_message,
        "extractedSkills": extracted_skills,
        "parsedProjects": parsed_projects,
        "parsedEducation": parsed_education,
        "deterministicReport": c.deterministic_report,
        "jevReport": c.jev_report,
        "linkReport": c.link_report,
        "reviewerNotes": c.reviewer_notes,
        "decisionReason": c.decision_reason,
        "outcomeRecordedAt": c.outcome_recorded_at,
        "assignedReviewerId": c.assigned_reviewer_id,
        "createdAt": c.created_at,
        "updatedAt": c.updated_at,
    }


def _normalize_course_id(value: object) -> str | None:
    if value is None:
        return None
    text = str(value).strip()
    return text or None


def _normalize_course_ids(values: object) -> list[str]:
    if not isinstance(values, (list, tuple, set)):
        return []
    result: list[str] = []
    seen: set[str] = set()
    for item in values:
        text = _normalize_course_id(item)
        if text and text not in seen:
            seen.add(text)
            result.append(text)
    return result


def _normalize_cohort_ids(values: object) -> list[int]:
    if not isinstance(values, (list, tuple, set)):
        return []
    result: list[int] = []
    seen: set[int] = set()
    for item in values:
        if isinstance(item, bool):
            continue
        try:
            num = int(item)
        except (TypeError, ValueError):
            continue
        if num not in seen:
            seen.add(num)
            result.append(num)
    return result


def _user_bulk_ats_scope(user: User) -> tuple[list[str], list[int]]:
    if is_admin_user(user):
        return [], []
    course_ids = _normalize_course_ids(getattr(user, "bulk_ats_course_ids", None))
    cohort_ids = _normalize_cohort_ids(getattr(user, "bulk_ats_cohort_ids", None))
    return course_ids, cohort_ids


def _is_restricted_bulk_ats_staff(user: User) -> bool:
    course_ids, cohort_ids = _user_bulk_ats_scope(user)
    return bool(course_ids or cohort_ids)


def _courses_with_all_batches(
    allowed_course_ids: list[str],
    allowed_cohort_ids: list[int],
    cohort_course_map: dict[int, str] | None = None,
) -> list[str]:
    """Courses in allowed_course_ids that have no specific batch selected."""
    if not allowed_course_ids:
        return []
    if not allowed_cohort_ids:
        return list(allowed_course_ids)
    # Fail closed if any chosen batch cannot be matched to a course; otherwise an
    # unmatched batch would make its course appear to have no batch limit and open
    # the entire course.
    if not cohort_course_map or any(
        cid not in cohort_course_map for cid in allowed_cohort_ids
    ):
        return []
    courses_with_specific = {
        str(cohort_course_map[cid]) for cid in allowed_cohort_ids
    }
    return [c for c in allowed_course_ids if c not in courses_with_specific]


async def _resolve_cohort_course_map(
    session: SQLAlchemyAsyncSession | None,
    cohort_ids: list[int],
) -> dict[int, str]:
    if not cohort_ids or session is None or not hasattr(session, "execute"):
        return {}
    mapping: dict[int, str] = {}
    try:
        from src.models.db.cohort import Cohort

        rows = (
            await session.execute(
                sa.select(Cohort.id, Cohort.course_id).where(Cohort.id.in_(cohort_ids))
            )
        ).all()
        for cid, course_id in rows:
            norm = _normalize_course_id(course_id)
            if cid is not None and norm:
                mapping[int(cid)] = norm
    except Exception:
        pass

    missing = [cid for cid in cohort_ids if cid not in mapping]
    if missing:
        try:
            batch_rows = (
                await session.execute(
                    sa.select(BulkATSBatch.cohort_id, BulkATSBatch.course_id).where(
                        BulkATSBatch.cohort_id.in_(missing),
                        BulkATSBatch.course_id.is_not(None),
                    )
                )
            ).all()
            for cid, course_id in batch_rows:
                norm = _normalize_course_id(course_id)
                if cid is not None and norm and int(cid) not in mapping:
                    mapping[int(cid)] = norm
        except Exception:
            pass

    missing = [cid for cid in cohort_ids if cid not in mapping]
    if missing:
        try:
            from src.services.barabari_integration import batches_connection
            from src.services.student_placement import open_batches

            base, key = batches_connection()
            if base and key:
                open_items, _ = await open_batches()
                missing_set = set(missing)
                for item in open_items:
                    try:
                        bid = int(item.batchId)
                    except (TypeError, ValueError):
                        continue
                    norm = _normalize_course_id(getattr(item, "course", None))
                    if bid in missing_set and norm and bid not in mapping:
                        mapping[bid] = norm
        except Exception:
            pass
    return mapping


async def _resolve_user_bulk_ats_scope(
    user: User,
    session: SQLAlchemyAsyncSession | None,
) -> tuple[list[str], list[int], list[str]]:
    """Returns (allowed_course_ids, allowed_cohort_ids, all_batches_course_ids).

    Falls back to People & Access course grants when Bulk ATS scope is empty.
    """
    if is_admin_user(user):
        return [], [], []
    course_ids, cohort_ids = _user_bulk_ats_scope(user)
    if not course_ids and not cohort_ids and session is not None and hasattr(session, "execute"):
        try:
            from src.services.course_access import grants_for

            grants = await grants_for(user, session)
            course_ids = sorted(
                {
                    norm
                    for g in grants
                    for c in g.course_ids
                    if (norm := _normalize_course_id(c)) is not None
                }
            )
        except Exception:
            pass
    cohort_course_map = (
        await _resolve_cohort_course_map(session, cohort_ids)
        if (course_ids and cohort_ids)
        else {}
    )
    all_batches_courses = _courses_with_all_batches(
        course_ids, cohort_ids, cohort_course_map
    )
    return course_ids, cohort_ids, all_batches_courses


def _batch_matches_scope(
    batch: BulkATSBatch,
    allowed_course_ids: list[str],
    allowed_cohort_ids: list[int],
    all_batches_course_ids: list[str] | None = None,
) -> bool:
    batch_cohort_id = getattr(batch, "cohort_id", None)
    batch_course_id = _normalize_course_id(getattr(batch, "course_id", None))
    if allowed_cohort_ids:
        if batch_cohort_id in allowed_cohort_ids:
            return True
        if all_batches_course_ids and batch_course_id in all_batches_course_ids:
            return True
        if batch_cohort_id is None:
            return bool(allowed_course_ids and batch_course_id in allowed_course_ids)
        return False
    if allowed_course_ids:
        return batch_course_id in allowed_course_ids
    return True


async def _resolve_course_cohort_names_bulk(
    session: SQLAlchemyAsyncSession | None,
    pairs: list[tuple[str | None, int | None, str | None, str | None]],
) -> list[tuple[str | None, str | None]]:
    """Resolve missing course/cohort display names in a single batch without N+1 calls."""
    results: list[tuple[str | None, str | None]] = [
        ((c_name or "").strip() or None, (ch_name or "").strip() or None)
        for _cid, _chid, c_name, ch_name in pairs
    ]
    needs_lookup = [
        idx
        for idx, (cid, chid, _cn, _chn) in enumerate(pairs)
        if (cid is not None or chid is not None) and (not results[idx][0] or not results[idx][1])
    ]
    if not needs_lookup:
        return results

    open_items = []
    try:
        from src.services.barabari_integration import batches_connection
        from src.services.student_placement import open_batches

        base, key = batches_connection()
        if base and key:
            open_items, _ = await open_batches()
    except Exception:
        open_items = []

    by_batch_id = {str(item.batchId): item for item in open_items}
    by_course_id = {item.course: item for item in open_items if item.courseName}

    missing_local_cohort_ids: set[int] = set()
    for idx in needs_lookup:
        cid, chid, _cn, _chn = pairs[idx]
        c_name, ch_name = results[idx]
        if chid is not None and str(chid) in by_batch_id:
            item = by_batch_id[str(chid)]
            if not ch_name:
                ch_name = item.batchName
            if not c_name and (cid is None or item.course == cid):
                c_name = item.courseName
        elif cid is not None and cid in by_course_id and not c_name:
            c_name = by_course_id[cid].courseName
        results[idx] = (c_name, ch_name)
        if chid is not None and not ch_name:
            missing_local_cohort_ids.add(chid)

    if missing_local_cohort_ids and session is not None:
        try:
            from src.models.db.cohort import Cohort

            rows = (
                await session.execute(
                    sa.select(Cohort.id, Cohort.name).where(
                        Cohort.id.in_(sorted(missing_local_cohort_ids))
                    )
                )
            ).all()
            local_names = {row.id: row.name for row in rows if row.name}
            for idx in needs_lookup:
                _cid, chid, _cn, _chn = pairs[idx]
                c_name, ch_name = results[idx]
                if chid is not None and not ch_name and chid in local_names:
                    results[idx] = (c_name, local_names[chid])
        except Exception:
            pass

    return results


async def _resolve_course_cohort_names(
    session: SQLAlchemyAsyncSession | None,
    *,
    course_id: str | None,
    cohort_id: int | None,
    course_name: str | None = None,
    cohort_name: str | None = None,
) -> tuple[str | None, str | None]:
    resolved = await _resolve_course_cohort_names_bulk(
        session, [(course_id, cohort_id, course_name, cohort_name)]
    )
    return resolved[0]


_CROSS_BATCH_VIEW_ROLES = {
    "placement staff",
    "placement_staff",
    "placement lead",
    "placement_lead",
    "placement coordinator",
    "placement_coordinator",
    "program staff",
    "program_staff",
}


async def _can_user_access_batch(
    repo: BulkATSCRUDRepository,
    current_user: User,
    batch: BulkATSBatch,
) -> bool:
    if is_admin_user(current_user):
        return True

    session = getattr(repo, "session", None)
    allowed_course_ids, allowed_cohort_ids, all_batches_courses = (
        await _resolve_user_bulk_ats_scope(current_user, session)
    )
    if allowed_course_ids or allowed_cohort_ids:
        return _batch_matches_scope(
            batch, allowed_course_ids, allowed_cohort_ids, all_batches_courses
        )

    if batch.created_by == getattr(current_user, "id", None):
        return True

    role = normalize_role(getattr(current_user, "_token_role", "") or getattr(current_user, "role", ""))
    if role in _CROSS_BATCH_VIEW_ROLES:
        return True

    session = getattr(repo, "session", None)
    if session is not None and hasattr(current_user, "id"):
        try:
            memberships = await get_user_active_memberships(current_user.id, session)
            if memberships:
                perms = calculate_user_permissions(current_user, memberships)
                if perms.get("can_manage_placement_handoff") or perms.get("can_review_program_handoff"):
                    return True
                # Otherwise a run stays inside the team that made it, plus anyone assigned to
                # review one of its candidates. Using Bulk ATS never opens every team's resumes.
                if batch.created_by in await repo.teammate_ids(current_user.id):
                    return True
                if await repo.is_assigned_reviewer(batch.id, current_user.id):
                    return True
        except Exception as exc:
            logger.warning("Error checking batch permissions: %s", exc)

    return False


async def _get_authorized_batch(
    repo: BulkATSCRUDRepository,
    *,
    batch_id: int,
    current_user: User,
    allow_deleted: bool = False,
):
    batch = await repo.get_batch(batch_id)
    if batch is None:
        raise HTTPException(status_code=404, detail="Batch not found")
    allowed = await _can_user_access_batch(repo, current_user, batch)
    if not allowed:
        session = getattr(repo, "session", None)
        c_ids, b_ids, _ = await _resolve_user_bulk_ats_scope(current_user, session)
        if c_ids or b_ids:
            raise HTTPException(
                status_code=403,
                detail="This screening run is outside your assigned course or batch scope.",
            )
        # Do not reveal that another recruiter's batch exists.
        raise HTTPException(status_code=404, detail="Batch not found")
    if not allow_deleted and getattr(batch, "deleted_at", None) is not None:
        raise HTTPException(
            status_code=404,
            detail="This screening run is in Deleted screenings. Restore it to open.",
        )
    return batch


async def _get_authorized_candidate(
    repo: BulkATSCRUDRepository,
    *,
    candidate_id: int,
    current_user: User,
) -> BulkATSCandidate:
    candidate = await repo.get_candidate(candidate_id)
    if candidate is None or candidate.batch is None:
        raise HTTPException(status_code=404, detail="Candidate not found")
    allowed = await _can_user_access_batch(repo, current_user, candidate.batch)
    if not allowed:
        session = getattr(repo, "session", None)
        c_ids, b_ids, _ = await _resolve_user_bulk_ats_scope(current_user, session)
        if c_ids or b_ids:
            raise HTTPException(
                status_code=403,
                detail="This screening run is outside your assigned course or batch scope.",
            )
        raise HTTPException(status_code=404, detail="Candidate not found")
    if getattr(candidate.batch, "deleted_at", None) is not None:
        raise HTTPException(
            status_code=404,
            detail="This screening run is in Deleted screenings. Restore it to open.",
        )
    return candidate


def _require_deepseek_feedback() -> None:
    if not settings.BULK_ATS_DEEPSEEK_FEEDBACK_ENABLED:
        raise HTTPException(
            status_code=503,
            detail="Shareable feedback is currently disabled",
        )
    if not settings.DEEPSEEK_API_KEY:
        raise HTTPException(
            status_code=503,
            detail="DeepSeek is not configured for shareable feedback",
        )


async def _queue_candidate_feedback(
    *,
    repo: BulkATSCRUDRepository,
    candidate: BulkATSCandidate,
    audience: FeedbackAudience,
    regenerate: bool,
    requested_by: int,
) -> dict:
    if candidate.status not in {"completed", "needs_review"}:
        return {"candidateId": candidate.id, "status": "not_eligible"}

    report = candidate.deterministic_report or {}
    if not report.get("bulkAtsScorecard"):
        return {"candidateId": candidate.id, "status": "not_eligible"}

    request_id = secrets.token_urlsafe(18)
    requested_at = datetime.datetime.now(datetime.timezone.utc).isoformat()
    queued_state = {
        "status": "queued",
        "audience": audience,
        "requestId": request_id,
        "requestedAt": requested_at,
        "requestedBy": requested_by,
    }
    reserved_candidate, reservation_status = await repo.begin_feedback_request(
        candidate.id,
        audience=audience,
        state=queued_state,
        regenerate=regenerate,
    )
    if reservation_status != "reserved":
        return {
            "candidateId": candidate.id,
            "status": (
                reservation_status
                if reservation_status in {"already_in_progress", "already_ready"}
                else "not_eligible"
            ),
        }
    candidate = reserved_candidate or candidate

    job_id = await enqueue_job(
        "generate_bulk_ats_feedback_task",
        candidate_id=candidate.id,
        audience=audience,
        request_id=request_id,
        requested_by=requested_by,
    )
    if not job_id:
        failed_state = {
            **queued_state,
            "status": "failed",
            "error": "Feedback queue is temporarily unavailable. Please try again.",
            "completedAt": datetime.datetime.now(datetime.timezone.utc).isoformat(),
        }
        await repo.update_feedback_state(
            candidate.id,
            audience=audience,
            state=failed_state,
            expected_request_id=request_id,
        )
        status = "queue_unavailable"
    else:
        status = "queued"

    await repo.record_audit(
        action="candidate_feedback_requested",
        actor_id=requested_by,
        batch_id=candidate.batch_id,
        candidate_id=candidate.id,
        metadata={
            "audience": audience,
            "requestId": request_id,
            "regenerate": regenerate,
            "queued": bool(job_id),
        },
    )
    return {
        "candidateId": candidate.id,
        "status": status,
        "jobId": job_id,
    }


@router.post("/batches", status_code=201)
async def create_batch(
    name: str = Form(..., max_length=160),
    creator_name: str = Form("", max_length=160),
    creator_email: str = Form("", max_length=320),
    role_name: str = Form(..., max_length=160),
    role_description: str = Form("", max_length=12000),
    evaluation_intent: str = Form("", max_length=2000),
    required_skills: str = Form("", max_length=10000),
    preferred_skills: str = Form("", max_length=10000),
    experience_mode: str = Form("experienced"),
    retention_days: int = Form(settings.BULK_ATS_DEFAULT_RETENTION_DAYS),
    job_profile_id: Optional[int] = Form(None),
    require_project_links: Optional[bool] = Form(None),
    course_id: Optional[str] = Form(None),
    cohort_id: Optional[int] = Form(None),
    course_name: Optional[str] = Form(None),
    cohort_name: Optional[str] = Form(None),
    current_user: User = Depends(get_current_bulk_ats_user),
    session: SQLAlchemyAsyncSession = Depends(get_async_session),
):
    normalized_course_id = _normalize_course_id(course_id)
    allowed_course_ids, allowed_cohort_ids, all_batches_courses = (
        await _resolve_user_bulk_ats_scope(current_user, session)
    )
    if allowed_cohort_ids:
        in_all_batches_course = bool(
            normalized_course_id and normalized_course_id in all_batches_courses
        )
        if cohort_id is None:
            if not (allowed_course_ids and normalized_course_id in allowed_course_ids):
                raise HTTPException(
                    status_code=403,
                    detail="Selected batch is outside your assigned cohort scope.",
                )
        elif cohort_id not in allowed_cohort_ids and not in_all_batches_course:
            raise HTTPException(
                status_code=403,
                detail="Selected batch is outside your assigned cohort scope.",
            )
        if (
            allowed_course_ids
            and normalized_course_id is not None
            and normalized_course_id not in allowed_course_ids
        ):
            raise HTTPException(
                status_code=403,
                detail="Selected course is outside your assigned course scope.",
            )
    elif allowed_course_ids:
        if normalized_course_id is None or normalized_course_id not in allowed_course_ids:
            raise HTTPException(
                status_code=403,
                detail="Selected course is outside your assigned course scope.",
            )
    if experience_mode not in ("fresher", "experienced"):
        raise HTTPException(
            status_code=400, detail="experience_mode must be 'fresher' or 'experienced'"
        )
    if not name.strip() or not role_name.strip():
        raise HTTPException(status_code=400, detail="name and role_name are required")
    normalized_creator_email = creator_email.strip().lower()
    if normalized_creator_email and not re.fullmatch(
        r"[^@\s]+@[^@\s]+\.[^@\s]+", normalized_creator_email
    ):
        raise HTTPException(
            status_code=400, detail="creator_email must be a valid email"
        )
    normalized_creator_name = (
        creator_name.strip() or current_user.name.strip() or current_user.email
    )
    normalized_creator_email = normalized_creator_email or current_user.email.lower()
    parsed_required_skills = _parse_skills(required_skills)
    parsed_preferred_skills = _parse_skills(preferred_skills)
    normalized_role_description = role_description.strip()
    repo = BulkATSCRUDRepository(session)
    is_team_lead = await _is_team_lead_for_jd(current_user, session)
    if normalized_course_id:
        get_jd_fn = getattr(repo, "get_course_default_jd", None)
        default_jd = (
            await get_jd_fn(course_id=normalized_course_id)
            if callable(get_jd_fn)
            else None
        )
        if default_jd is not None:
            if not is_team_lead or not normalized_role_description:
                normalized_role_description = default_jd.job_description
            default_req = getattr(default_jd, "required_skills", None) or []
            default_pref = getattr(default_jd, "preferred_skills", None) or []
            if not parsed_required_skills and default_req:
                parsed_required_skills = list(default_req)
            if not parsed_preferred_skills and default_pref:
                parsed_preferred_skills = list(default_pref)
    _require_role_rubric(
        job_profile_id=job_profile_id,
        role_description=normalized_role_description,
        required_skills=parsed_required_skills,
    )
    if retention_days < 1 or retention_days > settings.BULK_ATS_MAX_RETENTION_DAYS:
        raise HTTPException(
            status_code=400,
            detail=f"retention_days must be between 1 and {settings.BULK_ATS_MAX_RETENTION_DAYS}",
        )
    jd_analysis = analyze_job_description(
        normalized_role_description,
        required_skills=parsed_required_skills,
        preferred_skills=parsed_preferred_skills,
    )
    normalized_intent = evaluation_intent.strip()
    if normalized_intent:
        intent_analysis = analyze_job_description(
            normalized_intent,
            required_skills=parsed_required_skills,
            preferred_skills=parsed_preferred_skills,
        )
        jd_analysis["evaluationIntent"] = intent_analysis
        if intent_analysis["riskyCriteria"]:
            jd_analysis["riskyCriteria"] = sorted(
                set(jd_analysis["riskyCriteria"] + intent_analysis["riskyCriteria"])
            )
            jd_analysis["warnings"] = sorted(
                set(
                    jd_analysis["warnings"]
                    + ["evaluation_intent_has_potentially_discriminatory_criteria"]
                )
            )
    retention_until = datetime.datetime.now(datetime.timezone.utc) + datetime.timedelta(
        days=retention_days
    )

    resolved_course_name, resolved_cohort_name = await _resolve_course_cohort_names(
        session,
        course_id=normalized_course_id,
        cohort_id=cohort_id,
        course_name=course_name,
        cohort_name=cohort_name,
    )

    batch = await repo.create_batch(
        name=name.strip(),
        role_name=role_name.strip(),
        role_description=normalized_role_description or None,
        evaluation_intent=normalized_intent or None,
        required_skills=parsed_required_skills or None,
        preferred_skills=parsed_preferred_skills or None,
        experience_mode=experience_mode,
        job_profile_id=job_profile_id,
        weight_overrides=None,
        jd_analysis=jd_analysis,
        retention_until=retention_until,
        created_by=current_user.id,
        creator_name=normalized_creator_name,
        creator_email=normalized_creator_email,
        course_id=normalized_course_id,
        cohort_id=cohort_id,
        course_name=resolved_course_name,
        cohort_name=resolved_cohort_name,
        rubric_snapshot={
            "roleName": role_name.strip(),
            "roleDescription": normalized_role_description or None,
            "evaluationIntent": normalized_intent or None,
            "requiredSkills": parsed_required_skills,
            "preferredSkills": parsed_preferred_skills,
            "experienceMode": experience_mode,
            "requireProjectLinks": require_project_links,
            "require_project_links": require_project_links,
            "jdAnalysis": jd_analysis,
        },
    )
    await repo.record_audit(
        action="batch_created",
        actor_id=current_user.id,
        batch_id=batch.id,
        metadata={
            "retentionDays": retention_days,
            "jdQuality": jd_analysis["level"],
            "hasEvaluationIntent": bool(normalized_intent),
            "courseId": normalized_course_id,
            "cohortId": cohort_id,
        },
    )
    return {
        "id": batch.id,
        "name": batch.name,
        "roleName": batch.role_name,
        "courseId": batch.course_id,
        "courseName": batch.course_name,
        "cohortId": batch.cohort_id,
        "cohortName": batch.cohort_name,
        "status": batch.status,
        "createdAt": batch.created_at,
        "jdAnalysis": batch.jd_analysis,
        "rubricVersion": batch.rubric_version,
        "rubricSnapshot": batch.rubric_snapshot,
        "retentionUntil": batch.retention_until,
    }


@router.get("/batches")
async def list_batches(
    current_user: User = Depends(get_current_bulk_ats_user),
    session: SQLAlchemyAsyncSession = Depends(get_async_session),
    limit: int = 50,
    offset: int = 0,
    assigned_reviewer_id: int | None = None,
    course_id: str | None = None,
    cohort_id: int | None = None,
):
    repo = BulkATSCRUDRepository(session)
    normalized_course_id = _normalize_course_id(course_id)
    allowed_course_ids, allowed_cohort_ids, all_batches_courses = (
        await _resolve_user_bulk_ats_scope(current_user, session)
    )
    is_restricted = bool(allowed_course_ids or allowed_cohort_ids)
    can_view_all = False
    if is_admin_user(current_user):
        can_view_all = True
    elif not is_restricted:
        role = normalize_role(getattr(current_user, "_token_role", "") or getattr(current_user, "role", ""))
        if role in _CROSS_BATCH_VIEW_ROLES:
            can_view_all = True
        elif session is not None and hasattr(current_user, "id"):
            try:
                memberships = await get_user_active_memberships(current_user.id, session)
                if memberships:
                    perms = calculate_user_permissions(current_user, memberships)
                    if perms.get("can_manage_placement_handoff") or perms.get("can_review_program_handoff"):
                        can_view_all = True
            except Exception:
                pass

    list_kwargs: dict[str, Any] = {
        "created_by": None,
        "visible_to": None if (can_view_all or is_restricted) else current_user.id,
        "course_id": normalized_course_id,
        "cohort_id": cohort_id,
        "allowed_course_ids": allowed_course_ids if is_restricted else None,
        "allowed_cohort_ids": allowed_cohort_ids if is_restricted else None,
        "limit": min(limit, 200),
        "offset": offset,
    }
    if all_batches_courses and allowed_cohort_ids:
        list_kwargs["all_batches_course_ids"] = all_batches_courses
    batches = await repo.list_batches(**list_kwargs)
    # Self-heal stale processing states left by an interrupted worker after all
    # candidate rows had already reached a terminal state.
    for batch in batches:
        if batch.status == "processing":
            await repo.refresh_batch_status(batch.id)
    counts = await repo.decision_counts([b.id for b in batches])
    resolved_list = await _resolve_course_cohort_names_bulk(
        session,
        [
            (
                getattr(b, "course_id", None),
                getattr(b, "cohort_id", None),
                getattr(b, "course_name", None),
                getattr(b, "cohort_name", None),
            )
            for b in batches
        ],
    )
    resolved_names = {b.id: resolved_list[idx] for idx, b in enumerate(batches)}
    return [
        {
            "id": b.id,
            "name": b.name,
            "roleName": b.role_name,
            "courseId": getattr(b, "course_id", None),
            "courseName": resolved_names[b.id][0],
            "cohortId": getattr(b, "cohort_id", None),
            "cohortName": resolved_names[b.id][1],
            "status": b.status,
            "counts": counts.get(b.id, {}),
            "opportunityId": b.opportunity_id,
            "createdAt": b.created_at,
            "createdBy": {
                "id": b.created_by,
                "name": b.creator_name or (b.creator.name if b.creator else None),
                "email": b.creator_email or (b.creator.email if b.creator else None),
            },
        }
        for b in batches
    ]


async def _require_batch_delete_access(
    current_user: User, session: SQLAlchemyAsyncSession
) -> None:
    if is_super_admin_user(current_user) or is_admin_user(current_user):
        return
    led_team_ids = await _get_led_team_ids(current_user, session)
    if not led_team_ids:
        raise HTTPException(
            status_code=fastapi.status.HTTP_403_FORBIDDEN,
            detail="Only Super Admin, Admin, or Team Lead can delete or restore screening runs.",
        )


@router.get("/batches/trash")
async def list_deleted_batches(
    current_user: User = Depends(get_current_bulk_ats_user),
    session: SQLAlchemyAsyncSession = Depends(get_async_session),
    limit: int = 50,
    offset: int = 0,
):
    await _require_batch_delete_access(current_user, session)
    repo = BulkATSCRUDRepository(session)
    allowed_course_ids, allowed_cohort_ids, all_batches_courses = (
        await _resolve_user_bulk_ats_scope(current_user, session)
    )
    is_restricted = bool(allowed_course_ids or allowed_cohort_ids)
    can_view_all = is_admin_user(current_user) or (
        not is_restricted
        and normalize_role(
            getattr(current_user, "_token_role", "") or getattr(current_user, "role", "")
        )
        in _CROSS_BATCH_VIEW_ROLES
    )
    try:
        trash_kwargs: dict[str, Any] = {
            "visible_to": None if (can_view_all or is_restricted) else current_user.id,
            "allowed_course_ids": allowed_course_ids or None,
            "allowed_cohort_ids": allowed_cohort_ids or None,
            "deleted_only": True,
            "limit": min(limit, 100),
            "offset": max(offset, 0),
        }
        if all_batches_courses:
            trash_kwargs["all_batches_course_ids"] = all_batches_courses
        batches = await repo.list_batches(**trash_kwargs)
        resolved_names = await _resolve_course_cohort_names_bulk(
            session,
            [(b.course_id, b.cohort_id, b.course_name, b.cohort_name) for b in batches],
        )
    except HTTPException:
        raise
    except Exception as exc:
        logger.exception("Failed to list deleted batches")
        raise HTTPException(
            status_code=500,
            detail="Failed to load deleted screenings. Please try again.",
        ) from exc
    items = []
    for b, (c_name, co_name) in zip(batches, resolved_names):
        items.append(
            {
                "id": b.id,
                "name": b.name,
                "roleName": b.role_name,
                "status": b.status,
                "createdAt": b.created_at.isoformat() if b.created_at else None,
                "deletedAt": b.deleted_at.isoformat() if b.deleted_at else None,
                "createdBy": {
                    "id": b.created_by,
                    "name": b.creator_name,
                    "email": b.creator_email,
                },
                "courseId": b.course_id,
                "courseName": c_name,
                "cohortId": b.cohort_id,
                "cohortName": co_name,
            }
        )
    return items


@router.get("/batches/{batch_id}")
async def get_batch(
    batch_id: int,
    current_user: User = Depends(get_current_bulk_ats_user),
    session: SQLAlchemyAsyncSession = Depends(get_async_session),
):
    repo = BulkATSCRUDRepository(session)
    batch = await _get_authorized_batch(
        repo, batch_id=batch_id, current_user=current_user
    )
    if getattr(batch, "deleted_at", None) is not None:
        raise HTTPException(
            status_code=404,
            detail="This screening run is in Deleted screenings. Restore it to open.",
        )
    await repo.refresh_batch_status(batch_id)

    total = await repo.count_candidates(batch_id=batch_id)
    completed = await repo.count_candidates(batch_id=batch_id, status="completed")
    needs_review = await repo.count_candidates(batch_id=batch_id, status="needs_review")
    failed = await repo.count_candidates(batch_id=batch_id, status="failed")
    resolved_course_name, resolved_cohort_name = await _resolve_course_cohort_names(
        session,
        course_id=getattr(batch, "course_id", None),
        cohort_id=getattr(batch, "cohort_id", None),
        course_name=getattr(batch, "course_name", None),
        cohort_name=getattr(batch, "cohort_name", None),
    )

    return {
        "id": batch.id,
        "name": batch.name,
        "roleName": batch.role_name,
        "courseId": getattr(batch, "course_id", None),
        "courseName": resolved_course_name,
        "cohortId": getattr(batch, "cohort_id", None),
        "cohortName": resolved_cohort_name,
        "roleDescription": batch.role_description,
        "evaluationIntent": batch.evaluation_intent,
        "requiredSkills": batch.required_skills or [],
        "preferredSkills": batch.preferred_skills or [],
        "experienceMode": batch.experience_mode,
        "jdAnalysis": batch.jd_analysis,
        "rubricVersion": batch.rubric_version,
        "rubricSnapshot": batch.rubric_snapshot,
        "retentionUntil": batch.retention_until,
        "status": batch.status,
        "createdAt": batch.created_at,
        "createdBy": {
            "id": batch.created_by,
            "name": batch.creator_name
            or (batch.creator.name if batch.creator else None),
            "email": batch.creator_email
            or (batch.creator.email if batch.creator else None),
        },
        "counts": {
            "total": total,
            "completed": completed,
            "needsReview": needs_review,
            "failed": failed,
            "pending": total - completed - needs_review - failed,
        },
    }


@router.delete("/batches/{batch_id}", status_code=204)
async def delete_batch(
    batch_id: int,
    hard: bool = False,
    current_user: User = Depends(get_current_bulk_ats_user),
    session: SQLAlchemyAsyncSession = Depends(get_async_session),
):
    await _require_batch_delete_access(current_user, session)
    repo = BulkATSCRUDRepository(session)
    batch = await _get_authorized_batch(
        repo, batch_id=batch_id, current_user=current_user, allow_deleted=True
    )
    if not hard:
        if getattr(batch, "deleted_at", None) is not None:
            raise HTTPException(
                status_code=400,
                detail="This screening run is already in Deleted screenings.",
            )
        try:
            await repo.soft_delete_batch(batch, deleted_by=current_user.id)
            await repo.record_audit(
                action="batch_soft_deleted",
                actor_id=current_user.id,
                batch_id=batch.id,
            )
        except HTTPException:
            raise
        except Exception as exc:
            logger.exception("Failed to soft-delete batch %s", batch_id)
            raise HTTPException(
                status_code=500,
                detail="Failed to move screening run to Deleted screenings. Please try again.",
            ) from exc
        return
    candidates = await repo.list_candidates(
        batch_id=batch_id, limit=1000, sort="created"
    )
    deletion = await delete_bulk_ats_resumes_from_s3(
        [c.s3_key for c in candidates if c.s3_key]
    )
    if deletion["errors"]:
        raise HTTPException(
            status_code=503,
            detail="Stored resumes could not be deleted; the batch was retained",
        )
    await repo.record_audit(
        action="batch_deleted",
        actor_id=current_user.id,
        batch_id=batch.id,
        metadata={"storedResumesDeleted": deletion["deleted"]},
    )
    await repo.delete_batch(batch)


@router.post("/batches/{batch_id}/restore")
async def restore_batch(
    batch_id: int,
    current_user: User = Depends(get_current_bulk_ats_user),
    session: SQLAlchemyAsyncSession = Depends(get_async_session),
):
    await _require_batch_delete_access(current_user, session)
    repo = BulkATSCRUDRepository(session)
    batch = await _get_authorized_batch(
        repo, batch_id=batch_id, current_user=current_user, allow_deleted=True
    )
    if getattr(batch, "deleted_at", None) is None:
        raise HTTPException(
            status_code=400,
            detail="This screening run is not deleted.",
        )
    try:
        restored = await repo.restore_batch(batch)
        await repo.record_audit(
            action="batch_restored",
            actor_id=current_user.id,
            batch_id=batch.id,
        )
    except HTTPException:
        raise
    except Exception as exc:
        logger.exception("Failed to restore batch %s", batch_id)
        raise HTTPException(
            status_code=500,
            detail="Failed to restore screening run. Please try again.",
        ) from exc
    return {"restored": True, "batchId": restored.id}


@router.post("/batches/{batch_id}/resumes", status_code=202)
async def upload_resumes(
    batch_id: int,
    files: list[UploadFile] = File(...),
    current_user: User = Depends(get_current_bulk_ats_user),
    session: SQLAlchemyAsyncSession = Depends(get_async_session),
    _rate_limit=Depends(
        hybrid_rate_limiter(
            key_prefix="bulk_ats_upload",
            limit=settings.RATE_LIMIT_BULK_ATS_UPLOAD_PER_HOUR,
            window_seconds=3600,
        )
    ),
):
    """Accepts a PDF/DOCX folder-style multi-file upload for one batch.
    Each file becomes one candidate row and is queued for scoring
    independently - one bad file never blocks the rest of the upload."""
    repo = BulkATSCRUDRepository(session)
    batch = await _get_authorized_batch(
        repo, batch_id=batch_id, current_user=current_user
    )

    existing_count = await repo.count_candidates(batch_id=batch_id)
    remaining_capacity = settings.BULK_ATS_MAX_FILES_PER_BATCH - existing_count
    if len(files) > remaining_capacity:
        raise HTTPException(
            status_code=400,
            detail=(
                f"This batch has room for {max(remaining_capacity, 0)} more "
                f"candidate(s); the batch limit is "
                f"{settings.BULK_ATS_MAX_FILES_PER_BATCH}"
            ),
        )
    if len(files) > settings.BULK_ATS_MAX_FILES_PER_BATCH:
        raise HTTPException(
            status_code=400,
            detail=f"At most {settings.BULK_ATS_MAX_FILES_PER_BATCH} files per upload",
        )

    accepted: list[dict] = []
    skipped: list[dict] = []

    for file_index, upload in enumerate(files):
        try:
            raw_bytes = await upload.read(
                settings.BULK_ATS_MAX_FILE_SIZE_MB * 1024 * 1024 + 1
            )
            if len(raw_bytes) > settings.BULK_ATS_MAX_FILE_SIZE_MB * 1024 * 1024:
                skipped.append(
                    {
                        "fileIndex": file_index,
                        "filename": upload.filename,
                        "reason": "file is larger than the 10 MB limit",
                    }
                )
                continue
            try:
                _, canonical_content_type = inspect_resume_upload(
                    raw_bytes, upload.filename
                )
            except ValueError as exc:
                skipped.append(
                    {
                        "fileIndex": file_index,
                        "filename": upload.filename,
                        "reason": str(exc),
                    }
                )
                continue

            malware = await scan_document(raw_bytes)
            if malware["status"] in {"infected", "error"}:
                skipped.append(
                    {
                        "fileIndex": file_index,
                        "filename": upload.filename,
                        "reason": "document failed malware safety scan",
                    }
                )
                continue

            sha256 = hashlib.sha256(raw_bytes).hexdigest()
            duplicate = await repo.find_duplicate(
                batch_id=batch_id, file_sha256=sha256, candidate_key=None
            )
            if duplicate is not None:
                skipped.append(
                    {
                        "fileIndex": file_index,
                        "filename": upload.filename,
                        "reason": "duplicate of an existing candidate in this batch",
                    }
                )
                continue

            s3_key = upload_bulk_ats_resume_to_s3(
                raw_bytes,
                batch_id,
                upload.filename or "resume.pdf",
                canonical_content_type,
            )
            if s3_key is None:
                skipped.append(
                    {
                        "fileIndex": file_index,
                        "filename": upload.filename,
                        "reason": "storage upload failed; try again shortly",
                    }
                )
                continue

            candidate = BulkATSCandidate(
                batch_id=batch_id,
                original_filename=upload.filename,
                file_sha256=sha256,
                s3_key=s3_key,
                source="upload",
                status="queued",
            )
            candidate = await repo.create_candidate(candidate)
            queued = await enqueue_job(
                "process_bulk_ats_candidate_task", candidate_id=candidate.id
            )
            if not queued:
                try:
                    import asyncio
                    from src.worker.tasks import process_bulk_ats_candidate_task

                    asyncio.create_task(
                        process_bulk_ats_candidate_task({}, candidate_id=candidate.id)
                    )
                    queued = True
                except Exception as exc:
                    logger.warning(
                        "Could not launch background task fallback for candidate %s: %s",
                        candidate.id,
                        exc,
                    )
                    await _mark_queue_failure(
                        repo, candidate_id=candidate.id, batch_id=batch_id
                    )
            accepted.append(
                {
                    "fileIndex": file_index,
                    "candidateId": candidate.id,
                    "filename": upload.filename,
                    "queued": bool(queued),
                }
            )
        except Exception as exc:
            logger.exception("Bulk ATS upload failed for file %s", upload.filename)
            skipped.append(
                {
                    "fileIndex": file_index,
                    "filename": upload.filename,
                    "reason": "upload could not be completed; try again shortly",
                }
            )

    await repo.refresh_batch_status(batch_id)
    await repo.record_audit(
        action="resumes_uploaded",
        actor_id=current_user.id,
        batch_id=batch_id,
        metadata={"accepted": len(accepted), "skipped": len(skipped)},
    )
    return {"accepted": accepted, "skipped": skipped}


@router.post("/batches/{batch_id}/import-links", status_code=202)
async def import_links(
    batch_id: int,
    file: UploadFile | None = File(None),
    resume_urls: str = Form("", max_length=210000),
    current_user: User = Depends(get_current_bulk_ats_user),
    session: SQLAlchemyAsyncSession = Depends(get_async_session),
    _rate_limit=Depends(
        hybrid_rate_limiter(
            key_prefix="bulk_ats_import",
            limit=settings.RATE_LIMIT_BULK_ATS_UPLOAD_PER_HOUR,
            window_seconds=3600,
        )
    ),
):
    """Imports candidates from an Excel/CSV sheet with columns
    candidate_name, email_or_candidate_id, resume_url, role, source. The
    actual resume_url fetch happens in the worker task (see
    process_bulk_ats_candidate_task), not here, so one slow/dead link can't
    hold up the request."""
    if file is None and not resume_urls.strip():
        raise HTTPException(
            status_code=400,
            detail="Upload a CSV/XLSX file or paste at least one resume URL",
        )
    if file is not None and resume_urls.strip():
        raise HTTPException(
            status_code=400,
            detail="Choose either a spreadsheet or pasted resume URLs, not both",
        )
    if file is not None and file.content_type not in _ALLOWED_EXCEL_CONTENT_TYPES:
        raise HTTPException(
            status_code=400, detail="Only CSV or Excel (.xlsx) files are supported"
        )

    repo = BulkATSCRUDRepository(session)
    batch = await _get_authorized_batch(
        repo, batch_id=batch_id, current_user=current_user
    )

    rows = (
        await _read_candidate_rows(file)
        if file is not None
        else _parse_resume_urls(resume_urls)
    )
    existing_count = await repo.count_candidates(batch_id=batch_id)
    remaining_capacity = settings.BULK_ATS_MAX_FILES_PER_BATCH - existing_count
    if len(rows) > remaining_capacity:
        raise HTTPException(
            status_code=400,
            detail=(
                f"This batch has room for {max(remaining_capacity, 0)} more "
                f"candidate(s); the batch limit is "
                f"{settings.BULK_ATS_MAX_FILES_PER_BATCH}"
            ),
        )

    accepted: list[dict] = []
    skipped: list[dict] = []

    for row in rows:
        resume_url = _cell_text(row.get("resume_url"))
        email_or_id = _cell_text(row.get("email_or_candidate_id"))
        candidate_name = _cell_text(row.get("candidate_name"))
        source = _cell_text(row.get("source")) or "excel_import"
        if not resume_url:
            skipped.append({"row": row, "reason": "missing resume_url"})
            continue
        if urlparse(resume_url).scheme.lower() not in {"http", "https"}:
            skipped.append({"row": row, "reason": "resume_url must use http or https"})
            continue
        if len(resume_url) > 2048 or len(email_or_id) > 256:
            skipped.append(
                {"row": row, "reason": "candidate ID or resume URL is too long"}
            )
            continue

        dedupe_value = (
            f"{email_or_id.lower()}|{resume_url.lower()}"
            if email_or_id
            else resume_url.lower()
        )
        candidate_key = hashlib.sha256(dedupe_value.encode("utf-8")).hexdigest()
        duplicate = await repo.find_duplicate(
            batch_id=batch_id, file_sha256=None, candidate_key=candidate_key
        )
        if duplicate is not None:
            skipped.append({"row": row, "reason": "duplicate candidate in this batch"})
            continue

        candidate = BulkATSCandidate(
            batch_id=batch_id,
            candidate_name=candidate_name[:256] or None,
            email_or_candidate_id=email_or_id or None,
            candidate_key=candidate_key,
            resume_url=resume_url,
            original_filename=resume_url.rsplit("/", 1)[-1][:256],
            source=source[:64],
            status="queued",
        )
        candidate = await repo.create_candidate(candidate)
        queued = await enqueue_job(
            "process_bulk_ats_candidate_task", candidate_id=candidate.id
        )
        if not queued:
            try:
                import asyncio
                from src.worker.tasks import process_bulk_ats_candidate_task

                asyncio.create_task(
                    process_bulk_ats_candidate_task({}, candidate_id=candidate.id)
                )
                queued = True
            except Exception as exc:
                logger.warning(
                    "Could not launch background task fallback for candidate %s: %s",
                    candidate.id,
                    exc,
                )
                await _mark_queue_failure(
                    repo, candidate_id=candidate.id, batch_id=batch_id
                )
        accepted.append({"candidateId": candidate.id, "queued": bool(queued)})

    await repo.refresh_batch_status(batch_id)
    await repo.record_audit(
        action="resume_links_imported",
        actor_id=current_user.id,
        batch_id=batch_id,
        metadata={"accepted": len(accepted), "skipped": len(skipped)},
    )
    return {"accepted": accepted, "skipped": skipped}


async def _read_candidate_rows(file: UploadFile) -> list[dict]:
    content = await file.read()
    if not content:
        raise HTTPException(status_code=400, detail="Candidate import file is empty")
    if len(content) > settings.BULK_ATS_MAX_FILE_SIZE_MB * 1024 * 1024:
        raise HTTPException(
            status_code=400, detail="Candidate import file is too large"
        )
    filename = (file.filename or "").lower()

    if filename.endswith(".csv") or file.content_type == "text/csv":
        import csv
        import io

        text = content.decode("utf-8-sig", errors="replace")
        reader = csv.DictReader(io.StringIO(text))
        if reader.fieldnames:
            reader.fieldnames = [
                (name or "").strip().lower() for name in reader.fieldnames
            ]
        return [dict(row) for row in reader]

    import io

    import openpyxl

    workbook = openpyxl.load_workbook(
        io.BytesIO(content), read_only=True, data_only=True
    )
    sheet = workbook.active
    rows_iter = sheet.iter_rows(values_only=True)
    try:
        header = [
            str(h).strip().lower() if h is not None else "" for h in next(rows_iter)
        ]
    except StopIteration:
        return []

    results = []
    for row in rows_iter:
        if row is None or all(v is None for v in row):
            continue
        results.append(
            {header[i]: (row[i] if i < len(row) else None) for i in range(len(header))}
        )
    return results


@router.get("/batches/{batch_id}/candidates")
async def list_candidates(
    batch_id: int,
    current_user: User = Depends(get_current_bulk_ats_user),
    session: SQLAlchemyAsyncSession = Depends(get_async_session),
    status: Optional[str] = None,
    handoff_status: Optional[str] = None,
    sort: Literal["score", "confidence", "review_priority", "created"] = "score",
    limit: int = 50,
    offset: int = 0,
    assigned_reviewer_id: int | None = None,
):
    repo = BulkATSCRUDRepository(session)
    batch = await _get_authorized_batch(
        repo, batch_id=batch_id, current_user=current_user
    )

    list_kwargs = {
        "batch_id": batch_id,
        "status": status,
        "sort": sort,
        "limit": min(limit, 200),
        "offset": offset,
        "assigned_reviewer_id": assigned_reviewer_id,
    }
    if handoff_status is not None:
        list_kwargs["handoff_status"] = handoff_status

    candidates = await repo.list_candidates(**list_kwargs)

    count_kwargs = {
        "batch_id": batch_id,
        "status": status,
        "assigned_reviewer_id": assigned_reviewer_id,
    }
    if handoff_status is not None:
        count_kwargs["handoff_status"] = handoff_status

    total = await repo.count_candidates(**count_kwargs)
    return {"total": total, "candidates": [_candidate_summary(c) for c in candidates]}


@router.get("/candidates/{candidate_id}")
async def get_candidate(
    candidate_id: int,
    current_user: User = Depends(get_current_bulk_ats_user),
    session: SQLAlchemyAsyncSession = Depends(get_async_session),
):
    repo = BulkATSCRUDRepository(session)
    candidate = await _get_authorized_candidate(
        repo, candidate_id=candidate_id, current_user=current_user
    )
    batch_candidates = await repo.list_candidates(
        batch_id=candidate.batch_id, limit=1000, sort="score"
    )
    scored = [item for item in batch_candidates if item.final_score is not None]
    scores = sorted(item.final_score for item in scored if item.final_score is not None)
    rank = next(
        (index + 1 for index, item in enumerate(scored) if item.id == candidate.id),
        None,
    )
    score = candidate.final_score
    percentile = None
    median = None
    if scores and score is not None:
        midpoint = len(scores) // 2
        median = (
            scores[midpoint]
            if len(scores) % 2
            else (scores[midpoint - 1] + scores[midpoint]) / 2
        )
        percentile = round(
            sum(value <= score for value in scores) / len(scores) * 100, 1
        )
    detail = _candidate_detail(candidate)
    detail["rankExplanation"] = {
        "rank": rank,
        "totalScored": len(scores),
        "percentile": percentile,
        "batchMedian": median,
        "strongestEvidence": (
            (candidate.deterministic_report or {})
            .get("deterministicMetrics", {})
            .get("projectModule", {})
            .get("projectEvaluation", [])[:1]
        ),
        "missingEvidence": candidate.warnings or [],
    }
    return detail


@router.get("/batches/{batch_id}/candidates/{candidate_id}/resume-url")
async def get_batch_candidate_resume_url(
    batch_id: int,
    candidate_id: int,
    current_user: User = Depends(get_current_bulk_ats_user),
    session: SQLAlchemyAsyncSession = Depends(get_async_session),
):
    """Generate a short-lived presigned URL to view a candidate's uploaded resume in browser."""
    repo = BulkATSCRUDRepository(session)
    await _get_authorized_batch(repo, batch_id=batch_id, current_user=current_user)
    candidate = await repo.get_candidate(candidate_id)
    if candidate is None or candidate.batch_id != batch_id:
        raise HTTPException(status_code=404, detail="Candidate not found")

    if candidate.s3_key:
        presigned_url = generate_bulk_ats_resume_presigned_url(candidate.s3_key, expires_in=1800)
        if presigned_url:
            return {
                "url": presigned_url,
                "type": "s3_presigned",
                "expiresIn": 1800,
                "filename": candidate.original_filename,
            }
        logger.warning(
            "Failed to generate presigned URL for candidate=%s s3_key=%s",
            candidate_id,
            candidate.s3_key,
        )

    if candidate.resume_url:
        return {
            "url": candidate.resume_url,
            "type": "external",
            "expiresIn": None,
            "filename": candidate.original_filename,
        }

    raise HTTPException(
        status_code=404,
        detail="No resume document found for this candidate",
    )


@router.get("/candidates/{candidate_id}/resume-url")
async def get_candidate_resume_url(
    candidate_id: int,
    current_user: User = Depends(get_current_bulk_ats_user),
    session: SQLAlchemyAsyncSession = Depends(get_async_session),
):
    """Direct alias to view candidate resume by candidate ID."""
    repo = BulkATSCRUDRepository(session)
    candidate = await _get_authorized_candidate(
        repo, candidate_id=candidate_id, current_user=current_user
    )

    if candidate.s3_key:
        presigned_url = generate_bulk_ats_resume_presigned_url(candidate.s3_key, expires_in=1800)
        if presigned_url:
            return {
                "url": presigned_url,
                "type": "s3_presigned",
                "expiresIn": 1800,
                "filename": candidate.original_filename,
            }

    if candidate.resume_url:
        return {
            "url": candidate.resume_url,
            "type": "external",
            "expiresIn": None,
            "filename": candidate.original_filename,
        }

    raise HTTPException(
        status_code=404,
        detail="No resume document found for this candidate",
    )


@router.post("/candidates/{candidate_id}/merge")
async def merge_candidate(
    candidate_id: int,
    payload: MergeCandidateBody,
    current_user: User = Depends(get_current_bulk_ats_user),
    session: SQLAlchemyAsyncSession = Depends(get_async_session),
):
    repo = BulkATSCRUDRepository(session)
    duplicate = await _get_authorized_candidate(
        repo, candidate_id=candidate_id, current_user=current_user
    )
    canonical = await _get_authorized_candidate(
        repo, candidate_id=payload.canonical_candidate_id, current_user=current_user
    )
    if duplicate.batch_id != canonical.batch_id:
        raise HTTPException(
            status_code=400, detail="Candidates must belong to the same batch"
        )
    merged, archived = await repo.merge_candidates(
        duplicate_id=duplicate.id, canonical_id=canonical.id
    )
    if merged is None or archived is None:
        raise HTTPException(status_code=400, detail="Candidates could not be merged")
    await repo.record_audit(
        action="candidate_merged",
        actor_id=current_user.id,
        batch_id=merged.batch_id,
        candidate_id=merged.id,
        metadata={"mergedCandidateId": archived.id, "canonicalCandidateId": merged.id},
    )
    return {"canonicalCandidateId": merged.id, "mergedCandidateId": archived.id}


@router.post("/batches/{batch_id}/rubric-versions")
async def create_rubric_version(
    batch_id: int,
    payload: UpdateRubricBody,
    current_user: User = Depends(get_current_bulk_ats_user),
    session: SQLAlchemyAsyncSession = Depends(get_async_session),
):
    repo = BulkATSCRUDRepository(session)
    batch = await _get_authorized_batch(
        repo, batch_id=batch_id, current_user=current_user
    )
    required = [skill.strip() for skill in payload.required_skills if skill.strip()]
    preferred = [skill.strip() for skill in payload.preferred_skills if skill.strip()]
    description = payload.role_description.strip()
    _require_role_rubric(
        job_profile_id=batch.job_profile_id,
        role_description=description,
        required_skills=required,
    )
    next_version = (batch.rubric_version or 1) + 1
    analysis = analyze_job_description(
        description, required_skills=required, preferred_skills=preferred
    )
    batch.rubric_version = next_version
    batch.role_description = description or None
    batch.evaluation_intent = payload.evaluation_intent.strip() or None
    batch.required_skills = required or None
    batch.preferred_skills = preferred or None
    batch.experience_mode = payload.experience_mode
    batch.jd_analysis = analysis
    batch.rubric_snapshot = {
        **payload.model_dump(),
        "version": next_version,
        "jdAnalysis": analysis,
    }
    await session.commit()
    candidates = await repo.list_candidates(batch_id=batch_id, limit=1000)
    queued = 0
    for candidate in candidates:
        if await enqueue_job(
            "process_bulk_ats_candidate_task", candidate_id=candidate.id
        ):
            queued += 1
    await repo.record_audit(
        action="rubric_version_created",
        actor_id=current_user.id,
        batch_id=batch_id,
        metadata={"version": next_version, "queued": queued},
    )
    return {"batchId": batch_id, "rubricVersion": next_version, "queued": queued}


@router.post("/candidates/{candidate_id}/feedback", status_code=202)
async def generate_candidate_feedback(
    candidate_id: int,
    payload: GenerateFeedbackBody,
    current_user: User = Depends(get_current_bulk_ats_user),
    session: SQLAlchemyAsyncSession = Depends(get_async_session),
    _rate_limit=Depends(
        hybrid_rate_limiter(
            key_prefix="bulk_ats_feedback",
            limit=settings.RATE_LIMIT_BULK_ATS_FEEDBACK_PER_HOUR,
            window_seconds=3600,
        )
    ),
):
    """Queue one explicit, auditable DeepSeek feedback artifact."""

    _require_deepseek_feedback()
    repo = BulkATSCRUDRepository(session)
    candidate = await _get_authorized_candidate(
        repo, candidate_id=candidate_id, current_user=current_user
    )
    result = await _queue_candidate_feedback(
        repo=repo,
        candidate=candidate,
        audience=payload.audience,
        regenerate=payload.regenerate,
        requested_by=current_user.id,
    )
    if result["status"] == "not_eligible":
        raise HTTPException(
            status_code=409,
            detail="Complete candidate screening before generating feedback",
        )
    if result["status"] == "queue_unavailable":
        raise HTTPException(
            status_code=503,
            detail="Feedback queue is temporarily unavailable. Please try again.",
        )
    return result


@router.post("/batches/{batch_id}/feedback", status_code=202)
async def generate_batch_feedback(
    batch_id: int,
    payload: GenerateBatchFeedbackBody,
    current_user: User = Depends(get_current_bulk_ats_user),
    session: SQLAlchemyAsyncSession = Depends(get_async_session),
    _rate_limit=Depends(
        hybrid_rate_limiter(
            key_prefix="bulk_ats_feedback",
            limit=settings.RATE_LIMIT_BULK_ATS_FEEDBACK_PER_HOUR,
            window_seconds=3600,
        )
    ),
):
    """Queue feedback for a recruiter-selected set or every eligible candidate."""

    _require_deepseek_feedback()
    repo = BulkATSCRUDRepository(session)
    await _get_authorized_batch(repo, batch_id=batch_id, current_user=current_user)
    candidates = await repo.list_candidates(
        batch_id=batch_id, limit=settings.BULK_ATS_MAX_FILES_PER_BATCH, sort="created"
    )

    requested_ids = set(payload.candidate_ids or [])
    if payload.candidate_ids is not None and not requested_ids:
        raise HTTPException(status_code=400, detail="Select at least one candidate")
    if requested_ids:
        found_ids = {candidate.id for candidate in candidates}
        if requested_ids - found_ids:
            raise HTTPException(
                status_code=400,
                detail="One or more selected candidates are not in this batch",
            )
        candidates = [
            candidate for candidate in candidates if candidate.id in requested_ids
        ]

    results = []
    for candidate in candidates:
        results.append(
            await _queue_candidate_feedback(
                repo=repo,
                candidate=candidate,
                audience=payload.audience,
                regenerate=payload.regenerate,
                requested_by=current_user.id,
            )
        )

    counts: dict[str, int] = {}
    for result in results:
        counts[result["status"]] = counts.get(result["status"], 0) + 1
    await repo.record_audit(
        action="batch_feedback_requested",
        actor_id=current_user.id,
        batch_id=batch_id,
        metadata={
            "audience": payload.audience,
            "regenerate": payload.regenerate,
            "counts": counts,
        },
    )
    return {
        "audience": payload.audience,
        "counts": counts,
        "results": results,
    }


@router.get("/batches/{batch_id}/feedback")
async def list_batch_feedback(
    batch_id: int,
    audience: FeedbackAudience,
    current_user: User = Depends(get_current_bulk_ats_user),
    session: SQLAlchemyAsyncSession = Depends(get_async_session),
):
    """Return only completed artifacts for explicit copy/export actions."""

    repo = BulkATSCRUDRepository(session)
    batch = await _get_authorized_batch(
        repo, batch_id=batch_id, current_user=current_user
    )
    candidates = await repo.list_candidates(
        batch_id=batch_id, limit=settings.BULK_ATS_MAX_FILES_PER_BATCH, sort="created"
    )
    items = []
    for candidate in candidates:
        state = (
            (candidate.deterministic_report or {}).get("shareableFeedback") or {}
        ).get(audience) or {}
        content = state.get("content")
        if state.get("status") != "ready" or not isinstance(content, dict):
            continue
        items.append(
            {
                "candidateId": candidate.id,
                "candidateName": candidate.candidate_name,
                "emailOrCandidateId": candidate.email_or_candidate_id,
                "audience": audience,
                "generatedAt": (state.get("meta") or {}).get("generatedAt"),
                "content": content,
                "copyText": _format_feedback_copy(
                    candidate=candidate,
                    audience=audience,
                    role_name=batch.role_name,
                    content=content,
                ),
            }
        )
    return {"audience": audience, "total": len(items), "items": items}


@router.post("/candidates/{candidate_id}/rerun", status_code=202)
async def rerun_candidate(
    candidate_id: int,
    current_user: User = Depends(get_current_bulk_ats_user),
    session: SQLAlchemyAsyncSession = Depends(get_async_session),
):
    repo = BulkATSCRUDRepository(session)
    candidate = await _get_authorized_candidate(
        repo, candidate_id=candidate_id, current_user=current_user
    )

    await repo.update_candidate_status(candidate_id, "queued", error_message=None)
    queued = await enqueue_job(
        "process_bulk_ats_candidate_task", candidate_id=candidate_id
    )
    if not queued:
        await _mark_queue_failure(
            repo, candidate_id=candidate_id, batch_id=candidate.batch_id
        )
        await repo.record_audit(
            action="candidate_rerun_requested",
            actor_id=current_user.id,
            batch_id=candidate.batch_id,
            candidate_id=candidate.id,
            metadata={"queued": False},
        )
        raise HTTPException(
            status_code=503,
            detail="Background processing is unavailable. Please try again shortly.",
        )
    await repo.refresh_batch_status(candidate.batch_id)
    await repo.record_audit(
        action="candidate_rerun_requested",
        actor_id=current_user.id,
        batch_id=candidate.batch_id,
        candidate_id=candidate.id,
        metadata={"queued": True},
    )
    return {"candidateId": candidate_id, "queued": True, "jobId": queued}


@router.patch("/candidates/{candidate_id}/review")
async def review_candidate(
    candidate_id: int,
    reviewer_notes: str | None = Form(None),
    reviewer_decision: str | None = Form(None),
    decision_reason: str | None = Form(None),
    interview_outcome: str | None = Form(None),
    assigned_reviewer_id: int | None = Form(None),
    current_user: User = Depends(get_current_bulk_ats_user),
    session: SQLAlchemyAsyncSession = Depends(get_async_session),
):
    repo = BulkATSCRUDRepository(session)
    existing = await _get_authorized_candidate(
        repo, candidate_id=candidate_id, current_user=current_user
    )

    if reviewer_decision is not None:
        raw_decision = reviewer_decision.strip().lower()
        if raw_decision in {"", "none", "null", "not_decided", "pending"}:
            decision = None
        elif raw_decision in {"shortlist", "hold", "not_shortlisted"}:
            decision = raw_decision
        else:
            raise HTTPException(status_code=400, detail="Invalid reviewer_decision")
        update_reviewer_decision = True
    else:
        decision = None
        update_reviewer_decision = False

    outcome = (
        interview_outcome.strip() or None if interview_outcome is not None else None
    )
    if interview_outcome is not None and outcome not in {
        None,
        "not_interviewed",
        "interviewed",
        "advanced",
        "rejected",
        "hired",
        "withdrew",
    }:
        raise HTTPException(status_code=400, detail="Invalid interview_outcome")
    if assigned_reviewer_id is not None:
        try:
            reviewer = await UserCRUDRepository(session).get_user_by_id(
                user_id=assigned_reviewer_id
            )
        except EntityDoesNotExist:
            reviewer = None
        if reviewer is None or reviewer.role not in {"recruiter", "placement_staff", "program_staff"}:
            raise HTTPException(
                status_code=400,
                detail="assigned_reviewer_id must belong to Bulk ATS staff",
            )
    candidate = await repo.update_review(
        candidate_id,
        reviewer_notes=(reviewer_notes[:10000] if reviewer_notes is not None else None),
        reviewer_decision=decision,
        decision_reason=(
            decision_reason.strip()[:5000] or None
            if decision_reason is not None
            else None
        ),
        interview_outcome=(outcome if interview_outcome is not None else None),
        reviewed_by=current_user.id,
        assigned_reviewer_id=assigned_reviewer_id,
        update_reviewer_notes=reviewer_notes is not None,
        update_reviewer_decision=update_reviewer_decision,
        update_decision_reason=decision_reason is not None,
        update_interview_outcome=interview_outcome is not None,
    )
    if candidate is None:  # Defensive: it could only disappear between the two calls.
        raise HTTPException(status_code=404, detail="Candidate not found")
    await repo.record_audit(
        action="candidate_review_updated",
        actor_id=current_user.id,
        batch_id=existing.batch_id,
        candidate_id=candidate.id,
        metadata={
            "decision": (
                decision
                if reviewer_decision is not None
                else existing.reviewer_decision
            ),
            "interviewOutcome": (
                outcome if interview_outcome is not None else existing.interview_outcome
            ),
            "assignedReviewerId": assigned_reviewer_id,
        },
    )
    return _candidate_detail(candidate)


async def _get_placement_recipient_user_ids(session: SQLAlchemyAsyncSession) -> list[int]:
    """Find all active staff, admins, and super admins who should receive placement handoff bell notifications:
    - Super Admins (is_super_admin=True, in SUPER_ADMIN_EMAILS, or role 'super_admin' / 'super admin')
    - Admins (is_admin=True, in ADMIN_EMAILS, or role 'admin')
    - Placement / recruiter staff ('placement_staff', 'recruiter', 'placement_coordinator', 'placement_lead')
    - Active members of teams with 'placement' or 'partner' in their name
    """
    recipient_ids: set[int] = set()

    try:
        from src.api.dependencies.admin import _allow_listed_emails, _super_admin_allow_listed_emails
        allow_listed = _allow_listed_emails() | _super_admin_allow_listed_emails()

        conditions = [
            sa.func.lower(User.role).in_([
                "super_admin",
                "super admin",
                "superadmin",
                "admin",
                "placement_staff",
                "placement staff",
                "recruiter",
                "placement_coordinator",
                "placement coordinator",
                "placement_lead",
                "placement lead",
            ]),
            User.is_admin.is_(True),
            User.is_super_admin.is_(True),
        ]
        if allow_listed:
            conditions.append(sa.func.lower(User.email).in_(list(allow_listed)))

        role_stmt = sa.select(User.id).where(sa.or_(*conditions))
        role_results = (await session.execute(role_stmt)).scalars().all()
        for uid in role_results:
            if uid:
                recipient_ids.add(uid)
    except Exception as exc:
        logger.warning("Could not query users by placement/admin roles: %s", exc)

    try:
        from src.models.db.team import Team
        from src.models.db.team_member import TeamMember

        team_stmt = (
            sa.select(TeamMember.user_id)
            .join(Team, TeamMember.team_id == Team.id)
            .where(
                TeamMember.status == "active",
                Team.status == "active",
                sa.or_(
                    Team.name.ilike("%placement%"),
                    Team.name.ilike("%partner%"),
                ),
            )
        )
        team_results = (await session.execute(team_stmt)).scalars().all()
        for uid in team_results:
            if uid:
                recipient_ids.add(uid)
    except Exception as exc:
        logger.warning("Could not query team members for placement notifications: %s", exc)

    return sorted(list(recipient_ids))


@router.post("/batches/{batch_id}/send-student-feedback")
async def send_student_feedback_emails_endpoint(
    batch_id: int,
    payload: SendStudentFeedbackEmailBody,
    current_user: User = Depends(get_current_bulk_ats_user),
    session: SQLAlchemyAsyncSession = Depends(get_async_session),
):
    """Dispatch personalized improvement emails with skill gaps and link alerts to students."""
    repo = BulkATSCRUDRepository(session)
    batch = await _get_authorized_batch(
        repo, batch_id=batch_id, current_user=current_user
    )
    all_candidates = await repo.list_candidates(
        batch_id=batch_id, limit=500, sort="created"
    )

    if payload.candidate_ids:
        target_ids = set(payload.candidate_ids)
        targets = [c for c in all_candidates if c.id in target_ids]
    else:
        # Default: target unplaced/developing candidates who completed screening
        targets = [
            c for c in all_candidates
            if c.handoff_status in {"screened", "in_program_review"}
            and c.status in {"completed", "needs_review"}
        ]

    delivery_results = []
    sent_count = 0
    skipped_count = 0
    failed_count = 0

    for c in targets:
        recipient = (c.email_or_candidate_id or "").strip()
        if not recipient or "@" not in recipient:
            delivery_results.append({
                "candidateId": c.id,
                "candidateName": c.candidate_name,
                "status": "skipped",
                "reason": "No valid email address found",
            })
            skipped_count += 1
            continue

        report = c.deterministic_report or {}
        metrics = report.get("deterministicMetrics") or {}
        skills_mod = metrics.get("skillsModule") or {}
        missing_skills = (
            skills_mod.get("missingSkills")
            or report.get("missing_skills")
            or []
        )

        link_rep = c.link_report or {}
        links = link_rep.get("links") or []
        broken_links = [
            {
                "url": l.get("url") or "Project Link",
                "reason": l.get("reason") or f"HTTP {l.get('statusCode', 404)}",
            }
            for l in links
            if (l.get("statusCode") and l.get("statusCode") >= 400) or l.get("valid") is False
        ]

        # Extract DeepSeek feedback or build defaults
        student_fb = (report.get("shareableFeedback") or {}).get("student") or {}
        recommendations = (
            student_fb.get("improvements", []) + student_fb.get("nextSteps", [])
        )
        strengths = student_fb.get("strengths", [])

        if not recommendations and missing_skills:
            recommendations = [
                f"Develop practical projects demonstrating proficiency in {', '.join(missing_skills[:3])}.",
                "Ensure all public repositories and portfolio sites are live and properly configured.",
                "Review core foundational questions and practice technical explanation drills.",
            ]

        subject, html, text = build_student_feedback_email(
            candidate_name=c.candidate_name or "Candidate",
            role_name=batch.role_name,
            missing_skills=missing_skills,
            broken_links=broken_links,
            recommendations=recommendations,
            strengths=strengths,
            mentor_notes=c.program_feedback_notes,
        )

        success = send_email(to=recipient, subject=subject, html=html, text=text)
        if success:
            sent_count += 1
            delivery_results.append({
                "candidateId": c.id,
                "candidateName": c.candidate_name,
                "email": recipient,
                "status": "sent",
            })
        else:
            failed_count += 1
            delivery_results.append({
                "candidateId": c.id,
                "candidateName": c.candidate_name,
                "email": recipient,
                "status": "failed",
                "reason": "Email transport skipped or failed",
            })

    await repo.record_audit(
        action="bulk_student_feedback_emails_dispatched",
        actor_id=current_user.id,
        batch_id=batch_id,
        candidate_id=None,
        metadata={
            "totalTargets": len(targets),
            "sentCount": sent_count,
            "skippedCount": skipped_count,
            "failedCount": failed_count,
        },
    )

    return {
        "batchId": batch_id,
        "total": len(targets),
        "sent": sent_count,
        "skipped": skipped_count,
        "failed": failed_count,
        "results": delivery_results,
    }


@router.get("/batches/{batch_id}/audit-events")
async def list_audit_events(
    batch_id: int,
    current_user: User = Depends(get_current_bulk_ats_user),
    session: SQLAlchemyAsyncSession = Depends(get_async_session),
):
    repo = BulkATSCRUDRepository(session)
    await _get_authorized_batch(repo, batch_id=batch_id, current_user=current_user)
    events = await repo.list_audit_events(batch_id=batch_id)
    return [
        {
            "id": event.id,
            "action": event.action,
            "candidateId": event.candidate_id,
            "actorId": event.actor_id,
            "metadata": event.event_metadata or {},
            "createdAt": event.created_at,
        }
        for event in events
    ]


@router.get("/reviewers")
async def list_reviewers(
    current_user: User = Depends(get_current_bulk_ats_user),
    session: SQLAlchemyAsyncSession = Depends(get_async_session),
):
    """Return assignable placement/recruiting staff for candidate queues."""
    del current_user
    staff = await UserCRUDRepository(session).list_bulk_ats_staff()
    return [
        {"id": user.id, "email": user.email, "name": user.name, "role": user.role}
        for user in staff
    ]


@router.get("/batches/{batch_id}/calibration")
async def get_batch_calibration(
    batch_id: int,
    current_user: User = Depends(get_current_bulk_ats_user),
    session: SQLAlchemyAsyncSession = Depends(get_async_session),
):
    """Return auditable outcome/score aggregates for recruiter calibration."""
    repo = BulkATSCRUDRepository(session)
    await _get_authorized_batch(repo, batch_id=batch_id, current_user=current_user)
    candidates = await repo.list_candidates(batch_id=batch_id, limit=1000, sort="score")
    scored = [c for c in candidates if c.final_score is not None]
    outcomes: dict[str, int] = {}
    decisions: dict[str, int] = {}
    for candidate in candidates:
        outcome = candidate.interview_outcome or "not_recorded"
        outcomes[outcome] = outcomes.get(outcome, 0) + 1
        decision = candidate.reviewer_decision or "not_decided"
        decisions[decision] = decisions.get(decision, 0) + 1
    average = (
        (sum(c.final_score or 0 for c in scored) / len(scored)) if scored else None
    )
    hired = [
        c.final_score
        for c in candidates
        if c.interview_outcome == "hired" and c.final_score is not None
    ]
    rejected = [
        c.final_score
        for c in candidates
        if c.interview_outcome == "rejected" and c.final_score is not None
    ]
    return {
        "batchId": batch_id,
        "candidateCount": len(candidates),
        "scoredCount": len(scored),
        "averageScore": average,
        "outcomes": outcomes,
        "decisions": decisions,
        "hiredAverageScore": (sum(hired) / len(hired)) if hired else None,
        "rejectedAverageScore": (sum(rejected) / len(rejected)) if rejected else None,
        "calibrationNote": "Use these aggregates to inspect recruiter overrides and outcome patterns; they do not retrain scoring automatically.",
    }


@router.post("/candidates/{candidate_id}/interview-kit")
async def generate_interview_kit(
    candidate_id: int,
    current_user: User = Depends(get_current_bulk_ats_user),
    session: SQLAlchemyAsyncSession = Depends(get_async_session),
):
    """Create a deterministic, evidence-aware interview guide for human review."""
    repo = BulkATSCRUDRepository(session)
    candidate = await _get_authorized_candidate(
        repo, candidate_id=candidate_id, current_user=current_user
    )
    report = candidate.deterministic_report or {}
    scorecard = report.get("bulkAtsScorecard") if isinstance(report, dict) else {}
    scorecard = scorecard if isinstance(scorecard, dict) else {}
    category_scores = scorecard.get("categoryScores") or {}
    metrics = {
        "skills": "Ask the candidate to demonstrate the most important required capability with a concrete example.",
        "experience": "Ask how the candidate's most relevant responsibility maps to this role and what outcome they owned.",
        "projects": "Ask the candidate to walk through the strongest project, their contribution, trade-offs, and measurable result.",
        "education": "Confirm how the candidate's education or training supports the role's responsibilities.",
        "links": "Review one submitted work link and ask the candidate to explain authorship, decisions, and current status.",
    }
    questions = []
    for category, prompt in metrics.items():
        value = category_scores.get(category)
        if value is None or value < 70:
            questions.append(
                {
                    "category": category,
                    "question": prompt,
                    "reason": "Score or evidence gap needs human validation.",
                }
            )
    if not questions:
        questions.append(
            {
                "category": "verification",
                "question": "Which accomplishment best demonstrates readiness for this role, and what evidence can you share?",
                "reason": "Confirm the strongest evidence before advancing.",
            }
        )
    await repo.record_audit(
        action="interview_kit_generated",
        actor_id=current_user.id,
        batch_id=candidate.batch_id,
        candidate_id=candidate.id,
        metadata={"questionCount": len(questions)},
    )
    return {
        "candidateId": candidate.id,
        "questions": questions,
        "generatedAt": datetime.datetime.now(datetime.timezone.utc),
    }


@router.get("/google-drive/status")
async def get_google_drive_status(
    current_user: User = Depends(get_current_bulk_ats_user),
    session: SQLAlchemyAsyncSession = Depends(get_async_session),
):
    repo = BulkATSCRUDRepository(session)
    credential = await repo.get_drive_credential(user_id=current_user.id)
    configured = drive_oauth_is_configured()
    return {
        "configured": configured,
        "configurationErrors": [] if configured else drive_oauth_configuration_errors(),
        "connected": credential is not None,
        "googleEmail": credential.google_email if credential else None,
        "scopes": credential.scopes if credential else [],
        "lastUsedAt": credential.last_used_at if credential else None,
    }


@router.post("/google-drive/connect")
async def connect_google_drive(
    response: fastapi.Response,
    current_user: User = Depends(get_current_bulk_ats_user),
):
    if not drive_oauth_is_configured():
        raise HTTPException(
            status_code=503,
            detail="Google Drive OAuth is not configured on this deployment",
        )
    authorization_url, state = build_authorization_request(user_id=current_user.id)
    response.set_cookie(
        "bulk_ats_drive_oauth_state",
        state,
        max_age=settings.GOOGLE_DRIVE_OAUTH_STATE_MAX_AGE_SECONDS,
        httponly=True,
        secure=settings.GOOGLE_DRIVE_OAUTH_REDIRECT_URI.startswith("https://"),
        samesite="lax",
        path=f"{settings.API_PREFIX}/bulk-ats/google-drive",
    )
    return {"authorizationUrl": authorization_url}


@router.get("/google-drive/callback", include_in_schema=False)
async def google_drive_callback(
    request: fastapi.Request,
    state: str = "",
    code: str = "",
    error: str = "",
    session: SQLAlchemyAsyncSession = Depends(get_async_session),
):
    if error:
        return _drive_oauth_redirect(
            status="error", detail="Google Drive access was not approved"
        )
    if not state or not code:
        return _drive_oauth_redirect(
            status="error", detail="Google Drive callback was incomplete"
        )
    state_cookie = request.cookies.get("bulk_ats_drive_oauth_state", "")
    if not state_cookie or not secrets.compare_digest(state_cookie, state):
        return _drive_oauth_redirect(
            status="error", detail="Google Drive browser session did not match"
        )
    try:
        user_id = decode_state(state)
        user = await UserCRUDRepository(async_session=session).get_user_by_id(
            user_id=user_id
        )
        if not is_bulk_ats_user(user):
            return _drive_oauth_redirect(
                status="error", detail="Bulk ATS access is no longer available"
            )
        grant = await exchange_authorization_code(code=code)
        repo = BulkATSCRUDRepository(session)
        await repo.upsert_drive_credential(
            user_id=user.id,
            encrypted_refresh_token=encrypt_refresh_token(grant.refresh_token),
            google_email=grant.email,
            scopes=grant.scopes,
            key_id=settings.GOOGLE_DRIVE_TOKEN_ENCRYPTION_KEY_ID,
        )
        await repo.record_audit(
            action="google_drive_connected",
            actor_id=user.id,
            metadata={"scopes": grant.scopes},
        )
        return _drive_oauth_redirect(status="connected")
    except Exception as exc:
        logger.exception("Google Drive OAuth callback failed")
        return _drive_oauth_redirect(
            status="error", detail="Google Drive connection could not be completed"
        )


@router.delete("/google-drive/connection", status_code=204)
async def disconnect_google_drive(
    current_user: User = Depends(get_current_bulk_ats_user),
    session: SQLAlchemyAsyncSession = Depends(get_async_session),
):
    repo = BulkATSCRUDRepository(session)
    credential = await repo.get_drive_credential(user_id=current_user.id)
    if credential is None:
        return None
    try:
        await revoke_refresh_token(
            encrypted_refresh_token=credential.encrypted_refresh_token,
            key_id=credential.key_id,
        )
    except Exception:
        # Revocation is best effort: removing the local refresh token still
        # prevents this application from accessing Drive again.
        logger.warning(
            "Google Drive token revocation failed for user=%s", current_user.id
        )
    await repo.delete_drive_credential(user_id=current_user.id)
    await repo.record_audit(
        action="google_drive_disconnected", actor_id=current_user.id
    )
    return None


async def _get_led_team_ids(
    current_user: User,
    session: SQLAlchemyAsyncSession | None,
) -> set[int]:
    if session is None or not hasattr(session, "execute"):
        return set()
    user_id = getattr(current_user, "id", None)
    if not user_id:
        return set()
    memberships = await get_user_active_memberships(user_id, session)
    led_ids: set[int] = set()
    for item in memberships:
        member = (
            item[0]
            if isinstance(item, (tuple, list)) or hasattr(item, "__getitem__")
            else item
        )
        role = normalize_role(getattr(member, "access_role", ""))
        team_id = getattr(member, "team_id", None)
        if role in {"lead", "team lead", "manager"} and team_id:
            led_ids.add(int(team_id))
    return led_ids


async def _get_led_team_member_emails(
    led_team_ids: set[int],
    session: SQLAlchemyAsyncSession,
) -> set[str]:
    if not led_team_ids:
        return set()
    from src.models.db.team_member import TeamMember

    stmt = (
        sa.select(User.email)
        .join(TeamMember, TeamMember.user_id == User.id)
        .where(
            TeamMember.team_id.in_(list(led_team_ids)),
            TeamMember.status == "active",
        )
    )
    rows = (await session.execute(stmt)).scalars().all()
    return {str(e).strip().lower() for e in rows if e}


@router.get("/me")
async def get_bulk_ats_self(
    current_user: User = Depends(get_current_bulk_ats_user),
    session: SQLAlchemyAsyncSession = Depends(get_async_session),
):
    """Lets the frontend decide what to show (e.g. the staff-access admin tab)
    without duplicating the RBAC logic in get_current_bulk_ats_user client-side.
    Reaching this route at all already proves bulk-ats access; isAdmin and isSuperAdmin further
    distinguish who may grant/revoke access and take super-admin actions."""
    import shutil

    is_admin = is_admin_user(current_user)
    is_super_admin = is_super_admin_user(current_user)
    is_team_lead = False if is_admin else bool(await _get_led_team_ids(current_user, session))
    allowed_course_ids, allowed_cohort_ids, _ = await _resolve_user_bulk_ats_scope(
        current_user, session
    )

    return {
        "email": current_user.email,
        "name": current_user.name,
        "role": current_user.role or ("super_admin" if is_super_admin else ("admin" if is_admin else "user")),
        "isAdmin": is_admin,
        "isSuperAdmin": is_super_admin,
        "isTeamLead": is_team_lead,
        "canManageAccess": is_admin or is_team_lead,
        "allowedCourseIds": allowed_course_ids,
        "allowedCohortIds": allowed_cohort_ids,
        "canManagePlacementHandoff": True,
        "canReviewProgram": True,
        "supportsRecruiterTools": True,
        "jevConfigured": bool(settings.JEV_API_KEY),
        "deepseekConfigured": bool(settings.DEEPSEEK_API_KEY),
        "ocrEnabled": settings.BULK_ATS_OCR_ENABLED,
        "ocrAvailable": settings.BULK_ATS_OCR_ENABLED
        and shutil.which("tesseract") is not None,
        "malwareScannerConfigured": bool(settings.BULK_ATS_CLAMAV_HOST.strip()),
        "googleDriveOAuthConfigured": drive_oauth_is_configured(),
    }


class SetBulkATSRoleBody(pydantic.BaseModel):
    email: pydantic.EmailStr
    role: Literal["recruiter", "placement_staff", "program_staff"] | None = None
    course_ids: list[str | int] | None = pydantic.Field(
        default=None,
        validation_alias=pydantic.AliasChoices("courseIds", "course_ids"),
    )
    cohort_ids: list[int] | None = pydantic.Field(
        default=None,
        validation_alias=pydantic.AliasChoices("cohortIds", "cohort_ids"),
    )


def _serialize_bulk_ats_staff(user: User) -> dict:
    return {
        "email": user.email,
        "name": user.name,
        "role": user.role,
        "isAdmin": is_admin_user(user),
        "isSuperAdmin": is_super_admin_user(user),
        "courseIds": _normalize_course_ids(getattr(user, "bulk_ats_course_ids", None)),
        "cohortIds": _normalize_cohort_ids(getattr(user, "bulk_ats_cohort_ids", None)),
    }


@router.get("/admin/staff")
async def list_bulk_ats_staff(
    current_user: User = Depends(get_current_admin_user),
    session: SQLAlchemyAsyncSession = Depends(get_async_session),
):
    """Admin or Team Lead: who currently has Bulk ATS access.
    Admins see all staff; Team Leads see only active members of teams they lead."""
    is_admin = is_admin_user(current_user)
    led_team_ids = set() if is_admin else await _get_led_team_ids(current_user, session)
    if not is_admin and not led_team_ids:
        raise HTTPException(
            status_code=fastapi.status.HTTP_403_FORBIDDEN,
            detail="Administrator or team lead access required.",
        )
    user_repo = UserCRUDRepository(async_session=session)
    staff = await user_repo.list_bulk_ats_staff()
    if not is_admin:
        allowed_emails = await _get_led_team_member_emails(led_team_ids, session)
        staff = [
            u for u in staff if (u.email or "").strip().lower() in allowed_emails
        ]
    return [_serialize_bulk_ats_staff(u) for u in staff]


@router.post("/admin/staff")
async def set_bulk_ats_staff_role(
    payload: SetBulkATSRoleBody,
    current_user: User = Depends(get_current_admin_user),
    session: SQLAlchemyAsyncSession = Depends(get_async_session),
):
    is_admin = is_admin_user(current_user)
    led_team_ids = set() if is_admin else await _get_led_team_ids(current_user, session)
    if not is_admin and not led_team_ids:
        raise HTTPException(
            status_code=fastapi.status.HTTP_403_FORBIDDEN,
            detail="Administrator or team lead access required.",
        )
    from src.utilities.exceptions.database import EntityDoesNotExist

    user_repo = UserCRUDRepository(async_session=session)
    try:
        user = await user_repo.get_user_by_email(email=payload.email)
    except EntityDoesNotExist:
        raise HTTPException(
            status_code=404,
            detail="No Samvaad Saathi account exists for this email yet",
        )
    if not is_admin:
        if is_admin_user(user) or is_super_admin_user(user):
            raise HTTPException(
                status_code=fastapi.status.HTTP_403_FORBIDDEN,
                detail="Only administrators can modify administrator access.",
            )
        allowed_emails = await _get_led_team_member_emails(led_team_ids, session)
        if (user.email or "").strip().lower() not in allowed_emails:
            raise HTTPException(
                status_code=fastapi.status.HTTP_403_FORBIDDEN,
                detail="You can only manage Bulk ATS access for members of teams you lead.",
            )
    normalized_course_ids = (
        _normalize_course_ids(payload.course_ids)
        if payload.course_ids is not None
        else None
    )
    normalized_cohort_ids = (
        _normalize_cohort_ids(payload.cohort_ids)
        if payload.cohort_ids is not None
        else None
    )
    user = await user_repo.set_bulk_ats_role(
        email=user.email,
        role=payload.role,
        course_ids=normalized_course_ids,
        cohort_ids=normalized_cohort_ids,
    )
    return _serialize_bulk_ats_staff(user)


class UpsertCourseDefaultJDBody(pydantic.BaseModel):
    course_name: str | None = pydantic.Field(
        default=None,
        max_length=200,
        validation_alias=pydantic.AliasChoices("courseName", "course_name"),
    )
    job_description: str = pydantic.Field(
        ...,
        min_length=50,
        max_length=12000,
        validation_alias=pydantic.AliasChoices("jobDescription", "job_description"),
    )
    filename: str | None = pydantic.Field(default=None, max_length=255)
    required_skills: list[str] | str | None = pydantic.Field(
        default=None,
        validation_alias=pydantic.AliasChoices("requiredSkills", "required_skills"),
    )
    preferred_skills: list[str] | str | None = pydantic.Field(
        default=None,
        validation_alias=pydantic.AliasChoices("preferredSkills", "preferred_skills"),
    )


class CreateCourseJDChangeRequestBody(pydantic.BaseModel):
    course_name: str | None = pydantic.Field(
        default=None,
        max_length=200,
        validation_alias=pydantic.AliasChoices("courseName", "course_name"),
    )
    reason: str = pydantic.Field(..., min_length=5, max_length=1000)
    proposed_description: str | None = pydantic.Field(
        default=None,
        max_length=12000,
        validation_alias=pydantic.AliasChoices(
            "proposedDescription", "proposed_description"
        ),
    )


class ResolveCourseJDChangeRequestBody(pydantic.BaseModel):
    status: Literal["access_granted", "approved", "rejected"]
    resolution_note: str | None = pydantic.Field(
        default=None,
        max_length=1000,
        validation_alias=pydantic.AliasChoices("resolutionNote", "resolution_note"),
    )


def _serialize_course_default_jd(record: BulkATSCourseDefaultJD) -> dict:
    return {
        "courseId": record.course_id,
        "courseName": record.course_name,
        "jobDescription": record.job_description,
        "filename": record.filename,
        "requiredSkills": list(getattr(record, "required_skills", None) or []),
        "preferredSkills": list(getattr(record, "preferred_skills", None) or []),
        "updatedByName": record.updated_by_name,
        "updatedByEmail": record.updated_by_email,
        "updatedAt": record.updated_at.isoformat() if record.updated_at else None,
    }


def _serialize_course_jd_request(record: BulkATSCourseJDChangeRequest) -> dict:
    return {
        "id": str(record.id),
        "courseId": record.course_id,
        "courseName": record.course_name,
        "requestedByName": record.requested_by_name,
        "requestedByEmail": record.requested_by_email,
        "reason": record.reason,
        "proposedDescription": record.proposed_description,
        "status": record.status,
        "createdAt": record.created_at.isoformat() if record.created_at else None,
        "resolvedAt": record.resolved_at.isoformat() if record.resolved_at else None,
        "resolvedByName": record.resolved_by_name,
        "resolutionNote": record.resolution_note,
    }


async def _require_team_lead_for_jd(
    current_user: User, session: SQLAlchemyAsyncSession
) -> None:
    if is_super_admin_user(current_user):
        return
    if is_admin_user(current_user):
        raise HTTPException(
            status_code=fastapi.status.HTTP_403_FORBIDDEN,
            detail="Only a Super Admin or Team Lead can upload or edit default course job descriptions.",
        )
    led_team_ids = await _get_led_team_ids(current_user, session)
    if not led_team_ids:
        raise HTTPException(
            status_code=fastapi.status.HTTP_403_FORBIDDEN,
            detail="Only a Super Admin or Team Lead can upload or edit default course job descriptions.",
        )


async def _is_team_lead_for_jd(
    current_user: User, session: SQLAlchemyAsyncSession
) -> bool:
    if is_super_admin_user(current_user):
        return True
    if is_admin_user(current_user):
        return False
    return bool(await _get_led_team_ids(current_user, session))


async def _emit_jd_notifications(
    session: SQLAlchemyAsyncSession,
    *,
    recipient_ids: set[int],
    kind: str,
    title: str,
    body: str,
    course_id: str,
) -> None:
    if not recipient_ids or not hasattr(session, "add") or not hasattr(session, "commit"):
        return
    try:
        for rid in recipient_ids:
            session.add(
                Notification(
                    recipient_id=rid,
                    kind=kind,
                    title=title[:160],
                    body=body,
                    href="/dashboard/samvaad/opportunities?tab=courses",
                    related_type="bulk_ats_course_jd",
                    metadata={"course_id": str(course_id)},
                )
            )
        await session.commit()
    except Exception:
        logger.exception("Failed to create JD notification (%s)", kind)


async def _get_team_lead_recipient_ids(
    session: SQLAlchemyAsyncSession, *, exclude_user_id: int | None
) -> set[int]:
    if not hasattr(session, "execute"):
        return set()
    from src.models.db.team_member import TeamMember

    result = await session.execute(
        sa.select(TeamMember.user_id, TeamMember.access_role).where(
            TeamMember.status == "active",
            TeamMember.user_id.is_not(None),
        )
    )
    rows = result.all() if hasattr(result, "all") else []
    if not isinstance(rows, (list, tuple)):
        return set()
    ids: set[int] = set()
    for uid, access_role in rows:
        if uid and uid != exclude_user_id and normalize_role(access_role or "") in {
            "lead",
            "team lead",
            "manager",
        }:
            ids.add(int(uid))
    return ids


async def _get_course_member_recipient_ids(
    session: SQLAlchemyAsyncSession,
    *,
    course_id: str,
    exclude_user_id: int | None,
) -> set[int]:
    if not hasattr(session, "execute"):
        return set()
    from src.models.db.team_member import TeamMember

    ids: set[int] = set()
    norm_course = str(course_id)

    user_stmt = sa.select(User.id, User.bulk_ats_course_ids, User.role).where(
        sa.or_(
            User.bulk_ats_course_ids.is_not(None),
            User.role.in_(["program_staff", "placement_staff", "recruiter"]),
        )
    )
    if exclude_user_id is not None:
        user_stmt = user_stmt.where(User.id != exclude_user_id)
    user_res = await session.execute(user_stmt)
    user_rows = user_res.all() if hasattr(user_res, "all") else []
    if isinstance(user_rows, (list, tuple)):
        for uid, course_ids, role in user_rows:
            if not uid or uid == exclude_user_id:
                continue
            if isinstance(course_ids, list) and norm_course in [
                str(c) for c in course_ids
            ]:
                ids.add(int(uid))
            elif role in {"program_staff", "placement_staff", "recruiter"} and not course_ids:
                ids.add(int(uid))

    tm_stmt = sa.select(TeamMember.user_id, TeamMember.course_ids).where(
        TeamMember.status == "active",
        TeamMember.user_id.is_not(None),
        TeamMember.course_ids.is_not(None),
    )
    if exclude_user_id is not None:
        tm_stmt = tm_stmt.where(TeamMember.user_id != exclude_user_id)
    tm_res = await session.execute(tm_stmt)
    tm_rows = tm_res.all() if hasattr(tm_res, "all") else []
    if isinstance(tm_rows, (list, tuple)):
        for uid, course_ids in tm_rows:
            if not uid or uid == exclude_user_id:
                continue
            if isinstance(course_ids, list) and norm_course in [
                str(c) for c in course_ids
            ]:
                ids.add(int(uid))

    return ids


@router.get("/course-descriptions")
async def list_course_default_descriptions(
    current_user: User = Depends(get_current_bulk_ats_user),
    session: SQLAlchemyAsyncSession = Depends(get_async_session),
):
    allowed_course_ids, _ = _user_bulk_ats_scope(current_user)
    repo = BulkATSCRUDRepository(session)
    records = await repo.list_course_default_jds(
        course_ids=allowed_course_ids or None
    )
    return [_serialize_course_default_jd(r) for r in records]


@router.put("/courses/{course_id}/default-description")
async def upsert_course_default_description(
    course_id: str,
    payload: UpsertCourseDefaultJDBody,
    current_user: User = Depends(get_current_bulk_ats_user),
    session: SQLAlchemyAsyncSession = Depends(get_async_session),
):
    normalized_course_id = _normalize_course_id(course_id)
    if not normalized_course_id:
        raise HTTPException(status_code=400, detail="course_id is required")
    allowed_course_ids, _ = _user_bulk_ats_scope(current_user)
    if allowed_course_ids and normalized_course_id not in allowed_course_ids:
        raise HTTPException(
            status_code=403,
            detail="Selected course is outside your assigned course scope.",
        )
    repo = BulkATSCRUDRepository(session)
    is_team_lead = await _is_team_lead_for_jd(current_user, session)
    active_grant = None
    if not is_team_lead:
        get_grant_fn = getattr(repo, "get_active_granted_jd_request", None)
        active_grant = (
            await get_grant_fn(
                course_id=normalized_course_id, user_id=current_user.id
            )
            if callable(get_grant_fn)
            else None
        )
        if active_grant is None:
            raise HTTPException(
                status_code=fastapi.status.HTTP_403_FORBIDDEN,
                detail="Only a Team Lead (or a member granted one-time edit access) can update this job description.",
            )
    cleaned_jd = payload.job_description.strip()
    if len(cleaned_jd) < 50:
        raise HTTPException(
            status_code=400,
            detail="Job description must be at least 50 characters.",
        )
    def _normalize_skill_list(raw: list[str] | str | None) -> list[str] | None:
        if raw is None:
            return None
        if isinstance(raw, str):
            return _parse_skills(raw)
        return [s.strip() for s in raw if isinstance(s, str) and s.strip()]

    update_filename = "filename" in payload.model_fields_set
    upsert_kwargs: dict[str, Any] = {
        "course_id": normalized_course_id,
        "course_name": payload.course_name.strip() if payload.course_name else None,
        "job_description": cleaned_jd,
        "filename": payload.filename.strip() if payload.filename else None,
        "required_skills": _normalize_skill_list(payload.required_skills),
        "preferred_skills": _normalize_skill_list(payload.preferred_skills),
        "updated_by": current_user.id,
        "updated_by_name": current_user.name or current_user.email,
        "updated_by_email": current_user.email,
    }
    if not update_filename:
        upsert_kwargs["update_filename"] = False
    record = await repo.upsert_course_default_jd(**upsert_kwargs)
    if active_grant is not None:
        resolve_fn = getattr(repo, "resolve_course_jd_request", None)
        if callable(resolve_fn):
            await resolve_fn(
                record=active_grant,
                status="approved",
                resolved_by=getattr(active_grant, "resolved_by", None),
                resolved_by_name=getattr(active_grant, "resolved_by_name", None),
                resolution_note="Updated using one-time edit access",
            )
    course_label = (
        record.course_name or payload.course_name or f"Course #{normalized_course_id}"
    )
    actor_name = current_user.name or current_user.email or "Team member"
    member_ids = await _get_course_member_recipient_ids(
        session, course_id=normalized_course_id, exclude_user_id=current_user.id
    )
    await _emit_jd_notifications(
        session,
        recipient_ids=member_ids,
        kind="bulk_ats_jd_updated",
        title=f"{course_label} job description updated",
        body=f"{actor_name} updated the default job description for {course_label}.",
        course_id=normalized_course_id,
    )
    return _serialize_course_default_jd(record)


@router.get("/course-descriptions/requests")
async def list_course_jd_change_requests(
    course_id: Optional[str] = None,
    current_user: User = Depends(get_current_bulk_ats_user),
    session: SQLAlchemyAsyncSession = Depends(get_async_session),
):
    allowed_course_ids, _ = _user_bulk_ats_scope(current_user)
    normalized_course_id = _normalize_course_id(course_id)
    if (
        normalized_course_id
        and allowed_course_ids
        and normalized_course_id not in allowed_course_ids
    ):
        raise HTTPException(
            status_code=403,
            detail="Selected course is outside your assigned course scope.",
        )
    repo = BulkATSCRUDRepository(session)
    records = await repo.list_course_jd_requests(
        course_id=normalized_course_id,
        course_ids=allowed_course_ids or None,
    )
    return [_serialize_course_jd_request(r) for r in records]


@router.post("/courses/{course_id}/description-requests", status_code=201)
async def create_course_jd_change_request(
    course_id: str,
    payload: CreateCourseJDChangeRequestBody,
    current_user: User = Depends(get_current_bulk_ats_user),
    session: SQLAlchemyAsyncSession = Depends(get_async_session),
):
    normalized_course_id = _normalize_course_id(course_id)
    if not normalized_course_id:
        raise HTTPException(status_code=400, detail="course_id is required")
    allowed_course_ids, _ = _user_bulk_ats_scope(current_user)
    if allowed_course_ids and normalized_course_id not in allowed_course_ids:
        raise HTTPException(
            status_code=403,
            detail="Selected course is outside your assigned course scope.",
        )
    cleaned_reason = payload.reason.strip()
    if len(cleaned_reason) < 5:
        raise HTTPException(
            status_code=400, detail="Please provide a brief reason (5+ chars)."
        )
    repo = BulkATSCRUDRepository(session)
    record = await repo.create_course_jd_request(
        course_id=normalized_course_id,
        course_name=payload.course_name.strip() if payload.course_name else None,
        requested_by=current_user.id,
        requested_by_name=current_user.name or current_user.email or "Program Team Member",
        requested_by_email=current_user.email or "",
        reason=cleaned_reason,
        proposed_description=(
            payload.proposed_description.strip()
            if payload.proposed_description and payload.proposed_description.strip()
            else None
        ),
    )
    course_label = (
        record.course_name or payload.course_name or f"Course #{normalized_course_id}"
    )
    lead_ids = await _get_team_lead_recipient_ids(
        session, exclude_user_id=current_user.id
    )
    await _emit_jd_notifications(
        session,
        recipient_ids=lead_ids,
        kind="bulk_ats_jd_change_request",
        title=f"JD edit requested for {course_label}",
        body=f"{record.requested_by_name} requested access to update the job description: {cleaned_reason}",
        course_id=normalized_course_id,
    )
    if getattr(current_user, "id", None):
        await _emit_jd_notifications(
            session,
            recipient_ids={int(current_user.id)},
            kind="bulk_ats_jd_request_submitted",
            title=f"JD request sent for {course_label} (Pending)",
            body=f"Your request is pending Team Lead review: {cleaned_reason}",
            course_id=normalized_course_id,
        )
    return _serialize_course_jd_request(record)


@router.patch("/description-requests/{request_id}")
async def resolve_course_jd_change_request(
    request_id: int,
    payload: ResolveCourseJDChangeRequestBody,
    current_user: User = Depends(get_current_bulk_ats_user),
    session: SQLAlchemyAsyncSession = Depends(get_async_session),
):
    await _require_team_lead_for_jd(current_user, session)
    repo = BulkATSCRUDRepository(session)
    record = await repo.get_course_jd_request(request_id=request_id)
    if record is None:
        raise HTTPException(status_code=404, detail="JD change request not found")
    if getattr(record, "status", None) != "pending":
        raise HTTPException(
            status_code=409,
            detail="This JD change request has already been resolved.",
        )
    if not is_admin_user(current_user):
        allowed_course_ids, _, _ = await _resolve_user_bulk_ats_scope(
            current_user, session
        )
        if (
            allowed_course_ids
            and _normalize_course_id(getattr(record, "course_id", None))
            not in allowed_course_ids
        ):
            raise HTTPException(
                status_code=403,
                detail="Selected course is outside your assigned course scope.",
            )
    updated = await repo.resolve_course_jd_request(
        record=record,
        status=payload.status,
        resolved_by=current_user.id,
        resolved_by_name=current_user.name or current_user.email or "Team Lead",
        resolution_note=(
            payload.resolution_note.strip() if payload.resolution_note else None
        ),
    )
    if getattr(record, "requested_by", None):
        course_label = record.course_name or f"Course #{record.course_id}"
        lead_name = current_user.name or current_user.email or "Team Lead"
        if payload.status == "access_granted":
            await _emit_jd_notifications(
                session,
                recipient_ids={int(record.requested_by)},
                kind="bulk_ats_jd_access_granted",
                title=f"You got access to update {course_label} JD",
                body=f"{lead_name} granted you one-time access to update the job description for {course_label}.",
                course_id=record.course_id,
            )
        elif payload.status == "approved":
            await _emit_jd_notifications(
                session,
                recipient_ids={int(record.requested_by)},
                kind="bulk_ats_jd_request_approved",
                title=f"JD request approved for {course_label}",
                body=f"{lead_name} approved your job description change request for {course_label}.",
                course_id=record.course_id,
            )
        elif payload.status == "rejected":
            await _emit_jd_notifications(
                session,
                recipient_ids={int(record.requested_by)},
                kind="bulk_ats_jd_request_rejected",
                title=f"JD request rejected for {course_label}",
                body=f"{lead_name} rejected your job description change request for {course_label}.",
                course_id=record.course_id,
            )
    return _serialize_course_jd_request(updated)
