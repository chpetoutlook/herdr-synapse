"""``QueueDelivery``: the daemon side of the prompt queue (P1).

The queue itself (ordering, the per-member cap, idempotency, expiry) lives in
:mod:`herdr_team.prompt_queue`.  This module is the one place that takes a
queue item out of the store and puts it into a member's pane - once per daemon
tick, per team, per queue session.

Amendment A-2: it wraps the daemon's real delivery primitive
(``Daemon.deliver_line``, the Herdr ``agent.prompt`` JSON-RPC call) rather than
inventing shell commands, and maps the daemon's real ``RESULT_*`` codes into
queue evidence:

=====================================  =====================================
``RESULT_LANDED_WORKING`` /            delivered: ``mark_delivered`` with the
``RESULT_LANDED_IN_TURN`` /            daemon's evidence (never
``RESULT_DRY``                         ``mark_completed`` - that needs an
                                       observed ack, amendment A-3)
``RESULT_TRANSIENT`` /                 not delivered, ``fail(retry=True)``
``RESULT_HUNG`` /                      (pane unreachable, a busy prompt line,
``RESULT_NOT_SUBMITTED`` /             a restart blip)
``RESULT_REFUSED``
``RESULT_WRONG_OCCUPANT``              not delivered, ``fail(retry=False)``:
                                       the pane is not the roster's terminal,
                                       so a retry would type into a stranger
=====================================  =====================================

Idle gating mirrors the design (InterfaceSpec §5): a member is offered an item
only when Herdr reports it ``idle``/``done``; an ``interrupt=true`` item may go
into a working turn only for a kind the gate allows interrupts for and only
outside the interrupt cooldown.

One eligible item per member per tick (INV-02: the cap is the queue's, the tick
just honours it by asking one item at a time).  The lease sweep runs first so a
delivered-but-unacked item whose lease passed is requeued or dead-lettered
before selection (PRF F-01 - the sweep itself lives in ``PromptQueue``, and
here it is simply on the tick's path).
"""
from __future__ import annotations

import time
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Optional

from herdr_team import gate
from herdr_team import prompt_queue_jsonl as S
from herdr_team.ledger import (
    RESULT_DRY,
    RESULT_HUNG,
    RESULT_LANDED_IN_TURN,
    RESULT_LANDED_WORKING,
    RESULT_NOT_SUBMITTED,
    RESULT_REFUSED,
    RESULT_TRANSIENT,
    RESULT_WRONG_OCCUPANT,
)
from herdr_team.prompt_queue import PromptQueue

#: Results that mean the text reached the member's pane.
DELIVERED_RESULTS = (RESULT_LANDED_WORKING, RESULT_LANDED_IN_TURN, RESULT_DRY)
#: Results after which retrying is pointless: the occupant is not the roster's.
FAIL_CLOSED_RESULTS = (RESULT_WRONG_OCCUPANT,)
#: Everything else the daemon can return is worth another attempt later.
RETRYABLE_RESULTS = (RESULT_TRANSIENT, RESULT_HUNG, RESULT_NOT_SUBMITTED, RESULT_REFUSED)


@dataclass
class DeliveryResult:
    """What one push did, for the caller's log and the tests."""

    member: str
    item_id: int
    result: str
    delivered: bool
    evidence: Dict[str, Any] = field(default_factory=dict)

    def as_dict(self) -> Dict[str, Any]:
        return {"member": self.member, "id": self.item_id, "result": self.result,
                "delivered": self.delivered, "evidence": dict(self.evidence)}


def queue_for(team_paths: Any, doc: Dict[str, Any], *, session: Optional[str] = None,
              now: Optional[Callable[[], float]] = None) -> PromptQueue:
    """A queue over ``team_paths`` with the team's ``config.queue`` tunables applied."""
    config = doc.get("config") if isinstance(doc.get("config"), dict) else {}
    queue_cfg = config.get("queue") if isinstance(config.get("queue"), dict) else {}
    return PromptQueue(
        team_paths,
        lease_s=int(queue_cfg.get("lease_s", 300)),
        ttl_s=int(queue_cfg.get("ttl_s", 86400)),
        max_retries=int(queue_cfg.get("max_retries", 3)),
        session=session,
        now=now,
    )


def queued_sessions(team_paths: Any) -> List[str]:
    """Every queue session with at least one item, plus ``"default"``.

    Items are session-scoped (INV-08), but the daemon is the session's sole
    deliverer: draining only ``"default"`` would strand every item filed under
    any other queue session.  Enumerating the sessions present in the store
    keeps the isolation - each item is still only offered to its own session's
    members - without losing delivery.
    """
    sessions = {S.DEFAULT_SESSION}
    for item in S.load(team_paths).items.values():
        session = item.get("session")
        if isinstance(session, str) and session:
            sessions.add(session)
    return sorted(sessions)


class QueueDelivery:
    """Drives the queue from one daemon tick: select, gate, push, record."""

    def __init__(self, daemon: Any, now: Optional[Callable[[], float]] = None) -> None:
        self.daemon = daemon
        #: Wall clock for the queue's dates/leases; the daemon's monotonic clock
        #: is for intervals, not for timestamps that outlive the process.
        self._now = now or time.time

    # -- one tick ----------------------------------------------------------

    def delivery_tick(self, team: Any, doc: Optional[Dict[str, Any]] = None) -> List[DeliveryResult]:
        """Run one delivery pass for ``team``; returns one result per push."""
        doc = doc if doc is not None else (team.roster or {})
        out: List[DeliveryResult] = []
        for session in queued_sessions(team.paths):
            out.extend(self._tick_session(team, doc, session))
        return out

    def _tick_session(self, team: Any, doc: Dict[str, Any], session: str) -> List[DeliveryResult]:
        q = queue_for(team.paths, doc, session=session, now=self._now)
        # Expiry before selection: a member stuck behind an expired lease must be
        # able to make progress in this same pass (INV-05, PRF F-01).
        q.sweep_expired()
        results: List[DeliveryResult] = []
        for member in self._members(doc):
            name = str(member.get("name"))
            agent = self._agent_for(member)
            if agent is None:
                # No live agent on this member's pane: nothing to push to, and
                # claiming would hold the member's one slot against nobody.
                continue
            item = self._peek(q, name)
            if item is None:
                continue
            if not self._may_deliver(team, member, agent, item):
                continue
            result = self.push(team, member, item, agent=agent, session=session, doc=doc)
            results.append(result)
        return results

    # -- selection ---------------------------------------------------------

    def _members(self, doc: Dict[str, Any]) -> List[Dict[str, Any]]:
        members = doc.get("members") if isinstance(doc.get("members"), list) else []
        return [m for m in members
                if isinstance(m, dict)
                and m.get("kind") != "human"
                and m.get("name") != "human"
                and m.get("status") != "left"]

    def _agent_for(self, member: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        """The member's agent, or ``None`` when its pane has none.

        ``cached=True`` because this is the one read whose answer only decides
        *whether to try*: ``None`` skips the member for this tick -- the item
        stays pending, nothing is failed. It is asked once per member per tick,
        which is what made a roomful of absent panes cost ~16 requests a second
        indefinitely (PANE-RENAME-20261209-02). ``Daemon.fresh_agent`` records
        every miss whatever the flag, and drops it the moment a listing shows
        the agent back, so a member whose agent just started is picked up on
        the next poll.

        The delivery is unaffected either way: an agent that exists is never
        cached, so the record the push hands to ``deliver_line`` is a live read
        every time; only the "no agent" answer is throttled, and on that path
        the queue skips the member instead of failing it.
        """
        agent = self.daemon.agents.get(str(member.get("terminal_id") or ""))
        if agent is None and member.get("pane_id"):
            agent = self.daemon.fresh_agent(str(member.get("pane_id")), cached=True)
        return agent

    def _peek(self, q: PromptQueue, member: str) -> Optional[Dict[str, Any]]:
        """The member's next item *without* claiming it (the gate decides first).

        Ordering and the per-member cap are the queue's own rules, read through
        its public surface: ``list`` returns pending items in dispatch order,
        ``status`` says whether this member already holds an outstanding one.
        """
        summary = q.status(member=member)
        if summary["paused"]:
            return None
        if summary["in_flight"] or summary["delivered"]:
            return None   # cap = 1 (INV-02)
        for item in q.list(status=S.STATUS_PENDING, limit=1_000_000):
            if item.get("member") in (None, member):
                return dict(item)
        return None

    def _may_deliver(self, team: Any, member: Dict[str, Any], agent: Dict[str, Any],
                     item: Dict[str, Any]) -> bool:
        status = str(agent.get("agent_status") or "")
        if status in gate.IDLE_STATUSES:
            return True
        if not item.get("interrupt"):
            return False
        return self._interrupt_armed(team, member, item)

    def _interrupt_armed(self, team: Any, member: Dict[str, Any], item: Dict[str, Any]) -> bool:
        """Interrupts follow the board's rule: allowed kind, sender out of cooldown."""
        cfg = getattr(team, "gate_config", None) or gate.DEFAULT_CONFIG
        if str(member.get("kind")) not in cfg.interrupt_kinds:
            return False
        sender = str(item.get("origin") or "queue")
        target = str(member.get("name"))
        last = (getattr(team, "interrupts_sent", {}) or {}).get((sender, target))
        if last is None:
            return True
        return (self.daemon.now_ms() - last) >= float(cfg.interrupt_cooldown_ms)

    # -- push --------------------------------------------------------------

    def push(self, team: Any, member: Dict[str, Any], item: Dict[str, Any], *,
             agent: Optional[Dict[str, Any]] = None, session: Optional[str] = None,
             doc: Optional[Dict[str, Any]] = None) -> DeliveryResult:
        """Claim one item and type it into the member's pane; record the outcome."""
        name = str(member.get("name"))
        q = queue_for(team.paths, doc if doc is not None else (team.roster or {}),
                      session=session, now=self._now)
        agent = agent if agent is not None else self._agent_for(member)
        item_id = int(item["id"])
        if agent is None:
            return self._fail_closed(q, team, name, item_id, RESULT_WRONG_OCCUPANT,
                                     {"note": "no live agent behind the member's pane"})
        if not self.daemon._assert_roster_terminal(team, member, agent):
            return self._fail_closed(q, team, name, item_id, RESULT_WRONG_OCCUPANT,
                                     {"note": "the pane is not the roster's terminal"})
        pane = str(agent.get("pane_id") or member.get("pane_id") or "")
        gate_seq = int(agent.get("state_change_seq") or 0)

        claimed = q.next_for_member(name)
        if claimed is None:
            # Lost the race to another caller (the cap was taken between peek and
            # claim): nothing was typed, nothing to record.
            return DeliveryResult(name, item_id, "skipped", False, {"note": "no longer eligible"})

        result, details = self.daemon.deliver_line(
            team, member, str(item.get("prompt") or ""), gate_seq,
            pane_id=pane, in_turn=bool(item.get("interrupt")),
        )
        evidence = {"adapter": "daemon.deliver_line", "pane": pane, "result": result}
        evidence.update(details or {})
        if result in DELIVERED_RESULTS:
            q.mark_delivered(item_id, evidence, assigned_pane=pane)
            self.daemon.log("{}: queue item {} delivered to {} ({})".format(team.name, item_id, name, result))
            return DeliveryResult(name, item_id, result, True, evidence)
        if result in FAIL_CLOSED_RESULTS:
            return self._fail_closed(q, team, name, item_id, result, evidence)
        # Anything else: retry through the queue's own budget.
        error = "delivery failed: {}{}".format(result, ": " + str(details.get("note")) if details.get("note") else "")
        q.fail(item_id, error, retry=True)
        self.daemon.log("{}: queue item {} to {} not delivered ({}): {}".format(team.name, item_id, name, result, error))
        return DeliveryResult(name, item_id, result, False, evidence)

    def _fail_closed(self, q: PromptQueue, team: Any, member: str, item_id: int,
                     result: str, evidence: Dict[str, Any]) -> DeliveryResult:
        # A wrong occupant is found before the claim: the item is still pending,
        # and the store only dead-letters from in_flight/delivered. Use the
        # dead-letter transition (the one TTL expiry uses) so no attempt is
        # spent on a pane that was checked and refused, and the refusal is a
        # recorded, visible terminal state.
        reason = "delivery failed: {}".format(result)
        current = q.get(item_id)
        if current is not None and current["status"] == S.STATUS_PENDING:
            q.dead_letter(item_id, reason)
        else:
            q.fail(item_id, reason, retry=False)
        self.daemon.log("{}: queue item {} to {} failed closed ({})".format(team.name, item_id, member, result))
        return DeliveryResult(member, item_id, result, False, evidence)


__all__ = ["QueueDelivery", "DeliveryResult", "queue_for", "queued_sessions",
           "DELIVERED_RESULTS", "FAIL_CLOSED_RESULTS", "RETRYABLE_RESULTS"]
