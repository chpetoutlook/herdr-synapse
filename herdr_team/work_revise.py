"""Work revision: reorder a team's work into one order of operations.

A revision is a RECORD, never an in-place edit::

    propose -> approve (a second, party-distinct manager or lead) -> apply (once)
            -> undo (from the record alone)

Why a record: the order of a team's work is a shared decision. Rewriting ranks
in place would leave nobody able to say what the order was before, who changed
it, or why -- and no way back. The record carries the before and after order,
the rationale, the approver and the parallel bands, so apply is replayable and
undo needs nothing else.

The order is a per-item integer ``rank`` with gaps of ``RANK_STEP``: an insert
between two items does not renumber the team.

A band is a set of items that may run at the same time: no dependency path in
either direction, and no shared declared write path. Bands are conservative --
an unknown path keeps items apart, never together.
"""
from __future__ import annotations

import json
import os
import re
import uuid
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, Iterable, List, Optional, Sequence, Set, Tuple

from herdr_team import store
from herdr_team.errors import EXIT_REFUSED, HerdrTeamError
from herdr_team.paths import TeamPaths
from herdr_team.roster import now_iso

RANK_STEP = 100
REVISIONS_NAME = "work_revisions.jsonl"

STATUS_PROPOSED = "proposed"
STATUS_APPROVED = "approved"
STATUS_APPLIED = "applied"
STATUS_UNDONE = "undone"

#: A token that looks like a file path inside a brief field.
_PATH_RE = re.compile(r"[A-Za-z0-9_.-]+(?:[/\\][A-Za-z0-9_.-]+)+|[A-Za-z0-9_-]+\.py\b")


def _refuse(code: str, message: str, details: Optional[Dict[str, Any]] = None) -> None:
    raise HerdrTeamError(code, message, EXIT_REFUSED, details or {})


@dataclass
class Revision:
    id: str
    team: str
    at: str
    by: str
    rationale: str
    before: Dict[str, Optional[int]] = field(default_factory=dict)
    after: Dict[str, int] = field(default_factory=dict)
    added: List[str] = field(default_factory=list)
    revised: List[Dict[str, Any]] = field(default_factory=list)
    bands: List[List[str]] = field(default_factory=list)
    status: str = STATUS_PROPOSED
    approved_by: Optional[str] = None
    approved_at: Optional[str] = None
    applied_at: Optional[str] = None
    undone_at: Optional[str] = None

    def order(self) -> List[str]:
        return [item for item, _rank in sorted(self.after.items(), key=lambda kv: kv[1])]

    def to_json(self) -> Dict[str, Any]:
        return {
            "id": self.id, "team": self.team, "at": self.at, "by": self.by,
            "rationale": self.rationale, "before": dict(self.before), "after": dict(self.after),
            "added": list(self.added), "revised": [dict(r) for r in self.revised],
            "bands": [list(b) for b in self.bands], "status": self.status,
            "approved_by": self.approved_by, "approved_at": self.approved_at,
            "applied_at": self.applied_at, "undone_at": self.undone_at,
        }

    @classmethod
    def from_json(cls, obj: Dict[str, Any]) -> "Revision":
        return cls(
            id=str(obj["id"]), team=str(obj.get("team") or ""), at=str(obj.get("at") or ""),
            by=str(obj.get("by") or ""), rationale=str(obj.get("rationale") or ""),
            before={str(k): v for k, v in (obj.get("before") or {}).items()},
            after={str(k): int(v) for k, v in (obj.get("after") or {}).items()},
            added=[str(x) for x in obj.get("added") or []],
            revised=[dict(r) for r in obj.get("revised") or []],
            bands=[[str(x) for x in b] for b in obj.get("bands") or []],
            status=str(obj.get("status") or STATUS_PROPOSED),
            approved_by=obj.get("approved_by"), approved_at=obj.get("approved_at"),
            applied_at=obj.get("applied_at"), undone_at=obj.get("undone_at"),
        )


class RevisionStore:
    """Append-only revision events under the team dir, folded into Revisions."""

    def __init__(self, team: TeamPaths):
        self.team = team
        self.path = team.root / REVISIONS_NAME

    def _append(self, event: Dict[str, Any]) -> None:
        line = (json.dumps(event, ensure_ascii=False, separators=(",", ":")) + "\n").encode("utf-8")
        store.append_line(self.path, line, fsync=False)

    def _events(self) -> List[Dict[str, Any]]:
        raw = store.read_bytes(self.path, default=b"") or b""
        out = []
        for line in raw.split(b"\n"):
            if not line.strip():
                continue
            try:
                obj = json.loads(line.decode("utf-8", "replace"))
            except ValueError:
                continue
            if isinstance(obj, dict):
                out.append(obj)
        return out

    def all(self) -> Dict[str, Revision]:
        out: Dict[str, Revision] = {}
        for event in self._events():
            rev_id = str(event.get("id") or "")
            if not rev_id:
                continue
            if event.get("event") == "proposed" and isinstance(event.get("revision"), dict):
                out[rev_id] = Revision.from_json(event["revision"])
                continue
            rev = out.get(rev_id)
            if rev is None:
                continue
            if event.get("event") == "approved":
                rev.status, rev.approved_by, rev.approved_at = STATUS_APPROVED, event.get("by"), event.get("at")
            elif event.get("event") == "applied":
                rev.status, rev.applied_at = STATUS_APPLIED, event.get("at")
            elif event.get("event") == "undone":
                rev.status, rev.undone_at = STATUS_UNDONE, event.get("at")
        return out

    def get(self, rev_id: str) -> Optional[Revision]:
        return self.all().get(rev_id)


# --------------------------------------------------------------------------
# the graph


def dependency_closure(items: Dict[str, Any]) -> Dict[str, Set[str]]:
    """Every item's transitive dependency set (cycle-tolerant: stops on repeat)."""
    out: Dict[str, Set[str]] = {}
    for item_id in items:
        seen: Set[str] = set()
        stack = [item_id]
        while stack:
            current = stack.pop()
            item = items.get(current)
            if item is None:
                continue
            for dep in getattr(item, "deps", []) or []:
                if dep in seen:
                    continue
                seen.add(dep)
                stack.append(dep)
        out[item_id] = seen
    return out


def validate(items: Dict[str, Any], order: Sequence[str]) -> List[str]:
    """Every reason this order is not a valid order of operations (empty = valid).

    A missing item, an unknown id, a back edge (a dependency after its
    dependent) and a cycle among the planned items are all named with the edge.
    """
    errors: List[str] = []
    position = {item_id: i for i, item_id in enumerate(order)}
    if len(position) != len(order):
        errors.append("an item appears twice in the order")
    for item_id in items:
        if item_id not in position:
            errors.append("{} is missing from the order".format(item_id))
    closure = dependency_closure(items)
    for item_id in order:
        if item_id not in items:
            errors.append("{} is not a work item of this team".format(item_id))
            continue
        for dep in closure.get(item_id, set()):
            if dep in position and position[dep] > position[item_id]:
                errors.append("{} is ordered after its dependency {}".format(item_id, dep))
        if item_id in closure.get(item_id, set()):
            errors.append("dependency cycle through {}".format(item_id))
    return errors


def _declared_paths(item: Any) -> Set[str]:
    """Path-like tokens a brief declares (ownership, deliverable, target)."""
    paths: Set[str] = set()
    brief = getattr(item, "brief", None) or {}
    for key in ("ownership", "deliverable", "target"):
        value = brief.get(key) if isinstance(brief, dict) else None
        if not isinstance(value, str):
            continue
        for match in _PATH_RE.findall(value):
            paths.add(match.replace("\\", "/").lower())
    return paths


def bands(items: Dict[str, Any], order: Sequence[str]) -> List[List[str]]:
    """Group the ordered items into parallel bands.

    Two items may share a band only when neither is a dependency of the other
    (transitively) and their declared write paths do not intersect. Items are
    placed into the earliest band that accepts them, so the bands follow the
    order of operations while exposing every safe parallelization.
    """
    closure = dependency_closure(items)
    paths = {item_id: _declared_paths(items[item_id]) for item_id in order if item_id in items}
    out: List[List[str]] = []
    for item_id in order:
        if item_id not in items:
            continue
        placed = False
        for band in out:
            ok = True
            for other in band:
                if item_id in closure.get(other, set()) or other in closure.get(item_id, set()):
                    ok = False
                    break
                if paths.get(item_id, set()) & paths.get(other, set()):
                    ok = False
                    break
            if ok:
                band.append(item_id)
                placed = True
                break
        if not placed:
            out.append([item_id])
    return out


# --------------------------------------------------------------------------
# the lifecycle


def _id_number(item_id: Any) -> int:
    try:
        return int(str(item_id).rsplit("-", 1)[-1])
    except ValueError:
        return 0


def propose(team: TeamPaths, items: Dict[str, Any], *, by: str,
            order: Optional[Sequence[str]] = None, rationale: str = "",
            revised: Optional[Sequence[Dict[str, Any]]] = None) -> Revision:
    """Write a proposal; change nothing else. Refused orders are named, not fixed."""
    if not items:
        _refuse("no_work_items", "there is nothing to order in {}".format(team.name))
    default = [item_id for item_id in sorted(items, key=_id_number)]
    planned = list(order) if order is not None else default
    errors = validate(items, planned)
    if errors:
        _refuse("order_invalid", "; ".join(errors), {"order": planned, "errors": errors})
    before = {item_id: getattr(items[item_id], "rank", None) for item_id in planned}
    after = {item_id: (n + 1) * RANK_STEP for n, item_id in enumerate(planned)}
    revision = Revision(
        id="REV-" + uuid.uuid4().hex[:12], team=team.name, at=now_iso(), by=by,
        rationale=rationale or "unified order of operations",
        before=before, after=after,
        added=[item_id for item_id in planned if before.get(item_id) is None],
        revised=[dict(r) for r in (revised or [])],
        bands=bands(items, planned),
    )
    RevisionStore(team)._append({"event": "proposed", "id": revision.id, "at": revision.at,
                                 "by": by, "revision": revision.to_json()})
    return revision


def approve(store: RevisionStore, rev_id: str, *, by: str) -> Revision:
    """Approve one exact revision. The approver must be party-distinct."""
    rev = store.get(rev_id)
    if rev is None:
        _refuse("revision_unknown", "no revision {}".format(rev_id))
    if rev.status != STATUS_PROPOSED:
        _refuse("revision_not_proposed", "{} is {}; only a proposed revision is approved".format(rev_id, rev.status))
    if by == rev.by:
        _refuse("approver_not_distinct", "{} proposed it; a second, party-distinct seat must approve".format(by))
    store._append({"event": "approved", "id": rev_id, "at": now_iso(), "by": by})
    return store.get(rev_id)


def apply(store: RevisionStore, rev_id: str, *, by: str,
          write_rank: Callable[[str, Optional[int]], None]) -> Revision:
    """Apply an approved revision exactly once (a second call is a no-op)."""
    rev = store.get(rev_id)
    if rev is None:
        _refuse("revision_unknown", "no revision {}".format(rev_id))
    if rev.status == STATUS_APPLIED:
        return rev  # idempotent per revision id
    if rev.status != STATUS_APPROVED:
        _refuse("revision_not_approved", "{} is {}; it needs a second-seat approval before apply".format(rev_id, rev.status))
    for item_id in rev.order():
        write_rank(item_id, rev.after[item_id])
    store._append({"event": "applied", "id": rev_id, "at": now_iso(), "by": by})
    return store.get(rev_id)


def undo(store: RevisionStore, rev_id: str, *, by: str,
         write_rank: Callable[[str, Optional[int]], None]) -> Revision:
    """Restore the prior order from the record alone."""
    rev = store.get(rev_id)
    if rev is None:
        _refuse("revision_unknown", "no revision {}".format(rev_id))
    if rev.status != STATUS_APPLIED:
        _refuse("revision_not_applied", "{} is {}; only an applied revision is undone".format(rev_id, rev.status))
    for item_id, rank in rev.before.items():
        write_rank(item_id, rank)
    store._append({"event": "undone", "id": rev_id, "at": now_iso(), "by": by})
    return store.get(rev_id)
