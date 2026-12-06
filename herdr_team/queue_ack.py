"""``QueueAck``: delivered -> completed, only on evidence the daemon observed (P1, A-3b).

``QueueDelivery`` records that the text reached a member's pane; it never
completes an item.  This module is the one place that decides an item is done,
and it does so only on evidence it observed itself:

* **Push path** - the member's live agent must show a ``state_change_seq``
  strictly past the one recorded when the prompt landed
  (``delivery_evidence["seq"]``).  A turn moves the sequence, so an advance
  after the landing is the daemon's own proof that the member acted on it.
  ``RESULT_LANDED_IN_TURN`` is accepted the same way - its evidence carries the
  sequence at the send, and the running turn advances it when it ends.
* **Question path** - a ``kind=question`` item that names a ``board_seq`` is
  completed only by a board ``answer``/``done`` record whose ``reply_to`` is
  that seq and whose author is the member (seed.md §Acknowledgement, Design
  Artifact §9 #1).  Pane movement alone does not complete a question: the
  answer is the result, and the lease sweep handles one that never arrives.
* **No ack** - ``requires_ack=false`` is the submitter's explicit waiver
  (``queue submit --no-ack``), so delivery completes it.  Leaving it DELIVERED
  would let the lease sweep requeue it and run the same prompt twice.

Nothing here fabricates a completion (INV-06): adapter acceptance alone is not
evidence, a dry run is not a run, and a pane now hosting a different terminal
is not the member.  The ``board_seq`` a question answers to travels in the
item's ``metadata`` (the InterfaceSpec's QueueItem has no dedicated field -
M-03), so a question submitted without one falls back to the pane rule.

Amendment A-3b: completion is keyed on the daemon's ``state_change_seq``, not
on a re-derived pane-tail scan.
"""
from __future__ import annotations

import time
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Optional

from herdr_team import prompt_queue_jsonl as S
from herdr_team import store
from herdr_team.errors import HerdrTeamError
from herdr_team.ledger import RESULT_LANDED_IN_TURN, RESULT_LANDED_WORKING
from herdr_team.prompt_queue import KIND_QUESTION, PromptQueue
from herdr_team.queue_delivery import queue_for, queued_sessions

#: Board record kinds that accept an outstanding question item.
ANSWER_KINDS = ("answer", "done")
#: Delivery results whose evidence carries a sequence a later observation can pass.
SEQ_ACK_RESULTS = (RESULT_LANDED_WORKING, RESULT_LANDED_IN_TURN)


@dataclass
class AckResult:
    """One completion the ack pass recorded, with the evidence it saw."""

    member: str
    item_id: int
    reason: str
    evidence: Dict[str, Any] = field(default_factory=dict)

    def as_dict(self) -> Dict[str, Any]:
        return {"member": self.member, "id": self.item_id, "reason": self.reason,
                "evidence": dict(self.evidence)}


def _int_or_none(value: Any) -> Optional[int]:
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def board_seq_of(item: Dict[str, Any]) -> Optional[int]:
    """The board post a question item answers to, from the item or its metadata."""
    for source in (item, item.get("metadata")):
        if not isinstance(source, dict):
            continue
        value = _int_or_none(source.get("board_seq"))
        if value is not None and value > 0:
            return value
    return None


def _member_doc(doc: Dict[str, Any], name: str) -> Optional[Dict[str, Any]]:
    for member in doc.get("members") or []:
        if isinstance(member, dict) and member.get("name") == name and member.get("status") != "left":
            return member
    return None


class QueueAck:
    """Drives delivered -> completed from one daemon tick."""

    def __init__(self, daemon: Any, now: Optional[Callable[[], float]] = None) -> None:
        self.daemon = daemon
        self._now = now or time.time

    # -- one tick ----------------------------------------------------------

    def ack_tick(self, team: Any, doc: Optional[Dict[str, Any]] = None) -> List[AckResult]:
        """Complete every delivered item the evidence supports; returns the completions."""
        doc = doc if doc is not None else (team.roster or {})
        completed: List[AckResult] = []
        for session in queued_sessions(team.paths):
            q = queue_for(team.paths, doc, session=session, now=self._now)
            for item in q.list(status=S.STATUS_DELIVERED, limit=1_000_000):
                result = self._ack_one(team, doc, q, item)
                if result is not None:
                    completed.append(result)
        return completed

    def _ack_one(self, team: Any, doc: Dict[str, Any], q: PromptQueue,
                 item: Dict[str, Any]) -> Optional[AckResult]:
        item_id = int(item["id"])
        member = str(item.get("member") or "")
        if not item.get("requires_ack", True):
            return self._complete(team, q, member, item_id, None, "requires_ack=false", {})
        board_seq = board_seq_of(item)
        if item.get("kind") == KIND_QUESTION and board_seq is not None:
            return self._complete_from_board(team, q, member, item_id, board_seq)
        return self._complete_from_pane(team, doc, q, item)

    # -- evidence sources --------------------------------------------------

    def _complete_from_board(self, team: Any, q: PromptQueue, member: str,
                             item_id: int, board_seq: int) -> Optional[AckResult]:
        record = self._board_answer(team, member, board_seq)
        if record is None:
            return None   # a question waits for its answer; the lease bounds the wait
        answer = record.get("text")
        return self._complete(
            team, q, member, item_id, str(answer) if answer is not None else None,
            "board answer #{}".format(record.get("seq")),
            {"reply_to": board_seq, "answer_seq": record.get("seq"), "answer_from": record.get("from")},
        )

    def _board_answer(self, team: Any, member: str, board_seq: int) -> Optional[Dict[str, Any]]:
        """The member's first answer/done replying to ``board_seq``, or ``None``."""
        try:
            records = store.BoardStore(team.paths).read(
                since_seq=board_seq, from_name=member, include_archive=True,
            )
        except (OSError, HerdrTeamError):
            return None
        for record in records:
            if record.get("reply_to") == board_seq and record.get("kind") in ANSWER_KINDS:
                return record
        return None

    def _complete_from_pane(self, team: Any, doc: Dict[str, Any], q: PromptQueue,
                            item: Dict[str, Any]) -> Optional[AckResult]:
        evidence = item.get("delivery_evidence")
        if not isinstance(evidence, dict) or evidence.get("result") not in SEQ_ACK_RESULTS:
            return None   # a dry run or a result without a sequence is not an ack
        baseline = _int_or_none(evidence.get("seq"))
        if baseline is None:
            return None   # nothing observed to advance past
        member = str(item.get("member") or "")
        member_doc = _member_doc(doc, member)
        if member_doc is None:
            return None
        agent = self._observed_advance(team, member_doc, evidence, baseline)
        if agent is None:
            return None   # no advance seen yet, or the pane is not the member's
        seq_now = int(agent.get("state_change_seq") or 0)
        return self._complete(
            team, q, member, int(item["id"]), None,
            "state_change_seq {} -> {}".format(baseline, seq_now),
            {"baseline": baseline, "observed": seq_now,
             "status": agent.get("agent_status"), "pane": agent.get("pane_id")},
        )

    def _observed_advance(self, team: Any, member_doc: Dict[str, Any],
                          evidence: Dict[str, Any], baseline: int) -> Optional[Dict[str, Any]]:
        """The member's agent if its sequence is past ``baseline``, else ``None``.

        The polled map is free and usually current; when it is not past the
        baseline, one read of the pane itself decides - the same re-check the
        daemon does after a send. At most one delivered item per member exists
        (INV-02), so this is at most one extra ``agent.get`` per member per tick.
        """
        agent = self.daemon.agents.get(str(member_doc.get("terminal_id") or ""))
        if self._advanced(team, member_doc, agent, baseline):
            return agent
        pane = str(evidence.get("pane") or member_doc.get("pane_id") or "")
        if not pane:
            return None
        fresh = self.daemon.fresh_agent(pane)
        return fresh if self._advanced(team, member_doc, fresh, baseline) else None

    def _advanced(self, team: Any, member_doc: Dict[str, Any],
                  agent: Optional[Dict[str, Any]], baseline: int) -> bool:
        if agent is None:
            return False
        if not self.daemon._assert_roster_terminal(team, member_doc, agent):
            return False   # the pane hosts a stranger now; its sequence is not the member's
        return int(agent.get("state_change_seq") or 0) > baseline

    # -- recording ---------------------------------------------------------

    def _complete(self, team: Any, q: PromptQueue, member: str, item_id: int,
                  response: Optional[str], reason: str,
                  evidence: Dict[str, Any]) -> Optional[AckResult]:
        try:
            q.mark_completed(item_id, response)
        except HerdrTeamError as err:
            # A concurrent cancel/reopen has already moved the item; that is the
            # store's decision to make, not an ack failure to retry.
            self.daemon.log("{}: queue item {} not completed ({}): {}".format(
                team.name, item_id, err.code, err.message))
            return None
        self.daemon.log("{}: queue item {} completed for {} ({})".format(
            team.name, item_id, member, reason))
        return AckResult(member, item_id, reason, dict(evidence))


__all__ = ["QueueAck", "AckResult", "board_seq_of", "ANSWER_KINDS", "SEQ_ACK_RESULTS"]
