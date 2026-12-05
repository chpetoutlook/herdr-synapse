"""Frontmatter schema, validation, and tag conventions for synapse-kms."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import date
from typing import List, Optional, Tuple, Dict, Any


# ──────────────────────────────────────────────────────────────────────
# Tag Conventions
# ──────────────────────────────────────────────────────────────────────

TAG_PREFIXES: Dict[str, List[str]] = {
    "type": ["plan:", "decision:", "ref:", "runbook:", "onboard:", "charter:"],
    "status": ["status:active", "status:archived", "status:draft"],
    "domain": ["domain:beads", "domain:dolt", "domain:sync", "domain:kb", "domain:git", "domain:work"],
    "priority": ["priority:high", "priority:medium", "priority:low"],
    "component": ["comp:kb", "comp:beads", "comp:sync", "comp:work", "comp:board", "comp:charter"],
    "phase": ["phase:1", "phase:2", "phase:3", "phase:4", "phase:5"],
}

VALID_STATUSES = {"active", "archived", "draft"}
REQUIRED_FIELDS = ["title", "tags", "status", "owner", "created", "updated"]

# Regex for valid tag format: prefix:value or standalone
TAG_REGEX = re.compile(r"^[a-z]+:[a-z0-9_-]+$|^[a-z][a-z0-9_-]*$")


def validate_tags(tags: List[str]) -> Tuple[bool, List[str]]:
    """Validate tags against conventions.

    Returns (is_valid, list_of_errors).
    """
    errors: List[str] = []

    if not isinstance(tags, list):
        return False, ["tags must be a list"]

    for tag in tags:
        if not isinstance(tag, str):
            errors.append(f"tag must be string: {tag!r}")
            continue

        # Check format
        if not TAG_REGEX.match(tag):
            errors.append(f"invalid tag format: {tag!r} (expected prefix:value or lowercase)")

    # Check for duplicate tags (case-insensitive)
    seen = set()
    for tag in tags:
        tag_lower = tag.lower()
        if tag_lower in seen:
            errors.append(f"duplicate tag: {tag}")
        seen.add(tag_lower)

    return len(errors) == 0, errors


def validate_frontmatter(fm: Dict[str, Any]) -> Tuple[bool, List[str]]:
    """Validate frontmatter dictionary.

    Returns (is_valid, list_of_errors).
    """
    errors: List[str] = []

    if not isinstance(fm, dict):
        return False, ["frontmatter must be a dictionary"]

    # Required fields
    for field_name in REQUIRED_FIELDS:
        if field_name not in fm:
            errors.append(f"missing required field: {field_name}")
        elif not fm[field_name] and field_name != "tags":  # tags can be empty list
            errors.append(f"empty required field: {field_name}")

    # Status validation
    if "status" in fm and fm["status"] not in VALID_STATUSES:
        errors.append(f"invalid status: {fm['status']!r} (must be one of {sorted(VALID_STATUSES)})")

    # Tags validation
    if "tags" in fm:
        valid, tag_errors = validate_tags(fm["tags"])
        if not valid:
            errors.extend(tag_errors)

    # Date format validation (YYYY-MM-DD)
    date_fields = ["created", "updated"]
    for df in date_fields:
        if df in fm and fm[df]:
            try:
                date.fromisoformat(str(fm[df]))
            except ValueError:
                errors.append(f"invalid date format for {df}: {fm[df]!r} (expected YYYY-MM-DD)")

    return len(errors) == 0, errors


# ──────────────────────────────────────────────────────────────────────
# Data Classes
# ──────────────────────────────────────────────────────────────────────

@dataclass
class Frontmatter:
    """Parsed and validated document frontmatter."""

    title: str
    tags: List[str] = field(default_factory=list)
    status: str = "active"          # active | archived | draft
    owner: str = ""
    created: str = ""               # ISO date (YYYY-MM-DD)
    updated: str = ""               # ISO date (YYYY-MM-DD), auto-updated on write

    # Extra fields (preserved but not validated)
    extra: Dict[str, Any] = field(default_factory=dict)

    def __post_init__(self):
        # Ensure tags is a list
        if self.tags is None:
            self.tags = []

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "Frontmatter":
        """Create Frontmatter from dict, preserving extra fields."""
        known = {"title", "tags", "status", "owner", "created", "updated"}
        extra = {k: v for k, v in data.items() if k not in known}
        return cls(
            title=data.get("title", ""),
            tags=data.get("tags", []) or [],
            status=data.get("status", "active"),
            owner=data.get("owner", ""),
            created=data.get("created", ""),
            updated=data.get("updated", ""),
            extra=extra,
        )

    def to_dict(self) -> Dict[str, Any]:
        """Convert to dictionary for YAML serialization."""
        result = {
            "title": self.title,
            "tags": self.tags,
            "status": self.status,
            "owner": self.owner,
            "created": self.created,
            "updated": self.updated,
        }
        result.update(self.extra)
        return result

    def validate(self) -> Tuple[bool, List[str]]:
        """Validate this Frontmatter instance."""
        return validate_frontmatter(self.to_dict())


@dataclass
class DocRef:
    """Lightweight document reference for search/list results."""

    path: str
    title: str
    tags: List[str]
    status: str
    owner: str


@dataclass
class SearchResult:
    """Search result with snippet and score."""

    path: str
    title: str
    snippet: str
    score: float
    tags: List[str]


@dataclass
class Version:
    """Git commit version info."""

    commit_hash: str
    author: str
    date: str
    message: str
    files: List[str]


@dataclass
class BlameResult:
    """Line-by-line blame result."""

    path: str
    lines: List[Tuple[str, str, str]]  # (line_num, author, content)


# ──────────────────────────────────────────────────────────────────────
# Helpers
# ──────────────────────────────────────────────────────────────────────

def today_iso() -> str:
    """Return today's date as ISO string (YYYY-MM-DD)."""
    return date.today().isoformat()


def normalize_tag(tag: str) -> str:
    """Normalize tag to lowercase."""
    return tag.strip().lower()


def extract_tag_category(tag: str) -> Optional[str]:
    """Extract category from prefixed tag (e.g., 'plan:tier3' -> 'plan')."""
    if ":" in tag:
        return tag.split(":", 1)[0]
    return None