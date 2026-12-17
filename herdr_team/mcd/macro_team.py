"""MCD L5 - the macro team: proposals, projections, facts, relay (W-303).

The macro layer proposes; it never applies real work into a team system
(seed section 4.7). This module is that interface:

* **proposal** - one typed proposal (new milestone, wire, layer, verify) with
  its team, role and reason, and its one-line board text;
* **relay targets** - the managers of the teams a proposal touches: the people
  the proposal is posted to (a manager speaks for its team across a link);
* **projection commands** - the exact commands a TEAM MANAGER runs to create
  or remove a projection stub. The stub is ``mcd:link`` labelled AND blocked,
  because a label alone does not keep it out of ``bd ready`` (measured);
* **fact record** - the macro fact node shape for a relayed fact.

Nothing here writes into a team system: the commands are for the manager.
"""
from __future__ import annotations

from typing import Any, Dict, Iterable, List, Optional

from herdr_team import store
from herdr_team.mcd import links as K

PROPOSAL_KINDS = ("new_milestone", "wire", "set_layer", "add_verify")


def proposal(kind: str, team: str, role: str, target: str, why: str,
             payload: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    if kind not in PROPOSAL_KINDS:
        raise ValueError("{} is not a proposal kind".format(kind))
    return {"kind": kind, "team": str(team), "role": str(role), "target": str(target),
            "why": str(why), "payload": dict(payload or {})}


def proposal_text(p: Dict[str, Any]) -> str:
    """One line for a board post (no newlines - a typed nudge is one line)."""
    return "MCD proposal [{kind}] for {team} ({role}): {target} - {why}".format(**p).replace("\n", " ")[:400]


def relay_targets(state: Dict[str, Any], team: str) -> List[str]:
    """The managers of one team in a federation state (the relay recipients)."""
    out: List[str] = []
    for node in (state.get("nodes") or {}).values():
        home = node.get("home") or {}
        for observation in (home.values() if isinstance(home, dict) else []):
            if str(observation.get("instance")) != str(team):
                continue
            owner = observation.get("owner")
            if owner and str(owner) not in out:
                out.append(str(owner))
    return out


def projection_commands(address: str, team: str, remove: bool = False) -> List[str]:
    """The exact commands a team manager runs for one projection stub.

    Measured: the ``mcd:link`` label alone does not exclude a bead from
    ``bd ready``; the open blocker does. So a create is: create the stub bead,
    label it, then block it on a gate the macro layer resolves.
    """
    spec = K.stub_spec(address)
    title = spec["title"].replace('"', "'")
    if remove:
        return ["bd list --label {} --json # find the stub for {}".format(K.STUB_LABEL, address),
                "# close the stub's gate, then: bd close <stub-id> --reason \"mcd link retired\""]
    return [
        "bd create \"{}\" -t task --description \"projection of {}\" --json".format(title, address),
        "bd label add <stub-id> {}".format(K.STUB_LABEL),
        "bd gate create --blocks <stub-id> --type human --reason \"mcd link: resolved by the macro layer when {} closes\"".format(address),
    ]


def fact_record(statement: str, source: str, by: str, at: Optional[str] = None) -> Dict[str, Any]:
    """The macro fact node shape (a versioned statement other nodes pin)."""
    return {"kind": "fact", "statement": str(statement), "source": str(source),
            "by": str(by), "at": at or store.now_iso(), "version": 1}


def relay_note(proposal_doc: Dict[str, Any], fact: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """The board message a relay posts: the proposal and, when given, the fact."""
    text = proposal_text(proposal_doc)
    if fact:
        text += " | fact: {} (source {})".format(fact.get("statement"), fact.get("source"))
    return {"to": [proposal_doc["team"]], "kind": "request", "text": text[:2000]}
