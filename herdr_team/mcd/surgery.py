"""MCD L4 - surgery: the rewrite check and convex contraction (W-301).

A rewrite is a diff of the graph, and it is checked before it is accepted:

* **frozen regions** (approved plans, milestone contracts) may not change
  (MCD-INV-11);
* the **precedence plane stays acyclic** (MCD-INV-02);
* a **contraction** is only legal on a *convex* set: no path between two
  members leaves the set (MCD-INV-09). The contracted node keeps the set's
  external incoming and outgoing edges and its provides.
"""
from __future__ import annotations

from typing import Any, Dict, Iterable, List, Optional, Set

from herdr_team.mcd.events import MCDError


def _successors(state: Dict[str, Any]) -> Dict[str, Set[str]]:
    out: Dict[str, Set[str]] = {}
    for edge in state.get("edges") or []:
        out.setdefault(str(edge["from"]), set()).add(str(edge["to"]))
    return out


def _reachable(start: str, succ: Dict[str, Set[str]], limit: Set[str]) -> Set[str]:
    seen: Set[str] = set()
    stack = list(succ.get(start, []))
    while stack:
        cur = stack.pop()
        if cur in seen:
            continue
        seen.add(cur)
        stack.extend(succ.get(cur, []))
    return seen


def is_convex(state: Dict[str, Any], members: Iterable[str]) -> bool:
    """True when no path between two members passes through a non-member."""
    group = {str(m) for m in members}
    succ = _successors(state)
    for member in group:
        for reached in _reachable(member, succ, group):
            if reached in group or reached not in (state.get("nodes") or {}):
                continue
            # an outside node on the way: does it reach another member?
            if _reachable(reached, succ, group) & (group - {member}):
                return False
    return True


def _needs_cycle(edges: Iterable[Dict[str, Any]]) -> Optional[List[str]]:
    from herdr_team.mcd.writer import _needs_cycle as check
    return check(edges)


def check_rewrite(old: Dict[str, Any], new: Dict[str, Any],
                  frozen: Iterable[str] = ()) -> List[Dict[str, Any]]:
    """The rewrite violations (an empty list = accepted)."""
    out: List[Dict[str, Any]] = []
    frozen_set = {str(f) for f in frozen}
    for node_id in frozen_set:
        before = (old.get("nodes") or {}).get(node_id)
        after = (new.get("nodes") or {}).get(node_id)
        if before != after:
            out.append({"code": "R_FROZEN_CHANGED", "ids": [node_id],
                        "detail": "a frozen region changed - re-approval required"})
    cycle = _needs_cycle(new.get("edges") or [])
    if cycle:
        out.append({"code": "R_CYCLE", "ids": cycle, "detail": "the rewrite closes a needs cycle"})
    before_ids = set(old.get("nodes") or {})
    after_ids = set(new.get("nodes") or {})
    for edge in new.get("edges") or []:
        for end in ("from", "to"):
            if str(edge.get(end)) not in after_ids:
                out.append({"code": "R_DANGLING", "ids": [edge.get(end)], "detail": "edge endpoint"})
    if not before_ids <= after_ids and not (after_ids <= before_ids):
        out.append({"code": "R_MIXED", "ids": sorted(before_ids ^ after_ids)[:5],
                    "detail": "a rewrite adds and removes unrelated nodes - split it"})
    return out


def contract(state: Dict[str, Any], members: Iterable[str], new_id: str,
             new_type: str = "milestone") -> Dict[str, Any]:
    """Collapse a convex set into one node, keeping the external edges and provides."""
    group = {str(m) for m in members}
    if not group:
        raise MCDError("R_EMPTY", "nothing to contract")
    if not is_convex(state, group):
        raise MCDError("R_NOT_CONVEX", "the set is not convex - contracting it would create a cycle",
                       {"members": sorted(group)})
    nodes = {k: dict(v) for k, v in (state.get("nodes") or {}).items() if k not in group}
    provides: Set[str] = set()
    for member in group:
        provides |= {str(p) for p in ((state.get("nodes") or {}).get(member) or {}).get("provides") or []
                     if p}
    nodes[str(new_id)] = {"id": str(new_id), "type": str(new_type),
                          "provides": sorted(provides), "contracted": sorted(group)}
    edges: List[Dict[str, Any]] = []
    seen: Set[tuple] = set()
    for edge in state.get("edges") or []:
        src, dst = str(edge["from"]), str(edge["to"])
        new_src = new_id if src in group else src
        new_dst = new_id if dst in group else dst
        if new_src == new_dst:
            continue
        key = (new_src, new_dst, str(edge.get("type")))
        if key in seen:
            continue
        seen.add(key)
        edges.append({"from": new_src, "to": new_dst, "type": edge.get("type")})
    return {"nodes": nodes, "edges": edges, "status": {k: v for k, v in (state.get("status") or {}).items()
                                                       if k not in group}}
