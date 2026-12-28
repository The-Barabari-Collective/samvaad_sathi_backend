"""Placement Score Cards read API: AI assessments + released human interviews (no mock interviews)."""

from __future__ import annotations

import datetime as dt
from typing import Literal

import fastapi
import sqlalchemy as sa

from src.api.dependencies.admin import get_current_admin_user, is_admin_user, normalize_role
from src.api.dependencies.session import get_async_session
from src.api.routes.bulk_ats_handoff import who_is
from src.models.db.ai_resume_analysis import AIResumeAnalysis
from src.models.db.cohort import Cohort, CohortMember
from src.models.db.human_interview import HumanInterview
from src.models.db.human_scorecard import HumanScorecard
from src.models.db.interview import Interview
from src.models.db.job_profile import JobProfile
from src.models.db.student_placement import StudentPlacement
from src.models.db.summary_report import SummaryReport
from src.models.db.user import User
from src.services.barabari_integration import (
    extract_ai_assessment_scores,
    extract_human_scorecard_pct,
)
from src.services.people import student_only
from src.services.result_release import withheld

router = fastapi.APIRouter(prefix="/v2/placement", tags=["placement-score-cards"])

_EXTRA_PLACEMENT_ROLES = {"placement com", "placement_com"}


async def _require_placement_reader(user, session) -> None:
    if is_admin_user(user):
        return
    role = normalize_role(getattr(user, "_token_role", "") or getattr(user, "role", ""))
    if role in _EXTRA_PLACEMENT_ROLES:
        return
    who = await who_is(user, session)
    if who.placement:
        return
    raise fastapi.HTTPException(403, "Placement team access is required.")


def _iso(value: dt.datetime | None) -> str | None:
    return value.isoformat() if value is not None else None


def _extract_score_block(block: object) -> dict | None:
    if not isinstance(block, dict):
        return None
    raw_criteria = block.get("criteria") or block.get("breakdown")
    percentage = block.get("percentage") if block.get("percentage") is not None else block.get("averagePct")
    average = block.get("average") if block.get("average") is not None else block.get("average5pt")
    max_average = block.get("maxAverage") if block.get("maxAverage") is not None else (5.0 if average is not None else None)
    return {
        "score": block.get("score"),
        "maxScore": block.get("maxScore"),
        "average": average,
        "maxAverage": max_average,
        "percentage": percentage,
        "criteria": {
            str(k): v
            for k, v in raw_criteria.items()
            if isinstance(v, (int, float)) and not isinstance(v, bool)
        }
        if isinstance(raw_criteria, dict)
        else {},
    }


def _join_text_or_list(value: object) -> str | None:
    if isinstance(value, str):
        return value.strip() or None
    if isinstance(value, list):
        items = [str(v).strip() for v in value if isinstance(v, str) and v.strip()]
        return " ".join(items) if items else None
    return None


def _extract_student_report(report_json: dict | None) -> dict | None:
    if not isinstance(report_json, dict):
        return None
    fluency = report_json.get("speechFluencyFeedback")
    if not isinstance(fluency, dict):
        legacy_fluency = (report_json.get("overallFeedback") or {}).get("speechFluency")
        fluency = legacy_fluency if isinstance(legacy_fluency, dict) else None
    rec = report_json.get("recommendedPractice")
    tip = report_json.get("finalTip")
    candidate = report_json.get("candidateInfo") or {}
    evidence_summary = report_json.get("evidenceSummary")
    uncertainty_notice = report_json.get("uncertaintyNotice")
    raw_summary = report_json.get("overallScoreSummary") or report_json.get("scoreSummary")
    score_summary = None
    if isinstance(raw_summary, dict):
        knowledge_block = _extract_score_block(raw_summary.get("knowledgeCompetence"))
        speech_block = _extract_score_block(
            raw_summary.get("speechAndStructure") or raw_summary.get("speechStructure")
        )
        if knowledge_block or speech_block:
            score_summary = {
                "knowledgeCompetence": knowledge_block,
                "speechAndStructure": speech_block,
            }
    raw_steps = report_json.get("nextSteps") or []
    next_steps = [
        s.get("title") if isinstance(s, dict) else str(s)
        for s in raw_steps
        if s
    ]
    questions = []
    for q in report_json.get("questionAnalysis") or []:
        if not isinstance(q, dict):
            continue
        fb = q.get("feedback") or {}
        if isinstance(fb, dict) and "knowledgeRelated" in fb and isinstance(fb["knowledgeRelated"], dict):
            fb = fb["knowledgeRelated"]
        ev = q.get("evidence") or {}
        questions.append({
            "id": q.get("id"),
            "type": q.get("type"),
            "question": q.get("question"),
            "transcript": q.get("transcript"),
            "strengths": _join_text_or_list(fb.get("strengths")) if isinstance(fb, dict) else None,
            "areasOfImprovement": _join_text_or_list(fb.get("areasOfImprovement")) if isinstance(fb, dict) else None,
            "evidenceStatus": ev.get("status") if isinstance(ev, dict) else None,
            "evidenceObservation": ev.get("observation") if isinstance(ev, dict) else None,
        })
    if not any((score_summary, fluency, rec, tip, next_steps, questions, evidence_summary, uncertainty_notice)):
        return None
    return {
        "duration": candidate.get("duration") if isinstance(candidate, dict) else None,
        "reportStatus": report_json.get("reportStatus"),
        "uncertaintyNotice": uncertainty_notice if isinstance(uncertainty_notice, str) else None,
        "evidenceSummary": {
            "confidence": evidence_summary.get("confidence"),
            "statusMessage": evidence_summary.get("statusMessage"),
            "evaluatedAnswers": evidence_summary.get("evaluatedAnswers"),
            "totalQuestions": evidence_summary.get("totalQuestions"),
            "coveragePercentage": evidence_summary.get("coveragePercentage"),
        }
        if isinstance(evidence_summary, dict)
        else None,
        "scoreSummary": score_summary,
        "speechFluency": {
            "ratingTitle": fluency.get("ratingTitle"),
            "ratingDescription": fluency.get("ratingDescription"),
            "strengths": _join_text_or_list(fluency.get("strengths")),
            "areasOfImprovement": _join_text_or_list(fluency.get("areasOfImprovement")),
        }
        if isinstance(fluency, dict)
        else None,
        "recommendedPractice": {
            "title": rec.get("title"),
            "description": rec.get("description"),
            "reason": rec.get("reason"),
        }
        if isinstance(rec, dict)
        else None,
        "nextSteps": [s for s in next_steps if s],
        "finalTip": {
            "title": tip.get("title"),
            "description": tip.get("description"),
        }
        if isinstance(tip, dict)
        else None,
        "questions": questions,
    }


@router.get("/score-cards")
async def list_placement_score_cards(
    response: fastapi.Response,
    search: str | None = fastapi.Query(default=None, max_length=120),
    mode: Literal["all", "assessment", "human", "resume"] = fastapi.Query(default="all"),
    min_score: int | None = fastapi.Query(default=None, ge=0, le=100),
    sort: Literal["highest", "latest", "name"] = fastapi.Query(default="highest"),
    page: int = fastapi.Query(default=1, ge=1),
    page_size: int = fastapi.Query(default=25, ge=1, le=100),
    student_id: int | None = fastapi.Query(default=None, ge=1),
    include_reports: bool = fastapi.Query(default=False),
    user=fastapi.Depends(get_current_admin_user),
    session=fastapi.Depends(get_async_session),
):
    """Return students' AI assessment and released human interview scores for Placement Team."""
    response.headers["Cache-Control"] = "no-store"
    await _require_placement_reader(user, session)

    students_by_id: dict[int, dict] = {}

    def ensure_student(u: User) -> dict:
        entry = students_by_id.get(u.id)
        if entry is None:
            entry = {
                "studentId": u.id,
                "studentUniqueId": u.student_id,
                "name": u.name or u.email or f"Student #{u.id}",
                "email": u.email,
                "college": u.university,
                "degree": u.degree,
                "targetPosition": u.target_position,
                "courses": [str(c) for c in (getattr(u, "enrolled_course_ids", None) or []) if c],
                "batches": [],
                "latestAssessment": None,
                "latestHuman": None,
                "latestResume": None,
                "assessments": [],
                "humanInterviews": [],
                "assessmentCount": 0,
                "humanCount": 0,
                "aiScore": None,
                "humanScore": None,
                "interviewScore": None,
                "resumeScore": None,
                "samvaadScore": None,
                "samvaadScoreComplete": False,
                "bestScore": None,
                "latestAt": None,
            }
            students_by_id[u.id] = entry
        return entry

    ai_where = [
        Interview.interview_mode == "assessment",
        Interview.status == "completed",
        student_only(),
    ]
    if student_id is not None:
        ai_where.append(User.id == student_id)

    ai_rows = (
        await session.execute(
            sa.select(Interview, User, SummaryReport.report_json, JobProfile.job_name)
            .join(User, User.id == Interview.user_id)
            .join(SummaryReport, SummaryReport.interview_id == Interview.id)
            .outerjoin(JobProfile, JobProfile.id == Interview.job_profile_id)
            .where(*ai_where)
            .order_by(Interview.completed_at.desc().nullslast(), Interview.id.desc())
        )
    ).all()

    for interview, student, report_json, job_name in ai_rows:
        if withheld(interview):
            continue
        overall, knowledge, speech = extract_ai_assessment_scores(report_json)
        if overall is None:
            continue
        entry = ensure_student(student)
        entry["assessmentCount"] += 1
        completed = interview.completed_at or interview.created_at
        assessment_item = {
            "interviewId": interview.id,
            "overallScore": overall,
            "knowledgeScore": knowledge,
            "speechScore": speech,
            "level": interview.difficulty,
            "roleName": job_name or interview.track,
            "completedAt": _iso(completed),
            "studentReport": _extract_student_report(report_json) if include_reports else None,
        }
        entry["assessments"].append(assessment_item)
        if entry["latestAssessment"] is None:
            entry["latestAssessment"] = assessment_item
        if entry["aiScore"] is None or overall > entry["aiScore"]:
            entry["aiScore"] = overall
        if entry["interviewScore"] is None or overall > entry["interviewScore"]:
            entry["interviewScore"] = overall
        if entry["bestScore"] is None or overall > entry["bestScore"]:
            entry["bestScore"] = overall
        if completed and (entry["latestAt"] is None or completed > entry["latestAt"]):
            entry["latestAt"] = completed

    human_where = [
        HumanInterview.result_released_at.is_not(None),
        student_only(),
    ]
    if student_id is not None:
        human_where.append(User.id == student_id)

    human_rows = (
        await session.execute(
            sa.select(HumanInterview, User, HumanScorecard)
            .join(User, User.id == HumanInterview.student_id)
            .outerjoin(HumanScorecard, HumanScorecard.appointment_id == HumanInterview.id)
            .where(*human_where)
            .order_by(HumanInterview.result_released_at.desc(), HumanInterview.id.desc())
        )
    ).all()

    for row, student, card in human_rows:
        overall = extract_human_scorecard_pct(card)
        entry = ensure_student(student)
        entry["humanCount"] += 1
        completed = row.result_released_at or row.ends_at
        human_item = {
            "appointmentId": row.id,
            "overallScore": overall,
            "result": row.result,
            "roleName": row.role_name or row.title,
            "completedAt": _iso(completed),
        }
        entry["humanInterviews"].append(human_item)
        if entry["latestHuman"] is None:
            entry["latestHuman"] = human_item
        if overall is not None and (entry["humanScore"] is None or overall > entry["humanScore"]):
            entry["humanScore"] = overall
        if overall is not None and (entry["interviewScore"] is None or overall > entry["interviewScore"]):
            entry["interviewScore"] = overall
        if overall is not None and (entry["bestScore"] is None or overall > entry["bestScore"]):
            entry["bestScore"] = overall
        if completed and (entry["latestAt"] is None or completed > entry["latestAt"]):
            entry["latestAt"] = completed

    resume_where = [student_only()]
    if student_id is not None:
        resume_where.append(User.id == student_id)

    resume_rows = (
        await session.execute(
            sa.select(AIResumeAnalysis, User)
            .join(User, User.id == AIResumeAnalysis.user_id)
            .where(*resume_where)
            .order_by(AIResumeAnalysis.id.desc())
        )
    ).all()

    for resume_row, student in resume_rows:
        result_json = resume_row.analysis_result or {}
        raw_score = result_json.get("atsScore") if isinstance(result_json, dict) else None
        if isinstance(raw_score, bool) or not isinstance(raw_score, (int, float)):
            continue
        score = max(0, min(100, int(round(raw_score))))
        entry = ensure_student(student)
        if entry["latestResume"] is None:
            created = getattr(resume_row, "created_at", None)
            entry["latestResume"] = {
                "analysisId": resume_row.id,
                "score": score,
                "targetRole": resume_row.target_role,
                "analyzedAt": _iso(created),
            }
            entry["resumeScore"] = score
            if created and (entry["latestAt"] is None or created > entry["latestAt"]):
                entry["latestAt"] = created

    all_items = list(students_by_id.values())
    if all_items:
        student_ids = list(students_by_id.keys())
        placement_rows = (
            await session.execute(
                sa.select(StudentPlacement).where(
                    StudentPlacement.student_id.in_(student_ids),
                    StudentPlacement.ended_at.is_(None),
                )
            )
        ).scalars().all()
        for sp in placement_rows:
            entry = students_by_id.get(sp.student_id)
            if entry is None:
                continue
            if sp.course_id and sp.course_name:
                entry["courses"] = [
                    sp.course_name if c == sp.course_id else c for c in entry["courses"]
                ]
            course_label = sp.course_name or sp.course_id
            if course_label and course_label not in entry["courses"]:
                entry["courses"].append(course_label)
            if sp.batch_name and sp.batch_name not in entry["batches"]:
                entry["batches"].append(sp.batch_name)

        cohort_rows = (
            await session.execute(
                sa.select(CohortMember.student_id, Cohort.name, Cohort.course_id)
                .join(Cohort, Cohort.id == CohortMember.cohort_id)
                .where(
                    CohortMember.student_id.in_(student_ids),
                    Cohort.archived_at.is_(None),
                )
            )
        ).all()
        for sid, cohort_name, cohort_course_id in cohort_rows:
            entry = students_by_id.get(sid)
            if entry is None:
                continue
            if cohort_name and cohort_name not in entry["batches"]:
                entry["batches"].append(cohort_name)
            if cohort_course_id and not entry["courses"]:
                entry["courses"].append(cohort_course_id)

        for entry in all_items:
            entry["courses"] = list(dict.fromkeys(c for c in entry["courses"] if c))
            entry["batches"] = list(dict.fromkeys(b for b in entry["batches"] if b))

    for entry in all_items:
        ai_score = entry["aiScore"]
        human_score = entry["humanScore"]
        resume_score = entry["resumeScore"]
        if ai_score is not None or human_score is not None or resume_score is not None:
            entry["samvaadScore"] = round(
                0.30 * (ai_score or 0)
                + 0.20 * (human_score or 0)
                + 0.50 * (resume_score or 0)
            )
            entry["samvaadScoreComplete"] = (
                ai_score is not None
                and human_score is not None
                and resume_score is not None
            )
        entry["bestScore"] = entry["samvaadScore"]

    summary = {
        "totalStudents": len(all_items),
        "withAssessment": sum(1 for i in all_items if i["latestAssessment"] is not None),
        "withHuman": sum(1 for i in all_items if i["latestHuman"] is not None),
        "withResume": sum(1 for i in all_items if i["latestResume"] is not None),
        "highPerformers": sum(
            1
            for i in all_items
            if i["samvaadScoreComplete"]
            and i["samvaadScore"] is not None
            and i["samvaadScore"] >= 75
        ),
    }

    filtered = all_items
    if mode == "assessment":
        filtered = [i for i in filtered if i["latestAssessment"] is not None]
    elif mode == "human":
        filtered = [i for i in filtered if i["latestHuman"] is not None]
    elif mode == "resume":
        filtered = [i for i in filtered if i["latestResume"] is not None]

    if min_score is not None:
        filtered = [
            i for i in filtered if i["bestScore"] is not None and i["bestScore"] >= min_score
        ]

    if search and search.strip():
        q = search.strip().lower()
        filtered = [
            i
            for i in filtered
            if any(
                q in str(v).lower()
                for v in (
                    i["name"],
                    i["email"],
                    i["studentUniqueId"],
                    i["college"],
                    (i["latestAssessment"] or {}).get("roleName"),
                    (i["latestHuman"] or {}).get("roleName"),
                )
                if v
            )
        ]

    if sort == "name":
        filtered.sort(key=lambda i: (i["name"] or "").lower())
    elif sort == "latest":
        min_dt = dt.datetime.min.replace(tzinfo=dt.timezone.utc)
        filtered.sort(key=lambda i: i["latestAt"] or min_dt, reverse=True)
    else:
        filtered.sort(
            key=lambda i: (
                i["samvaadScoreComplete"],
                i["bestScore"] is not None,
                i["bestScore"] or -1,
            ),
            reverse=True,
        )

    total = len(filtered)
    start = (page - 1) * page_size
    page_items = filtered[start : start + page_size]
    for item in page_items:
        item["latestAt"] = _iso(item["latestAt"])

    return {
        "summary": summary,
        "items": page_items,
        "total": total,
        "page": page,
        "pageSize": page_size,
    }
