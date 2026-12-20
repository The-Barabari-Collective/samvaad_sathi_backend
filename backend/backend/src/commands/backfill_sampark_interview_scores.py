"""Backfill AI assessment and released human interview scores to Sampark Saathi.

Posts each completed AI assessment (never mock interviews) and released human
interview to Sampark with ``X-Backfill: true`` so Sampark stores the scores
without triggering student notifications.

Run from ``backend/backend``::

    python -m src.commands.backfill_sampark_interview_scores --dry-run
    python -m src.commands.backfill_sampark_interview_scores
"""

from __future__ import annotations

import argparse
import asyncio
import uuid
from dataclasses import dataclass, field
from typing import Awaitable, Callable

from src.services.barabari_integration import (
    PermanentCallbackError,
    extract_ai_assessment_scores,
    extract_human_scorecard_pct,
    submit_interview_score_to_barabari,
)


@dataclass(frozen=True)
class InterviewScoreItem:
    student_id: str
    interview_id: int
    interview_mode: str  # "assessment" | "human"
    overall_score: int | None
    knowledge_score: int | None = None
    speech_score: int | None = None
    result: str | None = None
    target_role: str | None = None
    completed_at: str | None = None


@dataclass
class BackfillReport:
    total_found: int = 0
    sent: int = 0
    refused: int = 0
    failed: int = 0
    failures: list[str] = field(default_factory=list)

    def lines(self, dry_run: bool) -> list[str]:
        out = [f"interview scores found:     {self.total_found}"]
        if not dry_run:
            out += [
                f"stored in Sampark:          {self.sent}",
                f"refused by Sampark (4xx):   {self.refused}",
                f"failed (retry later):       {self.failed}",
            ]
        return out


PostFn = Callable[[InterviewScoreItem, str], Awaitable[None]]


async def run(
    items: list[InterviewScoreItem],
    post: PostFn,
    *,
    dry_run: bool,
    per_second: float = 5.0,
) -> BackfillReport:
    report = BackfillReport(total_found=len(items))
    if dry_run:
        return report
    for item in items:
        try:
            await post(item, f"backfill-{uuid.uuid4()}")
            report.sent += 1
        except PermanentCallbackError:
            report.refused += 1
        except Exception:  # noqa: BLE001 - counted and reported; run continues
            report.failed += 1
            report.failures.append(f"{item.interview_mode}:{item.interview_id}")
        if per_second > 0:
            await asyncio.sleep(1 / per_second)
    return report


async def _fetch_items() -> list[InterviewScoreItem]:
    import sqlalchemy as sa
    from src.models.db.human_interview import HumanInterview
    from src.models.db.human_scorecard import HumanScorecard
    from src.models.db.interview import Interview
    from src.models.db.job_profile import JobProfile
    from src.models.db.summary_report import SummaryReport
    from src.models.db.user import User
    from src.repository.database import async_db

    items: list[InterviewScoreItem] = []
    async with async_db.get_session() as session:
        ai_rows = (
            await session.execute(
                sa.select(Interview, User.student_id, SummaryReport.report_json, JobProfile.job_name)
                .join(User, User.id == Interview.user_id)
                .join(SummaryReport, SummaryReport.interview_id == Interview.id)
                .outerjoin(JobProfile, JobProfile.id == Interview.job_profile_id)
                .where(
                    Interview.interview_mode == "assessment",
                    Interview.status == "completed",
                    User.student_id.is_not(None),
                    User.student_id != "",
                )
                .order_by(Interview.id.asc())
            )
        ).all()
        for interview, sid, report_json, job_name in ai_rows:
            overall, knowledge, speech = extract_ai_assessment_scores(report_json)
            if overall is None or not sid:
                continue
            completed = interview.completed_at or interview.created_at
            items.append(
                InterviewScoreItem(
                    student_id=sid.strip(),
                    interview_id=interview.id,
                    interview_mode="assessment",
                    overall_score=overall,
                    knowledge_score=knowledge,
                    speech_score=speech,
                    target_role=job_name or interview.track,
                    completed_at=completed.isoformat() if completed else None,
                )
            )

        human_rows = (
            await session.execute(
                sa.select(HumanInterview, User.student_id, HumanScorecard)
                .join(User, User.id == HumanInterview.student_id)
                .outerjoin(HumanScorecard, HumanScorecard.appointment_id == HumanInterview.id)
                .where(
                    HumanInterview.result_released_at.is_not(None),
                    User.student_id.is_not(None),
                    User.student_id != "",
                )
                .order_by(HumanInterview.id.asc())
            )
        ).all()
        for row, sid, card in human_rows:
            if not sid:
                continue
            completed = row.result_released_at or row.ends_at
            items.append(
                InterviewScoreItem(
                    student_id=sid.strip(),
                    interview_id=row.id,
                    interview_mode="human",
                    overall_score=extract_human_scorecard_pct(card),
                    result=row.result,
                    target_role=row.role_name or row.title,
                    completed_at=completed.isoformat() if completed else None,
                )
            )
    return items


async def _post(item: InterviewScoreItem, request_id: str) -> None:
    await submit_interview_score_to_barabari(
        student_id=item.student_id,
        interview_id=item.interview_id,
        interview_mode=item.interview_mode,
        overall_score=item.overall_score,
        knowledge_score=item.knowledge_score,
        speech_score=item.speech_score,
        result=item.result,
        target_role=item.target_role,
        completed_at=item.completed_at,
        request_id=request_id,
        backfill=True,
        event_id=f"backfill-{item.interview_mode}-{item.interview_id}",
    )


async def main_async(dry_run: bool, per_second: float) -> int:
    items = await _fetch_items()
    report = await run(items, _post, dry_run=dry_run, per_second=per_second)
    for line in report.lines(dry_run):
        print(line)
    return 0 if report.failed == 0 else 1


def main() -> int:
    parser = argparse.ArgumentParser(description="Backfill interview scores to Sampark Saathi.")
    parser.add_argument("--dry-run", action="store_true", help="Count records without posting.")
    parser.add_argument("--per-second", type=float, default=5.0, help="Rate limit (requests/sec).")
    args = parser.parse_args()
    return asyncio.run(main_async(args.dry_run, args.per_second))


if __name__ == "__main__":
    raise SystemExit(main())
