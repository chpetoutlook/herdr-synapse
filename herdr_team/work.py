"""Work items: what a team tracks, next to the board it talks on (0.19).

A board post says something; a work item is something that has to end. It has
a title, a brief that says what "done" looks like, an owner, dependencies on
other items, optional reviewers, and attempts. The board stays the only place
agents talk: every change to an item is also an ordinary authored post (a
``request`` to the owner, a ``done`` to the requester, ...) carrying a ``work``
field, so delivery, the idle gates, the Stop hook and the ask popup treat work
exactly like the posts they already know.

Storage is ``<team>/work.jsonl``: an append-only event log written under
``team.lock``, one JSON object per line. The current state is derived by
replaying it, the way cursors are derived from the board. Nothing is ever
rewritten, so the history of an item (who claimed it, what each attempt
settled with, what the reviewer said) is the file itself.

Three rules carry the design:

* **The brief contract.** An item says Target, Deliverable, Constraints,
  Ownership and Acceptance: what counts as done is written before anyone
  starts. Acceptance is domain-neutral evidence ("two dated sources per
  claim", "legal approved", "tests pass").
* **The settlement contract.** An attempt ends once, with an explicit outcome
  (``succeeded``, ``failed`` or ``partial``) and a short summary. Failure is
  never left in prose.
* **Generation fencing.** An attempt records the owner's generation when it
  was claimed. A cleared, restarted or swapped member is a new generation with
  no memory of the claim, so it cannot settle the old attempt: it claims again
  and starts a new one, and the log says so.
"""

from __future__ import annotations

import json
import re
import time
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, Iterable, List, Optional, Sequence, Tuple

from herdr_team import store
from herdr_team.errors import EXIT_REFUSED, HerdrTeamError, UsageError
from herdr_team.paths import TeamPaths

WORK_VERSION = 1
WORK_ID_RE = re.compile(r"^W-([1-9][0-9]{0,6})\Z")

STATUS_OPEN = "open"
STATUS_ASSIGNED = "assigned"
STATUS_IN_PROGRESS = "in_progress"
STATUS_BLOCKED = "blocked"
STATUS_IN_REVIEW = "in_review"
STATUS_CHANGES = "changes_requested"
STATUS_DONE = "done"
STATUS_FAILED = "failed"
STATUS_PARTIAL = "partial"
STATUS_CANCELLED = "cancelled"
STATUSES = (
    STATUS_OPEN, STATUS_ASSIGNED, STATUS_IN_PROGRESS, STATUS_BLOCKED, STATUS_IN_REVIEW,
    STATUS_CHANGES, STATUS_DONE, STATUS_FAILED, STATUS_PARTIAL, STATUS_CANCELLED,
)
#: Nothing more happens to these unless somebody reopens them.
FINAL = (STATUS_DONE, STATUS_CANCELLED)
#: An attempt ended here and a person (requester, manager, operator) decides what next.
SETTLED_NEEDS_DECISION = (STATUS_FAILED, STATUS_PARTIAL)
#: Where an owner is working on it.
ACTIVE = (STATUS_IN_PROGRESS, STATUS_BLOCKED, STATUS_CHANGES)

OUTCOMES = ("succeeded", "failed", "partial")
#: A ruling is not an attempt outcome: it is the operator's decision about a
#: work item that has no attempt to settle. Its vocabulary is the operator's
#: own (``ruled_recover_on_origin_main``, ``blocked_tree_collapse``,
#: ``accepted``), so it is open - but every slug is checked for shape, because
#: it lands in a status.
RULING_OUTCOME_RE = re.compile(r"\A[a-z][a-z0-9_]{0,63}\Z")
#: Where a ruling may leave an item. A ruling decides; it never leaves work
#: half-done in a way the owner has to finish.
RULING_STATUSES = (STATUS_DONE, STATUS_BLOCKED, STATUS_FAILED, STATUS_PARTIAL, STATUS_CANCELLED)
VERDICTS = ("approved", "changes")
BRIEF_FIELDS = ("target", "deliverable", "constraints", "ownership", "acceptance")
ACCEPTANCE_POLICIES = ("off", "warn", "require")
DEFAULT_ACCEPTANCE_POLICY = "warn"

# Deliberation move types for adversarial review (W-55)
DELIBERATION_MOVES = ("challenge", "evidence", "counter", "concede", "disposition")
# A challenge is "blocking" while its status is in BLOCKING_CHALLENGE_STATUSES
# (below): "open", "sustained", or "answered".
# A disposition resolves a challenge: "sustained" (challenge stands -- still
# blocking), "overruled" (challenge rejected -- cleared), "withdrawn"
# (challenger concedes -- cleared), "accepted" (an applied brief revision
# accepted what it answers -- cleared).
# An evidence move in response to a challenge ANSWERS it: the challenge becomes
# "answered", which is a PENDING-ACCEPTANCE state and still blocks. Evidence is
# a reply, not an acceptance; only a disposition by the chair or the challenger
# clears it (design A1).
DISPOSITION_OUTCOMES = ("sustained", "overruled", "withdrawn", "accepted")

#: W-56 participant roles. A contributor does work on the item; an adviser may
#: join the dialogue but is never expected to contribute before a settle.
PARTICIPANT_ROLES = ("contributor", "adviser")

#: W-55 D1. Challenge statuses that still block approval. ``sustained`` is here
#: because a sustained challenge was UPHELD by the chair and therefore stands;
#: treating it as cleared inverted the review gate.
#:
#: W-55 D3: ``answered`` is here too. An evidence move answers a challenge; it
#: does not accept it. If ``answered`` did not block, the party a challenge was
#: raised against could clear its own challenge by asserting evidence, with no
#: chair or challenger anywhere in the decision. Design A1 closes a challenge
#: only when an applied revision disposes of it in the same act -- so
#: ``answered`` is a pending-acceptance state that still blocks, and only
#: ``disposed`` (overruled/withdrawn/accepted) or ``conceded`` clears it.
BLOCKING_CHALLENGE_STATUSES = ("open", "sustained", "answered")

MAX_TITLE_CHARS = 200
MAX_FIELD_CHARS = 1000
MAX_SUMMARY_CHARS = 800
MAX_LIST_ITEMS = 20

#: W-90: what a settle's ``--deliverable`` turned out to be. A deliverable list
#: is posted as filesystem refs, so a reviewer has to be able to tell a file
#: that ships from a path that never existed and from an evidence note.
#:
#: The kinds are a DATA CONTRACT only -- ``work`` stays free of IO. The probe
#: that decides them runs in ``cmd_work._done``, on the host that is settling,
#: because existence and git-tracking are only meaningful relative to a cwd and
#: a repository. A central store cannot re-derive them afterwards, so they are
#: recorded at settle time instead of guessed at read time.
#:
#: ``url``              an http(s) reference; landable by definition, not a file
#: ``prose``            free text, not path-shaped ("two dated sources")
#: ``bare``            a single token with no separator that was not found here
#: ``path_ok``          exists and would be carried by a commit
#: ``path_untracked``   exists but git does not track it, so a commit misses it
#: ``path_ignored``     exists but is deliberately excluded from version control
#: ``path_missing``     path-shaped, and nothing is at that location
DELIVERABLE_KINDS = (
    "url", "prose", "bare", "path_ok", "path_untracked", "path_ignored", "path_missing",
)

#: Kinds that mean "this will not appear in a commit". They do not refuse on
#: their own -- 39% of the deliverables already recorded are bare names, and a
#: rule that rejected them would reject the team's actual work -- but they are
#: labelled wherever a reviewer reads the row.
DELIVERABLE_UNLANDABLE_KINDS = ("path_untracked", "path_ignored", "path_missing")

#: How the human ``work show`` view annotates a deliverable. Only the kinds that
#: need a word get one, so an ordinary clean path renders exactly as before.
DELIVERABLE_KIND_LABELS = {
    "bare": "a name, not a verified path",
    "path_untracked": "exists, not tracked by git - will not land",
    "path_ignored": "exists, gitignored - will not land",
    "path_missing": "no such file on the reporting host",
}

#: off: say nothing. record (default): note it on the attempt and warn.
#: require: refuse a settle that names a path which is not there.
DELIVERABLE_POLICIES = ("off", "record", "require")
DEFAULT_DELIVERABLE_POLICY = "record"

#: An attempt this long without a word from its owner is worth a look.
QUIET_AFTER_S = 5 * 60
#: The rank scale, matching Beads: 0 is the most urgent, 4 the least.
PRIORITIES = (0, 1, 2, 3, 4)
DEFAULT_PRIORITY = 2
#: Aging: one rank of promotion per AGING_AFTER_DAYS waited, capped at
#: AGING_MAX_STEPS, so a low-ranked item cannot starve under fresh urgent work.
#: Ordering only -- it never touches delivery, review or blocking.
AGING_AFTER_DAYS = 7
AGING_MAX_STEPS = 2
#: A note is a sentence or a paragraph, never a document.
MAX_NOTE_CHARS = 4000
#: Notes are append-only history, but a runaway loop must not grow an item
#: without bound: at the cap a new note is refused and the old ones stay.
MAX_NOTES = 500
#: How many items one seat may hold in progress at once (item_type, PRF Q3):
#: a hoarder starves the team. A manager may raise it per event (wip_limit).
WIP_LIMIT = 3

OP_CREATE = "create"
OP_ASSIGN = "assign"
OP_CLAIM = "claim"
OP_BLOCK = "block"
OP_UNBLOCK = "unblock"
OP_SETTLE = "settle"
OP_REVIEW = "review"
OP_REOPEN = "reopen"
OP_CLOSE = "close"
OP_CANCEL = "cancel"
OP_UPDATE = "update"
#: The operator's ruling on an item that has no attempt (W-50, W-60, W-61).
#: It is a decision, not a settlement: the operator may rule on work nobody
#: has started, and the ruling is the outcome.
OP_RULE = "rule"
#: A deliberation move during adversarial review: challenge, evidence, counter, concede, disposition
OP_DELIBERATE = "deliberate"
#: A disposition on a brief panel (adversarial:brief-panel). Panel members submit
#: their disposition on the brief at creation time. Dispositions required before claimable.
OP_BRIEF_PANEL = "brief_panel"
#: W-56: several agents on one item. ``join``/``leave`` move one participant in
#: and out; ``contribute`` records one participant's work on the current
#: attempt. None of the three settles: only OP_SETTLE does, and only for the
#: settled attempt's settler. ``release`` is a join/leave variant with an
#: explicit member (the settler removes an unresponsive participant).
OP_JOIN = "join"
OP_LEAVE = "leave"
OP_CONTRIBUTE = "contribute"
OP_REF = "ref"
#: An annotation on the item that changes nothing: no owner, no attempt, no
#: verdict. Any seat with ``work add`` authority may write one, and it is
#: mirrored as a bead comment so it survives a rebuild.
OP_NOTE = "note"
OPS = (OP_CREATE, OP_ASSIGN, OP_CLAIM, OP_BLOCK, OP_UNBLOCK, OP_SETTLE, OP_REVIEW, OP_REOPEN, OP_CLOSE, OP_CANCEL, OP_UPDATE, OP_RULE, OP_DELIBERATE, OP_BRIEF_PANEL, OP_JOIN, OP_LEAVE, OP_CONTRIBUTE, OP_NOTE, OP_REF)

#: What a cross-team reference can mean (W-144): a hard dependency, context,
#: a review gate, or an ownership handoff.
REF_ROLES = ("blocks", "informs", "review", "handoff")


def work_jsonl(team: TeamPaths) -> Any:
    return team.root / "work.jsonl"


def parse_id(value: Any) -> str:
    """``W-4``, ``w-4`` or ``4`` -> ``W-4``; anything else is a usage error."""
    text = str(value or "").strip()
    if text.isdigit():
        text = "W-" + text
    text = text[:1].upper() + text[1:]
    if not WORK_ID_RE.match(text):
        raise UsageError("a work id looks like W-4")
    return text


def id_number(work_id: str) -> int:
    match = WORK_ID_RE.match(work_id)
    return int(match.group(1)) if match else 0


# --------------------------------------------------------------------------
# the derived state


@dataclass
class Attempt:
    n: int
    owner: str
    gen: int
    claimed_at: str
    settled_at: Optional[str] = None
    outcome: Optional[str] = None
    summary: Optional[str] = None
    deliverables: List[str] = field(default_factory=list)
    evidence: List[str] = field(default_factory=list)
    #: W-90: parallel to ``deliverables`` -- one DELIVERABLE_KINDS value per
    #: entry, measured on the settling host. Empty on attempts settled before
    #: this existed, which is why readers must not assume it is populated.
    deliverable_kinds: List[str] = field(default_factory=list)
    submissions: int = 0
    closed: bool = False  # reopened, reassigned or cancelled: nothing more settles here
    #: W-56: participants whose contribution this settlement went without
    #: (a forced settle). Empty means nothing was overridden.
    overridden: List[str] = field(default_factory=list)

    def to_json(self) -> Dict[str, Any]:
        return {
            "n": self.n, "owner": self.owner, "gen": self.gen, "claimed_at": self.claimed_at,
            "settled_at": self.settled_at, "outcome": self.outcome, "summary": self.summary,
            "deliverables": list(self.deliverables), "evidence": list(self.evidence),
            "deliverable_kinds": list(self.deliverable_kinds),
            "submissions": self.submissions, "closed": self.closed,
            "overridden": list(self.overridden),
        }


@dataclass
class Item:
    id: str
    title: str
    requester: str
    created_at: str
    brief: Dict[str, str] = field(default_factory=dict)
    #: Brief revision number. Starts at 0 (initial create). Incremented on each
    #: brief change via OP_UPDATE. The revisions[] array carries the history.
    rev: int = 0
    #: Brief revision history. Each entry: {"rev": int, "at": iso_ts, "by": author, "brief": {...}, "proposed_by": Optional[str], "accepted_by": Optional[str]}.
    #: The current brief is always at item.brief; this array is the audit trail.
    revisions: List[Dict[str, Any]] = field(default_factory=list)
    #: A proposed brief revision staged by --propose, awaiting manager --apply.
    #: When set, the manager may accept it into item.brief via `work brief --apply`.
    proposed_brief: Optional[Dict[str, str]] = None
    owner: Optional[str] = None
    #: Rank on the Beads 0-4 scale (0 is the most urgent); 2 when unset. It
    #: orders every actionable list and never gates delivery or review.
    priority: int = DEFAULT_PRIORITY
    #: Fine-grained order of operations (W-133): an integer with gaps of
    #: ``work_revise.RANK_STEP`` written only by an approved revision. None
    #: means unranked. It changes no status, owner or attempt.
    rank: Optional[int] = None
    #: An ANCHOR is ownerless BY DESIGN (an epic anchor): the daemon never
    #: nudges an assignment for it. Set with `work add --anchor`.
    anchor: bool = False
    deps: List[str] = field(default_factory=list)
    review_by: List[str] = field(default_factory=list)
    #: Brief panel members for adversarial:brief-panel review spec.
    #: List of agent names seated on the brief panel at creation.
    brief_panel_members: List[str] = field(default_factory=list)
    #: Brief panel dispositions for adversarial:brief-panel review spec.
    #: Maps panel member name -> disposition ("approved" | "changes" | "concern").
    #: Used to enforce "dispositions required before claimable" for brief panels.
    brief_panel_dispositions: Dict[str, str] = field(default_factory=dict)
    status: str = STATUS_OPEN
    updated_at: Optional[str] = None
    updated_by: Optional[str] = None
    block_reason: Optional[str] = None
    blocked_from: Optional[str] = None  # the status a block interrupted; unblock returns to it
    attempts: List[Attempt] = field(default_factory=list)
    reviews: List[Dict[str, Any]] = field(default_factory=list)
    #: Deliberation moves during adversarial review: challenge, evidence, counter, concede, disposition
    #: Each entry: {"at": iso_ts, "by": author, "move": str, "text": str, "in_response_to": Optional[int], "disposition": Optional[str]}
    deliberations: List[Dict[str, Any]] = field(default_factory=list)
    #: W-56 participants. One settlement authority, many participants. Each
    #: entry: {"principal": name, "name": name, "team": team, "joined_at": iso,
    #: "joined_by": name, "role": "contributor"|"adviser", "released_at": iso|None,
    #: "released_by": name|None}. An empty list is the single-participant case
    #: and keeps every pre-W-56 behaviour exactly (the compatibility rule).
    participants: List[Dict[str, Any]] = field(default_factory=list)
    #: W-56 contributions. Immutable once recorded: a corrected contribution is
    #: a new contribution, never an edit. Each entry: {"participant": name,
    #: "attempt": int|None, "at": iso, "outcome": str, "summary": str,
    #: "deliverables": [str], "evidence": [str], "paths": [str],
    #: "source_moves": [str], "overridden": bool, "overlap_ok": bool,
    #: "overlap_ack_by": name|None}.
    contributions: List[Dict[str, Any]] = field(default_factory=list)
    #: W-56 the single principal who may settle the current attempt. None means
    #: the owner settles (the pre-W-56 behaviour). Named at join --settler.
    settler: Optional[str] = None
    #: Annotations attached without changing state. Each entry:
    #: {"n": int, "at": iso, "by": author, "text": str, "refs": [str]}. ``n`` is
    #: positional (derived at apply), so replay and rebuild agree by construction.
    notes: List[Dict[str, Any]] = field(default_factory=list)
    #: Open challenges that block approval. Each entry: {"id": int, "at": iso_ts, "by": author, "text": str, "status": "open|conceded|disposed", "disposition": Optional[str]}
    challenges: List[Dict[str, Any]] = field(default_factory=list)
    history: List[Dict[str, Any]] = field(default_factory=list)
    #: The operator's rulings on this item, newest last. A ruling is not an
    #: attempt: it decides an item that has none.
    rulings: List[Dict[str, Any]] = field(default_factory=list)
    #: Cross-team references (W-144): each {"team", "id", "role", "added_by",
    #: "added_at"}. A reference stores WHERE the other item lives and what the
    #: relationship is -- never a copy of its status (ADR-X-03); resolution is
    #: live and read-only (the waiting-on resolver, W-147).
    refs: List[Dict[str, Any]] = field(default_factory=list)
    #: Task type from the team registry (item_type): a routing key, not an owner.
    task_type: Optional[str] = None
    #: Who may claim it: {"by": "open"|"role", "roles": [str], "team": str|None}.
    #: An empty dict is "open" (the pre-item_type behaviour).
    fill: Dict[str, Any] = field(default_factory=dict)
    #: Named holds (a license, a security review): each {"slug", "by", "at"}.
    #: A gated item is not ready and earns no claim nudge until they are cleared.
    gates: List[Dict[str, Any]] = field(default_factory=list)
    #: Beads ID for Tier 1+ mirror. Optional, missing = not synced.
    bead_id: Optional[str] = None
    epic: Optional[str] = None  # Tier 4b: the parent work item this one belongs to
    run: Optional[str] = None   # run label slug, mirrored to beads as run:<slug>

    @property
    def attempt(self) -> Optional[Attempt]:
        """The live attempt: the open one with the highest number.

        Not simply the last in the list: a claim event can replay after a newer
        one (the native reconcile appends out of order), and the list order is
        not the attempt order -- n is.
        """
        open_attempts = [a for a in self.attempts if not a.closed]
        return max(open_attempts, key=lambda a: a.n) if open_attempts else None

    @property
    def summary(self) -> Optional[str]:
        """The thread brief: the newest settlement summary, or the newest ruling."""
        for attempt in reversed(self.attempts):
            if attempt.summary:
                return attempt.summary
        for ruling in reversed(self.rulings):
            if ruling.get("summary"):
                return str(ruling["summary"])
        return None

    def to_json(self) -> Dict[str, Any]:
        current = self.attempt
        return {
            "id": self.id, "title": self.title, "status": self.status, "owner": self.owner,
            "priority": self.priority, "rank": self.rank, "anchor": bool(self.anchor),
            "requester": self.requester, "deps": list(self.deps), "review_by": list(self.review_by),
            "brief": dict(self.brief), "rev": self.rev, "revisions": [dict(r) for r in self.revisions],
            "proposed_brief": dict(self.proposed_brief) if self.proposed_brief else None,
            "created_at": self.created_at, "updated_at": self.updated_at,
            "updated_by": self.updated_by, "block_reason": self.block_reason,
            "epic": self.epic, "run": self.run,
            "refs": [dict(r) for r in self.refs],
            "attempt": current.to_json() if current is not None else None,
            "attempts": [a.to_json() for a in self.attempts], "reviews": list(self.reviews),
            "deliberations": [dict(d) for d in self.deliberations],

            "participants": [dict(p) for p in self.participants],

            "contributions": [dict(c) for c in self.contributions],

            "settler": self.settler,
            "challenges": [dict(c) for c in self.challenges],
            "rulings": [dict(r) for r in self.rulings],
            "summary": self.summary,
            "brief_panel_members": list(self.brief_panel_members),
            "brief_panel_dispositions": dict(self.brief_panel_dispositions),
            "task_type": self.task_type,
            "fill": dict(self.fill),
            "gates": [dict(g) for g in self.gates] if isinstance(self.gates, list) else self.gates,
        }


def _int(value: Any, default: int) -> int:
    try:
        return int(value) if value is not None and not isinstance(value, bool) else default
    except (TypeError, ValueError):
        return default


# --------------------------------------------------------------------------
# the re-affirmation ceiling (operator-unblock)

#: Refusal code when a block ruling adds nothing to a packet's thread.
CEILING_REASON = "operator_unblock_ceiling"


def packet_at(item: "Item") -> Optional[str]:
    """The timestamp of the item's newest Unblock Packet note, or None.

    A packet note is any note whose text parses as a v2 packet; the validator
    is the write boundary, this is only the ceiling's reading.
    """
    from herdr_team import operator_unblock as OU

    newest: Optional[str] = None
    for note in item.notes or []:
        if OU.parse_packet(note.get("text") or "") is None:
            continue
        at = str(note.get("at") or "")
        if newest is None or at > newest:
            newest = at
    return newest


def block_rulings_since_packet(item: "Item") -> List[Dict[str, Any]]:
    """The block rulings recorded after the item's newest packet.

    These are the re-affirmations: each says the same thing the packet already
    says, without moving the item.
    """
    anchor = packet_at(item)
    if anchor is None:
        return []
    return [r for r in item.rulings or []
            if str(r.get("status")) == STATUS_BLOCKED and str(r.get("at") or "") > anchor]


def ceiling_verdict(item: "Item", evidence: Optional[Iterable[Any]] = None) -> Optional[str]:
    """``None`` to pass, ``"warn"`` on the first re-affirmation, ``"refuse"`` after.

    A ruling that brings evidence nobody has brought before is new information,
    not a re-affirmation, so it passes whatever the count.
    """
    prior = block_rulings_since_packet(item)
    if not prior:
        return None
    known = {str(e) for r in prior for e in (r.get("evidence") or [])}
    if {str(e) for e in (evidence or [])} - known:
        return None
    return "warn" if len(prior) == 1 else "refuse"


def _dict(value: Any) -> Dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _strs(value: Any) -> List[str]:
    return [v for v in value if isinstance(v, str)] if isinstance(value, list) else []


def _apply(items: Dict[str, Item], event: Dict[str, Any]) -> None:
    """Replay one event. Lenient: a log written by an older or newer version never breaks reading."""
    op = event.get("op")
    work_id = event.get("id")
    at = str(event.get("at") or "")
    by = str(event.get("by") or "?")
    if not isinstance(work_id, str):
        return
    if op == OP_CREATE:
        initial_brief = {k: str(v) for k, v in _dict(event.get("brief")).items() if k in BRIEF_FIELDS and v}
        item = Item(
            id=work_id, title=str(event.get("title") or ""), requester=by, created_at=at,
            brief=initial_brief,
            rev=0,
            revisions=[{"rev": 0, "at": at, "by": by, "brief": dict(initial_brief), "proposed_by": None, "accepted_by": None}] if initial_brief else [],
            owner=event.get("owner") if isinstance(event.get("owner"), str) else None,
            priority=priority_of(event),
            deps=_strs(event.get("deps")),
            review_by=_strs(event.get("review_by")),
            status=STATUS_ASSIGNED if isinstance(event.get("owner"), str) else STATUS_OPEN,
            updated_at=at, updated_by=by,
            epic=event.get("epic") if isinstance(event.get("epic"), str) else None,
            run=event.get("run") if isinstance(event.get("run"), str) else None,
            anchor=bool(event.get("anchor")),
            bead_id=str(event["bead_id"]) if event.get("bead_id") else None,
            task_type=str(event["task_type"]) if isinstance(event.get("task_type"), str) and event["task_type"] else None,
            fill=dict(event["fill"]) if isinstance(event.get("fill"), dict) else {},
            gates=_normalize_gates(event.get("gates")),
        )
        items[work_id] = item
        item.history.append({"op": op, "at": at, "by": by})
        return
    item = items.get(work_id)
    if item is None:
        return
    item.updated_at = at
    item.updated_by = by
    entry: Dict[str, Any] = {"op": op, "at": at, "by": by}
    current = item.attempt
    if op == OP_ASSIGN:
        if current is not None:
            current.closed = True
        item.owner = event.get("owner") if isinstance(event.get("owner"), str) else None
        item.status = STATUS_ASSIGNED if item.owner else STATUS_OPEN
        item.block_reason = None
        entry["owner"] = item.owner
    elif op == OP_CLAIM:
        if current is not None:
            current.closed = True
        item.owner = by
        # The attempt number may have been decided by the native write seam from
        # the authoritative bead (see cmd_work._native_append): the lifecycle
        # comment is written before this replay runs, and it has to name the same
        # attempt the cache will hold. Without this every CLAIM comment said n=1,
        # so a re-claim after changes collapsed into the settled attempt 1 and
        # the item read back as changes_requested forever (W-425, 2026-12-05).
        n = _int(event.get("n"), 0) or (len(item.attempts) + 1)
        item.attempts.append(Attempt(n=n, owner=by, gen=_int(event.get("gen"), 1), claimed_at=at))
        item.status = STATUS_IN_PROGRESS
        item.block_reason = None
        # Carry the attempt number on the event so CC-01 comments can key on it
        # (W-48/49, 2026-11-25: ATTEMPT #n used gen instead of n).
        event["n"] = n
        entry.update({"attempt": n, "gen": event.get("gen")})
    elif op == OP_BLOCK:
        # The standing a block interrupts is what the later unblock must
        # restore. Record it on the item AND carry it on the event: the event
        # is what the native BLOCKED comment is built from, and that comment is
        # the only place a native read can learn the target from. Without the
        # field the comment said `blocked_from=-`, so nothing -- neither the
        # cache replay nor the bead -- knew that an unclaimed `assigned` row had
        # been blocked, and every unblock guessed `in_progress` (W-51/W-54
        # straddled bead in_progress vs cache assigned, 2026-12-08).
        item.blocked_from = item.status if item.status != STATUS_BLOCKED else item.blocked_from
        event.setdefault("blocked_from", item.blocked_from)
        item.status = STATUS_BLOCKED
        item.block_reason = str(event.get("reason") or "")
        entry["reason"] = item.block_reason
    elif op == OP_UNBLOCK:
        # Prefer the target the block actually recorded (from the event, which
        # a native read reconstructs from the BLOCKED comment); fall back to
        # what the item itself remembers. `current` is only a hint about
        # whether an attempt is open -- it must not outvote a known standing.
        recorded = event.get("blocked_from") or item.blocked_from
        if recorded in (STATUS_IN_PROGRESS, STATUS_ASSIGNED, STATUS_CHANGES):
            item.status = recorded
        else:
            item.status = STATUS_IN_PROGRESS if current is not None else (
                STATUS_ASSIGNED if item.owner else STATUS_OPEN)
        item.blocked_from = None
        item.block_reason = None
    elif op == OP_SETTLE:
        # One settlement closes the thread: a lagging older attempt that was
        # never closed (out-of-order replay, W-149) is superseded here, or it
        # would resurface as the live attempt once this one settles.
        for other in item.attempts:
            if other is not current and not other.closed:
                other.closed = True
        if current is not None:
            current.settled_at = at
            current.outcome = str(event.get("outcome") or "")
            current.summary = str(event.get("summary") or "")
            current.deliverables = [str(d) for d in event.get("deliverables") or [] if d is not None] if isinstance(event.get("deliverables"), list) else []
            current.evidence = [str(e) for e in event.get("evidence") or [] if e is not None] if isinstance(event.get("evidence"), list) else []
            # W-90: the kinds measured at settle time, kept parallel to the
            # deliverables. Guarded by a length check rather than trusted: an
            # event written by an older build, or a truncated one, must not
            # shift the label onto the neighbouring path.
            kinds = event.get("deliverable_kinds")
            current.deliverable_kinds = (
                [str(k) if k in DELIVERABLE_KINDS else "prose" for k in kinds]
                if isinstance(kinds, list) and len(kinds) == len(current.deliverables)
                else []
            )
            current.submissions += 1
            if isinstance(event.get("overridden"), list):
                current.overridden = [str(n) for n in event["overridden"] if n is not None]
        outcome = event.get("outcome")
        if outcome == "succeeded":
            item.status = STATUS_IN_REVIEW if item.review_by else STATUS_DONE
        elif outcome == "partial":
            item.status = STATUS_PARTIAL
        else:
            item.status = STATUS_FAILED
        # W-56 8.3: a forced settle over missing contributions records exactly
        # who it went without, on the attempt, so the gap is auditable later.
        owed = awaiting_contribution(item)
        if owed:
            event.setdefault("overridden", owed)
            for contribution in item.contributions:
                if (contribution.get("attempt") == (current.n if current else None)
                        and contribution.get("participant") in owed):
                    contribution["overridden"] = True
        # W-56 8.4: an acknowledged overlap is recorded on BOTH contributions,
        # so the same pair is not refused again on this attempt.
        if event.get("overlap_ok"):
            acknowledged = {str(n) for pair in contribution_path_overlaps(item)
                            for n in (pair["a"], pair["b"])}
            for contribution in item.contributions:
                if (contribution.get("attempt") == (current.n if current else None)
                        and contribution.get("participant") in acknowledged):
                    contribution["overlap_ok"] = True
                    contribution["overlap_ack_by"] = by
        item.block_reason = None
        entry.update({"attempt": current.n if current else None, "outcome": outcome})
    elif op == OP_REVIEW:
        verdict = event.get("verdict")
        review = {"at": at, "by": by, "verdict": verdict, "note": event.get("note")}
        from_team = event.get("from_team")
        if isinstance(from_team, str) and from_team:
            # T-13: a reviewer from another team is attributed to its team in
            # the record itself, so the verdict's provenance is not inferred.
            review["team"] = from_team
        item.reviews.append(review)
        if verdict == "approved":
            item.status = STATUS_DONE
        elif verdict == "changes":
            item.status = STATUS_CHANGES
        elif verdict == "started":
            # Adversarial review session started - transition to in_review
            item.status = STATUS_IN_REVIEW
        entry.update({"verdict": verdict})
    elif op == OP_REOPEN:
        if current is not None:
            current.closed = True
        item.status = STATUS_ASSIGNED if item.owner else STATUS_OPEN
        item.block_reason = None
        entry["reason"] = event.get("reason")
    elif op == OP_CLOSE:
        if current is not None:
            current.closed = True
        item.status = STATUS_DONE
        entry["note"] = event.get("note")
    elif op == OP_CANCEL:
        if current is not None:
            current.closed = True
        item.status = STATUS_CANCELLED
        entry["reason"] = event.get("reason")
    elif op == OP_RULE:
        # The operator's ruling on an item that has no attempt. It decides the
        # item: the ruling's outcome slug is recorded on the item, and the
        # status it names is where the item stands from here.
        outcome = str(event.get("outcome") or "")
        status = str(event.get("status") or "")
        summary = str(event.get("summary") or "")
        item.rulings.append({
            "at": at, "by": by, "outcome": outcome, "status": status,
            "summary": summary,
            "evidence": [str(e) for e in event.get("evidence") or [] if e is not None] if isinstance(event.get("evidence"), list) else [],
        })
        if current is not None:
            current.closed = True
        if status in RULING_STATUSES:
            if status == STATUS_BLOCKED and item.status != STATUS_BLOCKED:
                # A ruling that blocks must remember the standing it interrupted,
                # exactly as `work block` does. Without it the later
                # `work unblock` has no blocked_from to restore and demotes an
                # in-progress item to merely assigned -- the cache row for W-349
                # lost its in-progress standing this way (2026-12-02).
                item.blocked_from = item.status
            item.status = status
            item.block_reason = summary if status == STATUS_BLOCKED else None
        entry.update({"outcome": outcome, "status": status})
    elif op == OP_UPDATE:
        brief_changed = False
        if isinstance(event.get("title"), str) and event["title"]:
            item.title = event["title"]
        new_brief = _dict(event.get("brief"))
        if new_brief:
            old_brief = dict(item.brief)
            for key, value in new_brief.items():
                if key in BRIEF_FIELDS:
                    if value:
                        item.brief[key] = str(value)
                    else:
                        item.brief.pop(key, None)
            if item.brief != old_brief:
                brief_changed = True
        if brief_changed:
            item.rev = int(item.rev) + 1
            proposed_by = event.get("proposed_by") or by
            item.revisions.append({
                "rev": item.rev,
                "at": at,
                "by": by,
                "brief": dict(item.brief),
                "proposed_by": proposed_by,
                "accepted_by": event.get("accepted_by") or None,
            })
        if isinstance(event.get("deps"), list):
            item.deps = _strs(event["deps"])
        if isinstance(event.get("review_by"), list):
            item.review_by = _strs(event["review_by"])
        if event.get("priority") is not None:
            # A rank is ordering data, not state: it changes no status, owner
            # or attempt. Clamped on read, so a bad value can never break a list.
            item.priority = priority_of(event)
        if "rank" in event:
            # The order of operations, written only by an approved revision
            # (work_revise). Ordering data like priority: no state changes.
            raw_rank = event.get("rank")
            item.rank = int(raw_rank) if isinstance(raw_rank, int) and not isinstance(raw_rank, bool) else None
        if "anchor" in event:
            # An anchor is ownerless by design; flipping it changes only the
            # nudge selector, never an owner or a status.
            item.anchor = bool(event.get("anchor"))
        if isinstance(event.get("requester"), str) and event["requester"]:
            # A corrected request attribution (who asked for it). Recorded as
            # an ordinary update: no status, owner or attempt moves.
            item.requester = event["requester"]
        if isinstance(event.get("brief_panel_members"), list):
            item.brief_panel_members = _strs(event["brief_panel_members"])
            # Initialize dispositions for new panel members
            for member in item.brief_panel_members:
                if member not in item.brief_panel_dispositions:
                    item.brief_panel_dispositions[member] = ""
        if event.get("bead_id") is not None:
            item.bead_id = str(event["bead_id"])
        if "task_type" in event:
            # item_type: a routing key, no state change. An empty value clears.
            raw_type = event.get("task_type")
            item.task_type = str(raw_type) if isinstance(raw_type, str) and raw_type else None
        if isinstance(event.get("fill"), dict):
            # Replace the whole requirement: by/roles/team always travel together,
            # so a partial merge could leave a role fill with no roles.
            item.fill = dict(event["fill"])
        if "gates" in event:
            item.gates = _normalize_gates(event.get("gates"))
        if isinstance(event.get("owner"), str):
            # Owner reconciliation only. A rebuild replays an item's attempt
            # history, and the last attempt can belong to a seat the bead was
            # since reassigned away from (W-359/W-354, 2026-12-02). The bead's
            # assignee is authoritative, so the rebuild closes with an update
            # naming it. Standing is never touched here: an update is not an
            # assign, and only an assign/claim moves the item to assigned.
            item.owner = event["owner"] or None
        if "proposed_brief" in event:
            # --propose stages a new proposed_brief; --apply clears it.
            # Staging creates its own revision entry (proposed_by set, accepted_by=None).
            # Clearing (apply) is covered by the brief_changed entry above when both
            # happen together; only create a separate entry if brief did NOT change.
            pb = event.get("proposed_brief")
            new_pb = dict(pb) if isinstance(pb, dict) else None
            if new_pb != item.proposed_brief and not brief_changed:
                item.proposed_brief = new_pb
                item.rev = int(item.rev) + 1
                item.revisions.append({
                    "rev": item.rev,
                    "at": at,
                    "by": by,
                    "brief": dict(item.brief),
                    "proposed_by": by,
                    "accepted_by": None,
                })
            elif new_pb != item.proposed_brief:
                # Clearing proposed_brief while brief also changed: just clear it.
                item.proposed_brief = new_pb
        if "epic" in event:
            item.epic = str(event["epic"]) if isinstance(event.get("epic"), str) and event["epic"] else None
        if "run" in event:
            item.run = str(event["run"]) if isinstance(event.get("run"), str) and event["run"] else None
        entry["fields"] = sorted(k for k in event if k not in ("v", "op", "id", "at", "by", "by_via", "by_gen"))
    elif op == OP_REF:
        # A cross-team reference (W-144): add or remove one (team, id) entry.
        # Lenient like every replay: a malformed event is ignored, not fatal.
        ref = _dict(event.get("ref"))
        ref_team, ref_id = ref.get("team"), ref.get("id")
        if not isinstance(ref_team, str) or not ref_team or not isinstance(ref_id, str) or not ref_id:
            return
        if event.get("action") == "remove":
            item.refs = [r for r in item.refs
                         if not (r.get("team") == ref_team and r.get("id") == ref_id)]
        elif not any(r.get("team") == ref_team and r.get("id") == ref_id for r in item.refs):
            role = str(ref.get("role") or "informs")
            item.refs.append({"team": ref_team, "id": ref_id,
                              "role": role if role in REF_ROLES else "informs",
                              "added_by": by, "added_at": at})
    elif op == OP_DELIBERATE:
        # Deliberation move: challenge, evidence, counter, concede, disposition
        move = str(event.get("move") or "")
        text = str(event.get("text") or "")
        in_response_to = event.get("in_response_to")
        disposition = event.get("disposition")
        if move not in DELIBERATION_MOVES:
            return
        deliberation_entry = {
            "at": at, "by": by, "move": move, "text": text,
            "in_response_to": in_response_to, "disposition": disposition,
        }
        item.deliberations.append(deliberation_entry)
        
        # Track challenges for the review gate
        if move == "challenge":
            challenge_id = len(item.challenges) + 1
            item.challenges.append({
                "id": challenge_id,
                "at": at,
                "by": by,
                "text": text,
                "status": "open",
                "disposition": None,
            })
        elif move == "disposition" and in_response_to is not None:
            # W-55 D1b: a challenge that is still BLOCKING may be re-dispositioned.
            # Matching only "open" made `sustained` a dead end: a second
            # disposition matched nothing, did nothing, and still reported
            # success, so the only way past an upheld challenge was --overrule
            # (which bypasses the gate instead of resolving it). Since sustained
            # now blocks, that dead end would be a permanent trap.
            for challenge in item.challenges:
                if (challenge["id"] == in_response_to
                        and challenge["status"] in BLOCKING_CHALLENGE_STATUSES
                        and challenge["status"] != "disposed"):
                    # Only overruled and withdrawn clear the challenge; sustained keeps it blocking.
                    if disposition in ("overruled", "withdrawn", "accepted"):
                        challenge["status"] = "disposed"
                        challenge["disposition"] = disposition
                    elif disposition == "sustained":
                        challenge["status"] = "sustained"
                        challenge["disposition"] = disposition
                    break
        elif move == "concede" and in_response_to is not None:
            # Concede a challenge (equivalent to withdrawn). Only the challenger
            # who raised it may concede it, and only while it still blocks.
            # W-55 D5: that standing rule is ENFORCED in cmd_work._deliberate
            # (work_no_standing), not here -- validate() leaves actor authority
            # to the caller. This arm trusts the caller and records the move.
            for challenge in item.challenges:
                if (challenge["id"] == in_response_to
                        and challenge["status"] in BLOCKING_CHALLENGE_STATUSES):
                    challenge["status"] = "conceded"
                    challenge["disposition"] = "withdrawn"
                    break
        elif move == "evidence" and in_response_to is not None:
            # W-55 D3: evidence ANSWERS a challenge, it does not clear it.
            # Previously this set "answered", which is non-blocking, so the party
            # a challenge was raised against could clear its own challenge by
            # asserting evidence -- consensus theatre with extra steps. Design
            # A1 closes a challenge only when an applied revision disposes of it
            # in the same act; a bare evidence move is not an acceptance.
            # "answered" therefore remains a BLOCKING pending-acceptance state:
            # the chair or the challenger must dispose of it.
            for challenge in item.challenges:
                if (challenge["id"] == in_response_to
                        and challenge["status"] in BLOCKING_CHALLENGE_STATUSES):
                    challenge["status"] = "answered"
                    challenge["disposition"] = None
                    challenge["answered_at"] = at
                    challenge["answered_by"] = by
                    break
        entry.update({"move": move, "in_response_to": in_response_to, "disposition": disposition})
    elif op == OP_JOIN:
        # W-56. A join adds one participant. Re-joining after a release
        # reactivates the same row rather than growing a second one, so an
        # active-participant count never double-counts a seat that left and
        # came back. The settler may be named on the join that appoints it.
        name = str(event.get("participant") or by)
        team_of = str(event.get("participant_team") or "")
        role = str(event.get("role") or "contributor")
        if role not in PARTICIPANT_ROLES:
            role = "contributor"
        existing = None
        for p in item.participants:
            if p.get("name") == name:
                existing = p
                break
        if existing is None:
            item.participants.append({
                "principal": name, "name": name, "team": team_of,
                "joined_at": at, "joined_by": by, "role": role,
                "released_at": None, "released_by": None,
            })
        else:
            existing["released_at"] = None
            existing["released_by"] = None
            existing["role"] = role
            if team_of:
                existing["team"] = team_of
        if event.get("settler_name"):
            item.settler = str(event["settler_name"])
        entry.update({"participant": name, "role": role,
                      "settler": item.settler})
    elif op == OP_LEAVE:
        # W-56. Releasing is not deleting: the row stays with released_at set so
        # the audit trail keeps who was there and when they left.
        name = str(event.get("participant") or by)
        for p in item.participants:
            if p.get("name") == name and not p.get("released_at"):
                p["released_at"] = at
                p["released_by"] = by
                break
        entry.update({"participant": name, "reason": event.get("reason")})
    elif op == OP_CONTRIBUTE:
        # W-56. A contribution is recorded against the CURRENT attempt and never
        # changes status: only a settle does that. An entry is append-only, so a
        # corrected contribution is a new entry rather than an edit.
        current_attempt = item.attempt
        item.contributions.append({
            "participant": str(event.get("participant") or by),
            "attempt": current_attempt.n if current_attempt is not None else None,
            "at": at,
            "outcome": str(event.get("outcome") or ""),
            "summary": str(event.get("summary") or ""),
            "deliverables": [str(d) for d in event.get("deliverables") or [] if d is not None] if isinstance(event.get("deliverables"), list) else [],
            "evidence": [str(e) for e in event.get("evidence") or [] if e is not None] if isinstance(event.get("evidence"), list) else [],
            "paths": [str(p) for p in event.get("paths") or [] if p is not None] if isinstance(event.get("paths"), list) else [],
            "source_moves": [str(m) for m in event.get("source_moves") or [] if m is not None] if isinstance(event.get("source_moves"), list) else [],
            "overridden": bool(event.get("overridden")),
            "overlap_ok": bool(event.get("overlap_ok")),
            "overlap_ack_by": event.get("overlap_ack_by") or None,
        })
        entry.update({"participant": str(event.get("participant") or by),
                      "attempt": current_attempt.n if current_attempt is not None else None})
    elif op == OP_NOTE:
        # An annotation, not a state change: no attempt, no verdict. ``n`` is
        # positional so a replay and a rebuild number the same list the same way.
        text = str(event.get("text") or "")
        if text:
            item.notes.append({"n": len(item.notes) + 1, "at": at, "by": by,
                               "text": text, "refs": _strs(event.get("refs"))})
    elif op == OP_BRIEF_PANEL:
        # Brief panel disposition: panel member submits their disposition on the brief
        # Event fields: panel_member (str), disposition (str: "approved"|"changes"|"concern"), note (optional str)
        panel_member = str(event.get("panel_member") or "")
        disposition = str(event.get("disposition") or "")
        note = event.get("note")
        if not panel_member or not disposition:
            return
        # Store the disposition
        item.brief_panel_dispositions[panel_member] = disposition
        entry.update({"panel_member": panel_member, "disposition": disposition, "note": note})
    else:
        return
    item.history.append(entry)


def read_events(team: TeamPaths) -> List[Dict[str, Any]]:
    """Every well-formed event line; a torn or foreign line is skipped, never fatal."""
    path = work_jsonl(team)
    raw = store.read_bytes(path)
    if not raw:
        return []
    out: List[Dict[str, Any]] = []
    for line in raw.decode("utf-8", "replace").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            event = json.loads(line)
        except ValueError:
            continue
        if isinstance(event, dict) and event.get("op") in OPS:
            out.append(event)
    return out


def load(team: TeamPaths) -> Dict[str, Item]:
    items: Dict[str, Item] = {}
    for event in read_events(team):
        _apply(items, event)
    return items


def sorted_items(items: Dict[str, Item], now: Optional[float] = None) -> List[Item]:
    """Actionable order: a revision rank first, then effective rank, then id.

    The rank is the team's order of operations, written only by an approved
    revision (work_revise): ranked items come before unranked ones, lowest
    rank first, and within a rank the aged priority decides (FIFO). The rank
    is aged (see :func:`effective_priority`), so an old low-ranked item rises
    above a fresh higher-ranked one after enough waiting. Every list -- CLI,
    daemon, digest -- goes through here, so they cannot disagree.
    """
    def key(i: Item):
        ranked = i.rank is not None
        return (0 if ranked else 1, i.rank if ranked else 0,
                effective_priority(i, now), id_number(i.id))
    return sorted(items.values(), key=key)


def priority_of(item: Any) -> int:
    """An item's rank, clamped to the Beads scale; the default when unset or unreadable."""
    value = item.get("priority") if isinstance(item, dict) else getattr(item, "priority", None)
    try:
        value = int(value)
    except (TypeError, ValueError):
        return DEFAULT_PRIORITY
    return min(max(value, PRIORITIES[0]), PRIORITIES[-1])


def effective_priority(item: Any, now: Optional[float] = None) -> int:
    """The rank after aging: one step per AGING_AFTER_DAYS waited, capped.

    Aging is what keeps a low-ranked item from starving under a stream of fresh
    high-ranked ones. It only affects ordering -- never delivery, review or
    blocking -- and never raises a rank above the default for a missing stamp.
    """
    rank = priority_of(item)
    stamp = store_parse_iso(getattr(item, "created_at", None)) or store_parse_iso(getattr(item, "updated_at", None))
    if stamp is None:
        return rank
    now = time.time() if now is None else now
    steps = min(AGING_MAX_STEPS, int(max(0.0, now - stamp) // (AGING_AFTER_DAYS * 86400)))
    return max(PRIORITIES[0], rank - steps)


# --------------------------------------------------------------------------
# readiness


def deps_done(item: Item, items: Dict[str, Item]) -> bool:
    return all(items.get(dep) is not None and items[dep].status == STATUS_DONE for dep in item.deps)


#: Ref roles that mean "do not start until the other item is done" (W-147).
#: ``informs`` is context, ``review``/``handoff`` are tracked elsewhere, so only
#: an explicit ``blocks`` reference gates readiness.
BLOCKING_REF_ROLES = ("blocks",)


def waiting_on_refs(item: Item, resolve: Callable[[str, str], Optional[Item]]) -> List[str]:
    """Cross-team refs that still block this item, named ``team/id``.

    ``resolve(team, id)`` reads the referenced team's store live and read-only;
    it is injected so this stays a pure function (ADR-X-03: a reference never
    stores the other item's status). An unreadable reference counts as waiting:
    an unknown dependency is not a satisfied one.
    """
    out: List[str] = []
    for ref in item.refs or []:
        if not isinstance(ref, dict) or ref.get("role") not in BLOCKING_REF_ROLES:
            continue
        team_name, ref_id = str(ref.get("team") or ""), str(ref.get("id") or "")
        if not team_name or not ref_id:
            continue
        label = "{}/{}".format(team_name, ref_id)
        try:
            other = resolve(team_name, ref_id)
        except Exception:  # noqa: BLE001 - a failed read is not a satisfied dependency
            other = None
        if other is None or other.status != STATUS_DONE:
            out.append(label)
    return out


def waiting_on(item: Item, items: Dict[str, Item],
               resolve: Optional[Callable[[str, str], Optional[Item]]] = None) -> List[str]:
    out = [dep for dep in item.deps if items.get(dep) is None or items[dep].status != STATUS_DONE]
    if resolve is not None:
        out.extend(waiting_on_refs(item, resolve))
    return out


#: A named gate's slug: lower-case words, max 32.
GATE_SLUG_RE = re.compile(r"^[a-z][a-z0-9-]{0,31}$")


def _normalize_gates(value: Any) -> List[Dict[str, Any]]:
    """The gates as [{"slug", "by", "at"}]; a bare slug is kept (older records).

    A non-list is returned UNCHANGED on purpose: ``gates_held`` treats an
    unreadable gate list as gated (fail closed), and flattening it to [] here
    would silently pass it.
    """
    if value is None:
        return []
    if not isinstance(value, list):
        return value
    out: List[Dict[str, Any]] = []
    for gate in value:
        if isinstance(gate, dict) and gate.get("slug"):
            out.append({"slug": str(gate["slug"]), "by": gate.get("by"), "at": gate.get("at")})
        elif isinstance(gate, str) and gate:
            out.append({"slug": gate, "by": None, "at": None})
        else:
            out.append({"slug": "", "by": None, "at": None})  # malformed -> held
    return out


def gates_held(item: Item) -> bool:
    """True when a named gate holds the item.

    A gate is a named hold (`license`, `security-review`, ...) that a person
    clears; an UNREADABLE gate list is held too - a gate you cannot read is
    not a gate you may pass (fail closed).
    """
    gates = getattr(item, "gates", None)
    if gates is None or gates == []:
        return False
    if not isinstance(gates, list):
        return True  # unreadable -> gated
    for gate in gates:
        slug = gate.get("slug") if isinstance(gate, dict) else gate
        if not isinstance(slug, str) or not slug:
            return True  # a malformed entry is unreadable -> gated
    return bool(gates)


def is_ready(item: Item, items: Dict[str, Item],
             resolve: Optional[Callable[[str, str], Optional[Item]]] = None) -> bool:
    """Nobody is on it yet, nothing it depends on is unfinished, and no gate holds it."""
    if not (item.status in (STATUS_OPEN, STATUS_ASSIGNED) and deps_done(item, items)):
        return False
    if gates_held(item):
        return False
    return not (resolve is not None and waiting_on_refs(item, resolve))


def newly_ready(before: Dict[str, Item], after: Dict[str, Item]) -> List[Item]:
    """Items that became ready because of the change between ``before`` and ``after``."""
    out = []
    for item in sorted_items(after):
        prior = before.get(item.id)
        if is_ready(item, after) and item.deps and (prior is None or not is_ready(prior, before)):
            out.append(item)
    return out


# --------------------------------------------------------------------------
# epics and swarms (Tier 4b)


def epic_children(items: Dict[str, Item], epic_id: str) -> List[Item]:
    """Every item whose ``epic`` is ``epic_id``, in id order."""
    return [i for i in sorted_items(items) if i.epic == epic_id]


def epic_progress(items: Dict[str, Item], epic_id: str) -> Dict[str, Any]:
    """Counts for one epic: total, done, active, ready, blocked.

    ``waves`` groups the unfinished children by dependency depth, so the
    manager can say "Wave 1: 3/5 done" rather than only a flat count.
    """
    children = epic_children(items, epic_id)
    done = [c for c in children if c.status == STATUS_DONE]
    cancelled = [c for c in children if c.status == STATUS_CANCELLED]
    active = [c for c in children if c.status == STATUS_IN_PROGRESS]
    ready = [c for c in children if is_ready(c, items)]
    blocked = [c for c in children if c.status == STATUS_BLOCKED or
               (c.status in (STATUS_OPEN, STATUS_ASSIGNED) and not deps_done(c, items))]
    return {
        "epic": epic_id,
        "total": len(children),
        "done": len(done),
        "cancelled": len(cancelled),
        "active": len(active),
        "ready": len(ready),
        "blocked": len(blocked),
        "remaining": len(children) - len(done) - len(cancelled),
        "complete": bool(children) and all(c.status in (STATUS_DONE, STATUS_CANCELLED) for c in children),
        "waves": epic_waves(items, epic_id),
        "children": children,
    }


def epic_waves(items: Dict[str, Item], epic_id: str) -> List[Dict[str, Any]]:
    """Unfinished children bucketed by dependency depth (wave 1 = no unfinished deps)."""
    children = [c for c in epic_children(items, epic_id)
                if c.status not in (STATUS_DONE, STATUS_CANCELLED)]
    child_ids = {c.id for c in children}
    depth: Dict[str, int] = {}

    def _depth(item: Item, seen: set) -> int:
        if item.id in depth:
            return depth[item.id]
        if item.id in seen:
            return 0  # a cycle: treat it as a root rather than recursing forever
        seen.add(item.id)
        deps = [d for d in item.deps if d in child_ids]
        value = 0 if not deps else 1 + max(_depth(items[d], seen) for d in deps)
        depth[item.id] = value
        return value

    buckets: Dict[int, List[Item]] = {}
    for child in children:
        buckets.setdefault(_depth(child, set()), []).append(child)
    out = []
    for index in sorted(buckets):
        wave = buckets[index]
        out.append({
            "wave": index + 1,
            "total": len(wave),
            "done": sum(1 for i in wave if i.status == STATUS_DONE),
            "active": sum(1 for i in wave if i.status == STATUS_IN_PROGRESS),
            "ids": [i.id for i in wave],
        })
    return out


def check_deps(items: Dict[str, Item], work_id: Optional[str], deps: Sequence[str]) -> List[str]:
    """Validated dependency ids: known, not itself, and no cycle."""
    out: List[str] = []
    for dep in deps:
        dep = parse_id(dep)
        if dep == work_id:
            raise HerdrTeamError("work_dep_invalid", "{} cannot depend on itself".format(dep), EXIT_REFUSED, {"id": work_id})
        if dep not in items:
            raise HerdrTeamError("work_not_found", "no work item {}".format(dep), EXIT_REFUSED, {"id": dep, "known": sorted(items, key=id_number)[-10:]})
        if dep not in out:
            out.append(dep)
    if work_id is not None:
        # a cycle would leave every member of it waiting for ever
        seen = set()
        stack = list(out)
        while stack:
            current = stack.pop()
            if current == work_id:
                raise HerdrTeamError("work_dep_cycle", "that would make {} depend on itself".format(work_id), EXIT_REFUSED, {"id": work_id, "deps": out})
            if current in seen:
                continue
            seen.add(current)
            stack.extend(items[current].deps if current in items else [])
    return out


# --------------------------------------------------------------------------
# transitions: validated under the lock, then appended


def _refuse(code: str, message: str, item: Optional[Item] = None, **details: Any) -> HerdrTeamError:
    if item is not None:
        details.setdefault("id", item.id)
        details.setdefault("status", item.status)
    return HerdrTeamError(code, message, EXIT_REFUSED, details)


def validate(items: Dict[str, Item], event: Dict[str, Any]) -> None:
    """Refuse an event the current state does not allow. Actor authority is the caller's job."""
    op = event["op"]
    work_id = event["id"]
    if isinstance(event.get("deps"), list) and op in (OP_CREATE, OP_UPDATE):
        # Again here, under the lock: two concurrent updates could otherwise close a cycle.
        check_deps(items, work_id if op == OP_UPDATE else None, event["deps"])
    if isinstance(event.get("epic"), str) and event["epic"]:
        # Tier 4b: a child belongs to a live epic, and never to itself.
        epic_id = event["epic"]
        if epic_id == work_id:
            raise HerdrTeamError("work_epic_invalid", "{} cannot be its own epic".format(work_id),
                                 EXIT_REFUSED, {"id": work_id})
        parent = items.get(epic_id)
        if parent is None:
            raise HerdrTeamError("work_epic_not_found", "no work item {}".format(epic_id),
                                 EXIT_REFUSED, {"id": epic_id, "epic": epic_id})
        if parent.status in FINAL:
            raise HerdrTeamError("work_epic_final",
                                 "{} is {} and cannot take new children".format(epic_id, parent.status),
                                 EXIT_REFUSED, {"id": epic_id, "status": parent.status})
    if op == OP_CREATE:
        if work_id in items:
            raise _refuse("work_exists", "{} already exists".format(work_id))
        return
    item = items.get(work_id)
    if item is None:
        raise _refuse("work_not_found", "no work item {}".format(work_id), id=work_id)
    by = event.get("by")
    current = item.attempt
    if op == OP_ASSIGN:
        if item.status in FINAL:
            raise _refuse("work_final", "{} is {}; reopen it first".format(item.id, item.status), item)
        # SU-C3 assign-time WIP: a manager may not hand an item to a seat that
        # already holds the cap of in-progress items -- the same held set the
        # claim-time cap counts (other items that seat owns with an open
        # attempt). Assigning an item back to its current holder is not a new
        # hold, and clearing the owner (unassign) is never capped.
        assignee = event.get("owner")
        if isinstance(assignee, str) and assignee and assignee != item.owner:
            held = [i for i in items.values()
                    if i.id != item.id and i.owner == assignee and i.status not in FINAL
                    and any(a.owner == assignee and not a.closed for a in i.attempts)]
            wip = _int(event.get("wip_limit"), WIP_LIMIT)
            if len(held) >= wip:
                raise _refuse("work_wip_limit",
                              "{} already holds {} items in progress (limit {}); settle one first".format(assignee, len(held), wip),
                              item, held=[i.id for i in held], limit=wip)
    elif op == OP_CLAIM:
        if item.status in FINAL or item.status in SETTLED_NEEDS_DECISION or item.status == STATUS_IN_REVIEW:
            raise _refuse("work_not_claimable", "{} is {}".format(item.id, item.status), item)
        if item.owner and item.owner != by:
            raise _refuse("work_taken", "{} belongs to {}; ask for it to be reassigned".format(item.id, item.owner), item, owner=item.owner)
        if current is not None and current.owner == by and current.gen == _int(event.get("gen"), 1) and item.status != STATUS_CHANGES and item.blocked_from != STATUS_CHANGES:
            raise _refuse("work_already_claimed", "you already hold attempt {} of {}".format(current.n, item.id), item, attempt=current.n)
        if not event.get("force") and not deps_done(item, items):
            raise _refuse("work_waiting", "{} waits on {}".format(item.id, ", ".join(waiting_on(item, items))), item, waiting_on=waiting_on(item, items))
        # item_type: the fill requirement. This runs inside W.append's team
        # lock, so the decision and the ownership write cannot interleave; the
        # event records the role and team that passed (by_role/by_team).
        fill = item.fill if isinstance(item.fill, dict) else {}
        if str(fill.get("by") or "open") == "role" and not item.owner:
            wanted = [str(r) for r in (fill.get("roles") or [])]
            got_role = str(event.get("by_role") or "")
            if wanted and got_role not in wanted:
                raise _refuse("work_role_mismatch",
                              "{} is for {}; you are {}".format(item.id, ", ".join(wanted), got_role or "unknown"),
                              item, fill=wanted, role=got_role)
        if fill.get("team") and str(event.get("by_team") or "") != str(fill.get("team")):
            raise _refuse("work_team_mismatch",
                          "{} is for team {}; you are {}".format(item.id, fill.get("team"), event.get("by_team") or "unknown"),
                          item, team=fill.get("team"))
        # WIP cap: a seat hoarding in-progress items starves the rest (PRF Q3).
        held = [i for i in items.values()
                if i.id != item.id and i.owner == by and i.status not in FINAL
                and any(a.owner == by and not a.closed for a in i.attempts)]
        wip = _int(event.get("wip_limit"), WIP_LIMIT)
        if len(held) >= wip:
            raise _refuse("work_wip_limit",
                          "you already hold {} items in progress (limit {}); settle one first".format(len(held), wip),
                          item, held=[i.id for i in held], limit=wip)
    elif op == OP_BLOCK:
        if item.status not in (STATUS_IN_PROGRESS, STATUS_ASSIGNED, STATUS_CHANGES):
            raise _refuse("work_not_active", "only work in progress can be blocked; {} is {}".format(item.id, item.status), item)
    elif op == OP_UNBLOCK:
        if item.status != STATUS_BLOCKED:
            raise _refuse("work_not_blocked", "{} is not blocked".format(item.id), item)
    elif op == OP_SETTLE:
        if item.status not in ACTIVE or current is None:
            raise _refuse("work_not_active", "{} has no attempt in progress ({})".format(item.id, item.status), item)
        # W-56: the attempt's settler, not merely its claimer. An item nobody
        # joined has settler == owner, so this is the pre-W-56 rule unchanged.
        authority = settlement_authority(item)
        if current.owner != by and by != authority:
            raise _refuse("work_not_owner", "attempt {} of {} belongs to {}".format(current.n, item.id, current.owner), item, owner=current.owner)
        if by != authority and not event.get("force"):
            raise _refuse(
                "work_not_settler",
                "{} is settled by {}, not {} (join --settler names the settler)".format(
                    item.id, authority, by), item, settler=authority)
        # W-56 8.3: every active contributor must have contributed or been
        # released. --force settles over a missing contribution and records the
        # names it overrode, so the gap is visible rather than absent.
        owed = awaiting_contribution(item)
        if owed and not event.get("force"):
            raise _refuse(
                "work_awaiting_contribution",
                "{} still owes a contribution from {}; they contribute or the settler releases them, or settle with --force".format(
                    item.id, ", ".join(owed)), item, awaiting=owed)
        if owed and event.get("force"):
            # Stamped here rather than in _apply because ``force`` is stripped
            # before the event is stored, while the override it authorises must
            # survive into the record. Same shape as OP_CLAIM's ``event["n"]``.
            event["overridden"] = owed
        # W-56 8.4: two live contributions declaring the same path is refused
        # until the settler acknowledges the overlap once.
        overlaps = contribution_path_overlaps(item)
        if overlaps and not event.get("overlap_ok"):
            first = overlaps[0]
            raise _refuse(
                "work_path_overlap",
                "{}: {} and {} both declare {}; the settler acknowledges the overlap with --overlap-ok".format(
                    item.id, first["a"], first["b"], ", ".join(first["paths"])),
                item, overlaps=overlaps)
        gen = _int(event.get("gen"), 1)
        if current.gen != gen:
            raise _refuse(
                "attempt_fenced",
                "attempt {} of {} was claimed by generation {} of {}; you are generation {} (restarted, cleared or swapped since). "
                "Claim it again to start a new attempt: herdr-synapse work claim {}".format(current.n, item.id, current.gen, by, gen, item.id),
                item, attempt=current.n, attempt_gen=current.gen, gen=gen,
            )
        resubmitting = item.status == STATUS_CHANGES or (item.status == STATUS_BLOCKED and item.blocked_from == STATUS_CHANGES)
        if current.settled_at and not resubmitting:
            raise _refuse("work_already_settled", "attempt {} of {} already settled".format(current.n, item.id), item, attempt=current.n)
    elif op == OP_REVIEW:
        verdict = str(event.get("verdict") or "")
        # Allow "started" verdict for adversarial review initiation from assigned/in_progress
        is_adversarial_start = (verdict == "started" and item.review_by and 
                                 any(r.startswith("adversarial:") for r in item.review_by) and
                                 item.status in (STATUS_ASSIGNED, STATUS_IN_PROGRESS))
        if not is_adversarial_start and item.status != STATUS_IN_REVIEW:
            raise _refuse("work_not_in_review", "{} is {}, not waiting for review".format(item.id, item.status), item)
    elif op == OP_REOPEN:
        if item.status not in FINAL + SETTLED_NEEDS_DECISION + (STATUS_IN_REVIEW,):
            raise _refuse("work_not_settled", "{} is {}; nothing to reopen".format(item.id, item.status), item)
    elif op == OP_CLOSE:
        if item.status not in SETTLED_NEEDS_DECISION + (STATUS_IN_REVIEW,):
            raise _refuse("work_not_settled", "only failed, partial or in-review work is closed by decision; {} is {}".format(item.id, item.status), item)
    elif op == OP_CANCEL:
        if item.status in FINAL:
            raise _refuse("work_final", "{} is already {}".format(item.id, item.status), item)
    elif op == OP_UPDATE:
        if item.status in FINAL:
            raise _refuse("work_final", "{} is {}; reopen it first".format(item.id, item.status), item)
        if event.get("priority") is not None:
            value = event.get("priority")
            if isinstance(value, bool) or value not in PRIORITIES:
                raise _refuse("work_bad_priority",
                              "{}: a rank is one of {}".format(item.id, ", ".join(str(p) for p in PRIORITIES)),
                              item)
        # P1-5: clearing reviewers while awaiting a verdict leaves an
        # in_review item with no actor and no nudge. Force is the explicit
        # escape hatch (the board post records why).
        if (item.status == STATUS_IN_REVIEW and "review_by" in event
                and not event.get("review_by") and not event.get("force")):
            raise _refuse("work_no_reviewers", "{} is in review; name a reviewer or use --force".format(item.id), item)
    elif op == OP_RULE:
        if item.status in FINAL:
            raise _refuse("work_final", "{} is {}; reopen it first".format(item.id, item.status), item)
        outcome = str(event.get("outcome") or "")
        if not RULING_OUTCOME_RE.match(outcome):
            raise _refuse("work_bad_outcome", "{}: a ruling outcome is lower-case words (ruled_recover_on_origin_main)".format(outcome or "(empty)"), item)
        status = str(event.get("status") or "")
        if status not in RULING_STATUSES:
            raise _refuse("work_bad_status", "{}: a ruling leaves the item {}".format(status or "(none)", ", ".join(RULING_STATUSES)), item)
        if not str(event.get("summary") or "").strip():
            raise _refuse("work_no_summary", "{}: a ruling says what it decides".format(item.id), item)
    elif op == OP_JOIN:
        # W-56: only a live item takes participants. A final one has closed its
        # dialogue (design 7.5) and a participant joining it would be recorded
        # against work nobody may change.
        if item.status in FINAL:
            raise _refuse("work_final", "{} is {}; nothing to join".format(item.id, item.status), item)
        name = str(event.get("participant") or by)
        role = str(event.get("role") or "contributor")
        if role not in PARTICIPANT_ROLES:
            raise _refuse("work_bad_role", "{}: a participant role is one of {}".format(role, ", ".join(PARTICIPANT_ROLES)), item)
        if is_participant(item, name):
            raise _refuse("work_already_participant", "{} is already on {}".format(name, item.id), item, participant=name)
    elif op == OP_LEAVE:
        name = str(event.get("participant") or by)
        if not is_participant(item, name):
            raise _refuse("work_not_participant", "{} is not on {}".format(name, item.id), item, participant=name)
    elif op == OP_CONTRIBUTE:
        name = str(event.get("participant") or by)
        if not is_participant(item, name):
            raise _refuse("work_not_participant", "only a participant contributes to {}; {} must join first".format(item.id, name), item, participant=name)
        attempt = item.attempt
        if item.status not in ACTIVE or attempt is None:
            raise _refuse("work_not_active", "{} has no attempt to contribute to ({})".format(item.id, item.status), item)
        if not str(event.get("summary") or "").strip():
            raise _refuse("work_no_summary", "{}: a contribution says what was done".format(item.id), item)
        # A contribution never settles, so it must not arrive after the attempt
        # it belongs to was settled.
        if attempt.settled_at:
            raise _refuse("work_already_settled", "attempt {} of {} already settled".format(attempt.n, item.id), item, attempt=attempt.n)
    elif op == OP_DELIBERATE:
        # Deliberation moves are only allowed during adversarial review (in_review status)
        if item.status != STATUS_IN_REVIEW:
            raise _refuse("work_not_in_review", "deliberation moves only allowed during review; {} is {}".format(item.id, item.status), item)
        move = str(event.get("move") or "")
        if move not in DELIBERATION_MOVES:
            raise _refuse("work_bad_move", "{}: deliberation move must be one of {}".format(move, ", ".join(DELIBERATION_MOVES)), item)
        if not str(event.get("text") or "").strip():
            raise _refuse("work_no_text", "deliberation move requires text", item)
        # disposition and concede must reference a challenge
        if move in ("disposition", "concede") and event.get("in_response_to") is None:
            raise _refuse("work_no_reference", "{}: must reference a challenge with --in-response-to".format(move), item)
        # A disposition must name a real outcome. Accepting a free-form string
        # let a typo land as a no-op that still reported success (and made
        # ``sustained`` unreachable when a caller spelled it differently).
        if move == "disposition":
            outcome = str(event.get("disposition") or "")
            if outcome not in DISPOSITION_OUTCOMES:
                raise _refuse("work_bad_disposition",
                              "{}: a disposition is one of {}".format(
                                  outcome or "(none)", ", ".join(DISPOSITION_OUTCOMES)), item)


def has_open_blocking_challenges(item: Item) -> bool:
    """Check if the item has any open challenges that block approval.

    W-55 D1: a ``sustained`` challenge BLOCKS. ``apply_move`` records
    ``disposition=sustained`` as ``status="sustained"``, and sustained means the
    chair upheld the challenge - it stands. Blocking only ``status == "open"``
    inverted the gate: agreeing a challenge was valid made the item approvable,
    which defeats the mechanism the gate exists to protect.

    Only ``overruled``, ``withdrawn``, ``conceded``, ``answered`` and ``disposed``
    clear a challenge.
    """
    return bool(_blocking_challenges(item))


def _blocking_challenges(item: Item) -> List[Dict[str, Any]]:
    """Challenges that still block approval. Single source for both readers."""
    return [c for c in (item.challenges or [])
            if c.get("status") in BLOCKING_CHALLENGE_STATUSES]


# --------------------------------------------------------------------------
# W-56: participants, contributions and the single settler


def active_participants(item: Item) -> List[Dict[str, Any]]:
    """Participants who have not been released, in join order."""
    return [p for p in (item.participants or []) if not p.get("released_at")]


def is_participant(item: Item, name: str) -> bool:
    return any(p.get("name") == name for p in active_participants(item))


def settlement_authority(item: Item) -> Optional[str]:
    """The one principal who may settle the current attempt.

    W-56 §8.1: the owner, or whoever the requester named at ``join --settler``.
    ``None`` means the item's owner -- the pre-W-56 authority, so an item
    nobody joined behaves exactly as it always did.
    """
    if item.settler:
        return item.settler
    attempt = item.attempt
    return attempt.owner if attempt is not None else item.owner


def awaiting_contribution(item: Item) -> List[str]:
    """Active participants who have neither contributed to the current attempt
    nor been released: they gate a plain (non-forced) settle.

    Advisers are excluded deliberately -- an adviser joined to be heard, not to
    be owed. Only contributors owe a contribution.
    """
    attempt = item.attempt
    n = attempt.n if attempt is not None else None
    contributed = {c.get("participant") for c in (item.contributions or [])
                   if c.get("attempt") == n}
    return [str(p["name"]) for p in active_participants(item)
            if p.get("role") == "contributor" and p.get("name") not in contributed]


def contribution_path_overlaps(item: Item) -> List[Dict[str, Any]]:
    """Live contribution pairs on the current attempt whose declared paths overlap.

    W-56 §8.4: this is not a merge. It is a refusal to let two seats silently
    edit one file. A pair the settler already acknowledged (``overlap_ok``) is
    not reported again: the acknowledgement is recorded on both contributions
    and is the one-time escape.
    """
    attempt = item.attempt
    n = attempt.n if attempt is not None else None
    live = [c for c in (item.contributions or []) if c.get("attempt") == n]
    out: List[Dict[str, Any]] = []
    for i, first in enumerate(live):
        for second in live[i + 1:]:
            if first.get("overlap_ok") and second.get("overlap_ok"):
                continue
            shared = sorted(set(first.get("paths") or []) & set(second.get("paths") or []))
            if shared:
                out.append({"a": first.get("participant"), "b": second.get("participant"),
                            "paths": shared})
    return out


def open_challenges(item: Item) -> List[Dict[str, Any]]:
    """Return list of open (blocking) challenges for the item.

    W-55 D1: includes ``sustained``. This is what the refusal message lists, so
    an upheld challenge must appear here or the reviewer is told nothing blocks.
    """
    return _blocking_challenges(item)


def next_id(items: Dict[str, Item]) -> str:
    return "W-{}".format(max([id_number(i) for i in items] + [0]) + 1)


def claim_actor_identity(team: TeamPaths, event: Dict[str, Any]) -> None:
    """Stamp a claim's ``by_role``/``by_team`` from the roster, in place.

    The assignment fit gate (``validate``) decides on these fields, so they are
    computed from ``team.json`` at the moment of the decision -- under
    ``team_lock`` in ``append`` -- never trusted from the caller. A role edit
    that landed between the caller's read and the append wins (D-4,
    synapse_upgrade 08 section 5a): the gate is locked on computation, not
    only on consumption. A member with no roster row gets empty fields, which
    fail a role fill and pass an open one, exactly as a caller-stamped empty
    string did. Until this ran, ``_claim`` stamped from its pre-lock read
    (``cmd_work._claim``).
    """
    by = event.get("by")
    role = ""
    if isinstance(by, str) and by:
        try:
            doc = store.RosterStore(team).load()
        except Exception:  # noqa: BLE001 - an unreadable roster stamps empty, never forged
            doc = {}
        for member in doc.get("members") or []:
            if isinstance(member, dict) and member.get("name") == by:
                role = str(member.get("role") or "")
                break
    event["by_role"] = role
    event["by_team"] = team.name


def append(team: TeamPaths, event: Dict[str, Any], lock_timeout: float = store.TEAM_LOCK_TIMEOUT_S, before: Optional[Dict[str, Item]] = None) -> Tuple[Dict[str, Item], Dict[str, Item], Dict[str, Any]]:
    """Validate ``event`` against the current state and append it, under ``team.lock``.

    ``event["id"]`` may be ``None`` for a create: the next id is allocated
    inside the lock. Returns ``(before, after, event)``.

    If ``before`` is provided, it is used as the authoritative state for
    validation and ID allocation instead of loading from the cache. This is
    used in native mode (W-87) where the cache may lag the bead's
    authoritative state (e.g., synapse_review dimension carrying in_review).
    """
    with store.team_lock(team, lock_timeout):
        if before is None:
            before = load(team)
        event = dict(event)
        if event.get("op") == OP_CREATE and not event.get("id"):
            event["id"] = next_id(before)
        if event.get("op") == OP_CLAIM:
            # Locked on computation (D-4): the fit gate reads by_role/by_team
            # from the roster as of this lock, so a role edited after the
            # caller's read cannot be laundered through a stale stamp.
            claim_actor_identity(team, event)
        event.setdefault("v", WORK_VERSION)
        event.setdefault("at", store.now_iso())
        validate(before, event)
        stored = {k: v for k, v in event.items() if k != "force"}
        store.append_line(work_jsonl(team), json.dumps(stored, ensure_ascii=False, sort_keys=False, separators=(",", ":")).encode("utf-8"))
        after = load(team)
    return before, after, stored


# --------------------------------------------------------------------------
# briefs


_HEADING_RE = re.compile(r"^#{1,6}\s*(.+?)\s*#*\s*$")
_BRIEF_ALIASES = {
    "target": "target", "scope": "target",
    "deliverable": "deliverable", "deliverables": "deliverable", "change": "deliverable", "output": "deliverable",
    "constraints": "constraints", "constraint": "constraints",
    "ownership": "ownership", "owner": "ownership", "boundaries": "ownership",
    "acceptance": "acceptance", "acceptance evidence": "acceptance", "definition of done": "acceptance", "done when": "acceptance",
}


def parse_brief_markdown(text: str) -> Dict[str, str]:
    """``## Target`` / ``## Deliverable`` / ... sections of a brief file; unknown headings are ignored."""
    out: Dict[str, List[str]] = {}
    current: Optional[str] = None
    for line in text.splitlines():
        match = _HEADING_RE.match(line)
        if match:
            current = _BRIEF_ALIASES.get(match.group(1).strip().rstrip(":").lower())
            continue
        if current is not None:
            out.setdefault(current, []).append(line)
    return {key: "\n".join(lines).strip() for key, lines in out.items() if "\n".join(lines).strip()}


def missing_brief(brief: Dict[str, str]) -> List[str]:
    return [key for key in BRIEF_FIELDS if not brief.get(key)]


# --------------------------------------------------------------------------
# attention: what should happen next, as a command someone can run


def _hint(code: str, who: str, argv: List[str], why: str, name: Optional[str] = None) -> Dict[str, Any]:
    return {"attention": code, "for": who, "name": name, "argv": argv, "why": why}


def hints(item: Item, items: Dict[str, Item], members: Dict[str, Dict[str, Any]], manager: Optional[Any], now: Optional[float] = None) -> List[Dict[str, Any]]:
    """The actionable next steps for one item, each a literal ``argv`` and who should run it.

    ``members`` maps a member name to its roster record (status, generation).
    A manager agent can follow these rows mechanically instead of re-reading
    the board to decide what is stuck; the human sees the same rows.

    ``manager`` is either one name or the whole set of managers, because a team
    may be co-managed. Authority is membership in that set, but a hint still
    names exactly one seat to act: the primary, the first in roster order. The
    set is never handed on as the ``name`` -- a caller renders that into text.
    """
    now = time.time() if now is None else now
    holders = [manager] if isinstance(manager, str) else [name for name in (manager or []) if name]
    decider = holders[0] if holders else "human"
    decider_role = "manager" if holders else "human"
    cli = "herdr-synapse"
    out: List[Dict[str, Any]] = []
    current = item.attempt
    # A dependency that was cancelled or failed will never be done: somebody has to decide.
    dead = [d for d in item.deps if items.get(d) is not None and items[d].status in (STATUS_CANCELLED, STATUS_FAILED)]
    if dead and item.status in (STATUS_OPEN, STATUS_ASSIGNED):
        out.append(_hint("dependency_dead", decider_role, [cli, "work", "update", item.id, "--deps", ",".join(d for d in item.deps if d not in dead)],
                         "waits on {} which ended {}; drop the dependency or cancel this".format(", ".join(dead), "/".join(sorted({items[d].status for d in dead}))), decider))
        return out
    if item.status == STATUS_OPEN:
        if deps_done(item, items):
            out.append(_hint("unassigned", decider_role, [cli, "work", "assign", item.id, "<member>"], "ready and nobody owns it", decider))
        else:
            out.append(_hint("waiting_on_deps", "nobody", [cli, "work", "show", item.id], "waits on {}".format(", ".join(waiting_on(item, items)))))
    elif item.status == STATUS_ASSIGNED:
        if deps_done(item, items):
            out.append(_hint("ready", "owner", [cli, "work", "claim", item.id], "assigned and ready to start", item.owner))
        else:
            out.append(_hint("waiting_on_deps", "nobody", [cli, "work", "show", item.id], "waits on {}".format(", ".join(waiting_on(item, items)))))
    elif item.status in ACTIVE and current is not None:
        owner = members.get(current.owner) or {}
        try:
            owner_gen = int(owner.get("generation") or 1)
        except (TypeError, ValueError):
            owner_gen = 1
        if owner and owner.get("status") not in ("active", "starting", None):
            out.append(_hint("owner_absent", decider_role, [cli, "resume", current.owner], "{} is {}".format(current.owner, owner.get("status")), decider))
        elif owner and owner_gen != current.gen:
            out.append(_hint("stale_attempt", "owner", [cli, "work", "claim", item.id],
                             "{} restarted since claiming attempt {} (generation {} -> {})".format(current.owner, current.n, current.gen, owner_gen), current.owner))
        if item.status == STATUS_BLOCKED:
            out.append(_hint("blocked", decider_role, [cli, "work", "show", item.id], item.block_reason or "blocked", decider))
        elif item.status == STATUS_CHANGES:
            out.append(_hint("changes_requested", "owner", [cli, "work", "show", item.id], "the reviewer asked for changes", current.owner))
        else:
            claimed = store_parse_iso(current.claimed_at)
            last = store_parse_iso(item.updated_at) or claimed
            if last is not None and now - last > QUIET_AFTER_S:
                out.append(_hint("quiet", decider_role, [cli, "board", "--from", current.owner, "--last", "5"],
                                 "no change for {:.0f} h".format((now - last) / 3600.0), decider))
    elif item.status == STATUS_IN_REVIEW:
        reviewer = item.review_by[0] if item.review_by else decider
        out.append(_hint("awaiting_review", "reviewer", [cli, "work", "review", item.id, "--approve"], "settled; waiting for {}".format(", ".join(item.review_by) or decider), reviewer))
    elif item.status in SETTLED_NEEDS_DECISION:
        out.append(_hint("settled_needs_decision", decider_role, [cli, "work", "reopen", item.id, "the defect that reopens it"],
                         "ended {}; reopen it with its reason, or accept it with: herdr-synapse work close {} \"why\"".format(item.status, item.id), decider))
    return out


def store_parse_iso(value: Any) -> Optional[float]:
    from herdr_team.roster import parse_iso

    return parse_iso(value) if isinstance(value, str) else None


def member_view(items: Dict[str, Item], name: str) -> Dict[str, List[Dict[str, Any]]]:
    """What ``me``, ``orient`` and ``who`` say about one member's work."""
    owned = [i for i in sorted_items(items) if i.owner == name and i.status not in FINAL]
    reviewing = [i for i in sorted_items(items) if i.status == STATUS_IN_REVIEW and name in i.review_by]
    requested = [i for i in sorted_items(items) if i.requester == name and i.status in SETTLED_NEEDS_DECISION]
    return {
        "owned": [{"id": i.id, "title": i.title, "status": i.status, "ready": is_ready(i, items),
                   "attempt": i.attempt.n if i.attempt else None, "attempt_gen": i.attempt.gen if i.attempt else None} for i in owned],
        "reviewing": [{"id": i.id, "title": i.title} for i in reviewing],
        "decide": [{"id": i.id, "title": i.title, "status": i.status} for i in requested],
    }


def counts(items: Dict[str, Item]) -> Dict[str, int]:
    out: Dict[str, int] = {}
    for item in items.values():
        out[item.status] = out.get(item.status, 0) + 1
    return out


def clip(text: Any, limit: int) -> str:
    flat = " ".join(str(text or "").split())
    return flat if len(flat) <= limit else flat[: limit - 1].rstrip() + "…"


def clean_list(values: Optional[Iterable[Any]], what: str) -> List[str]:
    out = [str(v).strip() for v in (values or []) if str(v).strip()]
    if len(out) > MAX_LIST_ITEMS:
        raise UsageError("at most {} {}".format(MAX_LIST_ITEMS, what))
    return out


def deliverable_kind(value: str, exists: Optional[bool], tracked: Optional[bool],
                     ignored: bool = False) -> str:
    """Classify one ``--deliverable`` from facts the caller measured.

    ``work`` does no IO: the caller decides what it can see and passes it in.
    ``exists is None`` means "not determined" -- the honest answer when the
    caller has no trustworthy cwd -- and that is what a bare name gets, so a
    name is never silently promoted to a verified path.

    A URL is landable in its own right and never a file, so it short-circuits.
    Path-shaped means a separator or a file-ish token: prose like "two dated
    sources" has spaces and is not a path, and classifying it as one would
    manufacture a failure out of a perfectly good deliverable.
    """
    text = str(value or "").strip()
    if not text:
        return "prose"
    if text.lower().startswith(("http://", "https://")):
        return "url"
    has_sep = ("/" in text) or ("\\" in text)
    if not has_sep and (" " in text or "\t" in text):
        # Free text, not a location. Requires whitespace to be prose: a single
        # token may still be a filename in the caller's cwd.
        return "prose"
    if exists is False:
        return "path_missing" if has_sep else "bare"
    if ignored:
        return "path_ignored"
    if exists and tracked is False:
        return "path_untracked"
    if exists and tracked:
        return "path_ok"
    # exists is None (caller could not determine it): do not guess. A bare name
    # stays "bare"; a path-shaped string with no evidence is still not claimed
    # as a verified path, so it is reported as missing rather than clean.
    if exists is None and has_sep:
        return "path_missing"
    return "path_ok" if exists else "bare"
