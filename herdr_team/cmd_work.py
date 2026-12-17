"""``work``: track units of work with a brief, an owner, dependencies, attempts and reviews (0.19).

The model and its rules live in ``herdr_team.work``; this module adds the
authority checks, the board posts that carry every change to the people it
concerns, and the audit lines. Every change is also an ordinary authored post
with a ``work`` field (``{"id", "op"}``), so the notifier delivers it through
the same gates as any other post; only "your dependency finished" is a system
record (``work_ready``, which wakes the owner).

Who may do what:

* anyone on the team may add work, for themselves, for a teammate, or open
  for whoever takes it (a request, like ``post --kind request``);
* the owner claims, blocks and settles its own attempt, and only from the
  generation that claimed it (``attempt_fenced``);
* a named reviewer, or a holder of a named role, reviews;
* the requester, the team manager, and the operator (or a delegate) assign,
  close, cancel and edit;
* a settled item is reopened - with the reason on the record - by the
  requester, the manager or the operator, or by one of the item's reviewers
  who did not approve the attempt being reopened (W-38). A reviewer who
  approved that attempt is refused, and the refusal names why.
"""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import time
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

from herdr_team import links as _links
from herdr_team import roster as _roster
from herdr_team import store
from herdr_team import work as W
from herdr_team.cli import Command, add_global_arguments, emit
from herdr_team.cmd_board import (
    AUTHOR_HUMAN,
    _open_team,
    agent_members,
    board_append,
    build_record,
    find_member,
    member_generation,
    member_or_raise,
    prepare_text,
    role_holders,
    task_file,
    warn,
)
from herdr_team.errors import EXIT_REFUSED, HerdrTeamError, UsageError
from herdr_team.identity import Author, audit
from herdr_team.sanitize import headline

CLI = "herdr-synapse"


# --------------------------------------------------------------------------
# helpers


def _clean(raw: Optional[str], limit: int, what: str) -> str:
    """Sanitized one-block text: echo markers and secrets are refused like a post's."""
    if raw is None:
        return ""
    text, _truncated, _body = prepare_text(str(raw), False, False)
    text = text.strip()
    if len(text) > limit:
        raise HerdrTeamError("text_too_long", "{} is {} characters; keep it under {}".format(what, len(text), limit), EXIT_REFUSED, {"field": what, "limit": limit})
    return text


#: W-90: the bases a ``--deliverable`` path is resolved against, in order. The
#: process cwd first (that is what the settling agent typed the path against),
#: then each member's cwd. Existence is only ever meaningful relative to a
#: working directory, so "not found here" records a fact about this host rather
#: than a claim about the world -- the label says which.
def _deliverable_bases(doc: Dict[str, Any]) -> List[str]:
    bases: List[str] = []
    try:
        bases.append(os.getcwd())
    except OSError:
        pass
    for member in doc.get("members") or []:
        if not isinstance(member, dict):
            continue
        cwd = member.get("cwd")
        if isinstance(cwd, str) and cwd and cwd not in bases:
            bases.append(cwd)
    return bases


def _git_probe(base: str, rel: str) -> Tuple[Optional[bool], Optional[bool], bool]:
    """``(exists, tracked, ignored)`` for ``rel`` under ``base`` -- measured, not assumed.

    ``exists`` is None when the probe could not run at all, which must not be
    confused with "not there": a git or filesystem error is not evidence either
    way, and defaulting it to False would manufacture a path_missing verdict.
    """
    try:
        path = Path(rel)
        full = path if path.is_absolute() else Path(base) / path
        exists = full.exists()
        if not exists:
            return False, False, False
    except (OSError, ValueError):
        return None, None, False
    tracked = ignored = False
    try:
        # --error-unmatch makes an untracked path exit non-zero; check-ignore -q
        # is silent and exits 0 only when a rule matches. Both are asked in the
        # path's OWN repository, so a file outside it is not misread as clean.
        where = full.parent if full.parent.exists() else Path(base)
        top = subprocess.run(["git", "rev-parse", "--show-toplevel"], cwd=str(where),
                             capture_output=True, text=True, check=False)
        if top.returncode == 0 and top.stdout.strip():
            repo = top.stdout.strip()
            tracked = subprocess.run(["git", "ls-files", "--error-unmatch", str(full)],
                                     cwd=repo, capture_output=True, text=True,
                                     check=False).returncode == 0
            ignored = subprocess.run(["git", "check-ignore", "-q", str(full)],
                                     cwd=repo, capture_output=True, text=True,
                                     check=False).returncode == 0
    except (OSError, ValueError):
        return exists, None, False
    return exists, tracked, ignored


def _deliverable_kinds(values: Sequence[str], doc: Dict[str, Any]) -> List[str]:
    """One DELIVERABLE_KINDS value per ``--deliverable``, measured on this host.

    The pure classifier owns the url/prose short-circuits so the two layers
    cannot drift: this function only supplies the facts it can actually measure.
    """
    bases = _deliverable_bases(doc)
    kinds: List[str] = []
    for value in values:
        text = str(value).strip()
        # Ask the classifier first, knowing nothing: it settles url and prose
        # without any IO, and everything else needs a probe.
        if W.deliverable_kind(text, None, None) in ("url", "prose"):
            kinds.append(W.deliverable_kind(text, None, None))
            continue
        exists: Optional[bool] = None
        tracked: Optional[bool] = None
        ignored = False
        determined = False
        for base in bases:
            probed_exists, probed_tracked, probed_ignored = _git_probe(base, text)
            if probed_exists:
                exists, tracked, ignored = True, probed_tracked, probed_ignored
                determined = True
                break
            if probed_exists is False:
                # Definitive for THIS base. Remember that some base answered,
                # but keep looking: another base is where the file may live.
                determined = True
        if exists is None and determined:
            # At least one base answered and none held the file. Only now is
            # "not there" a measurement rather than an absence of one.
            exists = False
        kinds.append(W.deliverable_kind(text, exists, tracked, ignored))
    return kinds


def _deliverable_policy(doc: Dict[str, Any]) -> str:
    config = doc.get("config") if isinstance(doc.get("config"), dict) else {}
    work_cfg = config.get("work") if isinstance(config.get("work"), dict) else {}
    policy = work_cfg.get("deliverable", W.DEFAULT_DELIVERABLE_POLICY)
    return policy if policy in W.DELIVERABLE_POLICIES else W.DEFAULT_DELIVERABLE_POLICY


def _managers(doc: Dict[str, Any]) -> List[str]:
    """Every current manager of this team, in roster order (a team may have several)."""
    return [str(member.get("name")) for member in agent_members(doc) if member.get("manager")]


def _manager(doc: Dict[str, Any]) -> Optional[str]:
    """The primary manager: the first designated one, for the surfaces that need one name."""
    holders = _managers(doc)
    return holders[0] if holders else None


def _leads(doc: Dict[str, Any]) -> List[str]:
    """Every seat holding ``role: lead`` in this team, in roster order.

    A team may be staffed with a lead role and no ``manager`` flag at all -- the
    synapse team is one -- and such a seat runs the team's queue exactly as a
    manager does. ``_verdict_holder`` already treats the two as one authority;
    this names the same set so the gates below cannot disagree with it.
    """
    return [str(member.get("name")) for member in agent_members(doc)
            if str(member.get("role") or "").strip().lower() == "lead"]


def _is_team_lead(author: Author, doc: Dict[str, Any]) -> bool:
    """Is ``author`` a verified member this team staffs as its manager or lead?

    The one predicate behind every gate that admits the team's own leadership.
    It deliberately does NOT admit a plain member, an unverified pane, or a
    name that merely looks like a role: ``operator`` is an authority and a
    role string is not a grant.
    """
    if not (author.is_member and author.verified):
        return False
    return author.name in _managers(doc) or author.name in _leads(doc)


def _verdict_holder(doc: Dict[str, Any], owner: Optional[str],
                    allow_plain_member: bool = False) -> Optional[str]:
    """The seat that owes the verdict when the item names the operator as reviewer.

    A review slot only the operator can fill is a review that never happens: the
    operator is not in the team's loop. A manager takes the verdict -- unless
    every manager owns the item, because a seat never reviews its own work --
    and then the lead does. ``None`` means this roster has no seat that can give
    it, and the request stays with the operator rather than being sent nowhere.

    ``allow_plain_member`` is for the caller whose item would otherwise have NO
    agent reviewer at all (W-85). It must stay False for the caller that is
    merely *preferring* to widen an operator-configured reviewer list: there the
    operator explicitly named the reviewer and widening it would let another seat
    give the verdict in the operator's place.
    """
    for manager in _managers(doc):
        if manager != owner:
            return manager
    for member in agent_members(doc):
        if member.get("role") == "lead" and str(member.get("name")) != owner:
            return str(member.get("name"))
    if not allow_plain_member:
        return None
    # W-85: the only manager owns the item, so the loops above find nobody and
    # this returned None -- "the request stays with the operator", who is not in
    # the team loop. That made an item owned by the sole manager permanently
    # unreviewable: work review refuses with work_self_review, and work update
    # --review-by is operator-only. Live on W-74 (2026-12-08).
    #
    # The role=='lead' test above is also narrowly wrong for these rosters: the
    # lead is designated by the `manager` flag and by its name, and no member
    # carries role=="lead". So fall through to any other agent seat. Any agent
    # that is not the owner may give the verdict -- that is the only condition
    # work_self_review enforces -- and a plain member is strictly better than
    # None, which cannot complete at all.
    for member in agent_members(doc):
        name = str(member.get("name") or "")
        if name and name != owner:
            return name
    return None


def _reviewable(doc: Dict[str, Any], review_by: Sequence[str], owner: Optional[str]) -> List[str]:
    """The reviewer list of an item owned by ``owner``, able to actually review.

    Three rules, one invariant: an item always has a reviewer who is not its
    owner, and an item that names the operator also names an agent who can give
    the verdict. Reassigning an item to its own reviewer would otherwise leave
    the work with nobody who may close it.
    """
    names = [str(r) for r in review_by if r]
    if not names:
        # No reviewer configured: the item settles on its own.
        return names
    if owner and owner in names:
        names = [n for n in names if n != owner]
        if not names:
            # The owner was the only reviewer: the verdict needs a seat that can
            # give it, or the work could never be closed. This is the case that
            # must not fall back to the operator (W-85), so it may take a plain
            # member.
            holder = _verdict_holder(doc, owner, allow_plain_member=True)
            if holder:
                names.append(holder)
    if AUTHOR_HUMAN in names:
        # Nothing waits on the operator: an item that names the operator also names
        # a seat that can give the verdict.
        holder = _verdict_holder(doc, owner)
        if holder and holder not in names:
            names.append(holder)
    return names


def _members(doc: Dict[str, Any]) -> Dict[str, Dict[str, Any]]:
    return {str(m.get("name")): m for m in agent_members(doc, include_left=True)}


def _can_manage(author: Author, item: Optional[W.Item], doc: Dict[str, Any], members_ok: bool = False) -> bool:
    if author.trusted_human or getattr(author, "operator", False):
        return True
    if not author.is_member or not author.verified:
        return False
    if members_ok:
        # Operator policy (2026-12-10): every verified member may dispatch work,
        # not only the requester or a manager. Opt-in per surface, so the verbs
        # that decide or close stay narrow.
        return True
    if item is not None and author.name == item.requester:
        return True
    return author.name in _managers(doc)


#: work verbs that may cross a team boundary, and their vocabulary feature (WC-4).
CROSS_TEAM_FEATURES = {
    "add": "work-add", "assign": "work-assign", "rule": "work-rule",
    "update": "work-update", "update --priority": "work-priority",
    "reopen": "work-reopen", "close": "work-close", "cancel": "work-cancel",
    "review": "work-review", "ref": "ref-add",
}

#: Verbs that end or judge another seat's work: a cross-team actor may not be a
#: constructor of the item (the extended self-review rule, C-2).
JUDGING_ACTIONS = ("review", "rule", "close", "cancel")


def _cross_team_gate(layout: Any, team_name: str, author: Author, action: str, item: Optional[W.Item] = None) -> Optional[str]:
    """Allow a cross-team manager within the target's denylist; None when in-team.

    Returns the basis when the action proceeds cross-team (audited), raises
    ``CrossTeamError`` when denied, and refuses a judging verb by a constructor.
    """
    feature = CROSS_TEAM_FEATURES.get(action)
    if feature is None:
        return None
    from herdr_team import cross_team as _cross

    home = str((getattr(author, "origin", {}) or {}).get("team") or team_name)
    try:
        basis = _cross.cross_team_authorize(author, layout.team(team_name), feature)
    except _cross.CrossTeamError as err:
        # A denied cross-team action is recorded too (WC-8 counts it), and the
        # row names WHY: the refused feature and its basis (denylisted, or the
        # error code for a hard denial). W-311.
        details = err.details if isinstance(err.details, dict) else {}
        audit(layout, home, "cross_team_denied", author,
              {"feature": feature, "target_team": team_name,
               "basis": details.get("basis") or err.code})
        raise
    if not basis:
        return None
    if action in JUDGING_ACTIONS and item is not None:
        constructors = {item.owner, item.requester}
        constructors |= {h.get("by") for h in (item.history or [])
                         if isinstance(h, dict) and h.get("op") in ("create", "assign", "claim", "rule")}
        if author.name in constructors:
            raise HerdrTeamError(
                "work_self_review",
                "{} cannot {} an item it constructed ({})".format(author.name, action, ", ".join(sorted(c for c in constructors if c))),
                EXIT_REFUSED, {"id": item.id, "action": action, "constructors": sorted(c for c in constructors if c)})
    # WC-6: the audit row belongs to the ACTING team (the caller's home), naming
    # the target and the feature; a board note on the target names the actor.
    audit(layout, home, "cross_team_action", author,
          {"action": "work " + action, "feature": feature, "target_team": team_name, "basis": basis})
    try:
        from herdr_team.cmd_board import load_doc as _load_doc

        target_paths = layout.team(team_name)
        target_doc = _load_doc(target_paths)
        recipients = _managers(target_doc) + ([item.owner] if item is not None and item.owner else [])
        _post(layout, target_paths, target_doc, author, recipients, "note",
              "cross-team {} by {} ({})".format(feature, author.name, home),
              {"op": "cross_team", "feature": feature})
    except HerdrTeamError:
        pass  # the action's own board record still lands; the note is a courtesy
    return basis


def _require_manage(layout: Any, team_name: str, author: Author, item: Optional[W.Item], doc: Dict[str, Any], action: str, members_ok: bool = False) -> None:
    if _cross_team_gate(layout, team_name, author, action, item):
        return
    if _can_manage(author, item, doc, members_ok):
        if getattr(author, "operator", False) and not author.trusted_human:
            audit(layout, team_name, "operator_action", author, {"action": "work " + action, "id": item.id if item else None})
        return
    audit(layout, team_name, "author_mismatch", author, {"action": "work " + action, "id": item.id if item else None})
    raise HerdrTeamError(
        "author_mismatch",
        "work {} is for the requester{}, the manager or the operator".format(action, " ({})".format(item.requester) if item else ""),
        EXIT_REFUSED, {"action": action, "author": author.name},
    )


def _require_operator(layout: Any, team_name: str, author: Author, item: Optional[W.Item], action: str) -> None:
    """The operator from a trusted origin, or a delegate (audited); nobody else.

    DEPRECATED (2026-12-08): no work verb calls this any more. Every surface that
    used it -- review in place of a named reviewer, close while in_review, and
    update --review-by -- now admits the team's own manager or lead through
    ``_require_lead``, because a gate only the operator can satisfy is a gate
    that never opens on a team the operator is not sitting in.

    Kept only because ``_require_lead`` states the same policy for those three
    surfaces, and a caller that genuinely must refuse a manager should have one
    place to say so. It has NO call site: do not wire it back without a reason.
    """
    if author.trusted_human:
        return
    if getattr(author, "operator", False) and author.is_member and author.verified:
        audit(layout, team_name, "operator_action", author, {"action": "work " + action, "id": item.id if item else None})
        return
    audit(layout, team_name, "author_mismatch", author, {"action": "work " + action, "id": item.id if item else None})
    raise HerdrTeamError("author_mismatch", "work {} is for the operator".format(action), EXIT_REFUSED, {"action": action, "author": author.name})


def _require_ruling(layout: Any, team_name: str, author: Author, item: Optional[W.Item], doc: Dict[str, Any], action: str) -> None:
    if _cross_team_gate(layout, team_name, author, action, item):
        return
    """Who may rule on a work item: the operator (or a delegate), the manager, or the requester.

    A ruling decides an item that has no attempt, so it is a judgement about
    work rather than a settlement of work. The operator's word is the
    natural authority -- every brief in this team says "the operator rules"
    -- and the team manager judges its own queue.

    2026-12-10, operator decision: the requester may now rule as well. The
    earlier rationale refused them ("the requester wants the work done, and
    letting them rule it done would route around the review the item names"),
    which still describes the risk -- a requester who rules their own item
    done skips its review. The operator accepted that trade to stop requesters
    being stuck on a queue only a manager or the operator could clear.

    An operator acting through a grant is audited, as every other delegated
    operator act is.
    """
    if author.trusted_human:
        return
    if getattr(author, "operator", False) and author.is_member and author.verified:
        audit(layout, team_name, "operator_action", author, {"action": "work " + action, "id": item.id if item else None})
        return
    if author.is_member and author.verified and author.name in _managers(doc):
        return
    if item is not None and author.is_member and author.verified and author.name == item.requester:
        return
    audit(layout, team_name, "author_mismatch", author, {"action": "work " + action, "id": item.id if item else None})
    raise HerdrTeamError(
        "author_mismatch",
        "work {} is for the operator (or a delegate the operator granted it to), or the team manager".format(action),
        EXIT_REFUSED, {"action": action, "author": author.name, "id": item.id if item else None},
    )


def _require_lead(layout: Any, team_name: str, author: Author, item: Optional[W.Item], doc: Dict[str, Any], action: str) -> str:
    """The operator (or a delegate), or this team's own manager/lead. Returns which.

    The companion to ``_require_operator`` for the surfaces where the team's own
    leadership stands in the operator's place: the operator is not in the team's
    loop, so a gate only the operator can satisfy is a gate that never opens.
    This is the same reasoning ``_verdict_holder`` applies to a review slot.

    It is NOT a widening of who may act on their own work: a plain member is
    still refused, and the caller keeps whatever further refusal it applies.
    """
    if _cross_team_gate(layout, team_name, author, action, item):
        return "cross_team_manager"
    if author.trusted_human:
        return "operator"
    if getattr(author, "operator", False) and author.is_member and author.verified:
        audit(layout, team_name, "operator_action", author, {"action": "work " + action, "id": item.id if item else None})
        return "delegate"
    if _is_team_lead(author, doc):
        authority = "manager" if author.name in _managers(doc) else "lead"
        audit(layout, team_name, "lead_action", author, {"action": "work " + action, "id": item.id if item else None, "authority": authority})
        return authority
    audit(layout, team_name, "author_mismatch", author, {"action": "work " + action, "id": item.id if item else None})
    raise HerdrTeamError(
        "author_mismatch",
        "work {} is for the operator (or a delegate the operator granted it to), or the team manager or lead".format(action),
        EXIT_REFUSED, {"action": action, "author": author.name, "id": item.id if item else None},
    )


def _require_verified_member(author: Author, action: str) -> None:
    if not author.is_member:
        raise HerdrTeamError("not_a_member", "work {} runs from a member's own pane; you are {}".format(action, author.name), EXIT_REFUSED, {"author": author.name, "via": author.via})
    if not author.verified:
        raise HerdrTeamError("author_unverified", "work {} needs a verified member pane ({})".format(action, author.reason or "identity unverified"), EXIT_REFUSED, {"author": author.name, "via": author.via})


def _is_remote_reviewer(author: Author, reviewers: Sequence[str], session: Any = None,
                        team_name: str = "") -> bool:
    """The author is a reviewer named as ``team:<team>/<member>`` for its own team (T-13).

    A review from another team is matched on the pair the entry records -- the
    author's own team and name -- so a same-named seat on a different team can
    never take the verdict. The two teams must also be ACTIVEly linked: the
    authority is scoped to this item through the link, never team membership
    (lead ruling 2026-12-13).
    """
    team = str(getattr(author, "team", "") or "")
    if not team or team == team_name:
        return False
    for entry in reviewers:
        if not isinstance(entry, str) or not entry.startswith("team:"):
            continue
        want_team, _sep, want_name = entry[len("team:"):].partition("/")
        if want_team != team or want_name != author.name:
            continue
        if session is None:
            return False
        try:
            found = _links.find(session, team_name, team)
        except Exception:  # noqa: BLE001 - an unreadable link registry is not a link
            found = None
        return bool(found is not None and found.active)
    return False


def _is_item_reviewer(author: Author, item: Optional[W.Item], doc: Dict[str, Any],
                      session: Any = None, team_name: str = "") -> bool:
    """Is this author one of the item's reviewers - named in ``review_by``, a
    holder of a role it names, a linked reviewer from another team - or already
    on its review record?"""
    if item is None or not author.is_member or not author.verified:
        return False
    if author.name in _expand_reviewers(doc, item.review_by):
        return True
    if _is_remote_reviewer(author, item.review_by, session, team_name):
        return True
    return any(r.get("by") == author.name for r in item.reviews)


def _approved_the_attempt(item: W.Item, author_name: str) -> Optional[str]:
    """What this author approved that they may not reopen, or ``None`` (W-38).

    A reviewer may reopen an item they did not approve; one who approved the
    attempt being reopened sends the defect back through the requester or the
    manager instead. An approval belongs to an attempt when it was recorded
    at or after that attempt was claimed, so a fresh attempt opened after a
    reopen is not the attempt the approval covered.
    """
    attempt = item.attempt
    for review in item.reviews:
        if review.get("by") != author_name or review.get("verdict") != "approved":
            continue
        if attempt is None:
            return "the approval of {}".format(item.id)
        at = W.store_parse_iso(review.get("at"))
        claimed = W.store_parse_iso(attempt.claimed_at)
        if at is None or claimed is None or at >= claimed:
            return "attempt {} of {}".format(attempt.n, item.id)
    return None


def _require_reopen(layout: Any, team_name: str, author: Author, item: W.Item, doc: Dict[str, Any]) -> None:
    """Who may reopen a settled item for a defect (W-38).

    The requester, the manager and the operator keep the authority they have.
    A reviewer gains one, and only one: on an item they did not approve in
    the attempt being reopened, with the reason on the record. A reviewer who
    approved that attempt is refused and the refusal names why, because that
    route is the lead's and the requester's - an author_mismatch answers a
    misuse here, not a defect.
    """
    if _can_manage(author, item, doc):
        if getattr(author, "operator", False) and not author.trusted_human:
            audit(layout, team_name, "operator_action", author, {"action": "work reopen", "id": item.id})
        return
    if _is_item_reviewer(author, item, doc, layout.session, team_name):
        approved = _approved_the_attempt(item, author.name)
        if approved is None:
            return
        audit(layout, team_name, "author_mismatch", author, {"action": "work reopen", "id": item.id})
        raise HerdrTeamError(
            "author_mismatch",
            "you approved {}; a reopen for a defect is the requester's ({}) or the manager's".format(approved, item.requester),
            EXIT_REFUSED, {"action": "reopen", "author": author.name, "id": item.id, "approved": approved},
        )
    audit(layout, team_name, "author_mismatch", author, {"action": "work reopen", "id": item.id})
    raise HerdrTeamError(
        "author_mismatch",
        "work reopen is for the requester ({}), the manager or the operator".format(item.requester),
        EXIT_REFUSED, {"action": "reopen", "author": author.name, "id": item.id},
    )


def _expand_reviewers(doc: Dict[str, Any], review_by: Sequence[str]) -> List[str]:
    names: List[str] = []
    for entry in review_by:
        if entry.startswith("role:"):
            holders = [str(m.get("name")) for m in role_holders(doc, entry[len("role:"):])]
        elif entry == AUTHOR_HUMAN:
            holders = [AUTHOR_HUMAN]
        elif entry.startswith("adversarial:"):
            # adversarial:panel_name or adversarial:auto - panel members resolved at review time
            holders = [entry]  # Keep as-is for validation; panel resolved during review
        else:
            holders = [entry]
        for name in holders:
            if name not in names:
                names.append(name)
    return names


def _is_adversarial_review(item: 'W.Item') -> bool:
    """Check if this item uses adversarial review."""
    return any(r.startswith("adversarial:") for r in item.review_by)


def _resolve_adversarial_panel(doc: Dict[str, Any], spec: str) -> List[str]:
    """Resolve an adversarial panel spec to agent names.
    
    Spec formats:
    - "auto" -> pick 3 agents with different roles/kinds (excluding owner)
    - "role1,role2,role3" -> holders of those roles
    - "config:panel_name" -> look up in team config
    """
    if spec == "auto":
        members = [m for m in agent_members(doc) if m.get("name")]
        # Prefer diverse kinds/roles, exclude owner (resolved at call site)
        return [str(m.get("name")) for m in members[:3]]
    elif spec.startswith("config:"):
        panel_name = spec[len("config:"):]
        config = doc.get("config") if isinstance(doc.get("config"), dict) else {}
        # Adversarial panels are under config.work.adversarial_panels
        work_config = config.get("work") if isinstance(config.get("work"), dict) else {}
        panels = work_config.get("adversarial_panels") if isinstance(work_config.get("adversarial_panels"), dict) else {}
        panel = panels.get(panel_name)
        if isinstance(panel, dict) and isinstance(panel.get("members"), list):
            return [str(m) for m in panel["members"] if isinstance(m, str)]
        # A bare list is the shape a human writes first:
        #   {"brief-panel": ["alice", "bob"]}
        # Returning [] for it would turn a plausible config into a panel that
        # quietly does not exist, so accept it rather than fail silently.
        if isinstance(panel, list):
            return [str(m) for m in panel if isinstance(m, str)]
        return []
    else:
        # Comma-separated role names: "security,performance,maintainability"
        roles = [r.strip() for r in spec.split(",") if r.strip()]
        holders = []
        for role in roles:
            role_holders_list = role_holders(doc, role)
            for m in role_holders_list:
                name = str(m.get("name"))
                if name not in holders:
                    holders.append(name)
        return holders


def _validate_reviewers(doc: Dict[str, Any], team_name: str, review_by: Sequence[str],
                        session: Any = None) -> List[str]:
    out: List[str] = []
    for raw in review_by:
        # Handle adversarial: specs as a single entry (don't split by comma)
        # because the comma inside adversarial: is part of the spec, not a separator
        if raw.strip().startswith("adversarial:"):
            entry = raw.strip()
            if entry not in out:
                out.append(entry)
            continue
        for entry in (part.strip() for part in raw.split(",")):
            if not entry:
                continue
            if entry.startswith("role:"):
                role_name = entry[len("role:"):]
                holders = role_holders(doc, role_name)
                if not holders:
                    # A role nobody holds adds nobody - this is not an error
                    # (the template's default reviewer role may not have a holder)
                    continue
                for m in holders:
                    name = str(m.get("name"))
                    if name not in out:
                        out.append(name)
            elif entry == AUTHOR_HUMAN:
                if AUTHOR_HUMAN not in out:
                    out.append(AUTHOR_HUMAN)
            elif entry.startswith("adversarial:"):
                # Accept adversarial: prefix; panel resolved at review time
                if entry not in out:
                    out.append(entry)
            elif entry.startswith("team:"):
                # A reviewer from another team (T-13): team:<team>/<member>.
                # The other roster is read once, read-only; a name that is not
                # there is refused rather than stored as a reviewer nobody holds.
                team_part, _sep, member_part = entry[len("team:"):].partition("/")
                if not team_part or not member_part or session is None:
                    raise HerdrTeamError(
                        "recipient_unknown",
                        "a cross-team reviewer is written team:<team>/<member>: {!r}".format(entry),
                        EXIT_REFUSED, {"entry": entry})
                try:
                    other_doc = store.read_json(session.team(team_part).team_json, default=None)
                except Exception:  # noqa: BLE001 - an unreadable team has nobody to vouch for
                    other_doc = None
                names = [str(m.get("name")) for m in (other_doc or {}).get("members", []) if isinstance(m, dict)]
                if member_part not in names:
                    raise HerdrTeamError(
                        "recipient_unknown",
                        "{} is not on team {}'s roster".format(member_part, team_part),
                        EXIT_REFUSED, {"entry": entry, "roster": names})
                if entry not in out:
                    out.append(entry)
            else:
                entry = str(member_or_raise(doc, entry, team_name).get("name"))
                if entry not in out:
                    out.append(entry)
    return out


def _owner_name(doc: Dict[str, Any], team_name: str, author: Author, raw: Optional[str]) -> Optional[str]:
    if not raw:
        return None
    if raw == "me":
        if not author.is_member:
            raise UsageError("--to me is for a member; name the member")
        return author.name
    return str(member_or_raise(doc, raw, team_name).get("name"))


def _post(layout: Any, team: Any, doc: Dict[str, Any], author: Author, to: Sequence[Optional[str]], kind: str, text: str, meta: Dict[str, Any], refs: Optional[List[str]] = None) -> Optional[int]:
    """One authored board post about a work item, to everyone concerned except the author."""
    recipients: List[str] = []
    for name in to:
        if not name or name == author.name or name in recipients:
            continue
        if name not in ("all", AUTHOR_HUMAN) and find_member(doc, name, allow_retired=False) is None:
            continue
        recipients.append(name)
    if not recipients:
        return None
    record = build_record(author, recipients, kind, text, refs=[r for r in (refs or []) if r], socket_path=os.fspath(layout.socket), from_gen=member_generation(doc, author))
    record["work"] = meta
    return board_append(team, record)


def _event(author: Author, doc: Dict[str, Any], op: str, work_id: Optional[str], **fields: Any) -> Dict[str, Any]:
    event: Dict[str, Any] = {"op": op, "id": work_id, "by": author.name, "by_via": author.via, "by_gen": member_generation(doc, author)}
    event.update({k: v for k, v in fields.items() if v is not None})
    return event


def _announce_ready(layout: Any, team: Any, doc: Dict[str, Any], before: Dict[str, W.Item], after: Dict[str, W.Item]) -> List[int]:
    """``work_ready`` for each item a settlement just unblocked: its owner (or the manager) is woken."""
    seqs: List[int] = []
    for item in W.newly_ready(before, after):
        target = item.owner or _manager(doc) or AUTHOR_HUMAN
        text = "{} is ready: what it waits on is done ({}). {}".format(
            item.id, ", ".join(item.deps),
            "Start with: {} work claim {}".format(CLI, item.id) if item.owner else "Assign it: {} work assign {} <member>".format(CLI, item.id))
        try:
            seqs.append(_roster.append_system_record(team, "work_ready", text, to=[target], extra={"work": {"id": item.id, "op": "ready"}}, socket=os.fspath(layout.socket)))
        except HerdrTeamError:
            continue
    return seqs


def _set_task(team: Any, name: str, text: str) -> None:
    """Claiming work is what a member does now, so the headline beside its name follows."""
    try:
        path = task_file(team, name)
        store.write_json(path, {"v": 1, "member": name, "text": text, "headline": headline(text), "set_at": store.now_iso()})
    except (HerdrTeamError, OSError):
        pass


def _load_item(team: Any, raw_id: Any) -> Tuple[Dict[str, W.Item], W.Item]:
    work_id = W.parse_id(raw_id)
    from herdr_team import work_store as WS
    # Beads-native mode: the authoritative item comes from beads, never the cache.
    if WS.native_enabled(team):
        # W-72: reconcile BEFORE projecting, so a bead write that never reached
        # the cache is repaired by this read rather than reported as a divergence
        # the caller then has to work around. Best-effort by design: a reconcile
        # failure must not stop a read of the authoritative side.
        _reconcile_pending(team)
        store = WS.get_store(team)
        items = store.load(team)   # fast projection for context (list/hints)
        native_item = store.load_item_native(team, work_id)
        if native_item is not None:
            items[work_id] = native_item
    else:
        items = W.load(team)
    item = items.get(work_id)
    if item is None:
        raise HerdrTeamError("work_not_found", "no work item {}".format(work_id), EXIT_REFUSED, {"id": work_id})
    return items, item


def _reconcile_pending(team: Any) -> Dict[str, Any]:
    """W-72: apply bead-accepted events the derived cache never recorded.

    Returns the outcome so tests and `work verify` can report what healed. An
    unresolved record (the bead could not be read) is reported, never guessed at.
    A record that can no longer be applied is classified rather than fatal: a
    superseded hint is dropped, and anything else is reported as a conflict with
    its record kept, so the divergence stays visible instead of taking the whole
    pass down with it.
    """
    from herdr_team import work_store as WS
    empty = {"applied": [], "settled": [], "discarded": [], "unresolved": [],
             "superseded": [], "conflicts": []}
    if not WS.native_enabled(team):
        return empty
    try:
        from herdr_team import work_pending as PEND
        return PEND.reconcile(team)
    except Exception:  # noqa: BLE001 - a read must not fail because self-heal did
        return dict(empty, error=True)




def _native_append(team, author, doc, event, before=None):
    """Beads-native write seam (CC-01).

    In native mode the authoritative bead mutation and its structured lifecycle
    comment happen BEFORE the derived work.jsonl event. A comment failure raises
    NativeWriteError and records the fault; no derived event is appended.
    Other modes keep the existing cache-first behaviour byte-for-byte.

    ``before`` is the authoritative item map a caller already read (``_load_item``
    returns one with the target item freshly reconstructed from beads). Passing it
    avoids a second per-item beads read on every write. When it is omitted,
    native mode reads the one event item fresh -- comments included -- and
    validates against that, never against the JSON cache.
    """
    from herdr_team import work_store as WS
    # W-72: bound before the native branch. The cache append below runs in BOTH
    # modes, so a token only assigned inside the native branch would raise
    # UnboundLocalError on every non-native write.
    token = None
    if WS.native_enabled(team):
        # Refuse an impossible transition BEFORE the bead is touched. The bead
        # write is authoritative and its lifecycle comment is written last, so
        # validating only afterwards (as CC-01 originally did) left a refused
        # claim/approval recorded on the bead: W-418 was reviewed and approved,
        # then reopened to in_progress by late `work claim`s that W.append
        # refused, and W-425 collected three CLAIM comments for one attempt that
        # never settled (2026-12-05). Pre-checking here means a refusal changes
        # nothing anywhere.
        caller_map = before is not None
        before = before if before is not None else W.load(team)
        work_id = event.get("id")
        # The JSON cache is NOT authoritative in native mode: it can be empty or
        # can lag beads, so it may show no attempt for an item that already has
        # one. Validating against it let a second `claim` through (W-425's three
        # phantom CLAIM comments, each n=1). When the caller did not hand us a
        # fresh map, read the one item from beads -- comments included, so its
        # attempts are reconstructed -- and validate against that. Writes are
        # rare, so one extra read is the right trade.
        if not caller_map and isinstance(work_id, str) and work_id:
            authoritative = None
            try:
                authoritative = WS.get_store(team).load_item_native(team, work_id)
            except Exception:  # noqa: BLE001 - a failed read falls back to the cache
                authoritative = None
            if authoritative is not None:
                before[work_id] = authoritative
        if not event.get("id"):
            event["id"] = W.next_id(before)
        if event.get("op") == W.OP_CLAIM:
            # Same decision point as `n` below: the CLAIM comment is built from
            # this event before W.append replays it, and the fit gate's
            # by_role/by_team must say what the roster says now. W.append
            # recomputes both under team_lock; without this the bead comment
            # and the cache event could carry different identities (D-4).
            W.claim_actor_identity(team, event)
        if event.get("op") == W.OP_CLAIM and not isinstance(event.get("n"), int):
            # The lifecycle comment is written before W.append replays the event,
            # so the attempt number has to be decided here -- from the
            # authoritative item, not from the event. Every CLAIM comment used to
            # default to n=1, which made a re-claim after changes collapse into
            # the settled attempt 1: the item read back as changes_requested, the
            # supervisor claimed it again on every pass, and each pass added
            # another CLAIM comment without moving anything (W-425, 2026-12-05).
            claim_item = before.get(str(event["id"]))
            if claim_item is not None:
                event["n"] = len(getattr(claim_item, "attempts", []) or []) + 1
        if event.get("op") == W.OP_UNBLOCK and not event.get("blocked_from"):
            # native_write decides the bead's restored status from the event, and
            # W._apply decides the cache's from the same field. Both read it here,
            # from the authoritative item, so the two cannot disagree.
            unblock_item = before.get(str(event["id"]))
            if unblock_item is not None:
                event["blocked_from"] = unblock_item.blocked_from
        if event.get("op") == W.OP_BLOCK and not event.get("blocked_from"):
            # Same reason as `n` above: the BLOCKED comment is rendered from the
            # event before W.append replays it, so the standing this block
            # interrupts has to be decided here, from the authoritative item.
            # A native read only ever sees that comment, so a block that omits
            # the field leaves the bead unable to say what an unblock restores.
            block_item = before.get(str(event["id"]))
            if block_item is not None and block_item.status != W.STATUS_BLOCKED:
                event["blocked_from"] = block_item.status
        # CC-01: stamp `at` before native_write so the bead comment and the
        # derived cache event record the same timestamp (W-48, 2026-11-25:
        # the comment previously had at= empty because W.append added `at`
        # only after native_write had already built the comment).
        event.setdefault("at", store.now_iso())
        try:
            W.validate(before, event)
        except HerdrTeamError:
            # A read that failed or raced can still leave `before` stale. Re-read
            # once against the authoritative item before refusing, so the guard
            # catches real phantom transitions without blocking a legitimate one.
            work_id = event.get("id")
            authoritative = None
            if isinstance(work_id, str):
                try:
                    authoritative = WS.get_store(team).load_item_native(team, work_id)
                except Exception:  # noqa: BLE001 - a failed re-read must not mask the refusal
                    authoritative = None
            if authoritative is None:
                raise
            before[work_id] = authoritative
            W.validate(before, event)
        if event.get("op") == W.OP_CREATE:
            # A create has no assigned W-ID until it is allocated; allocate it
            # from the state already read above, then create the bead from the
            # stored event. All other mutations keep CC-01 ordering: bead +
            # comment before the cache event.
            before, after, stored = W.append(team, event, before=before)
            try:
                WS.native_write(team, stored, getattr(author, "name", None))
                WS.clear_native_fault(team)
            except WS.NativeWriteError as exc:
                WS.mark_native_fault(team, getattr(exc, "message", str(exc)))
                raise
            return before, after, stored
        # W-72: record the intent AFTER validation (a refused write must leave no
        # record) and BEFORE the bead is touched, so a crash inside the
        # multi-step `bd` write still leaves a hint the read path can resolve
        # against the bead.
        try:
            from herdr_team import work_pending as PEND
            token = PEND.record_pending(team, event, getattr(author, "name", None))
        except Exception:  # noqa: BLE001 - the window is a risk, never a reason to refuse work
            token = None
        try:
            WS.native_write(team, event, getattr(author, "name", None))
            WS.clear_native_fault(team)
        except WS.NativeWriteError as exc:
            # The bead write raised, but `native_write` is multi-step and writes
            # its lifecycle comment LAST, so it may have moved the bead before
            # failing. The record is therefore NOT dropped here on the assumption
            # that nothing happened: it is left for the read path to resolve from
            # the bead. Dropping it would discard a real mutation -- the exact
            # silent half-write W-61 diagnosed.
            WS.mark_native_fault(team, getattr(exc, "message", str(exc)))
            raise
        from herdr_team import work_pending as PEND
        PEND.mark_committed(team, token)
    try:
        before, after, stored = W.append(team, event, before=before)
    except Exception:
        # The cache refused an event the bead already accepted. Leave the record
        # in place: the next read replays it, instead of the divergence becoming
        # permanent (W-61's shape on W-58, and W-55's on 2026-12-08).
        raise
    else:
        from herdr_team import work_pending as PEND
        PEND.discard_pending(team, token)
        return before, after, stored

def _acceptance_policy(doc: Dict[str, Any]) -> str:
    config = doc.get("config") if isinstance(doc.get("config"), dict) else {}
    work_cfg = config.get("work") if isinstance(config.get("work"), dict) else {}
    policy = work_cfg.get("acceptance", W.DEFAULT_ACCEPTANCE_POLICY)
    return policy if policy in W.ACCEPTANCE_POLICIES else W.DEFAULT_ACCEPTANCE_POLICY


def _brief_from_args(args: argparse.Namespace) -> Dict[str, str]:
    brief: Dict[str, str] = {}
    brief_file = getattr(args, "brief_file", None)
    if brief_file:
        try:
            text = Path(os.path.expanduser(brief_file)).read_text(encoding="utf-8")
        except OSError as err:
            raise HerdrTeamError("file_unreadable", "cannot read {}: {}".format(brief_file, err), EXIT_REFUSED, {"path": brief_file})
        brief.update(W.parse_brief_markdown(text))
    for key in W.BRIEF_FIELDS:
        value = getattr(args, key, None)
        if value is not None:
            brief[key] = value
    return {k: _clean(v, W.MAX_FIELD_CHARS, k) for k, v in brief.items() if v and v.strip()}


def _cross_ref_resolver(layout: Any) -> Callable[[str, str], Optional[W.Item]]:
    """Resolve a cross-team ref live and read-only: one read per team (W-147).

    A reference stores where the other item lives, never its status (ADR-X-03),
    so every display resolves it against that team's store. An unreadable team
    answers nothing -- and waiting_on_refs counts that as waiting, not done.
    """
    cache: Dict[str, Dict[str, W.Item]] = {}

    def resolve(team_name: str, item_id: str) -> Optional[W.Item]:
        if team_name not in cache:
            try:
                cache[team_name] = W.load(layout.team(team_name))
            except Exception:  # noqa: BLE001 - a missing or unreadable team is not a satisfied ref
                cache[team_name] = {}
        return cache[team_name].get(item_id)
    return resolve


def _row(item: W.Item, items: Dict[str, W.Item], doc: Dict[str, Any],
         resolve: Optional[Callable[[str, str], Optional[W.Item]]] = None) -> Dict[str, Any]:
    row = item.to_json()
    row["ready"] = W.is_ready(item, items, resolve)
    row["waiting_on"] = W.waiting_on(item, items, resolve)
    row["hints"] = W.hints(item, items, _members(doc), _managers(doc))
    row["attention"] = [h["attention"] for h in row["hints"] if h["for"] != "nobody"]
    row["next"] = next((h["argv"] for h in row["hints"] if h["for"] != "nobody"), None)
    return row


def _line(item: W.Item, items: Dict[str, W.Item],
          resolve: Optional[Callable[[str, str], Optional[W.Item]]] = None) -> str:
    extra = []
    rank = W.priority_of(item)
    if rank != W.DEFAULT_PRIORITY:
        extra.append("rank {}".format(rank))
    if item.attempt is not None and item.status in W.ACTIVE:
        extra.append("attempt {}".format(item.attempt.n))
    waiting = W.waiting_on(item, items, resolve)
    if waiting and item.status in (W.STATUS_OPEN, W.STATUS_ASSIGNED):
        extra.append("waits on " + ", ".join(waiting))
    elif W.is_ready(item, items, resolve):
        extra.append("ready")
    if item.status == W.STATUS_BLOCKED and item.block_reason:
        extra.append(W.clip(item.block_reason, 40))
    return "{:<6} {:<17} {:<24} {}{}".format(item.id, item.status, item.owner or "-", W.clip(item.title, 60), "  ({})".format("; ".join(extra)) if extra else "")


# --------------------------------------------------------------------------
# subcommands


def _add(args: argparse.Namespace) -> int:
    layout, _api, author, team_name, team, doc = _open_team(args, require_server=False, write=True)
    # WC-4: the cross-team gate runs for every author; in-team it is a no-op.
    _cross_team_gate(layout, team_name, author, "add")
    if author.name == "system":
        raise HerdrTeamError("author_mismatch", "hooks and startup processes cannot add work", EXIT_REFUSED)
    if author.is_member and not author.verified:
        raise HerdrTeamError("author_unverified", "work add needs a verified member pane ({})".format(author.reason or "identity unverified"), EXIT_REFUSED)
    if not author.is_member and not _can_manage(author, None, doc):
        _require_manage(layout, team_name, author, None, doc, "add")
    if getattr(args, "template", None):
        return _add_from_formula(args, layout, author, team_name, team, doc)
    title = _clean(args.title, W.MAX_TITLE_CHARS, "title")
    if not title:
        raise UsageError("work needs a title")
    brief = _brief_from_args(args)
    # item_type: the type and who may claim it (routing data, validated here).
    from herdr_team import task_types as _tt
    task_type = str(args.type) if getattr(args, "type", None) else None
    fill: Dict[str, Any] = {}
    if task_type:
        _tt.validate_type(team, task_type)
    if getattr(args, "fill_open", False):
        fill = {"by": "open"}
    elif getattr(args, "fill_role", None):
        if not task_type:
            raise UsageError("--fill-role needs --type")
        fill = {"by": "role", "roles": _tt.validate_fill(_tt.validate_type(team, task_type), args.fill_role)}
    if getattr(args, "fill_team", None):
        if str(args.fill_team) not in layout.session.list_teams():
            raise HerdrTeamError("work_team_unknown", "{} is not a team in this session".format(args.fill_team),
                                 EXIT_REFUSED, {"team": args.fill_team, "teams": layout.session.list_teams()})
        fill.setdefault("by", "open")
        fill["team"] = str(args.fill_team)
    missing = W.missing_brief(brief)
    policy = _acceptance_policy(doc)
    if not args.quick and "acceptance" in missing:
        if policy == "require":
            raise HerdrTeamError("brief_incomplete", "this team requires --acceptance: the evidence that proves it is done", EXIT_REFUSED, {"missing": missing})
        if policy == "warn":
            warn(args, "no --acceptance: say what evidence proves {} done (or pass --quick)".format("it is"))
    owner = _owner_name(doc, team_name, author, args.to)
    config = doc.get("config") if isinstance(doc.get("config"), dict) else {}
    default_review = (config.get("work") or {}).get("review_by") if isinstance(config.get("work"), dict) else None
    # Combine command-line reviewers with team config default reviewers
    all_review_specs = list(args.review_by or [])
    for entry in (default_review or []):
        if isinstance(entry, str):
            all_review_specs.append(entry)
    # Handle --brief-panel: add adversarial:brief-panel to review specs
    if getattr(args, "brief_panel", False):
        all_review_specs.append("adversarial:brief-panel")
    # Validate all reviewers together (including adversarial specs)
    reviewers = _validate_reviewers(doc, team_name, all_review_specs, layout.session)
    # P1-5: an explicitly requested reviewer panel that resolves to nobody
    # silently removes the review gate (settle then goes straight to done).
    if (args.review_by or []) and not reviewers:
        raise HerdrTeamError("work_no_reviewers",
                             "--review-by resolved to no holder; name a reviewer explicitly",
                             EXIT_REFUSED, {"review_by": list(args.review_by or [])})
    # Expand reviewers (role: -> holders, adversarial: stays as-is for resolution at review time)
    expanded = _expand_reviewers(doc, reviewers)
    # Remove owner from reviewers (nobody reviews their own work), and give the
    # verdict a seat that can give it when the item names the operator.
    reviewers = _reviewable(doc, expanded, owner)
    raw_deps = W.clean_list((",".join(args.deps or [])).split(","), "dependencies")
    if raw_deps:
        # The dependency gate must read the authority. The cache is the field a
        # dep divergence empties (W-437/W-441-W-446 had json_deps:[]), so gating
        # on it passed work whose blocker was invisible
        # (SYNAPSE-STALL-20261206-06 residual B).
        from herdr_team import work_store as _ws_deps
        try:
            dep_items = _ws_deps.load_for_display(team)
        except _ws_deps.DisplayReadUnavailable as err:
            raise HerdrTeamError(
                "work_deps_unverified",
                "cannot check --deps: {}".format(err.message),
                EXIT_REFUSED, {"deps": raw_deps, "reason": err.reason}) from err
        deps = W.check_deps(dep_items, None, raw_deps)
    else:
        deps = W.check_deps(W.load(team), None, raw_deps)
    epic = W.parse_id(args.epic) if getattr(args, "epic", None) else None
    run = getattr(args, "run", None) or config.get("default_run_label")
    _before, after, event = _native_append(team, author, doc, _event(author, doc, W.OP_CREATE, None, title=title, brief=brief, owner=owner, deps=deps, review_by=reviewers, epic=epic, run=run, priority=getattr(args, "priority", W.DEFAULT_PRIORITY), task_type=task_type, fill=fill or None, **({"anchor": True} if getattr(args, "anchor", False) else {})))
    item = after[event["id"]]
    # Tier 1: mirror to beads
    from herdr_team import work_store as WS
    bead_id = WS.mirror_add(team, item)
    if bead_id:
        # Store bead_id on the work item
        _before2, after2, _ev2 = _native_append(team, author, doc, _event(author, doc, W.OP_UPDATE, item.id, bead_id=bead_id))
        item = after2[item.id]
    elif WS.native_enabled(team) and deps:
        # Native create already made the bead; add_mirror cannot resolve its
        # siblings (no cached bead_id), so wire the dependency graph explicitly.
        WS.sync_bead_deps(team, item.id, deps)
    audit(layout, team_name, "work_add", author, {"id": item.id, "owner": owner, "deps": deps, "review_by": reviewers, "bead_id": bead_id, "epic": epic})

    # Handle --brief-panel: resolve panel members and initialize dispositions tracking
    brief_panel_members: List[str] = []
    if getattr(args, "brief_panel", False):
        # Resolve the brief-panel from config
        panel_specs = [r[len("adversarial:"):] for r in reviewers if r.startswith("adversarial:")]
        for spec in panel_specs:
            if spec == "brief-panel":
                brief_panel_members.extend(_resolve_adversarial_panel(doc, "config:brief-panel"))
        # Exclude owner from panel
        brief_panel_members = [m for m in brief_panel_members if m != owner]
        # Initialize brief_panel_dispositions with panel members (empty = pending)
        if brief_panel_members:
            _before3, after3, _ev3 = _native_append(team, author, doc, _event(author, doc, W.OP_UPDATE, item.id, brief_panel_members=brief_panel_members))
            item = after3[item.id]
            # Notify panel members
            acceptance = brief.get("acceptance", "No acceptance criteria specified")
            deliverable = brief.get("deliverable", "No deliverable specified")
            panel_notify = (
                "BRIEF PANEL SEATED\n"
                "Work: {} ({})\n"
                "Owner: {}\n"
                "Deliverable: {}\n"
                "Acceptance: {}\n"
                "Panel: {}\n"
                "Please provide your disposition on the brief using: {} work brief-panel-disposition {} --disposition approved|changes|concern [--note \"...\"]"
            ).format(item.id, item.title, owner or "unassigned", deliverable, acceptance, ", ".join(brief_panel_members), CLI, item.id)
            _post(layout, team, doc, author, brief_panel_members + [owner] if owner else brief_panel_members, "request", panel_notify, {"id": item.id, "op": "brief_panel_seated", "panel": brief_panel_members})

    meta = {"id": item.id, "op": "assign" if owner else "open"}
    if epic:
        meta["epic"] = epic
    done_when = " Done when: {}.".format(W.clip(brief["acceptance"], 200)) if brief.get("acceptance") else ""
    waits = " It waits on {}.".format(", ".join(deps)) if deps and not W.deps_done(item, after) else ""
    under = " Under epic {}.".format(epic) if epic else ""
    if brief_panel_members:
        waits += " Brief panel dispositions required before claimable."
    if owner:
        seq = _post(layout, team, doc, author, [owner], "request", "{} for you: {}.{}{}{} Brief: {} work show {}".format(item.id, title, done_when, waits, under, CLI, item.id), meta)
    else:
        seq = _post(layout, team, doc, author, ["all"], "note", "{} is open: {}.{}{}{} Take it with: {} work claim {}".format(item.id, title, done_when, waits, under, CLI, item.id), meta)
    payload = {"team": team_name, "work": _row(item, after, doc), "board_seq": seq, "missing_brief": missing}
    return emit(args, payload, "{} created{}: {}".format(item.id, " for {}".format(owner) if owner else " (open)", title))


def _add_from_formula(args: argparse.Namespace, layout: Any, author: Any,
                      team_name: str, team: Any, doc: Dict[str, Any]) -> int:
    """Tier 4c — instantiate a formula as a dependency-ordered set of work items."""
    import herdr_team.tier4 as T4
    from herdr_team import work_store as WS

    variables: Dict[str, str] = {}
    for raw in (getattr(args, "template_vars", None) or []):
        key, sep, value = str(raw).partition("=")
        if sep:
            variables[key.strip()] = value.strip()
    compiled = T4.compile_formula(team, str(args.template), variables)
    if not compiled or not compiled.get("steps"):
        raise HerdrTeamError("formula_not_found",
                             "no usable formula named {}".format(args.template),
                             EXIT_REFUSED, {"template": args.template})
    created: List[W.Item] = []
    gates: List[Dict[str, Any]] = []
    run = getattr(args, "run", None)
    if not run:
        cfg = doc.get("config") if isinstance(doc.get("config"), dict) else {}
        run = cfg.get("default_run_label")
    for step in compiled["steps"]:
        deps = [created[idx].id for idx in step.get("deps", []) if 0 <= idx < len(created)]
        # Beads-native mode: a formula step is an ordinary create, so it must go
        # through the same bead-first seam as `work add`. Writing only the JSON
        # cache here left each step without an authoritative bead, and `work
        # verify` (which iterates beads) could not see the orphan.
        _before, after, event = _native_append(
            team, author, doc,
            _event(author, doc, W.OP_CREATE, None, title=step["title"],
                   brief=step.get("brief") or {}, owner=step.get("assignee"),
                   deps=deps, run=run),
        )
        item = after[event["id"]]
        bead_id = WS.mirror_add(team, item)
        if bead_id:
            _b2, after2, _e2 = _native_append(team, author, doc, _event(author, doc, W.OP_UPDATE, item.id,
                                                     bead_id=bead_id))
            item = after2[item.id]
        elif WS.native_enabled(team) and deps:
            # add_mirror cannot resolve native dependencies (no cached
            # bead_id); wire the step chain into bd explicitly and fail closed.
            WS.sync_bead_deps(team, item.id, deps)
        created.append(item)
        if step.get("gate"):
            gate_type, _sep, condition = str(step["gate"]).partition(":")
            gates.append(T4.gate_add(team, item.id, gate_type or "human",
                                     condition or None,
                                     reason="formula {} step {}".format(compiled["name"],
                                                                       step["name"])))
    items = W.load(team)
    audit(layout, team_name, "work_formula", author,
          {"template": compiled["name"], "work": [i.id for i in created]})
    payload = {"team": team_name, "template": compiled["name"],
               "work": [_row(i, items, doc) for i in created], "gates": gates}
    text = "{} instantiated {} work item(s) from {}: {}".format(
        compiled["name"], len(created), compiled["name"], ", ".join(i.id for i in created))
    return emit(args, payload, text)


def _list(args: argparse.Namespace) -> int:
    layout, _api, author, team_name, team, doc = _open_team(args, require_server=False)
    if getattr(args, "all_repos", False):
        import herdr_team.tier4 as T4
        work = T4.all_repo_work(team)

        def cross_repo_text() -> str:
            if not work:
                return "no work items in any federated repo"
            return "\n".join(
                "{:<12} {:<12} {:<18} {}{}".format(
                    str(r.get("work_id") or r.get("bead_id") or "-"),
                    str(r.get("status") or "-"), str(r.get("assignee") or "-"),
                    W.clip(r.get("title") or "", 60),
                    "  [" + ", ".join(l for l in (r.get("labels") or [])
                                      if l.startswith("team:")) + "]")
                for r in work)
        return emit(args, {"team": team_name, "all_repos": True, "work": work},
                    cross_repo_text())
    from herdr_team import work_store as WS
    store = WS.get_store(team)
    # P0-1/P1-7: display the authoritative (and, in native mode, overlaid) work
    # state, not the derived JSON cache that lags status changes.
    items = WS.load_for_display(team)
    rows = W.sorted_items(items)
    if getattr(args, "sort", "priority") == "id":
        rows.sort(key=lambda i: W.id_number(i.id))
    # Cross-team refs resolve live and read-only; one read per referenced team.
    resolve_ref = _cross_ref_resolver(layout)
    if getattr(args, "ready", False):
        # Tier 4d: an open async gate keeps an item out of `ready`, matching
        # the daemon's nudge filter.
        try:
            import herdr_team.tier4 as T4
            gated = T4.gated_work_ids(team)
        except Exception:  # noqa: BLE001 - a gate read must not break listing
            gated = set()
        rows = [i for i in rows if i.id not in gated]
    epic_id = W.parse_id(args.epic) if getattr(args, "epic", None) else None
    show_all = bool(args.all)
    if epic_id:
        if epic_id not in items:
            raise HerdrTeamError("work_not_found", "no work item {}".format(epic_id), EXIT_REFUSED, {"id": epic_id})
        rows = [i for i in rows if i.epic == epic_id]
        show_all = True  # an epic view is the whole tree, finished children included
    if args.ready:
        rows = [i for i in rows if W.is_ready(i, items, resolve_ref)]
    if args.status:
        wanted = set(s for raw in args.status for s in raw.split(","))
        rows = [i for i in rows if i.status in wanted]
    elif not show_all and not args.ready:
        rows = [i for i in rows if i.status not in W.FINAL]
    if args.owner:
        owner = author.name if args.owner == "me" else args.owner
        rows = [i for i in rows if i.owner == owner]
    # item_type: filter by task type, or by what fits the caller (managers see all).
    if getattr(args, "type", None):
        rows = [i for i in rows if i.task_type == args.type]
    if getattr(args, "for_me", False):
        member_doc = next((m for m in doc.get("members") or [] if m.get("name") == author.name), {})
        my_role = str(member_doc.get("role") or "")
        is_manager = bool(member_doc.get("manager")) or getattr(author, "operator", False) or getattr(author, "superuser", False)
        if not is_manager:
            def fits(i):
                fill = i.fill if isinstance(i.fill, dict) else {}
                if str(fill.get("by") or "open") != "role":
                    return True
                return my_role in [str(r) for r in (fill.get("roles") or [])]
            rows = [i for i in rows if fits(i)]
    payload = {"team": team_name, "work": [_row(i, items, doc, resolve_ref) for i in rows], "counts": W.counts(items)}
    if epic_id:
        payload["epic"] = _epic_payload(W.epic_progress(items, epic_id))

    def human() -> str:
        if epic_id:
            return _epic_tree(items, epic_id)
        if not rows:
            return "no work items{}; add one with: {} work add \"<title>\" --to <member> --acceptance \"<evidence>\"".format(
                "" if show_all or not items else " open (--all shows finished ones)", CLI)
        return "\n".join(_line(i, items, resolve_ref) for i in rows)

    return emit(args, payload, human)


def _epic_tree(items: Dict[str, W.Item], epic_id: str) -> str:
    """The epic's children as a wave-ordered tree, with a progress header."""
    progress = W.epic_progress(items, epic_id)
    parent = items.get(epic_id)
    head = "{} {}  {} children: {} done, {} active, {} ready, {} blocked{}".format(
        epic_id, W.clip(parent.title if parent else "", 60), progress["total"],
        progress["done"], progress["active"], progress["ready"], progress["blocked"],
        "  [COMPLETE]" if progress["complete"] else "")
    lines = [head]
    for wave in progress["waves"]:
        lines.append("  wave {} ({} item(s), {} active): {}".format(
            wave["wave"], wave["total"], wave["active"], ", ".join(wave["ids"])))
    for child in progress["children"]:
        lines.append("  " + _line(child, items))
    if not progress["children"]:
        lines.append("  (no children yet; add one with: {} work add \"<title>\" --epic {})".format(CLI, epic_id))
    return "\n".join(lines)


def _show(args: argparse.Namespace) -> int:
    layout, _api, author, team_name, team, doc = _open_team(args, require_server=False)
    items, item = _load_item(team, args.id)
    posts = []
    try:
        for record in store.BoardStore(team).read(include_retracted=False):
            meta = record.get("work")
            if isinstance(meta, dict) and meta.get("id") == item.id:
                posts.append({"seq": record.get("seq"), "from": record.get("from"), "kind": record.get("kind"), "op": meta.get("op"), "text": record.get("text")})
    except HerdrTeamError:
        pass
    row = _row(item, items, doc)
    row["history"] = list(item.history)
    row["posts"] = posts[-50:]
    # Notes are not in to_json (every queue row would carry them); show adds them
    # explicitly, bounded like the posts section.
    row["notes_total"] = len(item.notes)
    row["notes"] = [dict(n) for n in item.notes[-50:]]

    def human() -> str:
        lines = ["{} [{}] {}".format(item.id, item.status, item.title),
                 "requested by {}; owner {}{}".format(item.requester, item.owner or "nobody", "; reviewed by {}".format(", ".join(item.review_by)) if item.review_by else "")]
        if item.deps:
            lines.append("depends on: {}".format(", ".join("{} ({})".format(d, items[d].status if d in items else "?") for d in item.deps)))
        for key in W.BRIEF_FIELDS:
            if item.brief.get(key):
                lines.append("{}: {}".format(key.capitalize(), item.brief[key]))
        for attempt in item.attempts:
            state = "{} {}".format(attempt.outcome, attempt.settled_at) if attempt.settled_at else ("closed" if attempt.closed else "in progress")
            lines.append("attempt {} by {} (generation {}), claimed {}: {}".format(attempt.n, attempt.owner, attempt.gen, attempt.claimed_at, state))
            if attempt.summary:
                lines.append("  summary: {}".format(attempt.summary))
            for index, d in enumerate(attempt.deliverables):
                kind = (attempt.deliverable_kinds[index]
                        if index < len(attempt.deliverable_kinds) else None)
                label = W.DELIVERABLE_KIND_LABELS.get(kind) if kind else None
                lines.append("  deliverable: {}{}".format(
                    d, "  [{}]".format(label) if label else ""))
            for e in attempt.evidence:
                lines.append("  evidence: {}".format(e))
        for review in item.reviews:
            lines.append("review by {}: {}{}".format(review.get("by"), review.get("verdict"), ": " + str(review["note"]) if review.get("note") else ""))
        for ruling in item.rulings:
            lines.append("ruled by {} at {}: {} (now {})".format(
                ruling.get("by"), ruling.get("at"), ruling.get("outcome"), ruling.get("status")))
            if ruling.get("summary"):
                lines.append("  ruling: {}".format(ruling["summary"]))
            for e in ruling.get("evidence") or []:
                lines.append("  evidence: {}".format(e))
        if item.notes:
            lines.append("notes ({} total{}):".format(
                len(item.notes), ", newest 50 shown" if len(item.notes) > 50 else ""))
            for note in item.notes[-50:]:
                lines.append("  #{} {} {}: {}{}".format(
                    note.get("n"), note.get("at"), note.get("by"), note.get("text"),
                    " [{}]".format(", ".join(note.get("refs") or [])) if note.get("refs") else ""))
            if len(item.notes) > 50:
                lines.append("  +{} older".format(len(item.notes) - 50))
        for hint in row["hints"]:
            if hint["for"] != "nobody":
                lines.append("next ({}{}): {}  # {}".format(hint["for"], " " + hint["name"] if hint.get("name") else "", " ".join(hint["argv"]), hint["why"]))
        return "\n".join(lines)

    from herdr_team import work_store as WS
    payload = {"team": team_name, "work": row}
    if WS.native_enabled(team):
        payload.update({"source": "beads", "beads_native": True,
                        "cache_fresh": not bool(WS.native_fault(team))})
    return emit(args, payload, human)


def _validate_cited_packet(spec: str, team_name: str, doc: Dict[str, Any], item: Any) -> None:
    """Validate an Unblock Packet before it is recorded or cited (W-125).

    ``spec`` is inline JSON or a path. A packet that cannot be read or does not
    pass the validator is refused with its own code - it never reaches the
    ledger as a packet.
    """
    from herdr_team import operator_unblock as OU

    text = spec
    if os.path.isfile(spec):
        with open(spec, encoding="utf-8") as handle:
            text = handle.read()
    packet = OU.parse_packet(text)
    if packet is None:
        raise HerdrTeamError("packet_unparseable",
                             "the cited packet is not a v2 Unblock Packet (a JSON object with v=2)",
                             EXIT_REFUSED, {"id": item.id})
    try:
        OU.validate_packet(packet, team=team_name, members=doc.get("members") or [],
                           owner=str(item.owner or ""))
    except OU.PacketError as err:
        raise HerdrTeamError(err.code, err.detail or err.code, EXIT_REFUSED, {"id": item.id})


def _note(args: argparse.Namespace) -> int:
    """Attach an annotation to an item, or list notes across items.

    A note is not a state change: any seat with ``work add`` authority writes one
    on any item without claiming it, and native mode mirrors it as a bead
    comment so it survives a rebuild. The todo scratchpad stays the private step
    list; this is the shared, item-attached record.
    """
    adding = getattr(args, "note_action", "list") == "add"
    layout, _api, author, team_name, team, doc = _open_team(args, require_server=False, write=adding)
    from herdr_team import work_store as WS

    if adding:
        if not args.id:
            raise UsageError("work note add needs a work id")
        items, item = _load_item(team, args.id)
        if author.is_member and not author.verified:
            raise HerdrTeamError(
                "author_unverified",
                "work note needs a verified member pane ({})".format(author.reason or "identity unverified"),
                EXIT_REFUSED)
        _require_manage(layout, team_name, author, item, doc, "note", members_ok=True)
        text = _clean(args.text, W.MAX_NOTE_CHARS, "note")
        if not text:
            raise UsageError("work note add needs text")
        if getattr(args, "kind", "note") == "packet":
            _validate_cited_packet(text, team_name, doc, item)
        if len(item.notes) >= W.MAX_NOTES:
            raise HerdrTeamError(
                "work_notes_full",
                "{} already holds {} notes; read them with: {} work show {}".format(
                    item.id, len(item.notes), CLI, item.id),
                EXIT_REFUSED, {"id": item.id, "notes": len(item.notes)})
        _before, after, _ev = _native_append(
            team, author, doc,
            _event(author, doc, W.OP_NOTE, item.id, text=text, refs=list(args.ref or []) or None),
            before=items)
        item = after[item.id]
        note = item.notes[-1] if item.notes else {}
        audit(layout, team_name, "work_note", author, {"id": item.id, "n": note.get("n")})
        return emit(args, {"team": team_name, "work": item.id, "note": note},
                    "{} #{} noted by {}: {}".format(item.id, note.get("n"), author.name, text[:80]))

    # list: read what `work list` reads -- authoritative, and native-overlaid when
    # the backend is beads, so the notes are the ones a member would see.
    items = WS.load_for_display(team)
    owner = author.name if args.owner == "me" else args.owner
    item_filter = args.item or args.id
    wanted_id = W.parse_id(item_filter) if item_filter else None
    wanted_epic = W.parse_id(args.epic) if args.epic else None
    since = str(args.since or "")
    rows: List[Dict[str, Any]] = []
    for item in W.sorted_items(items):
        if wanted_id and item.id != wanted_id:
            continue
        if wanted_epic and item.epic != wanted_epic:
            continue
        for note in item.notes:
            if owner and note.get("by") != owner:
                continue
            if since and str(note.get("at") or "") < since:
                continue
            rows.append({"work": item.id, "title": item.title, "status": item.status,
                         "epic": item.epic, "note": dict(note)})
    rows.sort(key=lambda r: (str(r["note"].get("at") or ""), r["work"]), reverse=True)
    rows = rows[:max(0, int(args.limit if args.limit is not None else 50))]
    lines = []
    for row in rows:
        note = row["note"]
        lines.append("{} [{}] #{} {} {}: {}".format(
            row["work"], row["status"], note.get("n"), note.get("at"), note.get("by"),
            (note.get("text") or "")[:100]))
    return emit(args, {"team": team_name, "notes": rows}, "\n".join(lines) or "no notes")


def _claim(args: argparse.Namespace) -> int:
    layout, _api, author, team_name, team, doc = _open_team(args, require_server=False, write=True)
    _require_verified_member(author, "claim")
    items, item = _load_item(team, args.id)

    # Check for brief panel dispositions requirement
    if item.brief_panel_members:
        pending = [m for m in item.brief_panel_members if not item.brief_panel_dispositions.get(m)]
        if pending and not args.force:
            raise HerdrTeamError("work_brief_panel_pending",
                                 "{} has pending brief panel dispositions from: {}. All panel members must provide dispositions before claimable. Use --force to override.".format(item.id, ", ".join(pending)),
                                 EXIT_REFUSED, {"id": item.id, "pending": pending})
        if pending and args.force:
            # Log warning but allow claim with --force
            warn(args, "claiming {} with pending brief panel dispositions from: {}".format(item.id, ", ".join(pending)))

    gen = member_generation(doc, author)
    # by_role/by_team are NOT stamped here: a roster read taken before the
    # append's lock is exactly the stale-read window the fit gate must not
    # trust (D-4, synapse_upgrade 08 section 5a). _native_append stamps them
    # at its decision point and W.append recomputes them under team_lock.
    _before, after, _event_stored = _native_append(team, author, doc, _event(
        author, doc, W.OP_CLAIM, item.id, gen=gen, force=bool(args.force),
        wip_limit=getattr(args, "wip_limit", None)), before=items)
    item = after[item.id]
    # Tier 1: mirror to beads
    from herdr_team import work_store as WS
    WS.mirror_claim(team, item, author.name)
    attempt = item.attempt
    audit(layout, team_name, "work_claim", author, {"id": item.id, "attempt": attempt.n if attempt else None, "gen": gen})
    _set_task(team, author.name, "{}: {}".format(item.id, item.title))
    # Not to the human: any member post to the operator opens the answer popup, and a claim
    # asks nothing. The operator sees claims on the board and in mission control.
    seq = _post(layout, team, doc, author, [item.requester if item.requester != AUTHOR_HUMAN else None] + _managers(doc), "note",
                "claimed {} (attempt {}): {}".format(item.id, attempt.n if attempt else "?", item.title), {"id": item.id, "op": "claim"})
    return emit(args, {"team": team_name, "work": _row(item, after, doc), "board_seq": seq},
                "{} is yours (attempt {}). Settle it with: {} work done {} --outcome succeeded|failed|partial --summary \"...\"".format(item.id, attempt.n if attempt else "?", CLI, item.id))


def _assign(args: argparse.Namespace) -> int:
    layout, _api, author, team_name, team, doc = _open_team(args, require_server=False, write=True)
    items, item = _load_item(team, args.id)
    _require_manage(layout, team_name, author, item, doc, "assign", members_ok=True)
    owner = _owner_name(doc, team_name, author, args.member)
    previous = item.owner
    _before, after, _ev = _native_append(team, author, doc, _event(author, doc, W.OP_ASSIGN, item.id, owner=owner), before=items)
    item = after[item.id]
    # A seat never reviews its own work: handing the item to its reviewer would
    # leave the work with nobody who may close it.
    review_by = _reviewable(doc, item.review_by, owner)
    if review_by != list(item.review_by):
        _before, after, _ev = _native_append(team, author, doc, _event(author, doc, W.OP_UPDATE, item.id, review_by=review_by), before=items)
        item = after[item.id]
    # Tier 1: mirror assignee change to beads
    from herdr_team import work_store as WS
    WS.mirror_assign(team, item, owner)
    audit(layout, team_name, "work_assign", author, {"id": item.id, "owner": owner, "previous": previous, "review_by": review_by})
    seq = _post(layout, team, doc, author, [owner], "request", "{} for you: {}.{} Brief: {} work show {}".format(
        item.id, item.title, " Done when: {}.".format(W.clip(item.brief["acceptance"], 200)) if item.brief.get("acceptance") else "", CLI, item.id), {"id": item.id, "op": "assign"})
    if previous and previous != owner:
        _post(layout, team, doc, author, [previous], "note", "{} was reassigned to {}; stop work on it".format(item.id, owner), {"id": item.id, "op": "unassign"})
    return emit(args, {"team": team_name, "work": _row(item, after, doc), "board_seq": seq}, "{} assigned to {}".format(item.id, owner))


def _block(args: argparse.Namespace) -> int:
    layout, _api, author, team_name, team, doc = _open_team(args, require_server=False, write=True)
    _require_verified_member(author, "block")
    items, item = _load_item(team, args.id)
    if item.owner != author.name:
        raise HerdrTeamError("work_not_owner", "{} belongs to {}".format(item.id, item.owner or "nobody"), EXIT_REFUSED, {"id": item.id, "owner": item.owner})
    reason = _clean(args.reason, W.MAX_FIELD_CHARS, "reason")
    if not reason:
        raise UsageError("say what blocks it")
    _before, after, _ev = _native_append(team, author, doc, _event(author, doc, W.OP_BLOCK, item.id, reason=reason), before=items)
    item = after[item.id]
    audit(layout, team_name, "work_block", author, {"id": item.id})
    seq = _post(layout, team, doc, author, [item.requester] + _managers(doc), "blocked", "{} blocked: {}".format(item.id, reason), {"id": item.id, "op": "block"})
    return emit(args, {"team": team_name, "work": _row(item, after, doc), "board_seq": seq}, "{} blocked".format(item.id))


def _unblock(args: argparse.Namespace) -> int:
    layout, _api, author, team_name, team, doc = _open_team(args, require_server=False, write=True)
    items, item = _load_item(team, args.id)
    if item.owner == author.name and author.is_member:
        _require_verified_member(author, "unblock")
    else:
        _require_manage(layout, team_name, author, item, doc, "unblock")
    _before, after, _ev = _native_append(team, author, doc, _event(author, doc, W.OP_UNBLOCK, item.id), before=items)
    item = after[item.id]
    seq = _post(layout, team, doc, author, [item.owner, item.requester] + _managers(doc), "note", "{} unblocked".format(item.id), {"id": item.id, "op": "unblock"})
    return emit(args, {"team": team_name, "work": _row(item, after, doc), "board_seq": seq}, "{} unblocked".format(item.id))


def _done(args: argparse.Namespace) -> int:
    layout, _api, author, team_name, team, doc = _open_team(args, require_server=False, write=True)
    _require_verified_member(author, "done")
    items, item = _load_item(team, args.id)
    summary = _clean(args.summary, W.MAX_SUMMARY_CHARS, "summary")
    if not summary:
        raise UsageError("--summary is required: what was done, what was found, what remains")
    deliverables = [_clean(d, 500, "deliverable") for d in W.clean_list(args.deliverable, "deliverables")]
    evidence = [_clean(e, 500, "evidence") for e in W.clean_list(args.evidence, "evidence entries")]
    # W-90: classify what was declared, so a reviewer can tell a file that ships
    # from evidence and from a path that was never there. Measured here, on the
    # settling host, because existence and git state are not reconstructable
    # from the store later. ``record`` (the default) annotates; only an explicit
    # ``require`` policy refuses, because 39% of already-recorded deliverables
    # are bare names and refusing those would reject the team's real work.
    kinds = _deliverable_kinds(deliverables, doc) if deliverables else []
    unlandable = [
        value for value, kind in zip(deliverables, kinds)
        if kind in W.DELIVERABLE_UNLANDABLE_KINDS
    ]
    if unlandable:
        policy = _deliverable_policy(doc)
        detail = ", ".join(
            "{} ({})".format(value, W.DELIVERABLE_KIND_LABELS.get(kind, kind))
            for value, kind in zip(deliverables, kinds)
            if kind in W.DELIVERABLE_UNLANDABLE_KINDS)
        if policy == "require":
            raise HerdrTeamError(
                "deliverable_unlandable",
                "{} names deliverables that will not land: {}. Fix the paths, pass URLs, or set "
                "config.work.deliverable to record".format(args.id, detail),
                EXIT_REFUSED, {"id": args.id, "unlandable": unlandable})
        if policy == "record":
            warn(args, "{} deliverable(s) will not land as declared: {}".format(
                len(unlandable), detail))
    gen = member_generation(doc, author)
    # CC-01 comment grammar: ATTEMPT #<n> is the attempt number, and claimed
    # must carry when that attempt was claimed (W-48, 2026-11-25). Both were
    # previously missing, so beads-only reconstruction lost the attempt.
    attempt = item.attempt
    settle_fields = dict(gen=gen, outcome=args.outcome, summary=summary,
                         deliverables=deliverables, evidence=evidence,
                         deliverable_kinds=kinds,
                         force=bool(getattr(args, "force", False)),
                         overlap_ok=bool(getattr(args, "overlap_ok", False)))
    if attempt is not None:
        settle_fields["n"] = attempt.n
        settle_fields["claimed_at"] = attempt.claimed_at
    before, after, _ev = _native_append(team, author, doc, _event(author, doc, W.OP_SETTLE, item.id, **settle_fields), before=items)
    item = after[item.id]
    # Tier 1: mirror to beads
    from herdr_team import work_store as WS
    WS.mirror_done(team, item, args.outcome, summary, " ".join(deliverables + evidence), owner=author.name)
    attempt = item.attempts[-1] if item.attempts else None
    audit(layout, team_name, "work_settle", author, {"id": item.id, "attempt": attempt.n if attempt else None, "outcome": args.outcome, "gen": gen})
    refs = [d for d in deliverables if not d.startswith(("http://", "https://"))]
    label = {"succeeded": "done", "failed": "FAILED", "partial": "PARTIAL"}[args.outcome]
    seqs: Dict[str, Optional[int]] = {}
    seqs["settled"] = _post(layout, team, doc, author, [item.requester] + _managers(doc), "done", "{} {}: {}".format(item.id, label, summary), {"id": item.id, "op": "settle", "outcome": args.outcome, "attempt": attempt.n if attempt else None}, refs=None)
    if item.status == W.STATUS_IN_REVIEW:
        reviewers = _expand_reviewers(doc, item.review_by)
        if AUTHOR_HUMAN in reviewers:
            # Nothing waits on the operator: the verdict request goes to the seat
            # that can give it. The operator is still told the item settled (the
            # requester and the manager see that post) but is not the addressee of
            # a review it may never come to.
            holder = _verdict_holder(doc, str(item.attempt.owner) if item.attempt and item.attempt.owner else item.owner)
            if holder:
                # The holder is already named on the item when it was opened
                # (``_reviewable`` adds it beside the operator), so it must not
                # be addressed twice for the same verdict.
                reviewers = [holder] + [r for r in reviewers if r not in (AUTHOR_HUMAN, holder)]
        seqs["review"] = _post(layout, team, doc, author, reviewers, "request",
                               "{} is ready for your review: {} Approve: {} work review {} --approve, or --changes \"what to fix\"".format(item.id, summary, CLI, item.id),
                               {"id": item.id, "op": "review_requested"})
    ready = _announce_ready(layout, team, doc, before, after)
    payload = {"team": team_name, "work": _row(item, after, doc), "board_seqs": seqs, "ready": ready, "refs": refs}
    return emit(args, payload, "{} settled {} (now {}){}".format(item.id, args.outcome, item.status, "; ready now: " + ", ".join("#{}".format(s) for s in ready) if ready else ""))


def _review(args: argparse.Namespace) -> int:
    layout, _api, author, team_name, team, doc = _open_team(args, require_server=False, write=True, cross_team_review=True)
    items, item = _load_item(team, args.id)
    
    # Check for adversarial review
    if _is_adversarial_review(item):
        # If --start flag is given, start the adversarial review session
        if getattr(args, "start", False):
            return _start_adversarial_review(args, layout, team_name, team, doc, author, item, items)
        # If no deliberations yet and no --start, auto-start (backwards compat)
        if not item.deliberations:
            return _start_adversarial_review(args, layout, team_name, team, doc, author, item, items)
        # Otherwise, use the normal review flow with challenge checking
        # (panel members deliberate via `work deliberate`, chair finalizes via `work review --approve`)
        # For adversarial review, resolve panel members for validation
        panel_specs = [r[len("adversarial:"):] for r in item.review_by if r.startswith("adversarial:")]
        reviewers = []
        for spec in panel_specs:
            reviewers.extend(_resolve_adversarial_panel(doc, spec))
        # Exclude owner from panel (already done in _start_adversarial_review)
        owner = item.attempt.owner if item.attempt else item.owner
        reviewers = [m for m in reviewers if m != owner]
    else:
        # EVERY non-adversarial review lands here, so this binding must always
        # happen. It used to be unconditional above the adversarial branch; a
        # refactor moved `reviewers = _expand_reviewers(...)` inside an
        # `else:` that was never reached on the plain path, so `named` below
        # raised UnboundLocalError and `work review` crashed for every ordinary
        # item -- a dead review path is a dead board (W-74, 2026-12-08).
        reviewers = _expand_reviewers(doc, item.review_by)
    
    named = (author.is_member and author.verified and
             (author.name in reviewers or _is_remote_reviewer(author, reviewers, layout.session, team_name))) or (
             author.trusted_human and AUTHOR_HUMAN in reviewers)
    in_place = False
    if not named:
        # Review is the point of naming a reviewer: the requester or a bystander standing in
        # for one would let the review the operator configured be skipped. The operator (or a
        # delegate, audited) may, and so may this team's own manager or lead -- a review slot
        # only the operator can fill is a review that never happens.
        _require_lead(layout, team_name, author, item, doc, "review in place of {}".format(", ".join(item.review_by) or "the reviewer"))
        in_place = True
    if author.is_member and author.name == (item.attempt.owner if item.attempt else item.owner):
        raise HerdrTeamError("work_self_review", "the owner cannot review its own work", EXIT_REFUSED, {"id": item.id})
    verdict = "approved" if args.approve else "changes"
    note = _clean(args.changes if args.changes else args.note, W.MAX_FIELD_CHARS, "note") or None
    if verdict == "changes" and not note:
        raise UsageError("--changes needs to say what to fix")
    
    # Challenge-aware review gate (W-55): block approval if open challenges exist
    if verdict == "approved" and W.has_open_blocking_challenges(item):
        if not getattr(args, "overrule", False):
            open_chals = W.open_challenges(item)
            raise HerdrTeamError("work_challenges_open",
                "{} has {} open challenge(s) blocking approval. Use --overrule to override, or resolve challenges first.".format(
                    item.id, len(open_chals)), EXIT_REFUSED, {"id": item.id, "open_challenges": open_chals})
        # Overrule: requires operator or lead authority
        if not (author.trusted_human or (getattr(author, "operator", False) and author.is_member and author.verified)):
            lead_holders = role_holders(doc, "lead")
            is_lead = any(str(h.get("name")) == author.name for h in lead_holders)
            if not is_lead:
                raise HerdrTeamError("author_mismatch", "--overrule requires operator or lead authority", EXIT_REFUSED, {"id": item.id, "author": author.name})
        # Overrule: record it and proceed
        overrule_note = "Overruled by {}: {}".format(author.name, note or "no reason given")
        audit(layout, team_name, "work_review_overrule", author,
              {"id": item.id, "overruled_by": author.name, "open_challenges": [c["id"] for c in W.open_challenges(item)]})
        note = overrule_note
    
    before, after, _ev = _native_append(team, author, doc, _event(author, doc, W.OP_REVIEW, item.id, verdict=verdict, note=note, from_team=author.team), before=items)
    item = after[item.id]
    audit(layout, team_name, "work_review", author, {"id": item.id, "verdict": verdict, "overruled": getattr(args, "overrule", False)})
    if in_place:
        # The verdict was given by the team's own leadership instead of the reviewer the item
        # names. That is a permitted act, but it must not look like the named reviewer spoke:
        # record it, and say whose verdict it stands in for on the board.
        authority = "manager" if author.name in _managers(doc) else "lead"
        audit(layout, team_name, "work_review_in_place", author,
              {"id": item.id, "verdict": verdict, "authority": authority,
               "in_place_of": [str(r) for r in item.review_by]})
    if verdict == "approved":
        seq = _post(layout, team, doc, author, [item.owner, item.requester] + _managers(doc), "answer",
                    "{} approved by {}{}{}".format(item.id, author.name,
                                                   " in place of " + ", ".join(item.review_by) if in_place and item.review_by else "",
                                                   ": " + note if note else ""),
                    {"id": item.id, "op": "approved", "overruled": getattr(args, "overrule", False), "in_place": in_place})
    else:
        seq = _post(layout, team, doc, author, [item.owner], "request",
                    "{} needs changes ({}): {} Resubmit with: {} work done {} --outcome succeeded --summary \"...\"".format(item.id, author.name, note, CLI, item.id), {"id": item.id, "op": "changes"})
    ready = _announce_ready(layout, team, doc, before, after)
    return emit(args, {"team": team_name, "work": _row(item, after, doc), "board_seq": seq, "ready": ready}, "{} {}".format(item.id, "approved" if verdict == "approved" else "sent back for changes"))


# --------------------------------------------------------------------------
# adversarial review
# --------------------------------------------------------------------------


def _start_adversarial_review(args: argparse.Namespace, layout: Any, team_name: str, team: Any, doc: Dict[str, Any], author: Author, item: 'W.Item', items: Dict[str, 'W.Item']) -> int:
    """Start an adversarial review session. Panel members then deliberate via `work deliberate`.
    
    The chair (or a reviewer) finalizes with `work review --approve` or `--changes`.
    """
    # Resolve the adversarial panel
    panel_specs = [r[len("adversarial:"):] for r in item.review_by if r.startswith("adversarial:")]
    if not panel_specs:
        raise HerdrTeamError("adversarial_config", "no adversarial panel spec found", EXIT_REFUSED, {"id": item.id})
    
    panel_members: List[str] = []
    for spec in panel_specs:
        panel_members.extend(_resolve_adversarial_panel(doc, spec))
    
    # Exclude owner from panel
    owner = item.attempt.owner if item.attempt else item.owner
    panel_members = [m for m in panel_members if m != owner]
    
    if len(panel_members) < 2:
        raise HerdrTeamError("adversarial_panel", "adversarial panel needs at least 2 members (got {})".format(len(panel_members)), EXIT_REFUSED, {"id": item.id, "panel": panel_members})
    
    # Determine chair: prefer role:lead, then first panel member
    chair = None
    lead_holders = role_holders(doc, "lead")
    if lead_holders:
        chair = str(lead_holders[0].get("name"))
    if not chair:
        chair = panel_members[0]
    
    # Build review context
    brief = item.brief
    acceptance = brief.get("acceptance", "No acceptance criteria specified")
    deliverable = brief.get("deliverable", "No deliverable specified")
    summary = item.summary or "No summary provided"
    
    # Post review session start to board
    session_text = (
        "ADVERSARIAL REVIEW SESSION STARTED\n"
        "Work: {} ({})\n"
        "Owner: {} (attempt {})\n"
        "Outcome: {}\n"
        "Summary: {}\n"
        "Deliverable: {}\n"
        "Acceptance: {}\n"
        "Panel: {} (chair: {})\n"
        "Process: Panel members post deliberation moves via `work deliberate --move <challenge|evidence|counter|concede|disposition>`.\n"
        "Chair finalizes with `work review --approve` or `--changes`."
    ).format(item.id, item.title, owner, item.attempt.n if item.attempt else 0, 
             item.attempt.outcome if item.attempt else "unknown",
             summary, deliverable, acceptance, ", ".join(panel_members), chair)
    
    meta = {"id": item.id, "op": "adversarial_review_start", "panel": panel_members, "chair": chair}
    _post(layout, team, doc, author, panel_members + [item.owner, item.requester] + _managers(doc), "request", session_text, meta)
    
    audit(layout, team_name, "work_adversarial_review_start", author,
          {"id": item.id, "panel": panel_members, "chair": chair})
    
    # Append review event with "started" verdict to transition item to in_review status
    before, after, _ev = _native_append(team, author, doc, _event(author, doc, W.OP_REVIEW, item.id, verdict="started", from_team=author.team), before=items)
    item = after[item.id]
    
    return emit(args, {"team": team_name, "work": _row(item, after, doc), "adversarial": True, "started": True},
                "Adversarial review started for {}. Panel: {} (chair: {}). Deliberate with: {} work deliberate {} --move <type> --text \"...\"".format(
                    item.id, ", ".join(panel_members), chair, CLI, item.id))


def _run_adversarial_review(args: argparse.Namespace, layout: Any, team_name: str, team: Any, doc: Dict[str, Any], author: Author, item: 'W.Item') -> int:
    """Legacy function - now delegates to normal review flow with challenge checking.
    
    Panel members deliberate via `work deliberate`. Chair finalizes via `work review --approve|--changes`.
    """
    # This should not be called directly anymore - the normal _review flow handles it
    # But keep for backwards compatibility: just show status
    panel_specs = [r[len("adversarial:"):] for r in item.review_by if r.startswith("adversarial:")]
    panel_members: List[str] = []
    for spec in panel_specs:
        panel_members.extend(_resolve_adversarial_panel(doc, spec))
    owner = item.attempt.owner if item.attempt else item.owner
    panel_members = [m for m in panel_members if m != owner]
    
    open_chals = W.open_challenges(item)
    return emit(args, {"team": team_name, "work": _row(item, items, doc), "adversarial": True,
                       "panel": panel_members, "open_challenges": open_chals},
                "Adversarial review in progress for {}. Panel: {}. Open challenges: {}. Use `work deliberate` to post moves, `work review --approve` to finalize.".format(
                    item.id, ", ".join(panel_members), len(open_chals)))
    # Resolve the adversarial panel
    panel_specs = [r[len("adversarial:"):] for r in item.review_by if r.startswith("adversarial:")]
    if not panel_specs:
        raise HerdrTeamError("adversarial_config", "no adversarial panel spec found", EXIT_REFUSED, {"id": item.id})
    
    panel_members: List[str] = []
    for spec in panel_specs:
        panel_members.extend(_resolve_adversarial_panel(doc, spec))
    
    # Exclude owner from panel
    owner = item.attempt.owner if item.attempt else item.owner
    panel_members = [m for m in panel_members if m != owner]
    
    if len(panel_members) < 2:
        raise HerdrTeamError("adversarial_panel", "adversarial panel needs at least 2 members (got {})".format(len(panel_members)), EXIT_REFUSED, {"id": item.id, "panel": panel_members})
    
    # Determine chair: prefer role:lead, then first panel member
    chair = None
    lead_holders = role_holders(doc, "lead")
    if lead_holders:
        chair = str(lead_holders[0].get("name"))
    if not chair:
        chair = panel_members[0]
    
    # Build review context
    brief = item.brief
    acceptance = brief.get("acceptance", "No acceptance criteria specified")
    deliverable = brief.get("deliverable", "No deliverable specified")
    summary = item.summary or "No summary provided"
    
    review_context = {
        "work_id": item.id,
        "title": item.title,
        "owner": owner,
        "attempt": item.attempt.n if item.attempt else 0,
        "outcome": item.attempt.outcome if item.attempt else "unknown",
        "summary": summary,
        "acceptance": acceptance,
        "deliverable": deliverable,
        "panel": panel_members,
        "chair": chair,
    }
    
    # Post review session start to board
    session_text = (
        "ADVERSARIAL REVIEW SESSION STARTED\n"
        "Work: {} ({})\n"
        "Owner: {} (attempt {})\n"
        "Outcome: {}\n"
        "Summary: {}\n"
        "Deliverable: {}\n"
        "Acceptance: {}\n"
        "Panel: {} (chair: {})\n"
        "Process: Each panel member posts CLAIM/CHALLENGE/DISPOSITION. Chair synthesizes VERDICT."
    ).format(item.id, item.title, owner, item.attempt.n if item.attempt else 0, 
             item.attempt.outcome if item.attempt else "unknown",
             summary, deliverable, acceptance, ", ".join(panel_members), chair)
    
    meta = {"id": item.id, "op": "adversarial_review_start", "panel": panel_members, "chair": chair}
    _post(layout, team, doc, author, panel_members + [item.owner, item.requester] + _managers(doc), "request", session_text, meta)
    
    # For now, we auto-synthesize based on the work outcome and acceptance criteria
    # In a full implementation, this would wait for panel members to post
    # Here we simulate the adversarial process by evaluating against acceptance criteria
    
    verdict, note = _synthesize_adversarial_verdict(review_context, args.approve, args.changes if hasattr(args, 'changes') else None, args.note if hasattr(args, 'note') else None)
    
    # Record the review
    before, after, _ev = _native_append(team, author, doc, _event(author, doc, W.OP_REVIEW, item.id, verdict=verdict, note=note, from_team=author.team))
    item = after[item.id]
    audit(layout, team_name, "work_review", author, {"id": item.id, "verdict": verdict, "adversarial": True, "panel": panel_members, "chair": chair})
    
    # Post verdict
    if verdict == "approved":
        seq = _post(layout, team, doc, author, [item.owner, item.requester] + _managers(doc), "answer",
                    "{} approved by adversarial panel (chair: {}){}".format(item.id, chair, ": " + note if note else ""), {"id": item.id, "op": "approved", "adversarial": True})
    else:
        seq = _post(layout, team, doc, author, [item.owner], "request",
                    "{} needs changes (adversarial panel, chair: {}): {} Resubmit with: {} work done {} --outcome succeeded --summary \"...\"".format(item.id, chair, note, CLI, item.id), {"id": item.id, "op": "changes", "adversarial": True})
    
    # Post session end
    end_text = "ADVERSARIAL REVIEW SESSION ENDED\nWork: {}\nVerdict: {}\nChair: {}\nPanel: {}".format(item.id, verdict, chair, ", ".join(panel_members))
    _post(layout, team, doc, author, panel_members + [item.owner, item.requester] + _managers(doc), "note", end_text, {"id": item.id, "op": "adversarial_review_end", "verdict": verdict})
    
    ready = _announce_ready(layout, team, doc, before, after)
    return emit(args, {"team": team_name, "work": _row(item, after, doc), "board_seq": seq, "ready": ready, "adversarial": True}, "{} {} (adversarial panel)".format(item.id, "approved" if verdict == "approved" else "sent back for changes"))


def _synthesize_adversarial_verdict(context: Dict[str, Any], approve: bool, changes: Optional[str], note: Optional[str]) -> Tuple[str, Optional[str]]:
    """Synthesize adversarial verdict.
    
    In a real implementation, this would wait for panel members to deliberate.
    Here we use a heuristic: if --approve is given and acceptance criteria are met,
    approve; otherwise require changes.
    """
    if approve:
        return "approved", note or "Adversarial panel concurs: acceptance criteria satisfied."
    else:
        change_text = changes or note or "Adversarial panel finds gaps against acceptance criteria."
        return "changes", change_text


def _deliberate(args: argparse.Namespace) -> int:
    """Post a deliberation move during adversarial review: challenge, evidence, counter, concede, disposition."""
    layout, _api, author, team_name, team, doc = _open_team(args, require_server=False, write=True)
    items, item = _load_item(team, args.id)
    
    # Only allowed during adversarial review
    if not _is_adversarial_review(item):
        raise HerdrTeamError("work_not_adversarial", "{} is not an adversarial review item".format(item.id), EXIT_REFUSED, {"id": item.id})
    if item.status != W.STATUS_IN_REVIEW:
        raise HerdrTeamError("work_not_in_review", "deliberation only allowed during review; {} is {}".format(item.id, item.status), item)
    
    # Verify author is a panel member or chair
    panel_specs = [r[len("adversarial:"):] for r in item.review_by if r.startswith("adversarial:")]
    panel_members: List[str] = []
    for spec in panel_specs:
        panel_members.extend(_resolve_adversarial_panel(doc, spec))
    owner = item.attempt.owner if item.attempt else item.owner
    panel_members = [m for m in panel_members if m != owner]
    
    lead_holders = role_holders(doc, "lead")
    chair = str(lead_holders[0].get("name")) if lead_holders else (panel_members[0] if panel_members else None)
    
    authorized = author.name in panel_members or author.name == chair or author.trusted_human
    if not authorized:
        raise HerdrTeamError("author_mismatch", "only panel members or chair may deliberate", EXIT_REFUSED, {"id": item.id, "author": author.name})
    
    move = args.move
    text = _clean(args.text, W.MAX_FIELD_CHARS, "text")
    if not text:
        raise UsageError("--text is required for deliberation moves")
    
    in_response_to = getattr(args, "in_response_to", None)
    disposition = getattr(args, "disposition", None)

    # W-55 D5: standing. Only the CHAIR or the CHALLENGER may dispose of a
    # challenge or concede it. Without this, a bystander panel member could
    # clear a blocking challenge raised against somebody else, which is the
    # same consensus theatre D3 removed one layer down: the comment on the
    # concede arm has always said "only the challenger who raised it may
    # concede it" and no check ever existed to make that true.
    if move in ("disposition", "concede") and in_response_to is not None:
        challenge = None
        for candidate in item.challenges:
            if candidate.get("id") == in_response_to:
                challenge = candidate
                break
        if challenge is None:
            raise HerdrTeamError(
                "work_no_such_challenge",
                "{} has no challenge #{}".format(item.id, in_response_to),
                EXIT_REFUSED, {"id": item.id, "in_response_to": in_response_to})
        challenger = str(challenge.get("by") or "")
        if author.name != challenger and author.name != chair:
            raise HerdrTeamError(
                "work_no_standing",
                "challenge #{} on {} was raised by {}; only {} or the chair ({}) may {} it (you are {})".format(
                    in_response_to, item.id, challenger, challenger, chair, move, author.name),
                EXIT_REFUSED,
                {"id": item.id, "in_response_to": in_response_to,
                 "challenger": challenger, "chair": chair, "author": author.name})

    event = _event(author, doc, W.OP_DELIBERATE, item.id,
                   move=move, text=text,
                   in_response_to=in_response_to,
                   disposition=disposition)
    before, after, _ev = _native_append(team, author, doc, event, before=items)
    item = after[item.id]
    
    # Post to board
    move_labels = {
        "challenge": "CHALLENGE",
        "evidence": "EVIDENCE",
        "counter": "COUNTER",
        "concede": "CONCEDE",
        "disposition": "DISPOSITION",
    }
    label = move_labels.get(move, move.upper())
    ref_text = " (in response to challenge #{})".format(in_response_to) if in_response_to else ""
    disp_text = " [{}]".format(disposition) if disposition else ""
    
    seq = _post(layout, team, doc, author,
                panel_members + [item.owner, item.requester, chair] + _managers(doc),
                "note",
                "{}: {}{}{}".format(item.id, label, ref_text, disp_text),
                {"id": item.id, "op": "deliberate", "move": move, "in_response_to": in_response_to, "disposition": disposition})
    
    audit(layout, team_name, "work_deliberate", author,
          {"id": item.id, "move": move, "in_response_to": in_response_to, "disposition": disposition})
    
    return emit(args, {"team": team_name, "work": _row(item, after, doc), "board_seq": seq,
                       "move": move, "in_response_to": in_response_to, "disposition": disposition},
                "{} deliberation: {}{}{}".format(item.id, label, ref_text, disp_text))


def _brief_panel_disposition(args: argparse.Namespace) -> int:
    """Submit a disposition on a brief panel (adversarial:brief-panel).

    Panel members seated at creation time use this to provide their disposition
    on the brief. Dispositions are required before the item becomes claimable.
    """
    layout, _api, author, team_name, team, doc = _open_team(args, require_server=False, write=True)
    items, item = _load_item(team, args.id)

    # Check if this item has a brief panel
    if not item.brief_panel_members:
        raise HerdrTeamError("work_no_brief_panel", "{} does not have a brief panel".format(item.id), EXIT_REFUSED, {"id": item.id})

    # Verify author is a panel member
    if author.name not in item.brief_panel_members:
        raise HerdrTeamError("author_mismatch", "only brief panel members may submit dispositions", EXIT_REFUSED, {"id": item.id, "author": author.name, "panel": item.brief_panel_members})

    disposition = args.disposition
    note = _clean(args.note, W.MAX_FIELD_CHARS, "note") if args.note else None

    # Record the disposition
    before, after, _ev = _native_append(team, author, doc, _event(author, doc, W.OP_BRIEF_PANEL, item.id, panel_member=author.name, disposition=disposition, note=note), before=items)
    item = after[item.id]

    # Post to board
    seq = _post(layout, team, doc, author,
                item.brief_panel_members + ([item.owner] if item.owner else []) + [item.requester] + _managers(doc),
                "note",
                "{}: BRIEF PANEL DISPOSITION from {}: {}{}".format(item.id, author.name, disposition, ": " + note if note else ""),
                {"id": item.id, "op": "brief_panel_disposition", "panel_member": author.name, "disposition": disposition})

    audit(layout, team_name, "work_brief_panel_disposition", author,
          {"id": item.id, "panel_member": author.name, "disposition": disposition})

    # Check if all panel members have provided dispositions
    pending = [m for m in item.brief_panel_members if not item.brief_panel_dispositions.get(m)]
    if not pending:
        # All dispositions received - notify that item is now claimable
        _post(layout, team, doc, author,
              ["all"],
              "note",
              "{} brief panel complete: all dispositions received. Item is now claimable.".format(item.id),
              {"id": item.id, "op": "brief_panel_complete"})

    return emit(args, {"team": team_name, "work": _row(item, after, doc), "board_seq": seq,
                       "panel_member": author.name, "disposition": disposition, "pending": pending},
                "{} brief panel disposition: {} ({}). Pending: {}".format(item.id, author.name, disposition, ", ".join(pending) if pending else "none"))


def _decide(args: argparse.Namespace, op: str) -> int:
    layout, _api, author, team_name, team, doc = _open_team(args, require_server=False, write=True)
    items, item = _load_item(team, args.id)
    if op == W.OP_REOPEN:
        # A reviewer may reopen an item they did not approve, with a reason on
        # the record; the requester, the manager and the operator are unchanged.
        _require_reopen(layout, team_name, author, item, doc)
    elif op == W.OP_CLOSE and item.status == W.STATUS_IN_REVIEW:
        # Closing in-review work skips the review the item names, so it is not a
        # member act. The team's own manager or lead may do it, as the operator may:
        # a queue that only the operator can unstick is a queue that never moves.
        _require_lead(layout, team_name, author, item, doc, "close without the review")
    else:
        _require_manage(layout, team_name, author, item, doc, op)
    text = _clean(args.reason, W.MAX_FIELD_CHARS, "reason") or None
    if op == W.OP_REOPEN and not text:
        raise UsageError("a reopen carries a reason: the defect that reopens it", {"action": "reopen", "id": item.id})
    fields = {"reason": text} if op in (W.OP_REOPEN, W.OP_CANCEL) else {"note": text}
    before, after, _ev = _native_append(team, author, doc, _event(author, doc, op, item.id, **fields), before=items)
    item = after[item.id]
    # Tier 1: mirror to beads
    from herdr_team import work_store as WS
    if op == W.OP_REOPEN:
        WS.mirror_reopen(team, item, fields.get("reason", ""), owner=author.name)
    elif op == W.OP_CANCEL:
        WS.mirror_cancel(team, item, owner=author.name)
    elif op == W.OP_CLOSE:
        WS.mirror_done(team, item, "succeeded", fields.get("note", ""), "", owner=author.name)
    audit(layout, team_name, "work_" + op, author, {"id": item.id})
    if op == W.OP_REOPEN:
        seq = _post(layout, team, doc, author, [item.owner], "request", "{} reopened{}. Claim it again: {} work claim {}".format(item.id, ": " + text if text else "", CLI, item.id), {"id": item.id, "op": op})
    else:
        verb = "closed as done" if op == W.OP_CLOSE else "cancelled"
        seq = _post(layout, team, doc, author, [item.owner], "note", "{} {} by {}{}".format(item.id, verb, author.name, ": " + text if text else ""), {"id": item.id, "op": op})
    ready = _announce_ready(layout, team, doc, before, after) if op == W.OP_CLOSE else []
    return emit(args, {"team": team_name, "work": _row(item, after, doc), "board_seq": seq, "ready": ready}, "{} {}".format(item.id, item.status))


def _handoff(args: argparse.Namespace) -> int:
    """Hand off an item in two acts (T-12): B opens its own item; A ends with a pointer.

    Not a dependency: B is an ordinary item owned by the target, carrying a
    ``handoff`` reference to A's closure. A is ruled ``handed_off``/cancelled
    with B's id, so one item has one owner at every moment and no item is left
    without an owner. Both acts are audited.
    """
    layout, _api, author, team_name, team, doc = _open_team(args, require_server=False, write=True)
    items, item = _load_item(team, args.id)
    _require_manage(layout, team_name, author, item, doc, "handoff", members_ok=True)
    target = _owner_name(doc, team_name, author, args.to)
    if target == item.owner:
        raise HerdrTeamError("handoff_self", "{} is already {}'s".format(item.id, target), EXIT_REFUSED, {"id": item.id})
    title = _clean(args.title or "Handoff from {}: {}".format(item.id, item.title), W.MAX_TITLE_CHARS, "title")
    brief: Dict[str, str] = {
        "target": "continues {} ({})".format(item.id, item.title),
        "ownership": "{} owns this; {} ends by handoff".format(target, item.id),
    }
    acceptance = args.acceptance or item.brief.get("acceptance")
    if acceptance:
        brief["acceptance"] = _clean(acceptance, W.MAX_FIELD_CHARS, "acceptance")
    # Act B: the successor, owned by the target.
    _b0, after_b, ev = _native_append(team, author, doc, _event(
        author, doc, W.OP_CREATE, None, title=title, brief=brief, owner=target,
        epic=item.epic, run=item.run), before=items)
    new_item = after_b[ev["id"]]
    from herdr_team import work_store as WS
    bead_id = WS.mirror_add(team, new_item)
    if bead_id:
        _b1, after_b, _e1 = _native_append(team, author, doc, _event(author, doc, W.OP_UPDATE, new_item.id, bead_id=bead_id), before=after_b)
        new_item = after_b[new_item.id]
    _b2, after_b, _e2 = _native_append(team, author, doc, _event(author, doc, W.OP_REF, new_item.id,
        action="add", ref={"team": team_name, "id": item.id, "role": "handoff"}), before=after_b)
    new_item = after_b[new_item.id]
    # Act A: A ends with a pointer to B (this closes any open attempt).
    summary = "handed off to {} as {}; the work continues there".format(target, new_item.id)
    _b3, after_a, _e3 = _native_append(team, author, doc, _event(author, doc, W.OP_RULE, item.id,
        outcome="handed_off", status="cancelled", summary=summary), before=after_b)
    item = after_a[item.id]
    WS.mirror_rule(team, item, "handed_off", "cancelled", summary, [], owner=author.name)
    audit(layout, team_name, "work_handoff_b", author, {"id": new_item.id, "from": item.id, "to": target})
    audit(layout, team_name, "work_handoff_a", author, {"id": item.id, "to": new_item.id})
    seq = _post(layout, team, doc, author, [target, item.requester] + _managers(doc), "handoff",
                "{} handed off by {}: take {} (it continues it). Brief: {} work show {}".format(
                    item.id, author.name, new_item.id, CLI, new_item.id),
                {"id": new_item.id, "op": "handoff", "from": item.id})
    return emit(args, {"team": team_name, "from": _row(item, after_a, doc), "to": _row(new_item, after_b, doc), "board_seq": seq},
                "{} handed off to {} as {}".format(item.id, target, new_item.id))


def _rule(args: argparse.Namespace) -> int:
    """Record the operator's ruling on a work item that has no attempt.

    Until this verb existed there was no sanctioned way to say "the operator
    ruled on this item": ``work done`` needs an attempt in progress and
    ``work block`` is the owner's alone, so an item the operator ruled on
    before anyone claimed it could only be recorded by hand-appending a
    board record. Hand-appended records carry no seq and no valid JSON, so
    every reader skips them: the ruling is on the board file and nowhere
    else. This verb writes both halves under one lock, through the store,
    so the seq is assigned and the JSON is valid.
    """
    layout, _api, author, team_name, team, doc = _open_team(args, require_server=False, write=True)
    items, item = _load_item(team, args.id)
    # A ruling is the operator's own (or the team manager's): it decides an
    # item that has no attempt, so it is a judgement, not a settlement.
    _require_ruling(layout, team_name, author, item, doc, "rule")
    outcome = _clean(args.outcome, 64, "outcome")
    if not W.RULING_OUTCOME_RE.match(outcome):
        raise UsageError("--outcome is lower-case words: e.g. ruled_recover_on_origin_main, blocked_tree_collapse, accepted")
    status = args.status
    if status not in W.RULING_STATUSES:
        raise UsageError("--status is one of: {}".format(", ".join(W.RULING_STATUSES)))
    summary = _clean(args.summary, W.MAX_SUMMARY_CHARS, "summary")
    if not summary:
        raise UsageError("--summary is required: what the ruling decides, and on what evidence")
    evidence = [_clean(e, 500, "evidence entries") for e in W.clean_list(args.evidence, "evidence entries")]
    ceiling = W.ceiling_verdict(item, evidence)
    if ceiling == "refuse":
        raise HerdrTeamError(
            W.CEILING_REASON,
            "{} already carries {} block ruling(s) since its packet and this one adds no new evidence; "
            "bring new evidence, or cancel/reopen the item".format(
                item.id, len(W.block_rulings_since_packet(item))),
            EXIT_REFUSED, {"id": item.id})
    if ceiling == "warn":
        warn(args, "{}: another block ruling after its packet; a second one without new evidence is refused".format(item.id))
    if getattr(args, "packet", None):
        _validate_cited_packet(args.packet, team_name, doc, item)
    before, after, _ev = _native_append(team, author, doc, _event(author, doc, W.OP_RULE, item.id, outcome=outcome, status=status, summary=summary, evidence=evidence), before=items)
    item = after[item.id]
    from herdr_team import work_store as WS
    WS.mirror_rule(team, item, outcome, status, summary, evidence, owner=author.name)
    audit(layout, team_name, "work_rule", author, {"id": item.id, "outcome": outcome, "status": status})
    # One board record, written through the store, carrying the ruling and
    # the item it rules on. The recipients are the people the ruling moves:
    # the owner, the requester, the manager and whoever reviews it.
    recipients = [item.owner, item.requester] + _managers(doc)
    for reviewer in _expand_reviewers(doc, item.review_by):
        if reviewer not in recipients:
            recipients.append(reviewer)
    label = "{} ruled {}: {}".format(item.id, outcome, summary)
    seq = _post(layout, team, doc, author, recipients, "note", label, {"id": item.id, "op": "rule", "outcome": outcome, "status": status})
    ready = _announce_ready(layout, team, doc, before, after)
    return emit(args, {"team": team_name, "work": _row(item, after, doc), "board_seq": seq, "ready": ready},
                "{} ruled {} (now {})".format(item.id, outcome, item.status))


def _update(args: argparse.Namespace) -> int:
    layout, _api, author, team_name, team, doc = _open_team(args, require_server=False, write=True)
    items, item = _load_item(team, args.id)
    _require_manage(layout, team_name, author, item, doc, "update", members_ok=True)
    fields: Dict[str, Any] = {}
    if args.title:
        fields["title"] = _clean(args.title, W.MAX_TITLE_CHARS, "title")
    if args.priority is not None:
        # A rank reorders everyone's queue, so it is the lead's or manager's to
        # set -- not every member's, unlike the brief and deps.
        _require_lead(layout, team_name, author, item, doc, "update --priority")
        fields["priority"] = args.priority
    brief = _brief_from_args(args)
    if brief:
        fields["brief"] = brief
    if args.deps is not None:
        fields["deps"] = W.check_deps(items, item.id, W.clean_list((",".join(args.deps)).split(","), "dependencies"))
    if args.review_by is not None:
        # Who reviews is a quality gate the requester's own work must pass, so raising or
        # dropping a reviewer is not the requester's to do: the request gate above already
        # refused them. The team's own manager or lead may change it, because a reviewer who
        # is saturated or gone is a row nobody can settle -- and that is a standing need, not
        # an operator errand. The self-review guard below is untouched either way.
        _require_lead(layout, team_name, author, item, doc, "update --review-by")
        fields["review_by"] = _validate_reviewers(doc, team_name, [r for r in args.review_by if r.strip()], layout.session)
    if getattr(args, "anchor", None) is not None:
        # Ownerless by design (or ordinary again): the nudge selector reads
        # this; no owner or status moves.
        _require_lead(layout, team_name, author, item, doc, "update --anchor")
        fields["anchor"] = bool(args.anchor)
    if getattr(args, "requester", None) is not None:
        # Who asked for the item is an authority clause (the requester's checks
        # in cmd_work/cmd_roster). Correcting it is a management act: the
        # team's lead, a manager, or the operator - never a plain member, and
        # never a silent one (the update is on the record).
        _require_lead(layout, team_name, author, item, doc, "update --requester")
        corrected = str(args.requester or "").strip()
        if not corrected:
            raise UsageError("--requester needs a name")
        fields["requester"] = corrected
    # item_type: the type and the fill are routing data (no status/owner move).
    from herdr_team import task_types as _tt
    new_type = item.task_type
    if getattr(args, "type", None) is not None:
        new_type = _tt.validate_type(team, args.type) and str(args.type)
        fields["task_type"] = new_type
    fill_roles = list(getattr(args, "fill_role", None) or [])
    if getattr(args, "fill_open", False):
        fields["fill"] = {"by": "open"}
    elif fill_roles:
        if not new_type:
            raise UsageError("--fill-role needs a task type: pass --type first")
        roles = _tt.validate_fill(_tt.validate_type(team, new_type), fill_roles)
        team_scope = item.fill.get("team") if isinstance(item.fill, dict) else None
        fields["fill"] = {"by": "role", "roles": roles, "team": team_scope}
    if getattr(args, "fill_team", None) is not None:
        from herdr_team.paths import validate_team_name
        scope = str(args.fill_team)
        if scope not in (layout.session.list_teams()):
            raise HerdrTeamError("work_team_unknown",
                                 "{} is not a team in this session".format(scope),
                                 EXIT_REFUSED, {"team": scope, "teams": layout.session.list_teams()})
        base = dict(fields.get("fill") or item.fill or {"by": "open"})
        base["team"] = validate_team_name(scope)
        fields["fill"] = base
    if not fields:
        raise UsageError("nothing to change: give --title, a brief field, --deps, --review-by, --type or a fill option")
    _before, after, _ev = _native_append(team, author, doc, _event(author, doc, W.OP_UPDATE, item.id, **fields), before=items)
    item = after[item.id]
    if "deps" in fields:
        from herdr_team import work_store as WS
        # Native mode already applied deps inside native_write (CC-01 ordering);
        # other modes mirror them here. Failure raises so the CLI cannot
        # report success on an unwired graph.
        WS.mirror_deps(team, item.id, [str(d) for d in item.deps])
    audit(layout, team_name, "work_update", author, {"id": item.id, "fields": sorted(fields)})
    seq = _post(layout, team, doc, author, [item.owner], "note", "{} was updated ({}): {} work show {}".format(item.id, ", ".join(sorted(fields)), CLI, item.id), {"id": item.id, "op": "update"})
    return emit(args, {"team": team_name, "work": _row(item, after, doc), "board_seq": seq}, "{} updated".format(item.id))


def _next(args: argparse.Namespace) -> int:
    """The actionable hints for the caller: what to run next, per item."""
    layout, _api, author, team_name, team, doc = _open_team(args, require_server=False)
    # P1-7: use the same authoritative store as `work list`; W.load() here read
    # the derived cache and told agents stale statuses in beads mode.
    from herdr_team import work_store as WS
    items = WS.load_for_display(team)
    managers = _managers(doc)
    manager = managers[0] if managers else None
    # P2-15: apply the same epic-container and gate filters as `work list --ready`
    # and the daemon, so hints never name work the daemon deliberately ignores.
    try:
        import herdr_team.tier4 as _t4
        gated = _t4.gated_work_ids(team)
    except Exception:  # noqa: BLE001 - a gate read must not hide all hints
        gated = set()
    epic_ids = {i.epic for i in items.values() if getattr(i, "epic", None)}
    rows: List[Dict[str, Any]] = []
    for item in W.sorted_items(items):
        if item.id in gated or item.id in epic_ids:
            continue
        for hint in W.hints(item, items, _members(doc), managers):
            if hint["for"] == "nobody":
                continue
            mine = hint.get("name") == author.name or (hint["for"] == "human" and author.is_human) or (hint["for"] == "manager" and author.name in managers)
            if args.all or mine:
                rows.append(dict(hint, id=item.id, title=item.title, status=item.status))

    def human() -> str:
        if not rows:
            return "nothing waits on {}".format("anyone" if args.all else "you")
        return "\n".join("{:<6} {:<22} {:<10} {}  # {}".format(r["id"], r["attention"], r.get("name") or r["for"], " ".join(r["argv"]), r["why"]) for r in rows)

    return emit(args, {"team": team_name, "next": rows}, human)


def _agent_status(api: Any, target: str) -> Tuple[Optional[str], int]:
    """``(agent_status, state_change_seq)`` for a pane, or ``(None, 0)``.

    Read-only: this is ``agent.get``, the same call the hook path and the
    daemon's poll use. It is deliberately NOT ``agent.prompt`` -- the daemon is
    the sole caller of that (daemon.py:1, enforced by
    tests/test_schema_conformance.py::MethodDedupTests), because a bracketed
    paste into a pane does not go through the notifier's queue, gate, ledger or
    delivery accounting. Waking by polling is the agent-reachable equivalent.
    """
    try:
        result = api.request("agent.get", {"target": target}, timeout=5.0)
    except Exception:  # noqa: BLE001 - a status read must never fail the wake
        return None, 0
    agent = result.get("agent") if isinstance(result, dict) else None
    if not isinstance(agent, dict):
        return None, 0
    try:
        seq = int(agent.get("state_change_seq") or 0)
    except (TypeError, ValueError):
        seq = 0
    return str(agent.get("agent_status") or "") or None, seq


def _wake(args: argparse.Namespace) -> int:
    """Ask the notifier to wake an idle/done seat, then report whether it moved.

    W-86: there was no agent-reachable wake lever. ``resume`` execs into the
    caller pane so it can never work from an agent pane; ``say`` needs the
    verified team console; and ``nudge`` queues but opencode delivers it only
    sometimes. The two properties this command exists to guarantee:

    * it is agent-reachable -- no operator gate; and
    * it reports whether the SEAT MOVED, not merely that a job was queued.
      Queuing rc=0 while the seat stays idle is the false-green W-86 was filed
      to kill, so a queued job alone is reported as ``woke: false``.

    It reuses the one delivery path the invariant allows: the ``nudge`` job the
    daemon already consumes (``enqueue_job`` -- the same call ``herdr-synapse
    nudge`` makes), then polls ``agent.get`` for the transition. The CLI never
    calls ``agent.prompt``; the daemon remains its sole caller.
    """
    from herdr_team.cmd_board import daemon_status, enqueue_job

    layout, api, author, team_name, team, doc = _open_team(args, require_server=False)
    member_name = args.member
    if member_name == "me":
        member_name = author.name

    member = find_member(doc, member_name)
    if member is None:
        raise HerdrTeamError("member_not_found", "{} is not in the roster".format(member_name), EXIT_REFUSED)

    # Only agent members can be woken.
    if member.get("kind") in ("human", "system"):
        raise HerdrTeamError("not_an_agent", "{} is not an agent member".format(member_name), EXIT_REFUSED)

    pane_id = member.get("pane_id") or member.get("terminal_id")
    if not pane_id:
        raise HerdrTeamError("no_pane", "{} has no pane or terminal_id".format(member_name), EXIT_REFUSED)

    # The nudge text is built by the notifier from the member's unread board
    # range (nudge.py), so a caller cannot inject arbitrary pane text here --
    # that is the whole point of routing through the daemon. --prompt is
    # therefore only valid for the message the seat is told to run.
    if args.prompt:
        raise UsageError("--prompt is not supported: a wake goes through the notifier, "
                         "which sends its own nudge text for the member's unread posts")

    before_status, before_seq = _agent_status(api, str(pane_id))
    if before_status in ("working", "blocked"):
        return emit(args, {"team": team_name, "member": member_name,
                           "status": before_status, "seq": before_seq, "woke": True,
                           "already_awake": True},
                    "wake: {} is already {} (seq {}); nothing to do".format(
                        member_name, before_status, before_seq))

    status = daemon_status(layout.session)
    if not status["alive"]:
        raise HerdrTeamError("daemon_down",
                             "the team notifier is not running ({}); it is the only thing that may "
                             "wake a seat -- run: herdr-synapse daemon start".format(status.get("reason")),
                             EXIT_REFUSED, {"member": member_name})

    job = enqueue_job(team, "nudge", str(member["name"]), author, force=bool(args.force))

    if not args.wait:
        return emit(args, {"team": team_name, "member": member_name, "job": job,
                           "status": before_status, "seq": before_seq, "woke": False,
                           "queued_only": True},
                    "wake: nudge job {} queued for {} (status {}, no wait: NOT verified as awake)"
                    .format(job, member_name, before_status))

    # Poll agent.get for the transition. The nudge is delivered by the daemon's
    # own tick, so this waits on the seat's state rather than on the queue.
    deadline_ms = max(0, int(args.timeout))
    step_ms = 200
    waited = 0
    after_status, after_seq = before_status, before_seq
    while waited < deadline_ms:
        time.sleep(step_ms / 1000.0)
        waited += step_ms
        after_status, after_seq = _agent_status(api, str(pane_id))
        if after_status in ("working", "blocked") and (after_seq != before_seq or before_status != after_status):
            woke = True
            break
        if after_seq != before_seq:
            # Any real state change counts as movement even if it landed back
            # on idle: the seat reacted, which is what the caller needs to know.
            woke = True
            break
    else:
        woke = False

    return emit(args, {"team": team_name, "member": member_name, "job": job,
                       "before": {"status": before_status, "seq": before_seq},
                       "after": {"status": after_status, "seq": after_seq},
                       "waited_ms": waited, "woke": woke, "verified": True},
                "wake: {} {} -> {} (seq {} -> {}, waited {}ms) {}".format(
                    member_name, before_status, after_status, before_seq, after_seq,
                    waited, "WOKE" if woke else "NO TRANSITION -- the nudge did not land"))


def _adopt_bead(args: argparse.Namespace) -> int:
    """Give existing beads their own work id and adopt them into the register.

    The repair verb for the duplicate-label defect. `bd create --parent`
    without `--no-inherit-labels` copies the epic's work-id label onto every
    child, so N beads answer to one W-ID and the register shows one row where
    the board shows N tasks. This rewrites only the work-id labels and adopts
    the rows; it never creates a bead and never renumbers an id another bead
    already holds.
    """
    layout, _api, author, team_name, team, doc = _open_team(args, require_server=False, write=True)
    if author.name == "system":
        raise HerdrTeamError("author_mismatch", "hooks and startup processes cannot adopt work", EXIT_REFUSED)
    if author.is_member and not author.verified:
        raise HerdrTeamError("author_unverified",
                             "work adopt-bead needs a verified member pane ({})".format(
                                 author.reason or "identity unverified"),
                             EXIT_REFUSED)
    if not _can_manage(author, None, doc):
        _require_manage(layout, team_name, author, None, doc, "adopt-bead")
    from herdr_team import work_store as WS
    result = WS.adopt_beads(team, list(args.bead), epic=args.epic, dry_run=args.dry_run)
    if result["errors"] and not result["adopted"]:
        raise HerdrTeamError("adopt_failed", "; ".join(result["errors"]),
                             EXIT_REFUSED, {"result": result})
    audit(layout, team_name, "work_adopt_bead", author, {
        "beads": list(args.bead), "epic": args.epic,
        "adopted": [a["work_id"] for a in result["adopted"]],
        "dry_run": bool(args.dry_run)})
    lines = []
    for entry in result.get("plan") or []:
        head = "would adopt" if args.dry_run else "adopted"
        lines.append("{} {} as {}{}".format(
            head, entry["bead"], entry["work_id"],
            " (was {})".format(entry["was"]) if entry.get("was") else ""))
    for entry in result["skipped"]:
        lines.append("skipped {}: {}".format(entry["bead"], entry["why"]))
    for entry in result["errors"]:
        lines.append("error: " + entry)
    if not lines:
        lines = ["nothing to adopt"]
    return emit(args, {"team": team_name, **result}, "\n".join(lines))


# --------------------------------------------------------------------------
# argument wiring


def _brief_arguments(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--target", metavar="TEXT", help="what is in scope")
    parser.add_argument("--deliverable", metavar="TEXT", help="what gets produced")
    parser.add_argument("--constraints", metavar="TEXT", help="what must not change or be violated")
    parser.add_argument("--ownership", metavar="TEXT", help="what the owner may edit or decide")
    parser.add_argument("--acceptance", metavar="TEXT", help="the evidence that proves it is done")
    parser.add_argument("--brief-file", dest="brief_file", metavar="PATH", help="a Markdown brief with ## Target / ## Deliverable / ## Constraints / ## Ownership / ## Acceptance")


def _add_work_arguments(parser: argparse.ArgumentParser) -> None:
    sub = parser.add_subparsers(dest="work_action", metavar="<action>")
    specs = [
        ("add", "add a work item: for a member (--to), or open for whoever claims it"),
        ("list", "work items that are not finished (--all for every one)"),
        ("ready", "items nobody has started whose dependencies are done"),
        ("show", "one item: brief, attempts, reviews, history, posts and what to do next"),
        ("claim", "take an item and start an attempt (the owner, from its own pane)"),
        ("assign", "give an item to a member (any verified member, the requester, the manager or the operator)"),
        ("block", "say what blocks your item; the requester and the manager are told"),
        ("unblock", "your item can move again"),
        ("done", "settle your attempt: outcome, a short summary, deliverables and evidence"),
        ("rule", "record a ruling on an item that has no attempt (the operator, a manager, or the requester; outcome, status, summary)"),
        ("review", "approve an item waiting for your review, or send it back with --changes"),
        ("reopen", "reopen a settled or cancelled item with the defect that reopens it (requester, manager, operator, or a reviewer who did not approve it)"),
        ("close", "accept a failed, partial or in-review item as done (requester, manager or operator)"),
        ("cancel", "cancel an item (requester, manager or operator)"),
        ("update", "change an item's title, brief, dependencies or reviewers"),
        ("brief", "propose or accept a brief revision: --propose to stage a new revision, --apply to accept a proposed revision"),
        ("deliberate", "post a deliberation move during adversarial review: --move challenge|evidence|counter|concede|disposition --text \"...\" [--in-response-to N] [--disposition sustained|overruled|withdrawn]"),
        ("brief-panel-disposition", "submit your disposition on a brief panel: --disposition approved|changes|concern [--note \"...\"]"),
        ("next", "what you should run next, one command per item (--all for everyone's)"),
        ("wake", "ask the notifier to wake an idle/done seat and report whether it actually moved (agent-reachable, not operator-gated)"),
        ("backend", "show or set the work backend (json or beads:tier1..4, beads:tier4:parallel)"),
        ("verify", "verify beads vs JSON consistency (beads:tier4:parallel only)"),
        ("merge-slot", "status: show merge-slot availability; release: release merge-slot; acquire: acquire merge-slot (git team)"),
        ("epic", "status [W-N]: epic tree and wave progress; close-eligible: close epics whose children are all done"),
        ("swarm", "create W-N: create a swarm over an epic; status W-N: wave progress; validate W-N: check the dependency DAG"),
        ("gate", "add W-N: add an async gate; list [W-N]: open gates; check: evaluate gates; resolve <id>: clear a gate"),
        ("sync", "sync work items with beads: --push (herdr->beads), --pull (beads->herdr), --full (both), --resolve <W-ID>"),
        ("adopt-bead", "give existing beads their own work id and adopt them (use instead of `bd create --parent`)"),
        ("join", "join an item as a participant (self-join for a member of the item's team; add another seat with --member)"),
        ("leave", "release a participant from an item (yourself, or --member X as the settler)"),
        ("contribute", "record your contribution to the current attempt: it never settles, and a later correction is a new contribution"),
        ("note", "attach a note to an item, or list notes across items (any verified member; no claim needed)"),
        ("ref", "cross-team references: add/remove/list a pointer to another team's item (owner, manager or operator); stores (team, id, role), never the other item's state"),
        ("hold", "named holds on an item: add/remove/list (a held item is not ready and earns no claim nudge)"),
        ("handoff", "hand off an item in two acts: the successor opens as its own item and the original ends with a pointer (one owner at a time; both audited)"),
        ("revise", "reorder the team's work into one order of operations: propose, approve (a second seat), apply, undo, list, show"),
    ]
    parsers: Dict[str, argparse.ArgumentParser] = {}
    for name, help_text in specs:
        p = sub.add_parser(name, help=help_text, description=help_text, allow_abbrev=False)
        add_global_arguments(p, nested=True)
        parsers[name] = p
    p = parsers["add"]
    p.add_argument("title", nargs="?", help="the title; omit when using --template")
    p.add_argument("--to", metavar="MEMBER", help="the owner (a member name, or me); omit to leave it open")
    p.add_argument("--type", metavar="T", help="the task type (from the team registry)")
    p.add_argument("--fill-role", dest="fill_role", metavar="R", action="append", help="who may claim: these roles (needs --type)")
    p.add_argument("--fill-open", dest="fill_open", action="store_true", help="who may claim: anyone (the explicit choice)")
    p.add_argument("--fill-team", dest="fill_team", metavar="TEAM", help="who may claim: only this team's seats")
    p.add_argument("--deps", metavar="W-N[,W-N]", action="append", help="items that must be done first")
    p.add_argument("--epic", metavar="W-N", help="the epic this item is a child of (Tier 4b)")
    p.add_argument("--run", metavar="SLUG", help="run label, mirrored to beads as run:<SLUG>")
    p.add_argument("--template", metavar="NAME", help="instantiate a formula instead of a single item (Tier 4c)")
    p.add_argument("--var", dest="template_vars", action="append", metavar="KEY=VALUE",
                   help="a formula variable (repeatable; used with --template)")
    p.add_argument("--review-by", dest="review_by", metavar="NAME|role:R|human", action="append", help="who must approve before it counts as done (repeatable)")
    p.add_argument("--brief-panel", action="store_true", help="seat an adversarial panel on the brief at creation using config.work.adversarial_panels.brief-panel; dispositions required before claimable")
    p.add_argument("--quick", action="store_true", help="a small item: no brief fields expected")
    p.add_argument("--anchor", action="store_true",
                   help="an ownerless anchor (epic anchor) by design: the assign nudge skips it")
    p.add_argument("--priority", type=int, choices=W.PRIORITIES, default=W.DEFAULT_PRIORITY,
                   metavar="0-4", help="rank (0 most urgent .. 4 least; default 2): orders every actionable list")
    _brief_arguments(p)
    p = parsers["list"]
    p.add_argument("--status", action="append", metavar="STATUS[,STATUS]", help="only these statuses: " + ", ".join(W.STATUSES))
    p.add_argument("--owner", metavar="MEMBER|me")
    p.add_argument("--type", metavar="T", help="only this task type")
    p.add_argument("--for-me", dest="for_me", action="store_true", help="only items whose fill you match (managers see all)")
    p.add_argument("--epic", metavar="W-N", help="only the children of this epic, as a tree (Tier 4b)")
    p.add_argument("--all-repos", action="store_true", help="include work from federated repos (Tier 4e)")
    p.add_argument("--all", action="store_true", help="include done and cancelled items")
    p.add_argument("--sort", choices=("priority", "id"), default="priority",
                   help="queue order: aged rank (default) or creation order")
    p.add_argument("--ready", action="store_true", help=argparse.SUPPRESS)
    parsers["ready"].set_defaults(ready=True, status=None, owner=None, all=False)
    for name in ("show", "claim", "assign", "block", "unblock", "done", "rule", "review", "reopen", "close", "cancel", "update"):
        parsers[name].add_argument("id", metavar="W-N")
    parsers["claim"].add_argument("--force", action="store_true", help="claim even though a dependency is unfinished")
    parsers["claim"].add_argument("--wip-limit", dest="wip_limit", type=int, default=None, metavar="N",
                                  help="override the per-seat in-progress cap for this claim (an operator decision, recorded)")
    parsers["assign"].add_argument("member", help="the new owner, or me")
    parsers["block"].add_argument("reason")
    p = parsers["done"]
    p.add_argument("--outcome", required=True, choices=W.OUTCOMES, help="succeeded, failed, or partial; never leave failure to the prose")
    p.add_argument("--summary", required=True, help="three sentences: what was done, what was found, what remains")
    p.add_argument("--deliverable", action="append", metavar="PATH|URL", help="what was produced (repeatable)")
    p.add_argument("--evidence", action="append", metavar="TEXT|URL", help="what proves the acceptance criteria (repeatable)")
    p.add_argument("--force", action="store_true", help="settle over a missing participant contribution (records who it overrode)")
    p.add_argument("--overlap-ok", dest="overlap_ok", action="store_true", help="acknowledge overlapping declared paths between two contributions (recorded on both)")
    p = parsers["rule"]
    p.add_argument("--outcome", required=True, metavar="SLUG", help="the ruling's own name: ruled_recover_on_origin_main, blocked_tree_collapse, accepted")
    p.add_argument("--status", required=True, choices=W.RULING_STATUSES, help="where the item stands after the ruling")
    p.add_argument("--summary", required=True, help="what the ruling decides, and on what evidence")
    p.add_argument("--evidence", action="append", metavar="TEXT|URL", help="what the ruling rests on (repeatable)")
    p.add_argument("--packet", metavar="PATH|JSON", help="the Unblock Packet this ruling cites; it is validated first and a malformed one refuses the ruling")
    p = parsers["review"]
    verdict = p.add_mutually_exclusive_group(required=False)
    verdict.add_argument("--approve", action="store_true")
    verdict.add_argument("--changes", metavar="TEXT", help="what to fix before it can be approved")
    verdict.add_argument("--start", action="store_true", help="start an adversarial review session (no verdict)")
    p.add_argument("--note", metavar="TEXT", help="a remark with an approval")
    p.add_argument("--overrule", action="store_true", help="overrule open challenges blocking approval (requires operator or lead)")
    for name in ("reopen", "close", "cancel"):
        parsers[name].add_argument("reason", nargs="?", help="why (a reopen must carry one: the defect it names)" if name == "reopen" else "why (optional)")
    p = parsers["join"]
    p.add_argument("id", metavar="W-N")
    p.add_argument("--member", metavar="MEMBER", help="add this member instead of yourself (requester, manager or operator)")
    p.add_argument("--role", choices=W.PARTICIPANT_ROLES, default="contributor", help="contributor owes a contribution before a plain settle; adviser does not")
    p.add_argument("--settler", metavar="MEMBER", help="name the single settler of the current attempt (requester, manager or operator)")
    p = parsers["leave"]
    p.add_argument("id", metavar="W-N")
    p.add_argument("--member", metavar="MEMBER", help="release this member instead of yourself (the settler, or a manager)")
    p.add_argument("--reason", help="why (recorded on the release)")
    p = parsers["contribute"]
    p.add_argument("id", metavar="W-N")
    p.add_argument("--summary", required=True, help="what you did and what you found")
    p.add_argument("--outcome", choices=("progress", "finding", "blocked"), default=None, help="optional kind of contribution")
    p.add_argument("--deliverable", action="append", metavar="PATH|URL", help="what you produced (repeatable)")
    p.add_argument("--evidence", action="append", metavar="TEXT|URL", help="what proves it (repeatable)")
    p.add_argument("--path", action="append", metavar="PATH", help="a file you touched; overlapping paths between two contributions are refused until acknowledged (repeatable)")
    p.add_argument("--member", metavar="MEMBER", help=argparse.SUPPRESS)
    p = parsers["note"]
    p.add_argument("note_action", nargs="?", default="list", choices=("add", "list"),
                   help="add: annotate an item; list: find notes across items (default)")
    p.add_argument("id", nargs="?", metavar="W-N", help="add: the item to note; list: only this item")
    p.add_argument("text", nargs="?", help="the note text (add)")
    p.add_argument("--kind", choices=("note", "packet"), default="note",
                   help="packet: the text is an Unblock Packet, validated before it is recorded")
    p.add_argument("--ref", action="append", metavar="PATH|URL", help="what the note refers to (repeatable)")
    p.add_argument("--item", metavar="W-N", help="list: only this item")
    p.add_argument("--owner", metavar="MEMBER|me", help="list: only notes by this member")
    p.add_argument("--epic", metavar="W-N", help="list: only notes on children of this epic")
    p.add_argument("--since", metavar="ISO", help="list: only notes at or after this timestamp")
    p.add_argument("--limit", type=int, default=50, help="list: at most this many (default 50)")
    p = parsers["handoff"]
    p.add_argument("id", metavar="W-N", help="the item being handed off (A)")
    p.add_argument("--to", required=True, metavar="MEMBER", help="who takes it (B's owner)")
    p.add_argument("--title", help="B's title (default: Handoff from A: <A's title>)")
    p.add_argument("--acceptance", help="B's acceptance (default: carried from A)")
    p = parsers["hold"]
    p.add_argument("id", metavar="W-N")
    p.add_argument("gate_action", nargs="?", default="list", choices=("add", "remove", "list"),
                   help="add: hold the item; remove: clear the hold; list: show them (default)")
    p.add_argument("slug", nargs="?", help="the hold's slug (add/remove), e.g. license")
    p = parsers["ref"]
    p.add_argument("id", metavar="W-N", help="the dependent work item")
    p.add_argument("ref_action", nargs="?", default="list", choices=("add", "remove", "list"),
                   help="add: record a reference; remove: drop it; list: show them (default)")
    p.add_argument("target", nargs="?", metavar="TEAM/W-N", help="the owning team and item, e.g. beta/W-2 (add/remove)")
    p.add_argument("--role", choices=W.REF_ROLES, default=None,
                   help="blocks (hard dependency), informs (context), review (approval gate), handoff (ownership move); default informs")
    p = parsers["revise"]
    p.add_argument("rev_action", nargs="?", default="list", metavar="<action>",
                   choices=("list", "show", "propose", "approve", "apply", "undo"),
                   help="list (default), show, propose, approve, apply, undo")
    p.add_argument("revision", nargs="?", help="the revision id (show/approve/apply/undo)")
    p.add_argument("--order", action="append", metavar="W-N[,W-N]",
                   help="the order of operations, comma separated (repeatable); default: id order")
    p.add_argument("--rationale", metavar="TEXT", help="why the order changes, for the record")
    p = parsers["update"]
    p.add_argument("--title")
    p.add_argument("--requester", metavar="MEMBER|human",
                   help="correct who requested the item (manager, lead or operator)")
    p.add_argument("--priority", type=int, choices=W.PRIORITIES, metavar="0-4",
                   help="rank (0 most urgent .. 4 least): orders every actionable list (manager, lead or operator)")
    p.add_argument("--deps", metavar="W-N[,W-N]", action="append", help="replace the dependencies")
    p.add_argument("--review-by", dest="review_by", metavar="NAME|role:R|human", action="append", help="replace the reviewers")
    anchor = p.add_mutually_exclusive_group()
    anchor.add_argument("--anchor", dest="anchor", action="store_true", default=None,
                        help="make it an ownerless anchor: the assign nudge skips it")
    anchor.add_argument("--no-anchor", dest="anchor", action="store_false",
                        help="it is ordinary work again: it may be assigned and nudged")
    p.add_argument("--type", metavar="T", help="set the task type (from the team registry)")
    p.add_argument("--fill-role", dest="fill_role", metavar="R", action="append", help="who may claim: these roles (needs a task type)")
    p.add_argument("--fill-open", dest="fill_open", action="store_true", help="who may claim: anyone")
    p.add_argument("--fill-team", dest="fill_team", metavar="TEAM", help="who may claim: only this team's seats")
    _brief_arguments(p)
    p = parsers["brief"]
    p.add_argument("id", metavar="W-N", help="the work item")
    p.add_argument("--propose", action="store_true", help="stage a new proposed revision of the brief (member proposes changes)")
    p.add_argument("--apply", dest="apply_rev", action="store_true", help="accept a proposed revision as the current brief (manager accepts)")
    p.add_argument("--overrule", action="store_true", help="overrule open challenges blocking brief apply (requires operator or lead)")
    p.add_argument("--answers", metavar="TEXT", help="answers to open challenges (format: \"challenge_id:answer;challenge_id:answer\")")
    p.add_argument("--note", metavar="TEXT", help="reason for overrule (required with --overrule)")
    _brief_arguments(p)
    p = parsers["deliberate"]
    p.add_argument("id", metavar="W-N", help="the work item")
    p.add_argument("--move", required=True, choices=W.DELIBERATION_MOVES, help="the deliberation move type")
    p.add_argument("--text", required=True, help="the move text")
    p.add_argument("--in-response-to", type=int, metavar="N", help="challenge ID this move responds to (for evidence, counter, concede, disposition)")
    p.add_argument("--disposition", choices=W.DISPOSITION_OUTCOMES, help="disposition outcome (for disposition moves)")
    p = parsers["brief-panel-disposition"]
    p.add_argument("id", metavar="W-N", help="the work item")
    p.add_argument("--disposition", required=True, choices=["approved", "changes", "concern"], help="your disposition on the brief")
    p.add_argument("--note", metavar="TEXT", help="optional remark with your disposition")
    parsers["next"].add_argument("--all", action="store_true", help="every actionable item, not only yours")
    p = parsers["wake"]
    p.add_argument("member", metavar="MEMBER|me", help="the member to wake (name or me)")
    p.add_argument("--prompt", metavar="TEXT",
                   help="not supported: a wake goes through the notifier, which sends its own nudge text")
    p.add_argument("--force", action="store_true",
                   help="skip done_hold and the per-target interval (never the gate)")
    p.add_argument("--wait", action="store_true", help="wait for a state transition (idle/done -> working/blocked)")
    p.add_argument("--timeout", type=int, metavar="MS", default=8000, help="timeout in ms for --wait (default: 8000)")
    p = parsers["backend"]
    p.add_argument("mode", nargs="?", help="backend mode to set: json, beads:tier1, beads:tier2, beads:tier3, beads:tier4, beads:tier4:parallel")
    p.add_argument("--global", dest="global_default", action="store_true", help="set the global default instead of this team's")
    p.add_argument("--beads-native", dest="beads_native", action="store_true", default=None,
                   help="enable beads-native mode (requires beads:tier4:parallel)")
    p.add_argument("--no-beads-native", dest="beads_native", action="store_false",
                   help="disable beads-native mode")
    p.add_argument("--assigner", choices=("manager", "supervisor", "both"),
                   help="who assigns ready items: the manager seat (default), the supervisor "
                        "(mutes the daemon's unassigned-list manager nudge), or both "
                        "(manager first; the supervisor is the fallback after --fallback-after seconds)")
    p.add_argument("--fallback-after", dest="fallback_after", type=int, metavar="SECONDS",
                   help="with --assigner both: how long the manager gets before the supervisor "
                        "may assign (default 300; range 1-3600)")
    p = parsers["verify"]
    p.add_argument("--verbose", "-v", action="store_true", help="show all divergences")
    p.add_argument("--status", action="store_true", help="show verification state only")
    p = parsers["merge-slot"]
    p.add_argument("action", nargs="?", choices=("status", "acquire", "release"), help="action: status (default), acquire, release")
    p.add_argument("--holder", help="holder name (for acquire/release)")
    p.add_argument("--wait", action="store_true", help="wait if slot is held (acquire)")
    p = parsers["epic"]
    p.add_argument("action", nargs="?", help="action: status (default), close-eligible; or the epic W-ID")
    p.add_argument("id", nargs="?", metavar="W-N", help="the epic (omit to list every epic)")
    p.add_argument("--dry-run", action="store_true", help="preview close-eligible without closing")
    p = parsers["swarm"]
    p.add_argument("action", nargs="?", help="action: status (default), create, validate; or the epic W-ID")
    p.add_argument("id", nargs="?", metavar="W-N", help="the epic work item")
    p.add_argument("--coordinator", help="coordinator address for the swarm molecule (create)")
    p.add_argument("--verbose", action="store_true", help="include the detailed issue graph (validate)")
    p = parsers["gate"]
    p.add_argument("action", nargs="?", help="action: list (default), add, check, resolve; or a W-ID")
    p.add_argument("id", nargs="?", help="the W-ID (add/list) or gate id (resolve)")
    p.add_argument("--type", dest="gate_type", help="ci, approval, time, custom, or a native bd gate type")
    p.add_argument("--condition", help="the condition the gate waits for")
    p.add_argument("--reason", help="why the gate exists (or why it was resolved)")
    p.add_argument("--timeout", help="timeout for a time gate (e.g. 2h)")
    p.add_argument("--await-id", dest="await_id", help="external condition id (run id, PR number)")
    p = parsers["adopt-bead"]
    p.add_argument("bead", nargs="+", metavar="BEAD-ID", help="the bead(s) to adopt")
    p.add_argument("--epic", metavar="W-N", help="the epic the beads belong under")
    p.add_argument("--dry-run", dest="dry_run", action="store_true", help="print the ids it would assign; write nothing")
    p = parsers["sync"]
    p.add_argument("--push", action="store_true", help="push herdr work items to beads (create/update)")
    p.add_argument("--pull", action="store_true", help="pull bead status changes into herdr")
    p.add_argument("--full", action="store_true", help="both push and pull (default if no flags)")
    p.add_argument("--resolve", metavar="W-ID", help="manually resolve a conflict for a specific work item")
    p.add_argument("--dry-run", action="store_true", help="show what would be done without making changes")
    p.add_argument("--rebuild-cache", action="store_true", help="rebuild work.jsonl from beads (requires beads_native mode)")


def _resolve_sync_conflict(args: argparse.Namespace, layout: Any, team: Any,
                           team_name: str, author: Any, doc: Dict[str, Any],
                           store: Any, work_id: str) -> int:
    """Resolve one work item whose cache state disagrees with authoritative beads.

    W-82: The resolve path previously read the cache (W.load) to decide the op,
    then re-read the bead via load_item_native for the attempt generation, and
    finally validated the planned op against the *cache* state via _native_append.
    When cache and bead disagreed on status, the op chosen for the bead's status
    was refused by the cache's validation. This fix loads the authoritative native
    item ONCE and uses it for both the decision and the validation (via the
    `before` parameter to _native_append). A dry run now plans against the same
    state the real run validates against.
    """
    import json
    from herdr_team import work_store as WS

    wid = W.parse_id(work_id)
    items = W.load(team)
    item = items.get(wid)
    if item is None:
        raise HerdrTeamError("work_not_found", "no work item {}".format(wid),
                             EXIT_REFUSED, {"id": wid})
    bead_id = (store._resolve_bead_id(team, item)
               if isinstance(store, WS.BeadsWorkStore) else None)
    if not bead_id:
        return emit(args, {"team": team_name, "resolved": wid, "success": False},
                    "{} has no bead to resolve against".format(wid))
    rc, out, err = WS._run_bd(["show", bead_id, "--json"], db_path=WS.get_db_path(team))
    if rc != 0 or not out:
        return emit(args, {"team": team_name, "resolved": wid, "success": False},
                    "cannot read bead {}: {}".format(bead_id, err or out))
    try:
        data = json.loads(out)
    except json.JSONDecodeError:
        data = {}
    bead = data[0] if isinstance(data, list) and data else (data if isinstance(data, dict) else {})
    bead_status = bead.get("status", "")

    # W-82: Load the authoritative native item ONCE. This is the state the bead
    # actually represents. We use it for BOTH the decision and the validation.
    # The raw bead status (from `bd show`) does not carry the synapse_review
    # dimension; only the native item does. So we must decide based on the
    # native item's status, not the raw bead status.
    native = None
    try:
        native = WS.BeadsWorkStore().load_item_native(team, wid)
    except Exception:  # noqa: BLE001 - if native read fails, fall back to cache for decision only
        native = None

    # Build the authoritative `before` map for validation. If native read
    # succeeded, use it; otherwise fall back to the cache item (which may be
    # stale but is all we have).
    before_map = {wid: native} if native is not None else {wid: item}

    # The authoritative status for decision-making comes from the native item
    # (which includes synapse_review dimension), not the raw bead status.
    # If native read failed, we cannot safely decide -- refuse and report both.
    if native is None:
        return emit(args, {"team": team_name, "resolved": wid, "success": False,
                           "bead_status": bead_status, "cache_status": item.status},
                    "cannot read native item for {}; bead={} cache={} -- refusing to guess".format(wid, bead_status, item.status))

    auth_status = native.status

    if auth_status == W.STATUS_CANCELLED and bead_status == "closed":
        # beads has no distinct cancelled state: a closed bead is the cache's
        # cancelled item already, so there is nothing to apply.
        return emit(args, {"team": team_name, "resolved": wid, "success": True,
                           "already_aligned": True, "bead_id": bead_id,
                           "bead_status": bead_status, "auth_status": auth_status},
                    "{} is already aligned (beads closed = herdr cancelled)".format(wid))
    if auth_status == W.STATUS_DONE and bead_status == "closed":
        # Already aligned: native says done, bead is closed
        return emit(args, {"team": team_name, "resolved": wid, "success": True,
                           "already_aligned": True, "bead_id": bead_id,
                           "bead_status": bead_status, "auth_status": auth_status},
                    "{} is already aligned (beads closed = herdr done)".format(wid))
    if auth_status == W.STATUS_IN_REVIEW:
        # Bead shows in_progress but native says in_review. We cannot resolve
        # this -- the item is in review and the resolve path must not invent
        # transitions bd cannot express. Report the divergence.
        return emit(args, {"team": team_name, "resolved": wid, "success": False,
                           "bead_status": bead_status, "auth_status": auth_status},
                    "{} is in_review (bead={}, native={}); resolve path cannot act on in_review items".format(wid, bead_status, auth_status))
    if auth_status == W.STATUS_CHANGES and bead_status == "in_progress":
        # Native says changes_requested, bead is in_progress. This is a genuine
        # divergence the resolve path should not silently align. Report it.
        return emit(args, {"team": team_name, "resolved": wid, "success": False,
                           "bead_status": bead_status, "auth_status": auth_status},
                    "{} is changes_requested (bead={}, native={}); genuine divergence -- not auto-resolved".format(wid, bead_status, auth_status))
    if auth_status == W.STATUS_IN_PROGRESS and bead_status == "in_progress":
        # The authoritative attempt carries its own fencing generation. Using
        # the resolving agent's generation produced a claim the real owner
        # could never settle, so prefer the native reconstruction's attempt.
        gen = member_generation(doc, author)
        claim_at = ""
        if native.attempts:
            gen = int(native.attempts[-1].gen) or gen
            claim_at = str(native.attempts[-1].claimed_at or "")
        params = {"gen": gen}
        if claim_at:
            params["at"] = claim_at
        op = W.OP_CLAIM
    elif auth_status in (W.STATUS_OPEN, W.STATUS_ASSIGNED) and bead_status == "open":
        op, params = W.OP_REOPEN, {"reason": "manual sync resolution: authoritative bead {} is open".format(bead_id)}
    elif auth_status == W.STATUS_BLOCKED and bead_status == "blocked":
        op, params = W.OP_BLOCK, {"reason": "manual sync resolution: authoritative bead {} is blocked".format(bead_id)}
    else:
        return emit(args, {"team": team_name, "resolved": wid, "success": False,
                           "bead_status": bead_status, "auth_status": auth_status},
                    "no resolution rule for bead status {!r} / native status {!r}".format(bead_status, auth_status))

    if getattr(args, "dry_run", False):
        return emit(args, {"team": team_name, "resolved": wid, "would_apply": op,
                           "bead_status": bead_status, "dry_run": True},
                    "DRY RUN: would resolve {} with {} (bead {})".format(wid, op, bead_status))
    try:
        _before, after, event = _native_append(team, author, doc, _event(author, doc, op, wid, **params), before=before_map)
    except HerdrTeamError as exc:
        return emit(args, {"team": team_name, "resolved": wid, "success": False,
                           "code": exc.code, "message": exc.message},
                    "could not resolve {}: {}".format(wid, exc.message))
    WS.mirror_rule(team, after[wid], "accepted", W.STATUS_DONE, params.get("summary", ""),
                   params.get("evidence", []), owner=author.name) \
        if op == W.OP_RULE else None
    audit(layout, team_name, "work_sync_resolve", author,
          {"id": wid, "op": op, "bead_id": bead_id})
    return emit(args, {"team": team_name, "resolved": wid, "success": True,
                       "op": op, "bead_id": bead_id, "bead_status": bead_status},
                "{} conflict resolved with {} (bead {})".format(wid, op, bead_id))


def _sync(args: argparse.Namespace) -> int:
    layout, _api, author, team_name, team, doc = _open_team(args, require_server=False, write=True)
    from herdr_team import work_store as WS
    mode = WS.get_mode(team)
    if mode == WS.MODE_JSON:
        return emit(args, {"team": team_name, "mode": mode}, "work backend is json; sync only available in beads mode")
    store = WS.get_store(team)
    if not store.available(team):
        return emit(args, {"team": team_name, "mode": mode}, "beads unavailable; cannot sync")

    if getattr(args, "rebuild_cache", False):
        if not WS.native_enabled(team):
            raise UsageError("--rebuild-cache requires beads_native mode")
        rebuilt = WS.rebuild_cache(team)
        return emit(args, {"team": team_name, "rebuild_cache": rebuilt},
                    "rebuilt cache: {} items, {} events".format(rebuilt["rebuilt"], rebuilt["events"]))

    push = args.push or args.full or (not args.pull and not args.push and not args.full)
    pull = args.pull or args.full or (not args.pull and not args.push and not args.full)

    if args.resolve:
        return _resolve_sync_conflict(args, layout, team, team_name, author, doc,
                                      store, args.resolve)

    items = W.load(team)
    results = {"pushed": [], "pulled": [], "conflicts": []}
    dry = bool(getattr(args, "dry_run", False))

    if push:
        # Push herdr items to beads - only items with bead_id or in active states
        # A legacy row can lose its bead_id while beads still holds the bead.
        # Resolve the whole team once and reuse it, so a non-final item is never
        # mirrored a second time (2026-12-05: 6 of 7 bead-less active items
        # already had a bead). Final rows stay untouched: they are the pull
        # path's, and re-closing their beads on every sync is pure churn.
        # Lazy: a team whose rows all carry a bead_id pays nothing, so the
        # common path stays as cheap as it was before the guard existed.
        wid_to_bead = None
        for item in items.values():
            bead_id = getattr(item, "bead_id", None)
            if not bead_id and item.status not in W.FINAL:
                if wid_to_bead is None:
                    wid_to_bead = store.beads_by_work_id(team)
                bead_id = wid_to_bead.get(item.id) or store._resolve_bead_id(team, item)
            if bead_id:
                # Update existing bead for active items
                if not dry:
                    if item.status in (W.STATUS_IN_PROGRESS, W.STATUS_IN_REVIEW):
                        if item.attempts:
                            WS.mirror_claim(team, item, item.attempts[-1].owner)
                        results["pushed"].append(item.id)
                    elif item.status == W.STATUS_DONE and item.attempts:
                        attempt = item.attempts[-1]
                        WS.mirror_done(team, item, attempt.outcome, attempt.summary or "", " ".join(attempt.deliverables + attempt.evidence))
                        results["pushed"].append(item.id)
                    elif item.status == W.STATUS_CANCELLED:
                        WS.mirror_cancel(team, item)
                        results["pushed"].append(item.id)
                    elif item.status == W.STATUS_BLOCKED:
                        # Could add block mirror if implemented
                        pass
            else:
                # Create new bead for items not in final state
                if item.status not in W.FINAL:
                    if dry:
                        results["pushed"].append(item.id)
                        continue
                    bead_id = WS.mirror_add(team, item)
                    if bead_id:
                        # Store bead_id on item
                        _before, after, _ev = _native_append(team, author, doc, _event(author, doc, W.OP_UPDATE, item.id, bead_id=bead_id))
                        results["pushed"].append(item.id)

    def _bead_status_to_op(bead_status: str, item: W.Item) -> tuple[str, dict]:
        """Map bead status to herdr operation and params."""
        if bead_status == "open":
            if item.status == W.STATUS_DONE or item.status == W.STATUS_CANCELLED:
                return W.OP_REOPEN, {"reason": "pulled from beads: reopened externally"}
            return None, {}
        elif bead_status == "in_progress":
            if item.status == W.STATUS_OPEN:
                # Need to claim - requires owner
                owner = item.owner or (item.attempts[-1].owner if item.attempts else None)
                if owner:
                    return W.OP_CLAIM, {"gen": member_generation(doc, author), "force": False}
            elif item.status == W.STATUS_DONE or item.status == W.STATUS_CANCELLED:
                # Reopen then claim
                return W.OP_REOPEN, {"reason": "pulled from beads: reopened from " + item.status}
            elif item.status == W.STATUS_ASSIGNED:
                return W.OP_CLAIM, {"gen": member_generation(doc, author), "force": False}
            return None, {}
        elif bead_status == "closed":
            if item.status in (W.STATUS_IN_PROGRESS, W.STATUS_IN_REVIEW, W.STATUS_ASSIGNED):
                # Settle as succeeded - need outcome/summary from bead
                return W.OP_SETTLE, {"outcome": "succeeded", "summary": "pulled from beads: closed externally", "deliverables": [], "evidence": ["pulled from beads"]}
            return None, {}
        elif bead_status == "blocked":
            if item.status in (W.STATUS_OPEN, W.STATUS_IN_PROGRESS, W.STATUS_ASSIGNED):
                return W.OP_BLOCK, {"reason": "pulled from beads: blocked externally"}
            return None, {}
        return None, {}

    def _bead_owner(bead_id: str) -> str:
        """The seat the bead itself names, or "" when it names none."""
        rc, out, _err = WS._run_bd(["show", bead_id, "--json"], db_path=db_path)
        if rc != 0 or not out:
            return ""
        try:
            data = json.loads(out)
            row = data[0] if isinstance(data, list) and data else data
            value = row.get("assignee") if isinstance(row, dict) else ""
        except (json.JSONDecodeError, AttributeError):
            return ""
        return str(value or "")

    def _member_gen(name: str) -> int:
        member = find_member(doc, name, allow_retired=False)
        try:
            return int((member or {}).get("generation", 1))
        except (TypeError, ValueError):
            return 1

    def _repair_terminal(team, doc, item, bead_status, author) -> bool:
        """Record the terminal transition beads already holds (cache-side only).

        See `work_store.append_repair_event`: the native write seam refuses a
        transition it considers impossible, so a row whose bead closed between
        rebuilds could not be settled by any verb and stayed a permanent
        divergence (W-427, 2026-12-05). A terminal bead is authoritative.
        """
        from herdr_team import work_store as _WS
        return _WS.append_repair_event(team, item, bead_status)

    if pull:
        # Pull bead status to herdr. `sync_pull` already batched its comparison
        # into one list; this reads the same statuses once more (instead of a
        # `bd show` per changed item) and hoists W.load out of the loop.
        changed = store.sync_pull(team, adopt_missing=not dry)
        adopted = list(getattr(store, "last_adopted", []) or [])
        if adopted:
            # A bead minted after the last rebuild is authoritative but had no
            # cache row; adopt it now instead of waiting for the next rebuild.
            results["pulled"].extend(adopted)
            results["adopted"] = len(adopted)
        if changed:
            import json
            statuses = {} if dry else (store.bead_statuses(team) or {})
            items = W.load(team)
            db_path = WS.get_db_path(team)
            # A legacy row may have no stored bead_id (it was created before the
            # create path persisted one). The push path already resolves those;
            # the pull used to skip them, so `sync --pull` reported "pulled 0"
            # for rows whose bead had moved -- a reconcile that silently did
            # nothing (W-448..W-456, 2026-12-05).
            pull_wid_to_bead = None
            for item_id in changed:
                item = items.get(item_id)
                if item is None:
                    continue
                bead_id = getattr(item, "bead_id", None)
                if not bead_id:
                    if pull_wid_to_bead is None:
                        pull_wid_to_bead = store.beads_by_work_id(team)
                    bead_id = pull_wid_to_bead.get(item_id) or store._resolve_bead_id(team, item)
                if not bead_id:
                    continue
                if dry:
                    results["pulled"].append(item_id)
                    continue
                bead_status = statuses.get(str(bead_id), "")
                if not bead_status:
                    rc, out, err = WS._run_bd(["show", bead_id, "--json"], db_path=db_path)
                    if rc != 0 or not out:
                        continue
                    try:
                        bead_data = json.loads(out)
                        bead = bead_data[0] if isinstance(bead_data, list) and bead_data else bead_data
                        bead_status = bead.get("status", "")
                    except (json.JSONDecodeError, AttributeError):
                        continue
                op, params = _bead_status_to_op(bead_status, item)
                if op is None:
                    # A bead that is already terminal is authoritative. Without
                    # this, the divergence is unfixable by every verb and only a
                    # rebuild cleared it (W-427, 2026-12-05).
                    if bead_status in ("closed", "cancelled") and item.status not in W.FINAL:
                        if _repair_terminal(team, doc, item, bead_status, author):
                            results["pulled"].append(item_id)
                            results["repaired"] = results.get("repaired", 0) + 1
                        else:
                            results["conflicts"].append({"id": item_id, "code": "repair_failed",
                                                         "message": "cache repair could not append an event"})
                    continue
                # A bead that another seat claims must not be claimed by the
                # puller: `_bead_status_to_op` maps `in_progress` to a claim, and
                # running it natively would reassign the bead to whoever ran the
                # pull (W-433, 2026-12-05). The bead already names its owner, so
                # replay the claim cache-side under that seat instead. Falls back
                # to the normal path when the bead names nobody.
                if op == W.OP_CLAIM and not dry:
                    bead_owner = _bead_owner(bead_id)
                    if bead_owner and bead_owner != author.name:
                        if WS.append_claim_repair(team, item, bead_owner,
                                                  _member_gen(bead_owner)):
                            results["pulled"].append(item_id)
                            results["adopted_claims"] = results.get("adopted_claims", 0) + 1
                        else:
                            results["conflicts"].append({
                                "id": item_id, "code": "repair_failed",
                                "message": "could not adopt the claim the bead holds"})
                        continue
                # Apply the operation; a single item's refusal must not abort
                # the whole cache refresh (beads remains authoritative).
                try:
                    if op == W.OP_CLAIM:
                        _before, after, _ev = _native_append(team, author, doc, _event(author, doc, op, item.id, **params))
                    elif op == W.OP_SETTLE:
                        _before, after, _ev = _native_append(team, author, doc, _event(author, doc, op, item.id, gen=member_generation(doc, author), **params))
                    elif op == W.OP_REOPEN:
                        _before, after, _ev = _native_append(team, author, doc, _event(author, doc, op, item.id, **params))
                    elif op == W.OP_BLOCK:
                        _before, after, _ev = _native_append(team, author, doc, _event(author, doc, op, item.id, **params))
                    else:
                        continue
                    results["pulled"].append(item_id)
                except HerdrTeamError as exc:
                    # The native seam refuses a transition it considers
                    # impossible. For a bead that is already terminal, the
                    # refusal is the *cache* being stale, not the operation
                    # being wrong, so repair the cache rather than record a
                    # conflict that no verb can act on.
                    if bead_status in ("closed", "cancelled") and _repair_terminal(
                            team, doc, item, bead_status, author):
                        results["pulled"].append(item_id)
                        results["repaired"] = results.get("repaired", 0) + 1
                        continue
                    results["conflicts"].append({"id": item_id, "code": exc.code,
                                                 "message": exc.message})

        if not dry:
            # Status and ownership are not the whole row: a dependency added in
            # beads after the create event left `work verify` reporting
            # `deps_mismatch` forever (W-437, W-441..W-446). Reconcile the graph
            # in the same pull, from the same authoritative side.
            try:
                aligned = store.repair_deps(team)
            except Exception:  # noqa: BLE001 - a failed dep pass must not fail the pull
                aligned = []
            if aligned:
                results["deps_aligned"] = len(aligned)
                for item_id in aligned:
                    if item_id not in results["pulled"]:
                        results["pulled"].append(item_id)
            # The reviewer list is compared against the bead labels for every
            # row, a settled row included, so it needs the same reconcile
            # (W-439 was the only remaining stale row after the dep pass).
            try:
                reviewed = store.repair_review_by(team)
            except Exception:  # noqa: BLE001 - a failed pass must not fail the pull
                reviewed = []
            if reviewed:
                results["review_aligned"] = len(reviewed)
                for item_id in reviewed:
                    if item_id not in results["pulled"]:
                        results["pulled"].append(item_id)
            # A recorded write fault outlives its cause otherwise: only a full
            # rebuild clears one (see `clear_resolved_fault`).
            try:
                cleared = store.clear_resolved_fault(team)
            except Exception:  # noqa: BLE001 - a failed check must not fail the pull
                cleared = None
            if cleared:
                results["fault_cleared"] = cleared

    if args.dry_run:
        text = "DRY RUN: would push {} items, pull {} items".format(len(results["pushed"]), len(results["pulled"]))
    else:
        text = "sync complete: pushed {} items, pulled {} items".format(len(results["pushed"]), len(results["pulled"]))
        if results.get("repaired"):
            text += " ({} repaired from beads)".format(results["repaired"])
        if results.get("adopted"):
            text += " ({} adopted from beads)".format(results["adopted"])
        if results.get("adopted_claims"):
            text += " ({} claim{} adopted from beads)".format(
                results["adopted_claims"],
                "" if results["adopted_claims"] == 1 else "s")
        if results.get("deps_aligned"):
            text += " ({} dep set{} aligned to beads)".format(
                results["deps_aligned"],
                "" if results["deps_aligned"] == 1 else "s")
        if results.get("review_aligned"):
            text += " ({} reviewer list{} aligned to beads)".format(
                results["review_aligned"],
                "" if results["review_aligned"] == 1 else "s")
        if results.get("fault_cleared"):
            text += " (stale write fault cleared: {})".format(results["fault_cleared"])
    # A refusal was previously invisible: `pulled 0` and exit 0 whether the pull
    # did nothing or every attempt was rejected. Say it in the text the operator
    # reads, not only under --json.
    if results["conflicts"]:
        text += "; {} conflict{} (details with --json)".format(
            len(results["conflicts"]), "" if len(results["conflicts"]) == 1 else "s")

    return emit(args, {"team": team_name, "results": results}, text)


def _backend(args: argparse.Namespace) -> int:
    layout, _api, author, team_name, team, doc = _open_team(args, require_server=False, write=bool(getattr(args, "mode", None)))
    from herdr_team import work_store as WS
    native_flag = getattr(args, "beads_native", None)
    assigner_flag = getattr(args, "assigner", None)
    fallback_flag = getattr(args, "fallback_after", None)
    if assigner_flag is not None or fallback_flag is not None:
        # Ownership rule 7 (supervisor design): one assigner per team, or a
        # manager-first pair under "both". The daemon reads config.work.assigner
        # in _nudge_manager_for_team; this is the only supported way to set it,
        # so the JSON shape stays consistent with the other team-config writes.
        if not author.is_member and not _can_manage(author, None, doc):
            _require_manage(layout, team_name, author, None, doc, "assigner")
        from herdr_team import store as _assigner_store
        with _assigner_store.team_lock(team):
            fresh = _assigner_store.read_json(team.team_json, default=None)
            if not isinstance(fresh, dict) or not fresh:
                raise HerdrTeamError("team_not_found", "team {!r} not found".format(team_name), EXIT_REFUSED)
            config = fresh.get("config") if isinstance(fresh.get("config"), dict) else {}
            work = config.get("work") if isinstance(config.get("work"), dict) else {}
            if assigner_flag is not None:
                work["assigner"] = assigner_flag
            if fallback_flag is not None:
                if int(fallback_flag) < 1 or int(fallback_flag) > 3600:
                    raise UsageError("--fallback-after must be between 1 and 3600 seconds")
                work["fallback_after"] = int(fallback_flag)
            effective = work.get("assigner") or "manager"
            if fallback_flag is not None and effective != "both":
                raise UsageError("--fallback-after only applies when the assigner is both")
            if effective != "both":
                # A stale grace window would confuse `work backend` display and
                # any future reader; the manager/supervisor modes do not use it.
                work.pop("fallback_after", None)
            config["work"] = work
            fresh["config"] = config
            fresh["revision"] = int(fresh.get("revision", 0) or 0) + 1
            _assigner_store.write_json(team.team_json, fresh)
        audit(layout, team_name, "work_assigner_set", author,
              {"assigner": work.get("assigner"), "fallback_after": work.get("fallback_after")})
        text = "work assigner for {} set to {}".format(team_name, work.get("assigner") or "manager")
        if effective == "both":
            text += " (manager first; supervisor fallback after {}s)".format(
                work.get("fallback_after") or 300)
        return emit(args, {"team": team_name, "assigner": effective,
                           "fallback_after": work.get("fallback_after"), "changed": True}, text)
    if native_flag is not None:
        if native_flag and WS.get_mode(team) != WS.MODE_BEADS_TIER4_PARALLEL:
            raise UsageError("--beads-native requires work_backend beads:tier4:parallel")
        if not author.is_member and not _can_manage(author, None, doc):
            _require_manage(layout, team_name, author, None, doc, "beads_native")
        from herdr_team import store as _native_store
        with _native_store.team_lock(team):
            fresh = _native_store.read_json(team.team_json, default=None)
            if not isinstance(fresh, dict) or not fresh:
                raise HerdrTeamError("team_not_found", "team {!r} not found".format(team_name), EXIT_REFUSED)
            config = fresh.get("config") if isinstance(fresh.get("config"), dict) else {}
            config["beads_native"] = bool(native_flag)
            fresh["config"] = config
            fresh["revision"] = int(fresh.get("revision", 0) or 0) + 1
            _native_store.write_json(team.team_json, fresh)
        audit(layout, team_name, "beads_native_set", author, {"enabled": bool(native_flag)})
        return emit(args, {"team": team_name, "beads_native": bool(native_flag),
                           "work_backend": WS.get_mode(team), "changed": True},
                    "beads-native {} for {}".format("enabled" if native_flag else "disabled", team_name))
    if not getattr(args, "mode", None):
        mode = WS.get_mode(team)
        if WS.is_beads_mode(mode):
            # Probe the real backend, not whichever store `get_store` happened
            # to return: the cache fallback must never read as "beads available".
            probe = WS.BeadsWorkStore(tier=WS.beads_tier(mode))
            beads_ok = probe.available(team)
        else:
            beads_ok = False
        store = WS.get_store(team)
        fallback = WS.is_beads_mode(mode) and isinstance(store, WS.JsonWorkStore)
        avail = " (beads available)" if beads_ok else (" (beads UNAVAILABLE - using json fallback)" if WS.is_beads_mode(mode) else "")
        text = "work backend for {}: {}{}".format(team_name, mode, avail)
        if fallback:
            text += "  [store fell back to json]"
        config = doc.get("config") if isinstance(doc.get("config"), dict) else {}
        work = config.get("work") if isinstance(config.get("work"), dict) else {}
        assigner = work.get("assigner") if work.get("assigner") in ("manager", "supervisor", "both") else "manager"
        payload = {"team": team_name, "work_backend": mode, "beads_native": WS.native_enabled(team),
                   "assigner": assigner}
        if assigner == "both":
            payload["fallback_after"] = work.get("fallback_after") or 300
            text += "  [assigner: manager first, supervisor fallback after {}s]".format(payload["fallback_after"])
        elif assigner == "supervisor":
            text += "  [assigner: supervisor]"
        return emit(args, payload, text)
    mode = args.mode.strip().lower()
    if mode not in WS.VALID_MODES:
        raise UsageError("invalid backend mode {!r}; valid: {}".format(mode, ", ".join(sorted(WS.VALID_MODES))))
    if not author.is_member and not _can_manage(author, None, doc):
        _require_manage(layout, team_name, author, None, doc, "backend")
    from herdr_team import store as _store
    with _store.team_lock(team):
        fresh = _store.read_json(team.team_json, default=None)
        if not isinstance(fresh, dict) or not fresh:
            raise HerdrTeamError("team_not_found", "team {!r} not found".format(team_name), EXIT_REFUSED)
        config = fresh.get("config") if isinstance(fresh.get("config"), dict) else {}
        if not isinstance(config, dict):
            config = {}
        if not isinstance(config.get("work"), dict):
            config["work"] = {}
        config["work_backend"] = mode
        fresh["config"] = config
        fresh["revision"] = int(fresh.get("revision", 0) or 0) + 1
        _store.write_json(team.team_json, fresh)
    audit(layout, team_name, "work_backend_set", author, {"mode": mode})
    return emit(args, {"team": team_name, "work_backend": mode, "changed": True,
                       "beads_native": WS.native_enabled(team)},
                "work backend for {} set to {}".format(team_name, mode))


def _verify(args: argparse.Namespace) -> int:
    """Verify beads vs JSON consistency (Tier 4 Parallel Mode only)."""
    layout, _api, author, team_name, team, doc = _open_team(args, require_server=False, write=False)
    from herdr_team import work_store as WS

    mode = WS.get_mode(team)

    # If --status, just show existing state
    if getattr(args, "status", False):
        store = WS.get_store(team)
        if isinstance(store, WS.Tier4ParallelWorkStore):
            state = store.get_verify_state(team)
            return emit(args, {"team": team_name, "state": state},
                        "Verification state for {}: divergent={}, critical={}, warning={}".format(
                            team_name, state.get("divergent", 0), state.get("critical", 0), state.get("warning", 0)))
        else:
            return emit(args, {"team": team_name, "error": "Not in beads:tier4:parallel mode"},
                        "Not in beads:tier4:parallel mode; verification not available")

    # Verify
    if mode != WS.MODE_BEADS_TIER4_PARALLEL:
        return emit(args, {"team": team_name, "mode": mode},
                    "Verification only available in beads:tier4:parallel mode (current: {})".format(mode))

    store = WS.get_store(team)
    if not isinstance(store, WS.Tier4ParallelWorkStore):
        # A transient ping failure can produce a fallback store even though the
        # configured mode is parallel. The mode is authoritative for verify:
        # use a real parallel store and let it report genuine beads errors.
        store = WS.Tier4ParallelWorkStore()

    result = store.verify(team, verbose=getattr(args, "verbose", False))

    # Format output. A deps divergence has no status or assignee field, so the
    # old line printed `W-446: ? vs MISSING` -- which reads as "the cache row is
    # missing" when the truth is "the dep sets differ". Say what the divergence
    # is, not which generic fields are absent.
    def _divergence_line(d):
        if d.get("type") == "deps_mismatch":
            return "  {}: deps beads={} cache={} (severity: {})".format(
                d.get("w_id", "?"), d.get("beads_deps", []), d.get("json_deps", []),
                d.get("severity", "?"))
        if d.get("type") == "json_missing":
            return "  {}: bead {} {} vs no cache row (severity: {})".format(
                d.get("w_id", "?"), d.get("bead_id", "?"),
                d.get("beads_status", "?"), d.get("severity", "?"))
        return "  {}: {} vs {} (severity: {})".format(
            d.get("w_id", "?"),
            d.get("beads_status", d.get("beads_assignee", "?")),
            d.get("json_status", d.get("json_assignee", "MISSING")),
            d.get("severity", "?"))

    details = ""
    if args.verbose or result["critical"] > 0 or result["divergences"]:
        details = "\n".join([_divergence_line(d)
                             for d in result["divergences"][:20]])
        if details:
            details = "\n" + details

    residue = result.get("residue") or {}
    residue_note = ""
    if args.verbose or residue.get("issues"):
        residue_note = "\n  residue: {} issue(s) — gates={}, tracker={}, unlabelled={}, probes={}, duplicate-wids={}".format(
            residue.get("issues", 0), len(residue.get("open_gates") or []),
            len(residue.get("stale_tracker_maps") or []),
            len(residue.get("unlabelled_work_beads") or []),
            len(residue.get("open_probe_beads") or []),
            len(residue.get("duplicate_work_ids") or []))
        for dup in (residue.get("duplicate_work_ids") or [])[:3]:
            beads = dup.get("beads") or []
            shown = ", ".join(beads[:4]) + (" +{}".format(len(beads) - 4) if len(beads) > 4 else "")
            residue_note += (
                "\n  duplicate work id {} carries {} beads ({}) — each child needs "
                "its own work id (mint with `work add --epic`, never `bd create "
                "--parent`)".format(dup.get("work_id"), dup.get("count", len(beads)), shown))

    # The text line used to be the whole report for most readers, and it never
    # printed `stale_items` -- so `divergent=0, clean!` could sit on top of a
    # cache the same run called not fresh (W-439, 2026-12-05). Say it in words.
    fresh_note = ""
    if not result.get("cache_fresh", True):
        stale = result.get("stale_items") or []
        fresh_note = "\n  cache not fresh: {} stale row(s){}".format(
            len(stale), (" — " + ", ".join(stale[:10])) if stale else "")
        errors = result.get("errors") or []
        if errors:
            fresh_note += " ({})".format("; ".join(str(e) for e in errors[:2]))

    # W-647: same rule as `residue_note` -- print it whenever it is non-zero,
    # not only under --verbose, or the reader who most needs it (the manager
    # reading the text line) never sees it.
    unproj_note = ""
    if result.get("unprojected_count"):
        unproj = result.get("unprojected") or []
        unproj_note = "\n  not projected: {} bead(s) with no work id{}".format(
            result.get("unprojected_count", 0),
            (" -- " + ", ".join(str(b.get("bead_id")) for b in unproj[:10])) if unproj else "")

    text = (
        "Verification for {}: total={}, divergent={}, critical={}, warning={}".format(
            team_name, result["total"], result["divergent"], result["critical"], result["warning"]) +
        details if result["divergences"] else
        "Verification for {}: total={}, divergent={}, critical={}, warning={} — clean!".format(
            team_name, result["total"], result["divergent"], result["critical"], result["warning"])
    ) + residue_note + fresh_note + unproj_note

    return emit(args, {
        "team": team_name,
        "total": result["total"],
        "divergent": result["divergent"],
        "critical": result["critical"],
        "warning": result["warning"],
        # A machine consumer reads --json, not the text line: dropping the
        # detail unless --verbose made divergent=3 arrive with divergences=[]
        # (a reporting gap git-plan flagged). Always carry a bounded list and
        # say when it was cut.
        "divergences": result["divergences"][:10],
        "divergences_truncated": len(result["divergences"]) > 10,
        "residue": residue,
        "beads_native": result.get("beads_native", False),
        "cache_fresh": result.get("cache_fresh", True),
        "stale_items": result.get("stale_items", []),
        # W-647: `total` counts a bead the projection skipped. Report it, or
        # the phantom row is invisible to a --json consumer too.
        "unprojected": result.get("unprojected", []),
        "unprojected_count": result.get("unprojected_count", 0),
        # Spec §6.3 / CC-01: surface the native fault text in work verify output
        # (leader LEADER-1, 2026-11-25). Without this the CLI showed errors=[]
        # even when a fault was recorded.
        "errors": result.get("errors", []),
    }, text)


_merge_slot_handlers = {
    "status": "show_status",
    "acquire": "acquire",
    "release": "release",
}


def _merge_slot(args: argparse.Namespace) -> int:
    """Tier 4a — Show/acquire/release merge slot."""
    from herdr_team import work_store as WS
    from herdr_team import paths as _paths
    
    action = getattr(args, "action", None) or "status"
    
    # Show status
    if action == "status" or not action:
        layout, _api, author, team_name, team, doc = _open_team(args, require_server=False, write=False)
        mode = WS.get_mode(team)
        if mode == WS.MODE_JSON:
            return emit(args, {"team": team_name, "mode": mode},
                        "Merge-slot only available in beads mode (current: json)")
        store = WS.get_store(team)
        if not isinstance(store, WS.BeadsWorkStore):
            return emit(args, {"team": team_name, "mode": mode},
                        "Merge-slot not available (not in beads mode)")
        status = store.merge_slot_status(team)
        if status.get("initialized") is False:
            text = "Merge slot: NOT INITIALIZED (create with: bd merge-slot create)"
        elif status["available"]:
            text = "Merge slot: AVAILABLE (can acquire)"
        else:
            holder = status.get("holder")
            text = ("Merge slot: HELD by {}".format(holder) if holder
                    else "Merge slot: HELD (holder unknown)")
        return emit(args, {"team": team_name, **status}, text)
    
    # Acquire
    if action == "acquire":
        layout, _api, author, team_name, team, doc = _open_team(args, require_server=False, write=True)
        holder = args.holder or author.name
        mode = WS.get_mode(team)
        if mode == WS.MODE_JSON:
            return emit(args, {"team": team_name, "mode": mode},
                        "Merge-slot only available in beads mode (current: json)")
        store = WS.get_store(team)
        if not isinstance(store, WS.BeadsWorkStore):
            return emit(args, {"team": team_name, "mode": mode},
                        "Merge-slot not available (not in beads mode)")
        result = store.merge_slot_acquire(team, holder, wait=getattr(args, "wait", False))
        if result["success"]:
            return emit(args, {"team": team_name, "holder": holder, "success": True},
                        f"Merge slot acquired by {holder}")
        else:
            return emit(args, {"team": team_name, "holder": holder, "success": False, "error": result["error"]},
                        f"Merge slot acquisition failed: {result['error']}")
    
    # Release
    if action == "release":
        layout, _api, author, team_name, team, doc = _open_team(args, require_server=False, write=True)
        holder = args.holder or author.name
        mode = WS.get_mode(team)
        if mode == WS.MODE_JSON:
            return emit(args, {"team": team_name, "mode": mode},
                        "Merge-slot only available in beads mode (current: json)")
        store = WS.get_store(team)
        if not isinstance(store, WS.BeadsWorkStore):
            return emit(args, {"team": team_name, "mode": mode},
                        "Merge-slot not available (not in beads mode)")
        result = store.merge_slot_release(team, holder)
        if result["success"]:
            return emit(args, {"team": team_name, "holder": holder, "success": True},
                        f"Merge slot released by {holder}")
        else:
            return emit(args, {"team": team_name, "holder": holder, "success": False, "error": result["error"]},
                        f"Merge slot release failed: {result['error']}")
    
    # Unknown action
    return emit(args, {"team": "?", "error": f"Unknown action: {action}"},
                f"Unknown merge-slot action: {action}")


# --------------------------------------------------------------------------
# Tier 4b — epics and swarms


def _epic_progress_for(team: Any, store: Any, epic_id: str) -> Dict[str, Any]:
    """Epic progress: beads truth when it is available, the local log otherwise."""
    from herdr_team import work_store as WS
    if isinstance(store, WS.BeadsWorkStore) and store.available(team):
        return store.epic_status(team, epic_id)
    return W.epic_progress(W.load(team), epic_id)


def _epic_payload(progress: Dict[str, Any]) -> Dict[str, Any]:
    """Progress as JSON-safe rows (local children are Items, beads children are dicts)."""
    out = {k: v for k, v in progress.items() if k != "children"}
    children = []
    for child in progress.get("children") or []:
        children.append(child if isinstance(child, dict) else child.to_json())
    out["children"] = children
    return out


def _render_epic(epic_id: str, progress: Dict[str, Any], items: Optional[Dict[str, W.Item]] = None) -> str:
    """One epic as a progress header, its waves, then its children."""
    head = "{}: {} child(ren): {} done, {} active, {} ready, {} blocked{}".format(
        epic_id, progress.get("total") or 0, progress.get("done") or 0,
        progress.get("active") or 0, progress.get("ready") or 0,
        progress.get("blocked") or 0,
        "  [COMPLETE]" if progress.get("complete") else "")
    lines = [head]
    for wave in progress.get("waves") or []:
        lines.append("  wave {} ({} item(s), {} active): {}".format(
            wave.get("wave"), wave.get("total"), wave.get("active"),
            ", ".join(str(i) for i in (wave.get("ids") or []))))
    for child in progress.get("children") or []:
        if isinstance(child, dict):
            lines.append("  {:<10} {:<12} {:<18} {}{}".format(
                str(child.get("work_id") or child.get("id") or "-"),
                str(child.get("status") or "-"),
                str(child.get("assignee") or "-"),
                W.clip(child.get("title") or "", 60),
                "  (ready)" if child.get("ready") else ""))
        else:
            lines.append("  " + _line(child, items or {}))
    if not progress.get("children"):
        lines.append("  (no children yet; add one with: {} work add \"<title>\" --epic {})".format(CLI, epic_id))
    return "\n".join(lines)


def _epic(args: argparse.Namespace) -> int:
    """Tier 4b — epic status, epic tree, and close-eligible sweeps."""
    from herdr_team import work_store as WS

    action = getattr(args, "action", None) or "status"
    if action not in ("status", "close-eligible"):
        # ``work epic W-100`` is the short form of ``work epic status W-100``.
        if not getattr(args, "id", None):
            args.id = action
        action = "status"

    if action == "close-eligible":
        layout, _api, author, team_name, team, doc = _open_team(args, require_server=False, write=True)
        mode = WS.get_mode(team)
        if mode == WS.MODE_JSON:
            return emit(args, {"team": team_name, "mode": mode},
                        "epic close-eligible only available in beads mode (current: json)")
        store = WS.get_store(team)
        if not isinstance(store, WS.BeadsWorkStore):
            return emit(args, {"team": team_name, "mode": mode},
                        "epic close-eligible not available (not in beads mode)")
        result = store.epic_close_eligible(team, dry_run=bool(getattr(args, "dry_run", False)))
        eligible = result.get("eligible") or []
        if not eligible:
            text = "No epic is ready to close: every child must be closed first."
        else:
            verb = "would close" if result.get("dry_run") else "closed"
            text = "{} epic(s) {}: {}".format(
                len(eligible), verb,
                ", ".join(str(e.get("work_id") or e.get("bead_id")) for e in eligible))
        return emit(args, {"team": team_name, **result}, text)

    layout, _api, author, team_name, team, doc = _open_team(args, require_server=False)
    mode = WS.get_mode(team)
    store = WS.get_store(team)
    epic_id = W.parse_id(args.id) if getattr(args, "id", None) else None

    if epic_id:
        progress = _epic_progress_for(team, store, epic_id)
        if progress.get("error"):
            return emit(args, {"team": team_name, "mode": mode, "epic": epic_id,
                               **_epic_payload(progress)},
                        "{}: {}".format(epic_id, progress["error"]))
        return emit(args, {"team": team_name, "mode": mode, **_epic_payload(progress)},
                    _render_epic(epic_id, progress))

    # No id: every epic this team knows, from the local log and from beads.
    items = W.load(team)
    epic_ids: List[str] = []
    for item in W.sorted_items(items):
        if item.epic and item.epic not in epic_ids:
            epic_ids.append(item.epic)
    if isinstance(store, WS.BeadsWorkStore) and store.available(team):
        for row in store.epic_list(team):
            wid = row.get("work_id") or row.get("bead_id")
            if wid and wid not in epic_ids:
                epic_ids.append(str(wid))
    rows = []
    for wid in epic_ids:
        progress = _epic_progress_for(team, store, wid)
        rows.append({
            "epic": wid,
            "total": progress.get("total") or 0,
            "done": progress.get("done") or 0,
            "active": progress.get("active") or 0,
            "ready": progress.get("ready") or 0,
            "blocked": progress.get("blocked") or 0,
            "complete": bool(progress.get("complete")),
        })
    if not rows:
        text = "No epics yet. Start one with: {} work add \"<epic title>\" --acceptance \"<evidence>\"".format(CLI)
    else:
        text = "\n".join(
            "{:<8} {:>3} child(ren): {:>3} done, {:>3} active, {:>3} ready, {:>3} blocked{}".format(
                r["epic"], r["total"], r["done"], r["active"], r["ready"], r["blocked"],
                "  [COMPLETE]" if r["complete"] else "")
            for r in rows)
    return emit(args, {"team": team_name, "mode": mode, "epics": rows}, text)


def _render_swarm_status(epic_id: str, data: Any) -> str:
    if not isinstance(data, dict):
        return "{}: swarm status: {}".format(epic_id, data)
    lines = ["{}: swarm status".format(epic_id)]
    found = False
    for key in ("completed", "active", "ready", "blocked"):
        val = data.get(key)
        if isinstance(val, list):
            found = True
            names = ", ".join(str(x.get("id") if isinstance(x, dict) else x) for x in val)
            lines.append("  {}: {}{}".format(key, len(val), " (" + names + ")" if names else ""))
    if not found:
        return "{}: {}".format(epic_id, data)
    return "\n".join(lines)


def _swarm(args: argparse.Namespace) -> int:
    """Tier 4b — create, inspect and validate a swarm over an epic."""
    from herdr_team import work_store as WS

    action = getattr(args, "action", None) or "status"
    if action not in ("create", "status", "validate"):
        # ``work swarm W-100`` is the short form of ``work swarm status W-100``.
        if not getattr(args, "id", None):
            args.id = action
        action = "status"
    layout, _api, author, team_name, team, doc = _open_team(
        args, require_server=False, write=(action == "create"))
    mode = WS.get_mode(team)
    if mode == WS.MODE_JSON:
        return emit(args, {"team": team_name, "mode": mode},
                    "swarm only available in beads mode (current: json)")
    store = WS.get_store(team)
    if not isinstance(store, WS.BeadsWorkStore):
        return emit(args, {"team": team_name, "mode": mode},
                    "swarm not available (not in beads mode)")
    epic_id = W.parse_id(args.id)

    if action == "create":
        result = store.swarm_create(team, epic_id, coordinator=getattr(args, "coordinator", None))
        if result.get("success"):
            return emit(args, {"team": team_name, **result},
                        "Swarm created for {} (bead {})".format(epic_id, result.get("bead_id")))
        return emit(args, {"team": team_name, **result},
                    "Swarm create failed for {}: {}".format(epic_id, result.get("error")))

    if action == "validate":
        result = store.swarm_validate(team, epic_id, verbose=bool(getattr(args, "verbose", False)))
        return emit(args, {"team": team_name, **result},
                    result.get("raw_output") or result.get("error") or "swarm validate produced no output")

    result = store.swarm_status(team, epic_id)
    if not result.get("available"):
        return emit(args, {"team": team_name, **result},
                    "Swarm status unavailable for {}: {}".format(epic_id, result.get("error")))
    if result.get("parsed") is not None:
        text = _render_swarm_status(epic_id, result["parsed"])
    else:
        text = result.get("raw_output") or "swarm status produced no output"
    return emit(args, {"team": team_name, **result}, text)


def _brief(args: argparse.Namespace) -> int:
    """Propose or accept a revisioned brief for a work item.

    --propose (member): stages a new proposed revision of the brief, incrementing
    rev and appending to revisions[] with proposed_by set to the caller. The
    proposed brief is not live until a manager accepts it.

    --apply (manager): accepts the latest proposed revision as the current
    brief, incrementing rev and appending to revisions[] with accepted_by set.
    If there is no proposed revision pending, a short error is returned.

    The current brief is always item.brief; revisions[] is the audit trail.
    """
    layout, _api, author, team_name, team, doc = _open_team(args, require_server=False, write=True)
    work_id = W.parse_id(args.id)
    items = W.load(team)
    item = items.get(work_id)
    if item is None:
        raise HerdrTeamError("work_not_found", "no work item {}".format(work_id),
                             EXIT_REFUSED, {"id": work_id})

    brief_fields = {}
    for field in ("target", "deliverable", "constraints", "ownership", "acceptance"):
        val = getattr(args, field, None)
        if val is not None:
            brief_fields[field] = val
    if getattr(args, "brief_file", None):
        try:
            text = Path(os.path.expanduser(args.brief_file)).read_text(encoding="utf-8")
        except OSError as err:
            raise HerdrTeamError("file_unreadable", "cannot read {}: {}".format(args.brief_file, err), EXIT_REFUSED, {"path": args.brief_file})
        parsed = W.parse_brief_markdown(text)
        brief_fields.update(parsed)

    if getattr(args, "propose", False):
        return _brief_propose(args, layout, team_name, team, doc, author, item, work_id, brief_fields)

    if getattr(args, "apply_rev", False):
        return _brief_apply(args, layout, team_name, team, doc, author, item, work_id)

    # Neither flag: show the current brief and revision history.
    return _brief_show(args, team_name, item)


def _brief_propose(args, layout, team_name, team, doc, author, item, work_id, brief_fields) -> int:
    if not brief_fields:
        raise UsageError("--propose requires at least one brief field: --target, --deliverable, "
                         "--constraints, --ownership, --acceptance, or --brief-file")

    if not getattr(item, "proposed_brief", None) and not item.revisions:
        # First time ever: no prior proposal, no history.
        pass

    # Merge proposed fields into a snapshot of the current brief, so a proposal
    # changes only what it names.
    proposed = dict(item.brief or {})
    proposed.update(brief_fields)

    # Validate by checking we have at least one field after cleaning (like _brief_from_args does)
    cleaned = {k: _clean(v, W.MAX_FIELD_CHARS, k) for k, v in proposed.items() if v and v.strip()}
    if not cleaned:
        raise UsageError("could not build brief from supplied fields")

    event = _event(author, doc, W.OP_UPDATE, work_id,
                   proposed_brief=proposed)
    try:
        _before, after, _ev = _native_append(team, author, doc, event)
    except HerdrTeamError as exc:
        return emit(args, {"team": team_name, "id": work_id, "op": "propose",
                           "code": exc.code, "message": exc.message},
                    "could not propose brief revision for {}: {}".format(work_id, exc.message))

    new_rev = int(after[work_id].rev)
    audit(layout, team_name, "work_brief_propose", author,
          {"id": work_id, "rev": new_rev, "fields": sorted(brief_fields)})
    text = ("brief revision {} proposed for {} by {}".format(new_rev, work_id, author.name)
            if not args.json else "")
    return emit(args, {"team": team_name, "id": work_id, "op": "propose", "rev": new_rev,
                       "proposed_brief": proposed, "fields": sorted(brief_fields)}, text)


def _brief_apply(args, layout, team_name, team, doc, author, item, work_id) -> int:
    proposed = getattr(item, "proposed_brief", None)
    if not proposed:
        return emit(args, {"team": team_name, "id": work_id, "op": "apply",
                           "code": "no_proposal", "message": "no proposed brief revision is pending"},
                    "no proposed brief revision is pending for {}; nothing to apply".format(work_id))

    proposed_by = item.revisions[-1].get("proposed_by") if item.revisions else None

    # Check for open challenges blocking the brief apply (W-55)
    open_chals = W.open_challenges(item)
    if open_chals and not getattr(args, "overrule", False):
        # Parse --answers if provided
        answers_text = getattr(args, "answers", None)
        if answers_text:
            answers_dict = {}
            for pair in answers_text.split(";"):
                if ":" in pair:
                    cid_str, answer = pair.split(":", 1)
                    try:
                        answers_dict[int(cid_str.strip())] = answer.strip()
                    except ValueError:
                        pass
            # W-55 D3 / design A1: an applied revision CLOSES what it answers,
            # in the same act. Posting these as `evidence` moves left the
            # challenge blocking (or, worse, let the challenged party clear its
            # own challenge unilaterally), so `--answers` could never satisfy
            # the gate it was meant to satisfy. Each answer is therefore
            # recorded as a disposition ACCEPTED by the person applying the
            # revision, which is the act the design names.
            for cid, answer in answers_dict.items():
                chal = next((c for c in open_chals if c["id"] == cid), None)
                if chal:
                    event = _event(author, doc, W.OP_DELIBERATE, work_id,
                                   move="disposition",
                                   text="Answer to challenge #{}: {}".format(cid, answer),
                                   in_response_to=cid, disposition="accepted")
                    _before, _after, _ev = _native_append(team, author, doc, event)
        
        # After answers, check if all challenges are resolved
        items_after = W.load(team)
        item_after = items_after.get(work_id)
        remaining_open = W.open_challenges(item_after) if item_after else open_chals
        if remaining_open:
            raise HerdrTeamError("work_challenges_open",
                "{} has {} open challenge(s) blocking brief apply. Use --overrule to override, or provide --answers to address them.".format(
                    work_id, len(remaining_open)), EXIT_REFUSED, {"id": work_id, "open_challenges": remaining_open})
    elif open_chals and getattr(args, "overrule", False):
        # Overrule: requires operator or lead authority (manager can be lead)
        if not (author.trusted_human or (getattr(author, "operator", False) and author.is_member and author.verified)):
            lead_holders = role_holders(doc, "lead")
            is_lead = any(str(h.get("name")) == author.name for h in lead_holders)
            if not is_lead:
                raise HerdrTeamError("author_mismatch", "--overrule requires operator or lead authority", EXIT_REFUSED, {"id": work_id, "author": author.name})
        # Overrule: record it
        overrule_note = "Overruled by {}: {}".format(author.name, getattr(args, "note", "no reason given") or "no reason given")
        audit(layout, team_name, "work_brief_apply_overrule", author,
              {"id": work_id, "overruled_by": author.name, "open_challenges": [c["id"] for c in open_chals]})

    # The current brief is replaced by the proposed one; manager accept does NOT
    # erase the member's own text -- the proposed brief itself is the member's
    # proposed text, and it becomes the live brief in full.
    new_brief = dict(proposed)

    event = _event(author, doc, W.OP_UPDATE, work_id,
                   brief=new_brief,
                   proposed_by=proposed_by,
                   accepted_by=author.name)
    # _event filters out None values, but we need proposed_brief=None in the
    # event so _apply() clears the staged proposal. Add it manually.
    event["proposed_brief"] = None
    try:
        _before, after, _ev = _native_append(team, author, doc, event)
    except HerdrTeamError as exc:
        return emit(args, {"team": team_name, "id": work_id, "op": "apply",
                           "code": exc.code, "message": exc.message},
                    "could not apply brief revision for {}: {}".format(work_id, exc.message))

    new_rev = int(after[work_id].rev)
    audit(layout, team_name, "work_brief_apply", author,
          {"id": work_id, "rev": new_rev,
           "proposed_by": proposed_by, "accepted_by": author.name,
           "overruled": getattr(args, "overrule", False)})
    return emit(args, {"team": team_name, "id": work_id, "op": "apply", "rev": new_rev,
                       "brief": new_brief,
            "proposed_by": proposed_by,
            "accepted_by": author.name,
            "overruled": getattr(args, "overrule", False)},
                "brief revision {} applied for {} (accepted by {}, proposed by {}{})".format(
                    new_rev, work_id, author.name, proposed_by, " [OVERULED]" if getattr(args, "overrule", False) else ""))

def _brief_show(args, team_name, item) -> int:
    lines = []
    lines.append("brief for {}: rev {}".format(item.id, int(getattr(item, "rev", 0) or 0)))
    b = item.brief or {}
    for field in ("target", "deliverable", "constraints", "ownership", "acceptance"):
        val = b.get(field)
        if val:
            lines.append("  {}: {}".format(field, val))
    if getattr(item, "proposed_brief", None):
        lines.append("  proposed_brief (pending manager accept): rev {}".format(
            int((item.revisions[-1] or {}).get("rev", 0) if item.revisions else 0)))
        for field in ("target", "deliverable", "constraints", "ownership", "acceptance"):
            val = item.proposed_brief.get(field)
            if val:
                lines.append("    proposed {}: {}".format(field, val))
    revs = getattr(item, "revisions", None) or []
    if revs:
        lines.append("  revision history:")
        for r in revs:
            lines.append("    rev {}: proposed_by={} accepted_by={} {}".format(
                r.get("rev"), r.get("proposed_by"), r.get("accepted_by"),
                r.get("timestamp", "")))
    return emit(args, {"team": team_name, "id": item.id, "rev": int(getattr(item, "rev", 0) or 0),
                       "brief": item.brief, "proposed_brief": item.proposed_brief,
                       "revisions": revs}, "\n".join(lines))


def _work_gate(args: argparse.Namespace) -> int:
    """Tier 4d — add, list, check and resolve async gates."""
    import herdr_team.tier4 as T4

    action = getattr(args, "action", None) or "list"
    if action not in ("add", "list", "check", "resolve"):
        if not getattr(args, "id", None):
            args.id = action
        action = "list"
    layout, _api, author, team_name, team, doc = _open_team(
        args, require_server=False, write=(action in ("add", "resolve")))

    if action == "check":
        result = T4.gate_check(team, getattr(args, "gate_type", None))
        return emit(args, {"team": team_name, **result},
                    result.get("raw_output") or "no gates to check")

    if action == "add":
        work_id = W.parse_id(args.id or "")
        result = T4.gate_add(
            team, work_id, getattr(args, "gate_type", None) or "approval",
            condition=getattr(args, "condition", None),
            reason=getattr(args, "reason", None),
            timeout=getattr(args, "timeout", None),
            await_id=getattr(args, "await_id", None),
        )
        text = ("Gate added to {}: type={}{}".format(
            work_id, result.get("native_type"), result.get("raw_output") or "")
            if result.get("success") else
            "Gate add failed for {}: {}".format(work_id, result.get("error")))
        return emit(args, {"team": team_name, **result}, text)

    if action == "resolve":
        result = T4.gate_resolve(team, str(args.id), getattr(args, "reason", None))
        text = ("Gate {} resolved".format(args.id) if result.get("success") else
                "Gate resolve failed: {}".format(result.get("error")))
        return emit(args, {"team": team_name, **result}, text)

    work_id = W.parse_id(args.id) if getattr(args, "id", None) else None
    result = T4.gate_list(team, work_id)
    gates = result.get("gates") or []
    if not gates:
        text = "no open gates{}".format(" for {}".format(work_id) if work_id else "")
    else:
        lines = []
        for gate in gates:
            if isinstance(gate, dict):
                lines.append("- {}: {} blocks {}{}".format(
                    str(gate.get("id") or "?"),
                    str(gate.get("await_type") or gate.get("issue_type") or gate.get("gate_type") or "gate"),
                    str(T4.gate_blocked_bead(gate) or "?"),
                    " ({})".format(gate.get("reason")) if gate.get("reason") else ""))
            else:
                lines.append("- {}".format(gate))
        text = "\n".join(lines)
    return emit(args, {"team": team_name, **result}, text)





def _join(args: argparse.Namespace) -> int:
    """W-56: join an item as a participant (self-join for own-team members)."""
    layout, _api, author, team_name, team, doc = _open_team(args, require_server=False, write=True)
    items, item = _load_item(team, args.id)
    target = _owner_name(doc, team_name, author, args.member) if getattr(args, "member", None) else author.name
    self_join = target == author.name
    role = getattr(args, "role", None) or "contributor"
    if role not in W.PARTICIPANT_ROLES:
        raise UsageError("--role is one of {}".format(", ".join(W.PARTICIPANT_ROLES)))
    # W-56 A3: join has its own predicate. It must NOT borrow
    # _require_verified_member (the claim gate) or _require_manage (the manage
    # gate): reusing either would silently widen that gate to cover joining.
    if self_join:
        _require_verified_member(author, "join")
        if not author.is_member:
            raise HerdrTeamError("not_a_member", "you are {}".format(author.name), EXIT_REFUSED, {"author": author.name})
    else:
        # Adding somebody else is an assignment of labour, not a self-join:
        # the same authority that may assign may add a participant.
        _require_manage(layout, team_name, author, item, doc, "join")
    settler = getattr(args, "settler", None)
    if settler:
        settler = _owner_name(doc, team_name, author, settler)
        if not self_join and not (author.name == item.requester or _can_manage(author, item, doc)):
            raise HerdrTeamError(
                "author_mismatch",
                "only the requester, the manager or the operator names the settler",
                EXIT_REFUSED, {"id": item.id, "author": author.name})
    fields: Dict[str, Any] = {"participant": target, "role": role,
                              "participant_team": team_name}
    if settler:
        fields["settler_name"] = settler
    _before, after, _ev = _native_append(team, author, doc, _event(author, doc, W.OP_JOIN, item.id, **fields), before=items)
    item = after[item.id]
    audit(layout, team_name, "work_join", author, {"id": item.id, "participant": target, "role": role, "settler": item.settler})
    seq = _post(layout, team, doc, author,
                [item.requester, item.owner, target] + _managers(doc), "note",
                "{}: {} joined as {}{}".format(item.id, target, role,
                                               "; settler is {}".format(item.settler) if item.settler else ""),
                {"id": item.id, "op": "join", "participant": target})
    return emit(args, {"team": team_name, "work": _row(item, after, doc), "participant": target,
                       "role": role, "settler": item.settler, "board_seq": seq},
                "{} joined {} as {}".format(target, item.id, role))


def _leave(args: argparse.Namespace) -> int:
    """W-56: release a participant. Self-leave, or the settler/manager releasing
    somebody else (that is what `work release --member X` is)."""
    layout, _api, author, team_name, team, doc = _open_team(args, require_server=False, write=True)
    items, item = _load_item(team, args.id)
    target = _owner_name(doc, team_name, author, args.member) if getattr(args, "member", None) else author.name
    if target != author.name:
        # Releasing another seat is a settler/manager act, never a peer's.
        authority = W.settlement_authority(item)
        if author.name != authority:
            _require_manage(layout, team_name, author, item, doc, "release")
    else:
        _require_verified_member(author, "leave")
    reason = getattr(args, "reason", None)
    _before, after, _ev = _native_append(team, author, doc,
                                          _event(author, doc, W.OP_LEAVE, item.id,
                                                 participant=target, reason=reason), before=items)
    item = after[item.id]
    audit(layout, team_name, "work_leave", author, {"id": item.id, "participant": target, "reason": reason})
    seq = _post(layout, team, doc, author,
                [item.requester, item.owner, target] + _managers(doc), "note",
                "{}: {} released{}".format(item.id, target, " ({})".format(reason) if reason else ""),
                {"id": item.id, "op": "leave", "participant": target})
    return emit(args, {"team": team_name, "work": _row(item, after, doc), "participant": target,
                       "board_seq": seq},
                "{} released from {}".format(target, item.id))


def _contribute(args: argparse.Namespace) -> int:
    """W-56: record a contribution for the current attempt. Never settles."""
    layout, _api, author, team_name, team, doc = _open_team(args, require_server=False, write=True)
    items, item = _load_item(team, args.id)
    summary = _clean(args.summary, W.MAX_SUMMARY_CHARS, "summary")
    if not summary:
        raise UsageError("--summary is required: what you did, what you found")
    deliverables = [_clean(d, 500, "deliverable") for d in W.clean_list(args.deliverable, "deliverables")]
    evidence = [_clean(e, 500, "evidence") for e in W.clean_list(args.evidence, "evidence entries")]
    paths = [_clean(p, 500, "path") for p in W.clean_list(args.path, "paths")]
    target = _owner_name(doc, team_name, author, args.member) if getattr(args, "member", None) else author.name
    if target != author.name and not _can_manage(author, item, doc):
        raise HerdrTeamError("author_mismatch",
                             "a contribution is recorded by its own participant",
                             EXIT_REFUSED, {"id": item.id, "author": author.name})
    _before, after, _ev = _native_append(team, author, doc,
                                          _event(author, doc, W.OP_CONTRIBUTE, item.id,
                                                 participant=target, summary=summary,
                                                 deliverables=deliverables, evidence=evidence,
                                                 paths=paths,
                                                 outcome=getattr(args, "outcome", None)),
                                          before=items)
    item = after[item.id]
    audit(layout, team_name, "work_contribute", author,
          {"id": item.id, "participant": target, "paths": paths})
    overlaps = W.contribution_path_overlaps(item)
    seq = _post(layout, team, doc, author,
                [item.requester, item.owner, W.settlement_authority(item)] + _managers(doc), "note",
                "{}: contribution from {}: {}".format(item.id, target, summary),
                {"id": item.id, "op": "contribute", "participant": target})
    payload: Dict[str, Any] = {"team": team_name, "work": _row(item, after, doc),
                               "participant": target, "board_seq": seq}
    if overlaps:
        payload["overlaps"] = overlaps
    text = "{} contributed to {}".format(target, item.id)
    if overlaps:
        text += "; WARNING overlapping paths: " + "; ".join(
            "{} and {} on {}".format(o["a"], o["b"], ", ".join(o["paths"])) for o in overlaps)
    return emit(args, payload, text)


def _hold(args: argparse.Namespace) -> int:
    """Named holds on an item (W-310): add, remove, list.

    A gated item is not ready and earns no claim nudge (``work.is_ready``). The
    owner, the manager or the operator holds or clears one; the record says who
    added it.
    """
    layout, _api, author, team_name, team, doc = _open_team(args, require_server=False, write=True)
    items, item = _load_item(team, args.id)
    action = getattr(args, "gate_action", "list") or "list"
    if action == "list":
        gates = item.gates if isinstance(item.gates, list) else []
        text = "\n".join("- {} (added by {}, {})".format(g.get("slug"), g.get("by") or "?", g.get("at") or "?")
                         for g in gates)
        return emit(args, {"team": team_name, "work": item.id, "gated": W.gates_held(item), "gates": item.gates},
                    text or "no gates")
    owner_ok = item.owner == author.name and author.is_member and author.verified
    if not owner_ok:
        # The owner, the manager or the operator - not any member (a peer's hold
        # is not a gate).
        _require_manage(layout, team_name, author, item, doc, "gate")
    slug = str(getattr(args, "slug", None) or "").strip()
    if not W.GATE_SLUG_RE.match(slug):
        raise UsageError("a gate slug is lower-case words (license, security-review), max 32")
    gates = [dict(g) for g in (item.gates if isinstance(item.gates, list) else [])]
    if action == "add":
        if any(g.get("slug") == slug for g in gates):
            raise HerdrTeamError("gate_exists", "{} already carries the {} gate".format(item.id, slug),
                                 EXIT_REFUSED, {"id": item.id, "gate": slug})
        gates.append({"slug": slug, "by": author.name, "at": store.now_iso()})
    elif action == "remove":
        if not any(g.get("slug") == slug for g in gates):
            raise HerdrTeamError("gate_absent", "{} carries no {} gate".format(item.id, slug),
                                 EXIT_REFUSED, {"id": item.id, "gate": slug})
        gates = [g for g in gates if g.get("slug") != slug]
    _before, after, _ev = _native_append(team, author, doc, _event(author, doc, W.OP_UPDATE, item.id, gates=gates), before=items)
    item = after[item.id]
    return emit(args, {"team": team_name, "work": item.id, "gates": item.gates, "gated": W.gates_held(item)},
                "{} {} gate {} ({} gate(s) hold it)".format(item.id, "added" if action == "add" else "removed", slug, len(item.gates)))


def _ref(args: argparse.Namespace) -> int:
    """Cross-team references on an item (W-144): add, remove or list.

    The reference stores (team, id, role) with provenance in THIS team's item
    only -- it never reads or writes the other team's store here; resolution is
    the waiting-on resolver's read-only job (W-147).
    """
    action = getattr(args, "ref_action", "list") or "list"
    layout, _api, author, team_name, team, doc = _open_team(
        args, require_server=False, write=action in ("add", "remove"))
    items, item = _load_item(team, args.id)
    if action == "list":
        text = "\n".join("{} -> {}/{} ({})".format(item.id, r.get("team"), r.get("id"), r.get("role"))
                         for r in item.refs) or "{} has no cross-team references".format(item.id)
        return emit(args, {"team": team_name, "work": item.id, "refs": item.refs}, text)
    owner_ok = bool(item.owner) and author.name == item.owner and author.is_member and author.verified
    if not owner_ok:
        # Rule 4 (W-144): the item's owner, its manager or the operator.
        _require_manage(layout, team_name, author, item, doc, "ref")
    from herdr_team.paths import validate_team_name

    team_part, _, ref_raw = str(args.target or "").partition("/")
    if not team_part or not ref_raw:
        raise UsageError("a reference target looks like TEAM/W-N")
    try:
        ref_team = validate_team_name(team_part)
    except HerdrTeamError:
        raise UsageError("the reference team name is not valid: {}".format(team_part))
    ref_id = W.parse_id(ref_raw)
    exists = any(r.get("team") == ref_team and r.get("id") == ref_id for r in item.refs)
    if action == "add" and exists:
        raise HerdrTeamError("ref_exists", "{} already references {}/{}".format(item.id, ref_team, ref_id),
                             EXIT_REFUSED, {"id": item.id, "ref": "{}/{}".format(ref_team, ref_id)})
    if action == "remove" and not exists:
        raise HerdrTeamError("ref_absent", "{} does not reference {}/{}".format(item.id, ref_team, ref_id),
                             EXIT_REFUSED, {"id": item.id, "ref": "{}/{}".format(ref_team, ref_id)})
    ref: Dict[str, Any] = {"team": ref_team, "id": ref_id}
    if action == "add":
        ref["role"] = args.role or "informs"
    _before, after, _ev = _native_append(
        team, author, doc, _event(author, doc, W.OP_REF, item.id, action=action, ref=ref), before=items)
    item = after[item.id]
    # T-17: a cross-team reference is a cross-team action; it leaves one row in
    # the ACTING team's audit, like a link post and a handoff already do.
    audit(layout, team_name, "work_ref", author,
          {"id": item.id, "action": action, "ref": "{}/{}".format(ref_team, ref_id), "role": ref.get("role")})
    return emit(args, {"team": team_name, "work": item.id, "action": action, "ref": ref, "refs": item.refs},
                "{} {} reference {}/{}".format(item.id, "added" if action == "add" else "removed", ref_team, ref_id))


def _revise(args: argparse.Namespace) -> int:
    """Reorder the team's work into one order of operations (W-133).

    propose writes a record and changes nothing; a second, party-distinct
    manager or lead approves that exact revision; apply writes the ranks once;
    undo restores them from the record alone. The revision file is the order of
    record: rank on the item is a convenience mirror (in beads-native mode it is
    not round-tripped through the bead).
    """
    from herdr_team import work_revise as R
    from herdr_team.cmd_roster import _team_ops

    action = getattr(args, "rev_action", "list") or "list"
    layout, _api, author, team_name, team, doc = _open_team(
        args, require_server=False, write=action in ("propose", "approve", "apply", "undo"))
    revisions = R.RevisionStore(team)
    if action == "list":
        rows = sorted(revisions.all().values(), key=lambda r: r.at, reverse=True)
        payload = {"team": team_name, "revisions": [r.to_json() for r in rows]}

        def listing() -> str:
            if not rows:
                return "no revisions in {}".format(team_name)
            return "\n".join("{} {} by {} ({} items, {} band(s))".format(
                r.id, r.status, r.by, len(r.after), len(r.bands)) for r in rows)
        return emit(args, payload, listing())
    if action == "show":
        revision = revisions.get(str(args.revision or ""))
        if revision is None:
            raise HerdrTeamError("revision_unknown", "no revision {}".format(args.revision), EXIT_REFUSED)
        text = "{} {} by {}\norder: {}\nbands: {}".format(
            revision.id, revision.status, revision.by, " -> ".join(revision.order()),
            " | ".join(", ".join(band) for band in revision.bands))
        return emit(args, {"team": team_name, "revision": revision.to_json()}, text)

    _team_ops(layout, team_name, author, "work revise " + action)

    def record(action_name: str, revision: Any) -> None:
        audit(layout, team_name, "work_revise_" + action_name, author,
              {"revision": revision.id, "status": revision.status, "items": len(revision.after)})

    if action == "propose":
        items = W.load(team)
        order: List[str] = []
        for raw in args.order or []:
            order.extend(part.strip() for part in raw.split(",") if part.strip())
        revision = R.propose(team, items, by=author.name, order=order or None,
                             rationale=str(args.rationale or ""))
        record("propose", revision)
        return emit(args, {"team": team_name, "revision": revision.to_json()},
                    "{} proposed: {} item(s), {} band(s); nothing changed. Approve: {} work revise approve {}".format(
                        revision.id, len(revision.after), len(revision.bands), CLI, revision.id))

    def write_rank(item_id: str, rank: Any) -> None:
        _native_append(team, author, doc, _event(author, doc, W.OP_UPDATE, item_id, rank=rank))

    if action == "approve":
        revision = R.approve(revisions, str(args.revision or ""), by=author.name)
        record("approve", revision)
        return emit(args, {"team": team_name, "revision": revision.to_json()},
                    "{} approved by {}; apply with: {} work revise apply {}".format(revision.id, author.name, CLI, revision.id))
    if action == "apply":
        revision = R.apply(revisions, str(args.revision or ""), by=author.name, write_rank=write_rank)
        record("apply", revision)
        return emit(args, {"team": team_name, "revision": revision.to_json()},
                    "{} is {} ({} item(s) ranked)".format(revision.id, revision.status, len(revision.after)))
    if action == "undo":
        revision = R.undo(revisions, str(args.revision or ""), by=author.name, write_rank=write_rank)
        record("undo", revision)
        return emit(args, {"team": team_name, "revision": revision.to_json()},
                    "{} undone; the prior order is restored from the record".format(revision.id))
    raise UsageError("unknown revise action {}".format(action))


_ACTIONS = {
    "add": _add, "list": _list, "ready": _list, "show": _show, "claim": _claim, "assign": _assign,
    "block": _block, "unblock": _unblock, "done": _done, "review": _review, "rule": _rule,
    "reopen": lambda a: _decide(a, W.OP_REOPEN), "close": lambda a: _decide(a, W.OP_CLOSE), "cancel": lambda a: _decide(a, W.OP_CANCEL),
    "update": _update, "brief": _brief, "deliberate": _deliberate, "brief-panel-disposition": _brief_panel_disposition, "next": _next, "wake": _wake, "backend": _backend, "verify": _verify, "merge-slot": _merge_slot, "sync": _sync,
    "note": _note,
    "ref": _ref,
    "hold": _hold,
    "handoff": _handoff,
    "revise": _revise,
    "epic": _epic, "swarm": _swarm, "gate": _work_gate, "adopt-bead": _adopt_bead,
    "join": _join, "leave": _leave, "contribute": _contribute,
}


def _run_work(args: argparse.Namespace) -> int:
    action = getattr(args, "work_action", None) or "list"
    if action == "list" and not hasattr(args, "status"):
        args.status, args.owner, args.all, args.ready = None, None, False, False
    return _ACTIONS[action](args)


# --------------------------------------------------------------------------
# Tier 4 top-level commands: formula (4c), federation (4e), tracker (4f)


def _add_formula_arguments(parser: argparse.ArgumentParser) -> None:
    sub = parser.add_subparsers(dest="formula_action", metavar="<action>")
    for name, help_text in (
        ("list", "list formulas visible to this team"),
        ("show", "show a formula definition"),
        ("compile", "resolve a formula's variables without creating work"),
    ):
        p = sub.add_parser(name, help=help_text, description=help_text, allow_abbrev=False)
        add_global_arguments(p, nested=True)
        if name in ("show", "compile"):
            p.add_argument("name")
        if name == "compile":
            p.add_argument("--var", action="append", dest="template_vars", metavar="KEY=VALUE",
                           help="variable value (repeatable)")


def _run_formula(args: argparse.Namespace) -> int:
    import herdr_team.tier4 as T4

    _layout, _api, _author, team_name, team, _doc = _open_team(args, require_server=False)
    action = getattr(args, "formula_action", None) or "list"
    if action == "show":
        found = T4.show_formula(team, args.name)
        if not found:
            return emit(args, {"team": team_name, "name": args.name},
                        "no formula named {}".format(args.name))
        return emit(args, {"team": team_name, **found},
                    "{}: {}\n  {}".format(found["name"], found["formula"].get("description", ""),
                                         found["path"]))
    if action == "compile":
        variables = {}
        for raw in (getattr(args, "template_vars", None) or []):
            key, sep, value = str(raw).partition("=")
            if sep:
                variables[key.strip()] = value.strip()
        compiled = T4.compile_formula(team, args.name, variables)
        if not compiled:
            return emit(args, {"team": team_name, "name": args.name},
                        "no formula named {}".format(args.name))
        return emit(args, {"team": team_name, **compiled},
                    "{}: {} step(s): {}".format(compiled["name"], len(compiled["steps"]),
                                                ", ".join(s["name"] for s in compiled["steps"])))
    formulas = T4.list_formulas(team)
    text = ("\n".join("{:<24} {:<3} step(s)  {}".format(f["name"], f["steps"], f["path"])
                      for f in formulas) if formulas else "no formulas found")
    return emit(args, {"team": team_name, "formulas": formulas}, text)


def _add_federation_arguments(parser: argparse.ArgumentParser) -> None:
    sub = parser.add_subparsers(dest="federation_action", metavar="<action>")
    specs = (
        ("status", "show federation sync status"),
        ("peers", "list configured federation peers"),
        ("add", "add a repo or Dolt peer"),
        ("remove", "remove a peer"),
        ("sync", "sync with a peer (or all peers)"),
    )
    for name, help_text in specs:
        p = sub.add_parser(name, help=help_text, description=help_text, allow_abbrev=False)
        add_global_arguments(p, nested=True)
        if name in ("add", "remove", "sync"):
            p.add_argument("target", help="repo URL (add) or peer name (remove/sync)")
        if name == "add":
            p.add_argument("--user", help="SQL user for the peer")
            p.add_argument("--password", help="SQL password for the peer")


def _run_federation(args: argparse.Namespace) -> int:
    import herdr_team.tier4 as T4

    _layout, _api, _author, team_name, team, _doc = _open_team(
        args, require_server=False, write=getattr(args, "federation_action", None) in ("add", "remove", "sync"))
    action = getattr(args, "federation_action", None) or "status"
    if action == "add":
        result = T4.repo_add(team, args.target) if "://" in args.target or "/" in args.target \
            else T4.federation_add(team, args.target, args.target)
        return emit(args, {"team": team_name, **result},
                    ("Peer added: {}".format(result.get("name")) if result.get("success")
                     else "Peer add failed: {}".format(result.get("error"))))
    if action == "remove":
        result = T4.federation_remove(team, args.target)
        return emit(args, {"team": team_name, **result},
                    ("Peer removed: {}".format(args.target) if result.get("success")
                     else "Peer remove failed: {}".format(result.get("error"))))
    if action == "sync":
        result = T4.federation_sync(team, args.target)
        return emit(args, {"team": team_name, **result},
                    result.get("raw_output") or ("Federation synced" if result.get("success")
                                                 else "Federation sync failed: {}".format(result.get("error"))))
    if action == "peers":
        peers = T4.federation_peers(team)
        text = ("\n".join(str(p.get("name") or p.get("raw") or p) for p in peers)
                if peers else "no federation peers configured")
        return emit(args, {"team": team_name, "peers": peers}, text)
    result = T4.federation_status(team)
    text = result.get("raw_output") or ("federation status unavailable: {}".format(result.get("error"))
                                        if result.get("error") else "federation status: ok")
    return emit(args, {"team": team_name, **result}, text)


def _add_tracker_arguments(parser: argparse.ArgumentParser) -> None:
    sub = parser.add_subparsers(dest="tracker_action", metavar="<action>")
    for name, help_text in (
        ("status", "show tracker sync state"),
        ("sync", "sync a provider: github, jira or linear"),
        ("map", "map a work item to an external issue URL"),
    ):
        p = sub.add_parser(name, help=help_text, description=help_text, allow_abbrev=False)
        add_global_arguments(p, nested=True)
        if name == "sync":
            p.add_argument("provider")
            p.add_argument("--dry-run", action="store_true")
            p.add_argument("--pull-only", action="store_true")
            p.add_argument("--push-only", action="store_true")
        if name == "map":
            p.add_argument("work_id", metavar="W-N")
            p.add_argument("issue_url")
            p.add_argument("--provider", help="github, jira, linear or custom")


def _run_tracker(args: argparse.Namespace) -> int:
    import herdr_team.tier4 as T4

    _layout, _api, _author, team_name, team, _doc = _open_team(
        args, require_server=False,
        write=getattr(args, "tracker_action", None) in ("sync", "map"))
    action = getattr(args, "tracker_action", None) or "status"
    if action == "map":
        result = T4.tracker_map(team, W.parse_id(args.work_id), args.issue_url,
                                getattr(args, "provider", None))
        return emit(args, {"team": team_name, **result},
                    ("Mapped {} to {}".format(result.get("work_id"), result.get("url"))
                     if result.get("success") else "Mapping failed"))
    if action == "sync":
        result = T4.tracker_sync(
            team, args.provider, dry_run=bool(getattr(args, "dry_run", False)),
            push=not getattr(args, "pull_only", False),
            pull=not getattr(args, "push_only", False))
        text = ("{} sync: {} bead(s) created, {} issue(s) created, {} error(s)".format(
            args.provider, len(result.get("created_beads") or []),
            len(result.get("created_issues") or []), len(result.get("errors") or []))
            if result.get("success") else "{} sync failed: {}".format(args.provider, result.get("error")))
        return emit(args, {"team": team_name, **result}, text)
    result = T4.tracker_status(team)
    configured = [k for k, v in (result.get("config") or {}).items() if v]
    return emit(args, {"team": team_name, **result},
                "tracker: {} configured provider(s) ({}), {} mapped item(s), {} stale".format(
                    len(configured), ", ".join(configured) or "none",
                    result.get("mapped") or 0, result.get("stale_count") or 0))


COMMANDS: List[Command] = [
    Command("work", "tracked work items: briefs, owners, dependencies, attempts, reviews", _add_work_arguments, _run_work),
    Command("formula", "reusable work formulas (Tier 4c)", _add_formula_arguments, _run_formula),
    Command("federation", "cross-repo federation (Tier 4e)", _add_federation_arguments, _run_federation),
    Command("tracker", "external tracker sync (Tier 4f)", _add_tracker_arguments, _run_tracker),
]
