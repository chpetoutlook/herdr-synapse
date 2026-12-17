"""Which board questions between members are still unanswered.

``asks.py`` owns the operator's queue: a post is an ask when it addresses
``human``, and only the operator (or a seat holding operator authority)
closes it. The same shape between members had no owner at all. A question
addressed to a teammate stopped being anyone's state as soon as the recipient
read it: the unread mail nudge ladder covers "not read yet", and nothing
covered "read and ignored". The sender waited with no reminder and no
escalation lane, and the team only found out when the work stalled.

This module derives peer asks from the board alone, the way ``asks.py``
derives the operator's: a member-to-member asking record is pending until an
addressed member replies to it (``reply_to`` is its seq) or it is retracted.
``daemon`` turns a pending ask into the two nudges: the target once it has
read the ask, and the sender when the ask is old enough to escalate.
"""
from __future__ import annotations

from typing import Any, Dict, List, Optional, Set

from herdr_team import store
from herdr_team.errors import HerdrTeamError
from herdr_team.paths import TeamPaths

#: Kinds that mean "I am asking you something", not "for your records".
ASKING_KINDS = ("question", "request", "blocked")

#: How much board to look back over; the same bound ``asks.py`` uses.
LOOKBACK = 400

#: Recipients that are not a single peer: the operator, a broadcast, the system.
NON_PEER_TARGETS = ("human", "all", "system", "me", "none", "team")

#: A cross-team recipient on the board is ``team:<name>``: a team, never a seat.
TEAM_PREFIX = "team:"


def team_targets(record: Any) -> List[str]:
    """The linked teams this record asks (``team:<name>``), in order, deduped."""
    if not isinstance(record, dict):
        return []
    out: List[str] = []
    for name in record.get("to") or []:
        if isinstance(name, str) and name.startswith(TEAM_PREFIX) and len(name) > len(TEAM_PREFIX):
            other = name[len(TEAM_PREFIX):]
            if other not in out:
                out.append(other)
    return out


def targets(record: Any) -> List[str]:
    """The named members this record asks, in order, without the operator or a broadcast.

    A ``team:<name>`` recipient is a team, not a member: it is returned by
    ``team_targets`` instead, so the nudge ladder never looks for a seat by
    that name.
    """
    if not isinstance(record, dict):
        return []
    out: List[str] = []
    for name in record.get("to") or []:
        if (isinstance(name, str) and name not in NON_PEER_TARGETS
                and not name.startswith(TEAM_PREFIX) and name not in out):
            out.append(name)
    return out


def is_broadcast(record: Any) -> bool:
    """A member's asking record addressed to the whole team instead of a named seat."""
    if not isinstance(record, dict):
        return False
    if record.get("from") in (None, "human", "system"):
        return False
    if record.get("kind") not in ASKING_KINDS:
        return False
    to = [t for t in (record.get("to") or []) if isinstance(t, str)]
    if "human" in to:
        return False
    return "all" in to and not targets(record)


def is_peer_ask(record: Any) -> bool:
    """True when ``record`` is a member asking teammates (named seats, a role, or all).

    An ask that names the operator is ``asks.py``'s, even when a member is
    named too: the operator's queue already carries it and the two must not
    double-nudge. A record with no real origin is not a voice -- the board
    renders it ``(unverified)`` and it counts for nothing there either.
    """
    if not isinstance(record, dict):
        return False
    if record.get("from") in (None, "human", "system"):
        return False
    if record.get("kind") not in ASKING_KINDS:
        return False
    to = [t for t in (record.get("to") or []) if isinstance(t, str)]
    if "human" in to:
        return False
    if isinstance(record.get("to_role"), str) and record.get("to_role"):
        return True
    return bool(targets(record)) or bool(team_targets(record)) or is_broadcast(record)


def _seq(value: Any) -> Optional[int]:
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def _answered_on_the_other_board(team: TeamPaths, asks_by_seq: Dict[int, Dict[str, Any]],
                                 lookback: int) -> Set[int]:
    """Ask seqs answered on the other team's board, followed by the link id.

    A cross-team ask is a mirror here and a delivered copy there; the reply is
    posted on the other board against that delivered seq. Reading one board
    (this module's design) cannot see it, so for asks that carry a link we
    look the delivered seq up on the other board and treat a reply to it as
    the answer. Read-only, bounded by the same lookback, one read per team.
    """
    answered: Set[int] = set()
    try:
        session = team.session_paths
    except Exception:  # noqa: BLE001 - an unusual path shape is not a reason to fail the read
        return answered
    boards: Dict[str, List[Dict[str, Any]]] = {}
    for ask_seq, ask in asks_by_seq.items():
        link = ask.get("link") if isinstance(ask.get("link"), dict) else None
        if not link or not link.get("mirror") or not isinstance(link.get("id"), str):
            continue
        other = link.get("to_team")
        if not isinstance(other, str) or not other:
            continue
        if other not in boards:
            try:
                boards[other] = store.BoardStore(session.team(other)).read(
                    last=max(1, int(lookback)), include_retracted=False)
            except Exception:  # noqa: BLE001 - a missing board answers nothing
                boards[other] = []
        rows = boards[other]
        delivered = None
        for row in rows:
            row_link = row.get("link") if isinstance(row.get("link"), dict) else None
            if row_link and row_link.get("id") == link.get("id") and not row_link.get("mirror"):
                delivered = _seq(row.get("seq"))
                break
        if delivered is None:
            continue
        for row in rows:
            if _seq(row.get("reply_to")) == delivered and row.get("from") not in (None, "system", ask.get("from")):
                answered.add(ask_seq)
                break
    return answered


def pending(team: TeamPaths, lookback: int = LOOKBACK) -> List[Dict[str, Any]]:
    """Peer asks still unanswered, newest first.

    An ask is answered by a later record from anyone but its author with
    ``reply_to`` naming it, or closed by a retract. A peer's note on the same
    thread without that link is not an answer; reading is not answering
    either -- that distinction is the whole reason this module exists.
    """
    try:
        records = store.BoardStore(team).read(last=max(1, int(lookback)), include_retracted=False)
    except HerdrTeamError:
        return []
    asks_by_seq: Dict[int, Dict[str, Any]] = {}
    for record in records:
        seq = _seq(record.get("seq"))
        if seq is not None and is_peer_ask(record):
            asks_by_seq[seq] = record
    answered: Set[int] = set()
    retracted: Set[int] = set()
    for record in records:
        if not isinstance(record, dict):
            continue
        reply = _seq(record.get("reply_to"))
        if reply is not None and reply in asks_by_seq:
            if record.get("from") not in (None, "system", asks_by_seq[reply].get("from")):
                answered.add(reply)
        retracts = _seq(record.get("retracts"))
        if retracts is not None:
            retracted.add(retracts)
    answered |= _answered_on_the_other_board(team, asks_by_seq, lookback)
    out = [r for r in asks_by_seq.values()
           if r.get("seq") not in answered and r.get("seq") not in retracted]
    out.sort(key=lambda r: int(r.get("seq") or 0), reverse=True)
    return out


def priority_replies(team: TeamPaths, lookback: int = LOOKBACK) -> Dict[str, Set[int]]:
    """``{member: {reply seqs}}`` -- mail that answers something ``member`` sent.

    Two shapes count, both derived from the board alone:

    * a reply whose ``reply_to`` names a peer ask the member authored (the ask
      is inside the lookback window);
    * a reply whose parent is outside the window, or an ``answer`` carrying no
      thread link, addressed to the member: the link is lost but the
      addressing still says who it answers.

    The daemon marks this mail priority: it skips the soft pacing holds
    (``done_hold`` and ``global_interval``) but no safety hold.
    """
    try:
        records = store.BoardStore(team).read(last=max(1, int(lookback)), include_retracted=False)
    except HerdrTeamError:
        return {}
    asks: Dict[int, str] = {}
    for record in records:
        seq = _seq(record.get("seq"))
        if seq is not None and is_peer_ask(record):
            asks[seq] = str(record.get("from"))
    out: Dict[str, Set[int]] = {}
    for record in records:
        seq = _seq(record.get("seq"))
        author = record.get("from")
        if seq is None or author in (None, "system"):
            continue
        reply = _seq(record.get("reply_to"))
        asker = asks.get(reply) if reply is not None else None
        if asker is not None:
            if asker != author:
                out.setdefault(asker, set()).add(seq)
            continue
        if reply is None and record.get("kind") != "answer":
            continue
        # No usable thread link: the addressing is the remaining evidence.
        for target in targets(record):
            if target != author:
                out.setdefault(target, set()).add(seq)
    return out
