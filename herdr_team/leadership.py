"""Resolve creation choices before runtime or roster changes can make refusal partial."""

from __future__ import annotations

import logging
from typing import Any, Dict, List, Optional, Sequence, Tuple

from herdr_team.errors import EXIT_REFUSED, HerdrTeamError

#: ``--leader self``. The creator names itself, which D10 permits: what is
#: forbidden is the EMPTY leader field, not the self-appointment. A creator
#: that resolves to no roster member (a designated outside principal, which is
#: not yet in the roster being formed) is resolved by NAME only; it cannot be
#: recorded as an agent member because it is not one yet.
LEADER_SELF = "self"

_log = logging.getLogger(__name__)


def resolve(
    selector: Optional[str],
    candidates: Sequence[Tuple[str, str]],
    required: bool,
    self_name: Optional[str] = None,
    candidate_rows: Optional[Sequence[Dict[str, Any]]] = None,
) -> Optional[str]:
    """Exact names win; role-qualified choices must identify one candidate member, never the first match.

    ``self`` (D10): the creator leads the team it is forming. When ``self_name``
    is already among ``candidates`` this is an ordinary exact-name match. When it
    is not, the creator is a principal outside the planned roster; the name is
    returned, and the caller decides whether it may be recorded, because this
    function has no roster to add it to. ``candidate_rows`` (the roster dicts) is
    only needed for that branch: it lets a self-leader inherit a role so the
    recorded lead is a real role holder (``role_holders`` reads role ``lead``),
    not a member with no role at all.
    """
    if not selector:
        if required:
            raise HerdrTeamError("leader_required", "A new team needs a leader. Pass --leader NAME (or --manager NAME), or use a template with a matching manager role.", EXIT_REFUSED)
        return None
    if selector == LEADER_SELF:
        if not self_name:
            raise HerdrTeamError(
                "leader_required",
                "--leader self needs a creator identity, and this caller resolved to none",
                EXIT_REFUSED,
            )
        roles = {
            str(row.get("name")): str(row.get("role") or "")
            for row in (candidate_rows or [])
            if isinstance(row, dict) and row.get("name")
        }
        if self_name not in roles and not any(name == self_name for name, _ in candidates):
            # Not in the roster being formed: allowed, but say so, because the
            # lead will not be a role holder until the principal joins.
            _log.warning(
                "leadership.self_outside_roster: %r is not an agent member of the team being created; "
                "recorded by name only, so role:lead will not resolve to it until it joins",
                self_name,
            )
        return self_name
    if not selector.startswith("role:"):
        if any(name == selector for name, _ in candidates):
            return selector
        raise HerdrTeamError("member_not_found", "leader {!r} is not an agent member in this creation; use a final name or role:ROLE".format(selector), EXIT_REFUSED, {"name": selector, "members": [name for name, _ in candidates]})
    role = selector[5:]
    matches = [name for name, candidate_role in candidates if candidate_role == role]
    if len(matches) != 1:
        code = "leader_ambiguous" if matches else "member_not_found"
        raise HerdrTeamError(code, "leader role {!r} needs exactly one member; found {}. Use an exact member name.".format(role, len(matches)), EXIT_REFUSED, {"role": role, "members": matches})
    return matches[0]
