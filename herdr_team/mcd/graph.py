"""MCD L0 - the graph store: the operation primitives folded over the event log.

The graph is not stored; it is the fold of the events. Every mutation is one
event (``add_node``, ``add_edge``, ``remove_edge``, ``set_status``), so the
state is reproducible from the chain and its canonical hash is stable.

Node: {"id", "type", "props"}. Edge: {"from", "to", "type", "props"}.
This is MCD-INV-10 and MCD-INV-16: derived views are never authoritative.
"""
from __future__ import annotations

import hashlib
from typing import Any, Dict, List, Optional

from herdr_team.mcd.events import EventLog, MCDError, canonical, replay


def _state() -> Dict[str, Any]:
    return {"nodes": {}, "edges": [], "status": {}}


def _fold(state: Dict[str, Any], event: Dict[str, Any]) -> None:
    op = event.get("op")
    payload = event.get("payload") or {}
    if op == "add_node":
        node = {"id": str(payload["id"]), "type": str(payload.get("type") or "task"),
                "props": dict(payload.get("props") or {})}
        state["nodes"][node["id"]] = node
    elif op == "set_node":
        node = state["nodes"].get(str(payload.get("id")))
        if node is not None:
            node["props"].update(payload.get("props") or {})
    elif op == "add_edge":
        edge = {"from": str(payload["from"]), "to": str(payload["to"]),
                "type": str(payload.get("type") or "needs"), "props": dict(payload.get("props") or {})}
        if edge not in state["edges"]:
            state["edges"].append(edge)
    elif op == "remove_edge":
        state["edges"] = [e for e in state["edges"]
                          if not (e["from"] == str(payload["from"]) and e["to"] == str(payload["to"])
                                  and e["type"] == str(payload.get("type") or "needs"))]
    elif op == "set_status":
        state["status"][str(payload["id"])] = str(payload["status"])


def state_hash(state: Dict[str, Any]) -> str:
    """Canonical hash of the folded state (order-independent for edges)."""
    doc = {"nodes": state["nodes"],
           "edges": sorted(state["edges"], key=lambda e: (e["from"], e["to"], e["type"])),
           "status": state["status"]}
    return "sha256:" + hashlib.sha256(canonical(doc)).hexdigest()


class GraphStore:
    """The macro graph of one team: mutations through the fenced event log."""

    def __init__(self, team_paths: Any) -> None:
        self.team = team_paths
        self.log = EventLog(team_paths)

    def state(self) -> Dict[str, Any]:
        self.log.verify_chain()
        return replay(self.log.read(), _fold, _state())

    def hash(self) -> str:
        return state_hash(self.state())

    def apply(self, op: str, expected_epoch: Optional[int] = None, **payload: Any) -> Dict[str, Any]:
        """One operation; the epoch fence refuses a stale writer."""
        if op in ("add_edge", "remove_edge"):
            # acyclic-by-construction at the write: a needs edge that closes a
            # cycle is refused BEFORE it is recorded (one whole-graph check).
            if op == "add_edge" and str(payload.get("type") or "needs") == "needs":
                state = self.state()
                if _reaches(state["edges"], str(payload["to"]), str(payload["from"])):
                    raise MCDError("mcd_cycle", "{} already reaches {}; the needs edge would close a cycle"
                                   .format(payload["to"], payload["from"]),
                                   {"from": payload["from"], "to": payload["to"]})
        return self.log.append(op, payload, expected_epoch=expected_epoch)


def _reaches(edges: List[Dict[str, Any]], start: str, goal: str) -> bool:
    """Does ``start`` reach ``goal`` following needs edges (from -> to)?"""
    stack, seen = [start], set()
    while stack:
        node = stack.pop()
        if node == goal:
            return True
        if node in seen:
            continue
        seen.add(node)
        stack.extend(e["to"] for e in edges if e["from"] == node and e["type"] == "needs")
    return False
