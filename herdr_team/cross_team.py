"""Cross-team coordination authority: the closed vocabulary and the denylist.

Design of record:
    Coordination/synapse/global/features/cross-team/work_coordination/design/

A manager or lead of one team may coordinate another team's work and board by
default. The safety comes from three layers, in this order:

1. ``HARD_DENIED`` - a constant set, never cross-teamable (grants, designations,
   team lifecycle, charter/rules, roster writes, daemon control, beads admin,
   git destructive ops). Code, not data: the CLI cannot widen it.
2. The target team's denylist (``<team>/cross-team.json``) - a deny always wins.
   A MISSING file means open; an INVALID or unreadable one means deny-all
   (fail closed: a corrupt boundary must not read as "no boundary").
3. The caller's own-team standing (manager flag or lead-tier role) - checked by
   the caller of :func:`cross_team_verdict`.

Nothing here grants authority to a plain member.
"""
from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any, Dict, Optional

from herdr_team import store
from herdr_team.errors import EXIT_REFUSED, HerdrTeamError

DENYLIST_NAME = "cross-team.json"
DENYLIST_VERSION = 1

#: Every feature a manager may exercise across teams. Anything else is not
#: cross-teamable at all (deny by default at the vocabulary level).
VOCABULARY = (
    "board-read", "board-post", "board-ack", "board-retract",
    "work-read", "work-add", "work-assign", "work-rule", "work-update",
    "work-priority", "work-revise", "work-review", "work-reopen",
    "work-cancel", "work-close", "ref-add",
)

#: Never cross-teamable, whatever a denylist says (ADR-05).
HARD_DENIED = (
    "operator-grant", "superuser-designate", "team-create", "team-dissolve",
    "charter-write", "rules-write", "instructions-write", "member-write",
    "manager-set", "daemon-control", "beads-admin", "git-destructive",
)

#: Roles that make a member a team lead for this feature.
LEAD_ROLES = ("lead", "plan", "manager", "supervisor")


class CrossTeamError(HerdrTeamError):
    def __init__(self, code: str, message: str, details: Optional[Dict[str, Any]] = None) -> None:
        super().__init__(code, message, EXIT_REFUSED, details or {})


def denylist_path(team_paths: Any) -> Path:
    return Path(team_paths.root) / DENYLIST_NAME


def _log_once(team_paths: Any, message: str) -> None:
    """One line per distinct problem in ``notifier/cross-team.log`` (never per tick)."""
    path = Path(team_paths.notifier_dir) / "cross-team.log"
    digest = hashlib.sha256(message.encode("utf-8", "replace")).hexdigest()[:16]
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        if path.exists() and digest in path.read_text(encoding="utf-8", errors="replace"):
            return
        with open(path, "a", encoding="utf-8") as handle:
            handle.write("[{}] {}\n".format(digest, message))
    except OSError:
        pass


def load_denylist(team_paths: Any) -> Dict[str, Any]:
    """The team's denylist; missing = open, invalid/unreadable = deny-all.

    The deny-all result is a real value (not an exception) so a caller cannot
    accidentally treat a failed read as "no boundary": it carries
    ``fail_closed: true`` and every feature is denied by :func:`denied_reason`.
    """
    path = denylist_path(team_paths)
    if not path.is_file():
        return {"v": DENYLIST_VERSION, "deny": {"features": [], "members": []}, "missing": True}
    try:
        doc = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as err:
        _log_once(team_paths, "denylist unreadable ({}): denying every cross-team action".format(err))
        return {"v": DENYLIST_VERSION, "deny": {"features": list(VOCABULARY), "members": []}, "fail_closed": True}
    deny = doc.get("deny") if isinstance(doc, dict) else None
    if not isinstance(deny, dict):
        _log_once(team_paths, "denylist invalid (no deny map): denying every cross-team action")
        return {"v": DENYLIST_VERSION, "deny": {"features": list(VOCABULARY), "members": []}, "fail_closed": True}
    return {"v": DENYLIST_VERSION, "deny": {"features": [str(f) for f in deny.get("features") or []],
                                            "members": [str(m) for m in deny.get("members") or []]},
            "note": doc.get("note"), "updated_at": doc.get("updated_at"), "updated_by": doc.get("updated_by")}


def validate_feature(feature: str) -> str:
    """A vocabulary feature, or ``cross_team_bad_feature`` (a typo must not silently never match)."""
    value = str(feature or "").strip()
    if value not in VOCABULARY:
        raise CrossTeamError("cross_team_bad_feature",
                             "{} is not a cross-team feature (known: {})".format(value or "(empty)", ", ".join(VOCABULARY)),
                             {"feature": value})
    return value


def denied_reason(team_paths: Any, feature: str, member: Optional[str] = None) -> Optional[str]:
    """Why this feature is denied on this team, or None when it is allowed."""
    feature = validate_feature(feature)
    if feature in HARD_DENIED:  # defensive: hard denials are not in VOCABULARY
        return "hard_denied"
    doc = load_denylist(team_paths)
    deny = doc.get("deny") or {}
    if feature in (deny.get("features") or []):
        return "denylisted"
    if member and member in (deny.get("members") or []):
        return "member_denylisted"
    return None


def cross_team_verdict(team_paths: Any, feature: str, member: Optional[str] = None) -> None:
    """Raise when the action is denied; return None when it may proceed."""
    reason = denied_reason(team_paths, feature, member)
    if reason in ("denylisted", "member_denylisted"):
        raise CrossTeamError("cross_team_denied",
                             "{} is denied on this team ({})".format(feature, reason),
                             {"feature": feature, "team": getattr(team_paths, "team", None), "basis": reason})
    if reason == "hard_denied":
        raise CrossTeamError("cross_team_hard_denied",
                             "{} can never be cross-teamable".format(feature),
                             {"feature": feature})


def write_denylist(team_paths: Any, features=None, members=None, note: Optional[str] = None, by: str = "human") -> Path:
    """Replace the deny lists (the caller has already proven target-team authority)."""
    from herdr_team.roster import now_iso

    doc = {"v": DENYLIST_VERSION,
           "deny": {"features": [validate_feature(f) for f in (features or [])],
                    "members": [str(m) for m in (members or [])]},
           "note": note, "updated_at": now_iso(), "updated_by": by}
    path = denylist_path(team_paths)
    with store.team_lock(team_paths):
        store.write_json(path, doc)
    return path


# --------------------------------------------------------------------------
# home-member resolution (WC-2): who is the caller, in which team?

#: A roster row counts as standing only while it is live.
LIVE_STATUSES = ("active", "starting")


def home_member(teams, terminal_id: Optional[str] = None, principal_id: Optional[str] = None,
                live_terminals=None) -> Optional[Dict[str, Any]]:
    """The caller's own member row across the session's teams, or None.

    ``teams`` is an iterable of ``(team_name, [member dicts])``. The match is by
    ``principal_id``/``terminal_id`` FIRST - unique per pane - never by name
    (names move between seats). Only a LIVE row counts: a stale row left in a
    team you moved out of is not standing. Two matches refuse: the caller is
    ambiguous and must be fixed, never guessed. ``live_terminals``, when given,
    is the set of terminals the server currently reports.
    """
    matches: list = []
    for team_name, members in teams:
        for member in members or []:
            if not isinstance(member, dict) or member.get("kind") == "human":
                continue
            if member.get("status") not in LIVE_STATUSES:
                continue
            hit = False
            if principal_id and member.get("principal_id") == principal_id:
                hit = True
            if terminal_id and (member.get("terminal_id") == terminal_id
                                or member.get("principal_id") == terminal_id):
                hit = True
            if not hit:
                continue
            if live_terminals is not None and member.get("terminal_id") not in live_terminals:
                continue
            matches.append(dict(member, team=team_name))
    if not matches:
        return None
    if len(matches) > 1:
        raise CrossTeamError("cross_team_ambiguous",
                             "this pane matches {} live members; fix the roster before acting".format(len(matches)),
                             {"matches": [(m.get("team"), m.get("name")) for m in matches]})
    return matches[0]


def is_manager_or_lead(member: Optional[Dict[str, Any]]) -> bool:
    """Whether a home member may act across teams (the manager flag or a lead-tier role)."""
    if not member:
        return False
    return bool(member.get("manager")) or str(member.get("role") or "") in LEAD_ROLES


def cross_team_authorize(author: Any, team_paths: Any, feature: str) -> Optional[str]:
    """Gate helper: a cross-team author is checked against the target's denylist.

    Returns the basis (``cross_team_manager``) for a cross-team action, or None
    for an ordinary in-team one (the existing gates own it). Raises
    :class:`CrossTeamError` on a denial - so a call site only has to call this
    before its ordinary refusal.
    """
    origin = getattr(author, "origin", None) or {}
    if not origin.get("cross_team_coordination"):
        return None
    cross_team_verdict(team_paths, feature, getattr(author, "name", None))
    return "cross_team_manager"


# --------------------------------------------------------------------------
# health and metrics (WC-8)

def denylist_health(team_paths: Any):
    """(warning, error) for doctor: open-by-default warns, a corrupt file errors."""
    name = getattr(team_paths, "name", None) or getattr(team_paths, "team", str(team_paths))
    path = denylist_path(team_paths)
    if not path.exists():
        return ("{}: cross-team is open by default (no {})".format(name, DENYLIST_NAME), None)
    doc = load_denylist(team_paths)
    if doc.get("fail_closed"):
        return (None, "{}: the cross-team denylist is unreadable - every action is denied".format(name))
    return (None, None)


def count_actions(team_paths: Any) -> Dict[str, Any]:
    """Cross-team counters from the team's own audit: actions and denials per feature."""
    counts: Dict[str, Any] = {"actions": {}, "denied": {}}
    path = getattr(team_paths, "audit_jsonl", None)
    try:
        lines = Path(str(path)).read_text(encoding="utf-8", errors="replace").splitlines() if path else []
    except OSError:
        lines = []
    for line in lines:
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if not isinstance(row, dict):
            continue
        # identity.audit stores the verb under ``event``; older rows used
        # ``action``. Reading only the latter made every counter zero forever.
        action = str(row.get("event") or row.get("action") or "")
        details = row.get("details") if isinstance(row.get("details"), dict) else row
        feature = str(details.get("feature") or details.get("action") or "unknown")
        if action == "cross_team_action":
            counts["actions"][feature] = counts["actions"].get(feature, 0) + 1
        elif action == "cross_team_denied":
            counts["denied"][feature] = counts["denied"].get(feature, 0) + 1
    return counts
