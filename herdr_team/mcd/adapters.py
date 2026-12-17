"""MCD L1 - read-only adapters: the real Beads and Synapse snapshots (W-291).

The macro layer observes; it never writes into a team system (MCD-INV-22).
Both adapters produce the snapshot shape the federation registers:

    {"schema": "mcd.snapshot/1", "system": "beads"|"synapse", "instance",
     "team", "taken_at", "illustrative": false, "items": [...]}

Each item carries ``id``, ``title``, ``status``, ``owner``, ``brief``, ``deps``
and ``correlates`` (addresses that are the same unit - a bead and its work
item). A read failure is raised, never turned into an empty snapshot: an
empty snapshot would read as "this team has no work", which is a lie.
"""
from __future__ import annotations

import subprocess
from typing import Any, Dict, List, Optional

from herdr_team import store
from herdr_team.errors import HerdrTeamError

SNAPSHOT_SCHEMA = "mcd.snapshot/1"


def _now() -> str:
    return store.now_iso()


def _snapshot(system: str, instance: str, team: str, items: List[Dict[str, Any]]) -> Dict[str, Any]:
    return {"schema": SNAPSHOT_SCHEMA, "system": system, "instance": instance, "team": team,
            "taken_at": _now(), "illustrative": False, "items": items}


def beads_items(rows: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """bd issue rows -> snapshot items (a pure mapping, so it is testable).

    A parent-child dependency is CONTAINMENT, not precedence: it travels as
    ``containment`` so registering it cannot make a child wait on its epic.
    """
    items: List[Dict[str, Any]] = []
    for row in rows or []:
        if not isinstance(row, dict) or not row.get("id"):
            continue
        deps: List[str] = []
        containment: List[str] = []
        for dep in row.get("dependencies") or []:
            if not isinstance(dep, dict):
                continue
            target = dep.get("depends_on_id") or dep.get("id")
            if not target:
                continue
            if str(dep.get("dependency_type") or "").startswith("parent"):
                containment.append(str(target))
            else:
                deps.append(str(target))
        items.append({"id": str(row["id"]), "title": str(row.get("title") or ""),
                      "status": str(row.get("status") or "open"),
                      "owner": row.get("assignee"), "brief": str(row.get("description") or "")[:300],
                      "type": str(row.get("issue_type") or ""),
                      "deps": deps,
                      # bd keeps the parent in its own field; a parent-child dependency is
                      # containment too, so both are collected
                      "containment": ([str(row["parent"])] if row.get("parent") else []) + containment,
                      "correlates": []})
    return items


def beads_snapshot(rows: List[Dict[str, Any]], instance: str, team: Optional[str] = None) -> Dict[str, Any]:
    return _snapshot("beads", instance, team or instance, beads_items(rows))


def read_beads(db_path: str, timeout: int = 120) -> List[Dict[str, Any]]:
    """Run ``bd list --all --json`` read-only against one store and return its rows."""
    import json
    import os

    env = dict(os.environ, BEADS_DIR=db_path)
    proc = subprocess.run(["bd", "list", "--all", "--json"], capture_output=True, text=True,
                          env=env, timeout=timeout)
    if proc.returncode != 0:
        raise HerdrTeamError("beads_unreadable",
                             "bd list failed in {}: {}".format(db_path, (proc.stderr or "")[:300]),
                             3, {"db": db_path})
    return json.loads(proc.stdout or "[]")


def synapse_items(team_paths: Any) -> List[Dict[str, Any]]:
    """The team's work items as snapshot items - a read of the work store only."""
    from herdr_team import work_store as WS

    items = WS.load_for_display(team_paths)
    out: List[Dict[str, Any]] = []
    for item in items.values():
        out.append({"id": item.id, "title": item.title, "status": item.status,
                    "owner": item.owner,
                    "brief": str(item.brief.get("acceptance") or "")[:300],
                    "deps": [str(d) for d in item.deps or []],
                    "correlates": (["bead://{}".format(item.bead_id)] if item.bead_id else [])})
    return out


def synapse_snapshot(team_paths: Any, instance: Optional[str] = None) -> Dict[str, Any]:
    name = instance or getattr(team_paths, "name", None) or getattr(team_paths, "team", "team")
    return _snapshot("synapse", str(name), str(name), synapse_items(team_paths))
