"""Operator-held gates: compose one honest ask, and answer it without inventing authority.

A team that parks on an operator-held gate (a push-wall freeze, a one-way packet
apply, a ref delete) stops asking, so the operator queue is empty and the
auto-reply has nothing to answer. This module is the bridge:

* ``classify`` reads a block reason and names a gate class;
* ``compose`` builds the structured ask body (item, gate, measured, decision,
  decision class, evidence, safe default, state digest);
* ``needs_ask`` decides whether an ask is owed yet (age and dedupe by digest);
* ``answer_text`` is the case-aware auto-reply: a reversible, verifiable ask
  gets the delegation path; an irreversible one gets the evidence required and
  the statement that only the operator may rule. It never approves.

Nothing here grants authority. It exists so the decision is visible and the
answer is honest.

Unblock Packet v2
-----------------
``work.py`` (the re-affirmation ceiling), ``cmd_work.py`` (``work rule --packet``,
``work note add --kind packet``) and ``operator_unblock_check.py`` read and
validate packets through this module: ``parse_packet``, ``validate_packet`` and
``PacketError``. The packet is a JSON object::

    {"v": 2, "item": "W-468", "team": "git",
     "ask": {"question": "...", "requested": "...", "safe_default": "stay_held"},
     "party": {"owner": "git-pm", "requester": "git-plan", "manager": "git-head"},
     "evidence": ["..."], "gate": "push_wall_freeze", "decision_class": "irreversible"}

``parse_packet`` is the quiet reading (a JSON object with ``v == 2``, else None --
it runs over every note); ``validate_packet`` is the write boundary and raises
``PacketError`` with ``packet_bad_version``, ``packet_no_question``,
``packet_no_party_map``, ``packet_bad_party``, ``packet_unknown_party``,
``packet_team_mismatch`` or ``packet_owner_not_party``.
"""
from __future__ import annotations

import hashlib
import json
from typing import Any, Dict, Iterable, List, Optional, Set

#: The board event that carries a structured operator ask.
OPERATOR_ASK_EVENT = "operator_ask"
#: Always stated on an ask and on an answer: silence is not approval.
SAFE_DEFAULT = "stay_held"
REVERSIBLE = "reversible"
IRREVERSIBLE = "irreversible"

#: Gate classes an operator may hold. ``patterns`` are matched, lower-cased,
#: against an item's block reason. A new class is a governed addition: name its
#: decision class and the evidence a manager could verify.
GATES: Dict[str, Dict[str, Any]] = {
    "push_wall_freeze": {
        "decision_class": IRREVERSIBLE,
        "patterns": ("freeze", "push wall", "push-wall", "pushwall"),
        "decision": "LIFT the freeze, or KEEP it",
        "evidence_required": ["the push dry-run output", "the freeze register read"],
        "evidence_commands": ["git push --dry-run origin <branch>", "read the freeze register"],
    },
    "packet_apply": {
        "decision_class": IRREVERSIBLE,
        "patterns": ("mint-25", "packet apply", "apply plan-", "one-way write"),
        "decision": "APPLY the packet, or HOLD it",
        "evidence_required": ["the dry-run against the corrected store", "a backup receipt"],
        "evidence_commands": ["the packet's own dry-run command", "the backup command"],
    },
    "ref_delete": {
        "decision_class": IRREVERSIBLE,
        "patterns": ("ref delete", "snapshot-ref", "update-ref -d", "snapshot cleanup"),
        "decision": "DELETE the refs, or KEEP them",
        "evidence_required": ["the pre-delete ref dump", "the surviving-ref re-walk", "the retention cutoff"],
        "evidence_commands": ["dump every doomed ref first", "re-walk the surviving refs for sole copies"],
    },
    "authority_grant": {
        "decision_class": REVERSIBLE,
        "patterns": ("operator grant", "grant authority", "designate superuser"),
        "decision": "GRANT, or REFUSE",
        "evidence_required": ["a manager's or lead's safety determination"],
        "evidence_commands": ["herdr-synapse --team <team> who --json"],
    },
}

#: ``after_ms``: how old a park must be before it earns an ask. ``ttl_ms``: how
#: long an ask stands before the same state may be asked again.
DEFAULT_CONFIG: Dict[str, float] = {"after_ms": 900000.0, "ttl_ms": 21600000.0}

#: The packet version this module reads and validates (an "Unblock Packet").
PACKET_VERSION = 2


class PacketError(ValueError):
    """An Unblock Packet that fails validation: a machine code and a human detail."""

    def __init__(self, code: str, detail: Optional[str] = None) -> None:
        super().__init__(detail or code)
        self.code = code
        self.detail = detail or code


def parse_packet(text: Any) -> Optional[Dict[str, Any]]:
    """The v2 Unblock Packet in ``text``, or None.

    ``text`` is a note body, an inline JSON string or a file's content, so this
    is deliberately strict and quiet: anything that is not a JSON object with
    ``v == 2`` is None (a prose note is not a packet), and field validation is
    ``validate_packet``'s job -- the write boundary, not this reading.
    """
    if not isinstance(text, str) or not text.strip():
        return None
    try:
        obj = json.loads(text)
    except (ValueError, TypeError):
        return None
    if not isinstance(obj, dict) or obj.get("v") != PACKET_VERSION:
        return None
    return obj


def validate_packet(packet: Any, team: Optional[str] = None, members: Any = (),
                    owner: str = "") -> None:
    """Validate a parsed packet at the write boundary; raises ``PacketError``.

    The packet must ask something (``ask.question``), name the parties it binds
    (a non-empty ``party`` map of role -> seat), and stay inside the team it is
    recorded on. Party names must resolve to a real member (or ``human``), and
    an item owner, when given, must be one of the parties.
    """
    if not isinstance(packet, dict) or packet.get("v") != PACKET_VERSION:
        raise PacketError("packet_bad_version", "an Unblock Packet is a JSON object with v=2")
    ask = packet.get("ask")
    question = ask.get("question") if isinstance(ask, dict) else None
    if not isinstance(question, str) or not question.strip():
        raise PacketError("packet_no_question", "the packet's ask.question is empty")
    party = packet.get("party")
    if not isinstance(party, dict) or not party:
        raise PacketError("packet_no_party_map", "the packet names no parties (party: {role: seat})")
    known = {str(m.get("name")) for m in members if isinstance(m, dict)} | {"human"}
    for role, seat in party.items():
        if not isinstance(seat, str) or not seat:
            raise PacketError("packet_bad_party", "party {!r} names no seat".format(role))
        if seat not in known:
            raise PacketError("packet_unknown_party", "party {!r} is {!r}, not on this team".format(role, seat))
    packet_team = packet.get("team")
    if isinstance(packet_team, str) and packet_team and team and packet_team != team:
        raise PacketError("packet_team_mismatch", "the packet is for team {!r}, not {!r}".format(packet_team, team))
    if owner and owner not in {str(s) for s in party.values()}:
        raise PacketError("packet_owner_not_party", "{} owns the item but is not in the packet's party map".format(owner))


# --------------------------------------------------------------------------
# de-stall composition (W-241): the policy, the verifier count, the nudge text

#: The operator's blanket pre-authorization, verbatim (the seed's text; the
#: terminal comma is normalised to a full stop). Quoted in every de-stall nudge.
POLICY = (
    "All recommended solution paths are approved, if safety is verified by one other manager or lead. "
    "Anything requiring an operator override requires the safety adversarial verification of 2 manager or "
    "lead in TOTAL (can be 1 manager and 1 lead, including if the manager or lead is the initiator of the "
    "override request)."
)


def required_verifiers(wait: Dict[str, Any]) -> int:
    """How many verifier names a disposition must carry.

    One for a recommended path: a manager or lead *other than* the disposer.
    Two in total for an override: the initiator may be one of them, both named.
    The wait's gate decides which class it is (``GATES[gate].decision_class``).
    """
    gate_name = (wait or {}).get("gate")
    spec = GATES.get(str(gate_name)) if gate_name else None
    return 2 if spec is not None and spec.get("decision_class") == IRREVERSIBLE else 1


def compose_de_stall(wait: Dict[str, Any], *, team: str, initiator: Optional[str] = None) -> Dict[str, Any]:
    """One de-stall nudge for one wait: the item, the measurement, the policy, the exact commands.

    It never decides anything: it names the decision, the number of verifiers the
    policy requires, and the two commands that record a disposition.
    """
    member = str(wait.get("member") or "")
    item = str(wait.get("item") or "")
    seq = (wait.get("evidence") or {}).get("seq")
    needed = required_verifiers(wait)
    override = needed == 2
    if item:
        where = "item {}".format(item)
        rule = ("herdr-synapse --team {t} work rule {item} --outcome <outcome> --status <status> "
                "--summary \"<decision> verified by <name1>{maybe2}\" --evidence \"verified by <names>\"".format(
                    t=team, item=item, maybe2=",<name2>" if override else ""))
    else:
        where = "ask #{}".format(seq if seq is not None else "?")
        rule = ("herdr-synapse --team {t} board post --to <asker> --kind answer --reply-to {seq} "
                "\"<decision> verified by <name1>{maybe2}\"".format(t=team, seq=seq, maybe2=",<name2>" if override else ""))
    lines = [
        "DE-STALL: {} waits on the operator ({}, measured: {}).".format(where, wait.get("source") or "?", wait.get("measured") or "-"),
        "POLICY (the operator's standing pre-authorization): {}".format(POLICY),
        "Needed: {}".format(
            "2 verifiers IN TOTAL (a manager or lead mix; the initiator may be one, both are named)."
            if override else
            "1 verifier besides you: a manager or lead who checks the safety of this path."),
        "Record it: {}".format(rule),
        "Not yours to judge? Say so on the board and name who should.",
    ]
    if override:
        lines.append("This is an irreversible/override-class gate: keep its recorded preconditions "
                     "(first-party evidence, a pre-action dump where one applies, and the in-the-moment yes).")
    if initiator:
        lines.append("Initiator of this request: {}.".format(initiator))
    text = "\n".join(lines)
    return {"member": member, "source": wait.get("source"), "item": item, "gate": wait.get("gate"),
            "verifiers_required": needed, "override": override, "policy": POLICY, "commands": [rule],
            "text": text, "state_digest": wait.get("state_digest") or wait_digest(wait)}


def named_verifiers(text: Any, candidates: Iterable[str]) -> List[str]:
    """The candidate names that appear in ``text`` (case-insensitive), in candidate order."""
    hay = str(text or "").lower()
    return [str(c) for c in candidates if c and str(c).lower() in hay]


def disposition_closes(wait: Dict[str, Any], record: Dict[str, Any], *,
                       candidates: Iterable[str], required: Optional[int] = None) -> bool:
    """Does ``record`` close ``wait``?

    It must be a verified record (a trusted human origin or a verified member),
    it must be the right record (a ``rule`` on the wait's item, or an answer with
    ``reply_to`` naming the wait's ask), and its text/evidence must NAME enough
    verifiers: one besides its author for a recommended path, two in total for an
    override (the initiator may be one of them).
    """
    if not isinstance(wait, dict) or not isinstance(record, dict):
        return False
    from herdr_team import identity as _identity

    origin = record.get("origin") if isinstance(record.get("origin"), dict) else {}
    if not (_identity.record_human_ok(origin) or origin.get("verified") is True):
        return False
    need = required_verifiers(wait) if required is None else int(required)
    text = " ".join([str(record.get("summary") or ""), str(record.get("text") or ""),
                     " ".join(str(e) for e in (record.get("evidence") or []))])
    named = named_verifiers(text, candidates)
    if need == 1:
        # A recommended path needs a verifier who is not the disposer.
        author = str(record.get("by") or "")
        named = [n for n in named if n != author]
    if len(named) < need:
        return False
    item = str(wait.get("item") or "")
    if item:
        return record.get("op") == "rule" and str(record.get("id") or "") == item
    seq = (wait.get("evidence") or {}).get("seq")
    return isinstance(record.get("reply_to"), int) and record["reply_to"] == seq


# --------------------------------------------------------------------------
# de-stall detectors (W-240): the four ways a member waits on the operator

WAIT_OPERATOR_ASK = "operator_ask"
WAIT_OPERATOR_GATE = "operator_gate"
WAIT_PEER_ASK_TO_HUMAN = "peer_ask_to_human"
WAIT_OPERATOR_HOLD = "operator_hold"
WAIT_SOURCES = (WAIT_OPERATOR_ASK, WAIT_OPERATOR_GATE, WAIT_PEER_ASK_TO_HUMAN, WAIT_OPERATOR_HOLD)

#: Holds that mean "a person or a decision is needed", not "the agent is busy".
#: The same set the stall escalation watches.
OPERATOR_HOLDS = frozenset({"dialog", "draft_present", "blocked"})
#: A hold younger than this is normal turn behaviour, not a stall.
OPERATOR_HOLD_AFTER_MS = 600000.0


def wait_digest(wait: Dict[str, Any]) -> str:
    """A stable key for "the same wait": member, source, item and measurement."""
    key = {k: wait.get(k) for k in ("member", "source", "item", "gate", "measured")}
    return hashlib.sha256(json.dumps(key, sort_keys=True).encode("utf-8")).hexdigest()[:16]


def detect_waits(*, items: Any = (), records: Any = (), members: Any = (),
                 cursors: Any = None, now_ms: float = 0.0,
                 hold_after_ms: float = OPERATOR_HOLD_AFTER_MS) -> List[Dict[str, Any]]:
    """The four wait sources, grouped per member, each group carrying its waits.

    Every source is isolated: a corrupt work row, board record or member is one
    skipped line, never a failed sweep (INV-DS-08). ``cursors`` is
    ``name -> (cursor_seq, seen_seqs)`` and is used for the operator's read of
    asks addressed to it. Nothing here writes; this is the read half of the
    de-stall sweep.
    """
    waits: List[Dict[str, Any]] = []

    def add(member: Any, source: str, measured: str, item: str = "", gate: Optional[str] = None,
            evidence: Optional[Dict[str, Any]] = None) -> None:
        name = str(member or "")
        if not name or name in ("human", "system"):
            return
        wait = {"member": name, "source": source, "item": item, "gate": gate,
                "measured": measured, "evidence": dict(evidence or {})}
        wait["state_digest"] = wait_digest(wait)
        waits.append(wait)

    records = list(records or ())
    try:
        hcursor, hseen = (cursors("human") if callable(cursors) else (0, set()))
    except Exception:  # noqa: BLE001 - an unreadable cursor only means "treat as unread"
        hcursor, hseen = 0, set()

    def read_by_operator(seq: Any) -> bool:
        return isinstance(seq, int) and (seq <= int(hcursor or 0) or seq in (hseen or set()))

    # 1 and 3. a member's ask addressed to the operator: unread belongs to the
    # read ladder (3), read-but-unanswered to the open-ask lane (1). One wait,
    # never both, so the two sources cannot double count. A retracted ask is no
    # wait at all.
    try:
        from herdr_team import asks as _asks

        retracted = {r.get("retracts") for r in records
                     if isinstance(r, dict) and isinstance(r.get("retracts"), int)}
        for rec in records:
            if not isinstance(rec, dict) or not _asks.is_ask(rec):
                continue
            if rec.get("seq") in retracted:
                continue
            if "human" not in [t for t in (rec.get("to") or []) if isinstance(t, str)]:
                continue
            seq = rec.get("seq")
            if read_by_operator(seq):
                add(rec.get("from"), WAIT_OPERATOR_ASK,
                    "ask #{} ({}) was read and not answered".format(seq, rec.get("kind")),
                    evidence={"seq": seq, "kind": rec.get("kind")})
            else:
                add(rec.get("from"), WAIT_PEER_ASK_TO_HUMAN,
                    "ask #{} to the operator is unread".format(seq), evidence={"seq": seq})
    except Exception:  # noqa: BLE001 - one source must not stop the sweep
        pass
    # 2. a blocked item parked on an operator-held gate
    for item in (items.values() if isinstance(items, dict) else items or ()):
        try:
            if str(getattr(item, "status", "")) in ("done", "cancelled"):
                continue
            reason = str(getattr(item, "block_reason", "") or "")
            gate_name = classify(reason)
            if gate_name is not None:
                add(getattr(item, "owner", None), WAIT_OPERATOR_GATE, reason[:200],
                    item=str(getattr(item, "id", "")), gate=gate_name)
        except Exception:  # noqa: BLE001
            continue
    # 4. a member held on a person-shaped hold for too long
    for member in members or ():
        try:
            if not isinstance(member, dict):
                continue
            hold = str(member.get("hold") or "")
            if hold not in OPERATOR_HOLDS:
                continue
            since = member.get("hold_since_ms")
            if since is not None and now_ms - float(since) < hold_after_ms:
                continue
            add(member.get("name"), WAIT_OPERATOR_HOLD,
                "held on {} for {:.0f} min".format(hold, ((now_ms - float(since)) if since is not None else 0.0) / 60000.0),
                evidence={"hold": hold, "since_ms": since})
        except Exception:  # noqa: BLE001
            continue
    grouped: Dict[str, List[Dict[str, Any]]] = {}
    for wait in waits:
        grouped.setdefault(wait["member"], []).append(wait)
    out: List[Dict[str, Any]] = []
    for name in sorted(grouped):
        group = sorted(grouped[name], key=lambda w: (w["source"], w["item"], w["state_digest"]))
        out.append({"member": name, "waits": group,
                    "state_digest": hashlib.sha256("|".join(w["state_digest"] for w in group).encode("utf-8")).hexdigest()[:16]})
    return out


def config_of(raw: Any) -> Dict[str, float]:
    """The operator-ask config from a team's ``config.operator_ask``, defaults kept."""
    out = dict(DEFAULT_CONFIG)
    if isinstance(raw, dict):
        for key in ("after_ms", "ttl_ms"):
            value = raw.get(key)
            if isinstance(value, (int, float)) and not isinstance(value, bool) and value >= 0:
                out[key] = float(value)
    return out


def classify(text: Any) -> Optional[str]:
    """The gate class a block reason names, or None. First matching class wins, in GATES order."""
    hay = str(text or "").lower()
    if not hay:
        return None
    for gate_name, spec in GATES.items():
        if any(pattern in hay for pattern in spec["patterns"]):
            return gate_name
    return None


def state_digest(body: Dict[str, Any]) -> str:
    """A stable key for "the same park": item, gate, measurement and decision class."""
    key = {k: body.get(k) for k in ("item", "gate", "measured", "decision_class")}
    return hashlib.sha256(json.dumps(key, sort_keys=True).encode("utf-8")).hexdigest()[:16]


def compose(item_id: str, team: str, gate_name: str, measured: str, now_iso: str) -> Dict[str, Any]:
    """The structured body of one operator ask."""
    spec = GATES[gate_name]
    body: Dict[str, Any] = {
        "item": "{}/{}".format(team, item_id),
        "gate": gate_name,
        "measured": measured,
        "decision": spec["decision"],
        "decision_class": spec["decision_class"],
        "evidence_required": list(spec["evidence_required"]),
        "evidence_commands": list(spec["evidence_commands"]),
        "safe_default": SAFE_DEFAULT,
        "composed_at": now_iso,
    }
    body["state_digest"] = state_digest(body)
    return body


def ask_of(record: Any) -> Optional[Dict[str, Any]]:
    """The structured body carried by a record, if it has one."""
    if not isinstance(record, dict):
        return None
    body = record.get("operator_ask")
    if isinstance(body, dict) and body.get("item") and body.get("gate"):
        return body
    return None


def open_ask_digests(records: Iterable[Dict[str, Any]]) -> Set[str]:
    """Digests of operator asks on a board that nothing has answered or retracted."""
    asked: Dict[int, Optional[str]] = {}
    closed: Set[int] = set()
    for record in records:
        if not isinstance(record, dict):
            continue
        seq = record.get("seq")
        if record.get("event") == OPERATOR_ASK_EVENT:
            body = ask_of(record)
            if body is not None and isinstance(seq, int):
                asked[seq] = body.get("state_digest")
        reply = record.get("reply_to")
        if isinstance(reply, int) and reply in asked:
            closed.add(reply)
        retracts = record.get("retracts")
        if isinstance(retracts, int):
            closed.add(retracts)
    return {digest for seq, digest in asked.items() if seq not in closed and digest}


def needs_ask(body: Dict[str, Any], open_digests: Iterable[str], now_ms: float,
              blocked_since_ms: Optional[float], config: Optional[Dict[str, float]] = None) -> bool:
    """Owe an ask? Old enough, and this exact state is not already open."""
    cfg = config_of(config)
    if blocked_since_ms is not None and now_ms - blocked_since_ms < cfg["after_ms"]:
        return False
    return body.get("state_digest") not in set(open_digests or ())


def render(body: Dict[str, Any]) -> str:
    """The ask as the operator reads it: item, gate, measurement, decision, evidence, default."""
    return ("[operator decision needed] {item}\n"
            "gate: {gate} ({decision_class})\n"
            "measured: {measured}\n"
            "decision requested: {decision}\n"
            "evidence a manager can verify: {evidence}\n"
            "safe default: STAY HELD (no answer is not an approval)").format(
                item=body.get("item") or "?", gate=body.get("gate") or "?",
                decision_class=body.get("decision_class") or "?",
                measured=body.get("measured") or "-", decision=body.get("decision") or "-",
                evidence="; ".join(body.get("evidence_required") or []) or "-")


def answer_text(record: Dict[str, Any], lead: str = "team-lead") -> str:
    """The auto-reply: item-specific, case-aware, and never an approval it cannot give."""
    seq = record.get("seq")
    body = ask_of(record)
    if body is None:
        # A member's ask without the structured body: state the delegation path and ask
        # for the specific decision instead of hardcoding an adversarial dialogue.
        return ("AUTO-REPLY (operator): your message #{} was received. Under the standing operator "
                "delegation a recommended solution path may proceed when a manager or lead verifies it safe; "
                "converge with {} (the lead) and post the exact decision you need with its evidence. This reply "
                "carries no grant and cannot approve an irreversible step.".format(seq, lead))
    evidence = "; ".join(body.get("evidence_required") or []) or "-"
    commands = " ;; ".join(body.get("evidence_commands") or []) or "-"
    if body.get("decision_class") == IRREVERSIBLE:
        head = ("AUTO-REPLY (operator): decision needed on {} -- {} is the OPERATOR'S decision and I am NOT "
                "approving it. This reply carries no authority for an irreversible or fleet-wide step.").format(
                    body.get("item") or "?", body.get("decision") or "the decision")
    else:
        head = ("AUTO-REPLY (operator): decision needed on {} -- {} may proceed by delegation -- a manager or "
                "lead must verify it safe with the evidence below, and the record must name the verifier.").format(
                    body.get("item") or "?", body.get("decision") or "the decision")
    return ("{}\n\nevidence required: {}\nevidence commands: {}\n\n"
            "Post the measurement first; if it is green and the step is reversible, a manager or lead may clear it. "
            "If it is irreversible, only the operator rules.\n\n"
            "safe default: STAY HELD -- no answer is not an approval.").format(head, evidence, commands)


# --------------------------------------------------------------------------
# verifier eligibility (operator ruling 2026-12-13)
#
# "Anyone can verify as long as they are not the one who constructed the
# thing" - the discriminator is the SEAT, not the role: two seats in one role
# are different people, and one seat under two names is the same person.
# Experience with the thing constructed is a PREFERENCE (who to pick), never
# a gate (who may).

def same_principal(a: Optional[Dict[str, Any]], b: Optional[Dict[str, Any]]) -> bool:
    """Are these two roster rows the same seat, whatever their names say?

    The identity facts: the principal id, the terminal, and the rename history
    (a name in the other's ``previous_names`` is the same seat under an old
    name). Role is not consulted.
    """
    if not a or not b:
        return False
    for key in ("principal_id", "terminal_id"):
        if a.get(key) and a.get(key) == b.get(key):
            return True
    names_a = {a.get("name")} | {p.get("name") for p in a.get("previous_names") or [] if isinstance(p, dict)}
    names_b = {b.get("name")} | {p.get("name") for p in b.get("previous_names") or [] if isinstance(p, dict)}
    return bool((names_a & names_b) - {None})


def verifier_experience(member: Optional[Dict[str, Any]], owner: Optional[Dict[str, Any]]) -> int:
    """A preference score for a verifier: higher is better. Never a gate."""
    if not member:
        return 0
    owner_role = str((owner or {}).get("role") or "")
    score = 0
    if owner_role and str(member.get("role")) == owner_role:
        score += 1
    if owner_role and any(isinstance(p, dict) and p.get("role") == owner_role
                          for p in member.get("previous_roles") or []):
        score += 2
    if member.get("manager") or str(member.get("role")) in ("lead", "plan", "manager", "supervisor", "advisor"):
        score += 1
    return score


def rank_verifiers(candidates: Iterable[Dict[str, Any]], owner: Optional[Dict[str, Any]],
                   author: Optional[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Eligible verifiers (not the constructor), best-experienced first."""
    eligible = [m for m in candidates
                if not same_principal(m, owner) and not same_principal(m, author)]
    return sorted(eligible, key=lambda m: (-verifier_experience(m, owner), str(m.get("name"))))
