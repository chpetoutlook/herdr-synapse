"""Task types and role-fillable assignment (the item_type design, W-222 onward).

A task type is a closed, versioned vocabulary the team owns
(``<team>/task-types.json``). A work item carries a type and a fill
requirement: who may claim it (anyone, or a role list, optionally narrowed to a
team). This module is the registry half - loading, validating and seeding.

Design of record:
    Coordination/beads/features/item_type/design/index.md
"""
from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional

from herdr_team import store
from herdr_team.errors import EXIT_REFUSED, HerdrTeamError

REGISTRY_NAME = "task-types.json"
REGISTRY_VERSION = 1
#: A fill made only of these is meaningless after the 2026-12-13 role
#: consolidation - most seats hold it - so it is refused.
GENERIC_FILL_ROLES = frozenset({"organizer"})

#: The shared default. Specific roles per type; ``organizer`` never stands alone.
DEFAULT_TYPES: Dict[str, Dict[str, Any]] = {
    "build": {"description": "implement something", "roles": ["builder"]},
    "fix": {"description": "repair a defect", "roles": ["builder", "analysis"]},
    "review": {"description": "judge work", "roles": ["lead", "plan", "manager", "analysis", "advisor", "organizer"]},
    "analysis": {"description": "investigate", "roles": ["analysis", "researcher", "plan"]},
    "docs": {"description": "write documentation", "roles": ["organizer", "analysis"]},
    "ops": {"description": "operate the system", "roles": ["executor", "supervisor", "manager"]},
    "design": {"description": "produce a design", "roles": ["plan", "analysis", "lead"]},
    "verify": {"description": "independent check", "roles": ["analysis", "lead", "plan", "organizer"]},
}


class TaskTypeError(HerdrTeamError):
    """A registry refusal. The code is the stable name the CLI reports."""

    def __init__(self, code: str, message: str, details: Optional[Dict[str, Any]] = None) -> None:
        super().__init__(code, message, EXIT_REFUSED, details or {})


def registry_path(team_paths: Any) -> Path:
    return Path(team_paths.root) / REGISTRY_NAME


def load_registry(team_paths: Any) -> Dict[str, Dict[str, Any]]:
    """The team's types; ``{}`` when there is no registry.

    A registry that EXISTS but cannot be read fails closed (a corrupt file is
    not an empty one). A missing file means the team has not adopted types yet.
    """
    path = registry_path(team_paths)
    if not path.is_file():
        return {}
    try:
        doc = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as err:
        raise TaskTypeError("task_registry_corrupt",
                            "{} is unreadable: {}".format(path, err), {"path": os.fspath(path)})
    types = doc.get("types") if isinstance(doc, dict) else None
    if not isinstance(types, dict) or not all(isinstance(v, dict) for v in types.values()):
        raise TaskTypeError("task_registry_corrupt",
                            "{} has no valid types map".format(path), {"path": os.fspath(path)})
    return types


def validate_type(team_paths: Any, name: str) -> Dict[str, Any]:
    """The type's entry, or ``work_unknown_type`` (a missing registry has no types)."""
    types = load_registry(team_paths)
    entry = types.get(str(name))
    if not isinstance(entry, dict):
        raise TaskTypeError("work_unknown_type",
                            "{} is not a task type of this team (known: {})".format(
                                name, ", ".join(sorted(types)) or "none"),
                            {"type": name, "known": sorted(types)})
    return entry


def validate_fill(entry: Dict[str, Any], roles: Iterable[str]) -> List[str]:
    """The roles, cleaned - each named by the type, and not generic-only."""
    named = [str(r) for r in (entry.get("roles") or [])]
    wanted = [str(r) for r in roles if str(r)]
    if not wanted:
        raise TaskTypeError("work_fill_empty", "a role fill needs at least one role")
    unknown = [r for r in wanted if r not in named]
    if unknown:
        raise TaskTypeError("work_fill_role_unknown",
                            "{} is not a role of this type (its roles: {})".format(
                                ", ".join(unknown), ", ".join(named) or "none"),
                            {"roles": unknown, "type_roles": named})
    if set(wanted) <= GENERIC_FILL_ROLES:
        raise TaskTypeError("work_fill_role_generic",
                            "{} alone is too generic to route work after the role consolidation; "
                            "name a specific role".format(", ".join(sorted(GENERIC_FILL_ROLES))),
                            {"roles": wanted})
    return wanted


def seed_registry(team_paths: Any, force: bool = False, types: Optional[Dict[str, Dict[str, Any]]] = None) -> Path:
    """Write the shared default registry (never over an existing one unless forced)."""
    path = registry_path(team_paths)
    if path.exists() and not force:
        return path
    path.parent.mkdir(parents=True, exist_ok=True)
    store.write_json(path, {"v": REGISTRY_VERSION, "types": types or DEFAULT_TYPES})
    return path
