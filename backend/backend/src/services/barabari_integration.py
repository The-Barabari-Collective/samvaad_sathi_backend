"""Callback to Barabari's resume-score endpoint.

Runs as an arq background job (see src/worker/tasks.py), never inline in the
request path, so it never blocks or fails the caller's request if Barabari's
side is down. Raises on failure so arq's built-in retry can act on it - the
caller enqueues the job and moves on; arq's own logging covers final,
after-retries failures."""

import logging

import httpx

from src.config.manager import settings

logger = logging.getLogger(__name__)

RESUME_SCORE_PATH = "/samvaad-saathi/v1/resume-score"
INTERVIEW_SCORE_PATH = "/samvaad-saathi/v1/interview-score"


class PermanentCallbackError(Exception):
    """Sampark rejected the request in a way retrying cannot fix (for example 400 or 404)."""


def verify_sampark_integration_configuration() -> None:
    """Fail at startup, naming what is missing, when the Sampark callbacks cannot work.

    Without this, a missing setting made every resume-score callback return early with a log
    line, so scores never reached Sampark and nobody noticed (platform audit F18). Local work
    and tests opt out with SAMPARK_INTEGRATION_ENABLED=False.
    """
    if not getattr(settings, "SAMPARK_INTEGRATION_ENABLED", True):
        logger.warning("Sampark integration is off (SAMPARK_INTEGRATION_ENABLED=False): resume scores will not be sent")
        return
    missing = [
        name
        for name in ("SAMPARK_SAATHI_BASE_URL", "SAMPARK_SAATHI_API_KEY")
        if not str(getattr(settings, name, "") or "").strip()
    ]
    if missing:
        raise RuntimeError(
            "Sampark integration is on but not configured: set "
            + ", ".join(missing)
            + ". Without them no resume score reaches Sampark. For local work only, set "
            "SAMPARK_INTEGRATION_ENABLED=False."
        )


def is_permanent_status(status_code: int) -> bool:
    """4xx means the request itself is wrong; retrying will not help. 408 and 429 are the exceptions."""
    return 400 <= status_code < 500 and status_code not in (408, 429)


def batches_connection() -> tuple[str, str]:
    """(base URL, service key) for the batch list and batch-choice calls to Sampark.

    SAMPARK_BATCHES_* when set, otherwise the SAMPARK_SAATHI_* pair the resume-score callback uses.
    Each is chosen separately, so a key can be shared while the address differs."""
    base = (settings.SAMPARK_BATCHES_BASE_URL or settings.SAMPARK_SAATHI_BASE_URL or "").strip().rstrip("/")
    key = (settings.SAMPARK_BATCHES_API_KEY or settings.SAMPARK_SAATHI_API_KEY or "").strip()
    return base, key


async def submit_resume_score_to_barabari(
    student_id: str,
    resume_score: int,
    request_id: str,
    target_role: str | None = None,
    backfill: bool = False,
    event_id: str | None = None,
) -> None:
    """Posts a resume score to Sampark. backfill=True asks Sampark to store it without messaging."""
    api_key = settings.SAMPARK_SAATHI_API_KEY
    base_url = settings.SAMPARK_SAATHI_BASE_URL

    if not api_key or not base_url:
        if not getattr(settings, "SAMPARK_INTEGRATION_ENABLED", True):
            return
        # Startup refuses this configuration; reaching here means settings changed at runtime.
        # Raise so the job is retried and shows up as failed, instead of being skipped silently.
        raise RuntimeError("SAMPARK_SAATHI_API_KEY/BASE_URL not configured")

    try:
        async with httpx.AsyncClient(timeout=10.0) as client:
            response = await client.post(
                f"{base_url}{RESUME_SCORE_PATH}",
                headers={
                    "SAMVAAD-SAATHI-API-KEY": api_key,
                    "requestId": request_id,
                    **({"X-Backfill": "true"} if backfill else {}),
                },
                json={
                    "studentUniqueId": student_id,
                    "resumeScore": resume_score,
                    "targetRole": target_role,
                    # Same on every retry of this evaluation, so Sampark applies it once
                    # (contracts/resume-score v1).
                    **({"eventId": event_id} if event_id else {}),
                },
            )
            response.raise_for_status()
            logger.info(
                "RequestId: %s | Resume score submitted to Barabari for student: %s",
                request_id, student_id,
            )
    except httpx.HTTPStatusError as exc:
        if is_permanent_status(exc.response.status_code):
            raise PermanentCallbackError(
                f"Sampark refused the resume score for student {student_id}: HTTP {exc.response.status_code}"
            ) from exc
        logger.warning(
            "RequestId: %s | Resume score for student %s not accepted yet (HTTP %s); will retry",
            request_id, student_id, exc.response.status_code,
        )
        raise
    except Exception:
        logger.exception(
            "RequestId: %s | Failed to submit resume score to Barabari for student: %s (will retry via arq if attempts remain)",
            request_id, student_id,
        )
        raise


BATCH_CHOICE_PATH = "/samvaad-saathi/v1/batch-choice"


async def submit_batch_choice_to_sampark(email: str, batch_key: str, request_id: str) -> None:
    """Tell Sampark which batch a learner chose, so its own records can follow.

    Runs as an arq job, never inline, so a Sampark outage can never fail the learner's choice.
    A learner who is not in Sampark is an ordinary answer (200), not a failure, so it is not
    retried. Anything else (a network error, a non-2xx reply) raises so arq retries."""
    base_url, api_key = batches_connection()
    if not api_key or not base_url:
        if not getattr(settings, "SAMPARK_INTEGRATION_ENABLED", True):
            return
        raise RuntimeError("Sampark batches connection not configured (SAMPARK_BATCHES_* or SAMPARK_SAATHI_*)")
    async with httpx.AsyncClient(timeout=10.0) as client:
        response = await client.post(
            f"{base_url}{BATCH_CHOICE_PATH}",
            headers={"SAMVAAD-SAATHI-API-KEY": api_key, "requestId": request_id},
            json={"email": email, "batchKey": batch_key},
        )
    if is_permanent_status(response.status_code):
        raise PermanentCallbackError(f"Sampark refused the batch choice: HTTP {response.status_code}")
    response.raise_for_status()
    outcome = (response.json() or {}).get("data") or {}
    logger.info(
        "RequestId: %s | Sampark batch choice for batch %s: recorded=%s reason=%s",
        request_id, batch_key, outcome.get("recorded"), outcome.get("reason"),
    )


def _to_score_int(value: object) -> int | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return max(0, min(100, int(round(value))))


def extract_ai_assessment_scores(
    report_json: dict | None,
) -> tuple[int | None, int | None, int | None]:
    """Return (overall, knowledge, speech) percentages (0-100) from a summary report."""
    if not isinstance(report_json, dict):
        return None, None, None
    summary = report_json.get("overallScoreSummary") or report_json.get("scoreSummary") or {}
    if not isinstance(summary, dict):
        return None, None, None
    knowledge_block = summary.get("knowledgeCompetence") or {}
    speech_block = summary.get("speechStructure") or summary.get("speechAndStructure") or {}
    knowledge = _to_score_int(
        knowledge_block.get("averagePct")
        if knowledge_block.get("averagePct") is not None
        else knowledge_block.get("percentage")
    )
    speech = _to_score_int(
        speech_block.get("averagePct")
        if speech_block.get("averagePct") is not None
        else speech_block.get("percentage")
    )
    parts = [p for p in (knowledge, speech) if p is not None]
    overall = round(sum(parts) / len(parts)) if parts else None
    return overall, knowledge, speech


def extract_human_scorecard_pct(card: object | None) -> int | None:
    """Compute a 0-100 percentage from a HumanScorecard's answers (preferred) or criteria."""
    if card is None:
        return None
    answers = getattr(card, "answers", None) or []
    scale = getattr(card, "scale", None) or 7
    answer_scores = [
        a["score"]
        for a in answers
        if isinstance(a, dict)
        and isinstance(a.get("score"), (int, float))
        and not isinstance(a.get("score"), bool)
    ]
    if answer_scores and isinstance(scale, (int, float)) and scale > 0:
        avg = sum(answer_scores) / len(answer_scores)
        return max(0, min(100, int(round((avg / scale) * 100))))
    criteria = getattr(card, "criteria", None) or []
    criteria_scores = [
        c["score"]
        for c in criteria
        if isinstance(c, dict)
        and isinstance(c.get("score"), (int, float))
        and not isinstance(c.get("score"), bool)
    ]
    if criteria_scores:
        avg = sum(criteria_scores) / len(criteria_scores)
        return max(0, min(100, int(round((avg / 5.0) * 100))))
    return None


async def submit_interview_score_to_barabari(
    *,
    student_id: str,
    interview_id: int,
    interview_mode: str,
    request_id: str,
    overall_score: int | None = None,
    knowledge_score: int | None = None,
    speech_score: int | None = None,
    result: str | None = None,
    target_role: str | None = None,
    completed_at: str | None = None,
    backfill: bool = False,
    event_id: str | None = None,
) -> None:
    """Posts an AI assessment or human interview score to Sampark Saathi.

    Mock interviews must never be passed here. Raises on transient failures so
    arq's retry mechanism handles delivery without blocking API requests.
    """
    if not getattr(settings, "SAMPARK_INTERVIEW_SCORE_CALLBACK_ENABLED", False):
        logger.debug(
            "Skipping interview-score callback for %s (SAMPARK_INTERVIEW_SCORE_CALLBACK_ENABLED=False)",
            student_id,
        )
        return

    api_key = settings.SAMPARK_SAATHI_API_KEY
    base_url = settings.SAMPARK_SAATHI_BASE_URL

    if not api_key or not base_url:
        if not getattr(settings, "SAMPARK_INTEGRATION_ENABLED", True):
            return
        raise RuntimeError("SAMPARK_SAATHI_API_KEY/BASE_URL not configured")

    payload: dict[str, object] = {
        "studentUniqueId": student_id,
        "interviewId": interview_id,
        "interviewMode": interview_mode,
        "overallScore": overall_score,
        "knowledgeScore": knowledge_score,
        "speechScore": speech_score,
        "result": result,
        "targetRole": target_role,
        "completedAt": completed_at,
        **({"eventId": event_id} if event_id else {}),
    }

    try:
        async with httpx.AsyncClient(timeout=10.0) as client:
            response = await client.post(
                f"{base_url}{INTERVIEW_SCORE_PATH}",
                headers={
                    "SAMVAAD-SAATHI-API-KEY": api_key,
                    "requestId": request_id,
                    **({"X-Backfill": "true"} if backfill else {}),
                },
                json=payload,
            )
            response.raise_for_status()
            logger.info(
                "RequestId: %s | Interview score (%s:%s) submitted to Barabari for student: %s",
                request_id, interview_mode, interview_id, student_id,
            )
    except httpx.HTTPStatusError as exc:
        if is_permanent_status(exc.response.status_code):
            raise PermanentCallbackError(
                f"Sampark refused the interview score for student {student_id}: HTTP {exc.response.status_code}"
            ) from exc
        logger.warning(
            "RequestId: %s | Interview score for student %s not accepted yet (HTTP %s); will retry",
            request_id, student_id, exc.response.status_code,
        )
        raise
    except Exception:
        logger.exception(
            "RequestId: %s | Failed to submit interview score to Barabari for student: %s (will retry via arq if attempts remain)",
            request_id, student_id,
        )
        raise


async def enqueue_ai_interview_score(
    session,
    interview,
    report_json: dict | None,
    *,
    student_unique_id: str | None = None,
    target_role: str | None = None,
    request_id: str | None = None,
) -> bool:
    """Enqueue an AI assessment score callback to Sampark. Never sends mock interviews."""
    import uuid
    import sqlalchemy as sa
    from src.models.db.job_profile import JobProfile
    from src.models.db.user import User
    from src.services.result_release import withheld
    from src.worker.queue import enqueue_job

    if not getattr(settings, "SAMPARK_INTERVIEW_SCORE_CALLBACK_ENABLED", False):
        return False

    if getattr(interview, "interview_mode", None) != "assessment" or withheld(interview):
        return False

    overall, knowledge, speech = extract_ai_assessment_scores(report_json)
    if overall is None:
        return False

    sid = (student_unique_id or "").strip()
    if not sid:
        sid = (
            await session.execute(sa.select(User.student_id).where(User.id == interview.user_id))
        ).scalar_one_or_none() or ""
        sid = sid.strip()
    if not sid:
        return False

    role = target_role
    if not role and getattr(interview, "job_profile_id", None):
        role = (
            await session.execute(
                sa.select(JobProfile.job_name).where(JobProfile.id == interview.job_profile_id)
            )
        ).scalar_one_or_none()
    role = role or getattr(interview, "track", None)

    completed = getattr(interview, "completed_at", None) or getattr(interview, "created_at", None)
    completed_iso = completed.isoformat() if completed is not None else None
    event_id = str(uuid.uuid4())
    return await enqueue_job(
        "submit_interview_score_task",
        student_id=sid,
        interview_id=interview.id,
        interview_mode="assessment",
        overall_score=overall,
        knowledge_score=knowledge,
        speech_score=speech,
        target_role=role,
        completed_at=completed_iso,
        request_id=request_id or f"assessment-{interview.id}",
        event_id=event_id,
    )


async def enqueue_human_interview_score(
    session,
    row,
    card: object | None = None,
    *,
    student_unique_id: str | None = None,
    request_id: str | None = None,
) -> bool:
    """Enqueue a released human interview score/result callback to Sampark."""
    import uuid
    import sqlalchemy as sa
    from src.models.db.user import User
    from src.worker.queue import enqueue_job

    if not getattr(settings, "SAMPARK_INTERVIEW_SCORE_CALLBACK_ENABLED", False):
        return False

    if getattr(row, "result_released_at", None) is None:
        return False

    sid = (student_unique_id or "").strip()
    if not sid:
        sid = (
            await session.execute(sa.select(User.student_id).where(User.id == row.student_id))
        ).scalar_one_or_none() or ""
        sid = sid.strip()
    if not sid:
        return False

    overall = extract_human_scorecard_pct(card)
    completed = row.result_released_at or getattr(row, "ends_at", None)
    completed_iso = completed.isoformat() if completed is not None else None
    role = getattr(row, "role_name", None) or getattr(row, "title", None)
    event_id = str(uuid.uuid4())
    return await enqueue_job(
        "submit_interview_score_task",
        student_id=sid,
        interview_id=row.id,
        interview_mode="human",
        overall_score=overall,
        result=getattr(row, "result", None),
        target_role=role,
        completed_at=completed_iso,
        request_id=request_id or f"human-{row.id}",
        event_id=event_id,
    )
