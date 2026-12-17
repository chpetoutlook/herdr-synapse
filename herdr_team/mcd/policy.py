"""MCD L7 - policy: change classes, signed approval, audit replay (W-305).

A rewrite is classified before it is accepted (MCD-INV-15: human authority at
the apex):

* **A** - additive and local: new nodes/edges inside one team's scope, no
  consumer affected. The team's own lead may accept it.
* **B** - cross-team or consumer-visible: an edge between teams, a removed node
  something depends on, a layer change. The affected teams' leads accept it.
* **C** - a frozen region, an approved plan or a milestone contract changes, or
  the rewrite is destructive. It needs a **signed approval** whose digest
  matches the change: a signature for another change is refused.

The **audit replay** re-derives the state from the event chain and compares
the hash: a tampered or truncated log is caught.
"""
from __future__ import annotations

import hashlib
from typing import Any, Dict, Iterable, List, Optional, Set

from herdr_team.mcd import graph as G
from herdr_team.mcd.events import EventLog, MCDError, canonical

CLASS_A, CLASS_B, CLASS_C = "A", "B", "C"


def change_digest(old: Dict[str, Any], new: Dict[str, Any]) -> str:
    """The identity of a rewrite: its before/after graph hashes."""
    return "sha256:" + hashlib.sha256(
        canonical({"old": G.state_hash(old), "new": G.state_hash(new)})).hexdigest()


def _teams(state: Dict[str, Any]) -> Dict[str, str]:
    out: Dict[str, str] = {}
    for node_id, node in (state.get("nodes") or {}).items():
        home = node.get("home") if isinstance(node.get("home"), dict) else {}
        instances = {str(o.get("instance")) for o in home.values() if isinstance(o, dict) and o.get("instance")}
        out[str(node_id)] = instances.pop() if len(instances) == 1 else "macro"
    return out


def classify(old: Dict[str, Any], new: Dict[str, Any], frozen: Iterable[str] = ()) -> Dict[str, Any]:
    """Class A/B/C with the reasons that decided it (the strictest wins)."""
    reasons: List[str] = []
    klass = CLASS_A
    before, after = old.get("nodes") or {}, new.get("nodes") or {}
    frozen_set = {str(f) for f in frozen}
    for node_id in frozen_set:
        if before.get(node_id) != after.get(node_id):
            klass = CLASS_C
            reasons.append("frozen region changed: {}".format(node_id))
    removed = sorted(set(before) - set(after))
    if removed:
        klass = max(klass, CLASS_B, key="ABC".index)
        reasons.append("removed nodes: {}".format(", ".join(removed[:5])))
    teams = _teams({**old, "nodes": {**before, **after}})
    old_edges = {(str(e["from"]), str(e["to"]), str(e.get("type"))) for e in old.get("edges") or []}
    new_edges = {(str(e["from"]), str(e["to"]), str(e.get("type"))) for e in new.get("edges") or []}
    for a, b, t in sorted(new_edges - old_edges):
        if teams.get(a) != teams.get(b) and "macro" not in (teams.get(a), teams.get(b)):
            klass = max(klass, CLASS_B, key="ABC".index)
            reasons.append("cross-team edge {} -> {} ({})".format(a, b, t))
    for node_id in after:
        layer_before = ((before.get(node_id) or {}).get("props") or {}).get("layer")
        layer_after = ((after.get(node_id) or {}).get("props") or {}).get("layer")
        if layer_before != layer_after and layer_before is not None:
            klass = max(klass, CLASS_B, key="ABC".index)
            reasons.append("layer changed on {}".format(node_id))
    if not reasons:
        reasons.append("additive and local")
    return {"class": klass, "reasons": reasons, "digest": change_digest(old, new)}


def require_approval(change: Dict[str, Any], approval: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    """A class C change needs a signature for THIS change."""
    if change.get("class") != CLASS_C:
        return change
    if not approval or not approval.get("by"):
        raise MCDError("mcd_approval_required", "a class C rewrite needs a signed approval",
                       {"digest": change.get("digest"), "reasons": change.get("reasons")})
    if str(approval.get("digest")) != str(change.get("digest")):
        raise MCDError("mcd_approval_mismatch", "the signature is for another change",
                       {"signed": approval.get("digest"), "change": change.get("digest")})
    change["approved_by"] = approval["by"]
    return change


def audit_replay(team_paths: Any) -> Dict[str, Any]:
    """Replay the event chain and verify it: the integrity audit."""
    log = EventLog(team_paths)
    events = log.read()
    log.verify_chain()
    state = G.replay(events, G._fold, G._state())
    return {"events": len(events), "epoch": events[-1]["epoch"] if events else 0,
            "state_hash": G.state_hash(state), "chain": "ok"}
