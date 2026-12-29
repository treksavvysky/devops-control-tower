"""Read back an uncertain draft. No command here may publish a change."""

from __future__ import annotations

import json
import re
import subprocess
from typing import Any, Dict, Optional

PROBES = 3
FIELDS = (
    "url,body,state,isDraft,isCrossRepository,headRepository,headRepositoryOwner,"
    "baseRefName,headRefName,headRefOid"
)


def branch_for(issue: str, task_id: str) -> str:
    return f"claude/dct-{issue.lower()}-{task_id[:8]}"


def valid_url(slug: str, url: Any) -> bool:
    return isinstance(url, str) and bool(
        re.fullmatch(rf"https://github\.com/{re.escape(slug)}/pull/[1-9][0-9]*", url)
    )


def valid_intent(
    intent: Any, task_id: str, entry: Dict[str, Any], repos: Dict[str, Any]
) -> bool:
    slug = entry.get("repo")
    issue = entry.get("issue")
    return (
        isinstance(intent, dict)
        and isinstance(slug, str)
        and slug in repos
        and isinstance(issue, str)
        and intent.get("repo") == slug
        and intent.get("task") == task_id
        and intent.get("branch") == branch_for(issue, task_id)
        and isinstance(intent.get("base"), str)
        and bool(intent["base"].strip())
        and isinstance(intent.get("head"), str)
        and bool(re.fullmatch("[a-f0-9]{40}", intent["head"]))
        and type(intent.get("probes")) is int
        and 0 <= intent["probes"] < PROBES
    )


def unique_fields(pairs: list[tuple[str, Any]]) -> Dict[str, Any]:
    data = dict(pairs)
    if len(data) != len(pairs):
        raise ValueError("duplicate draft field")
    return data


def lookup(intent: Dict[str, Any], header: str) -> Optional[str]:
    """Require a unique same-repository draft with the full task and commit."""
    slug = intent["repo"]
    try:
        result = subprocess.run(
            ["gh", "pr", "list", "--repo", slug, "--head", intent["branch"]]
            + ["--state", "all", "--limit", "2", "--json", FIELDS],
            timeout=5,
            capture_output=True,
            text=True,
        )
        if result.returncode != 0:
            return None
        rows = json.loads(result.stdout, object_pairs_hook=unique_fields)
    except (ValueError, OSError, subprocess.SubprocessError):
        return None
    if not isinstance(rows, list) or len(rows) != 1 or not isinstance(rows[0], dict):
        return None
    pr = rows[0]
    repo = pr.get("headRepository")
    owner = pr.get("headRepositoryOwner")
    if (
        valid_url(slug, pr.get("url"))
        and pr.get("state") == "OPEN"
        and pr.get("isDraft") is True
        and pr.get("isCrossRepository") is False
        and pr.get("baseRefName") == intent["base"]
        and pr.get("headRefName") == intent["branch"]
        and pr.get("headRefOid") == intent["head"]
        and isinstance(repo, dict)
        and repo.get("nameWithOwner") == slug
        and isinstance(owner, dict)
        and owner.get("login") == slug.split("/")[0]
        and isinstance(pr.get("body"), str)
        and pr["body"].splitlines()[:1] == [header]
    ):
        return pr["url"]
    return None
