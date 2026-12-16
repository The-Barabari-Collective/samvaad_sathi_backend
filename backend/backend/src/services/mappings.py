from __future__ import annotations

# Change: Extracted TRACK_TO_CATEGORY mapping from analytics service into this dedicated mappings module.
# Why it was made: Decouples static role/domain category mappings from core analytics logic, keeping
# service classes clean and making track additions/updates maintainable in one place.
TRACK_TO_CATEGORY: dict[str, list[str]] = {
    "it": [
        "full stack developer",
        "javascript developer",
        "react developer",
        "node js developer",
        "express js developer",
        "ui developer",
        "developer",
        "frontend developer",
        "backend developer",
        "software engineer",
        "web developer",
        "devops engineer",
        "cloud engineer",
        "qa engineer",
        "software developer",
    ],
    "design": [
        "ui/ux",
        "ui/ux designer",
        "product designer",
        "product desigmer",
        "non-tech: ui/ux designer",
        "non-tech: product desigmer",
        "non-tech: ui/ux",
        "graphic designer",
    ],
    "data": [
        "data analyst",
        "data analystics",
        "data analysis",
        "data scientist",
        "data engineer",
        "machine learning engineer",
        "business intelligence",
    ],
    "sales": [
        "sales",
        "sales executive",
        "sales representative",
        "business development",
        "account executive",
        "inside sales",
    ],
    "marketing": [
        "marketing",
        "digital marketing",
        "marketing specialist",
        "seo specialist",
        "content marketing",
        "growth marketing",
        "social media marketing",
    ],
    "hr": [
        "hr",
        "human resources",
        "hr executive",
        "talent acquisition",
        "technical recruiter",
        "hr manager",
        "hr generalist",
    ],
    "operations": [
        "operations",
        "operations manager",
        "operations associate",
        "supply chain",
        "logistics",
        "business operations",
    ],
}

VALID_DOMAINS: frozenset[str] = frozenset(TRACK_TO_CATEGORY.keys())


def parse_assigned_domains(raw: str | None) -> list[str]:
    """Parse a comma-separated TeamMember.domain string into ordered, valid lowercase domain keys.

    Legacy team-type values (e.g. 'program', 'placement') that are not in VALID_DOMAINS are ignored
    so they do not accidentally lock a user out of all role categories.
    """
    if not raw or not isinstance(raw, str):
        return []
    seen: set[str] = set()
    result: list[str] = []
    for part in raw.split(","):
        cleaned = part.strip().lower()
        if cleaned in VALID_DOMAINS and cleaned not in seen:
            seen.add(cleaned)
            result.append(cleaned)
    return result


