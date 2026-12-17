"""MCD L6 - views, queries, metrics and drift (W-304).

* **Views** zoom by contraction over the same node set: the program view
  contracts each team's subtree into its milestone, the team view is one team
  unfolded, the VCS view is the artifact lineage.
* **Queries** answer with machine-readable causes (MCD-INV-12): ``why`` names
  what holds a node, ``impact`` names what a change reaches.
* **Metrics** count the graph by a few honest buckets.
* **Drift** compares an observation against the record: a stale observation is
  ``unknown``, never "closed" (MCD-INV-24).
"""
from __future__ import annotations

from typing import Any, Dict, List, Optional

from herdr_team.mcd import scheduler as S, surgery as SG

FINAL = ("done", "verified", "closed", "cancelled")


def program_view(state: Dict[str, Any]) -> Dict[str, Any]:
    """Contract each team's subtree into its milestone (one node per team)."""
    nodes = state.get("nodes") or {}
    by_team: Dict[str, List[str]] = {}
    for node_id, node in nodes.items():
        team = str(((node.get("home") or {}) if isinstance(node.get("home"), dict) else {}) and
                   next(iter((node.get("home") or {}).values()), {}).get("instance") or "macro")
        by_team.setdefault(team, []).append(node_id)
    view = {"nodes": {}, "edges": [], "status": {}}
    mapping: Dict[str, str] = {}
    for team, group in by_team.items():
        view["nodes"][team] = {"id": team, "type": "milestone", "contracted": sorted(group)}
        for node_id in group:
            mapping[node_id] = team
    for edge in state.get("edges") or []:
        a, b = mapping.get(str(edge["from"])), mapping.get(str(edge["to"]))
        if a and b and a != b:
            item = {"from": a, "to": b, "type": edge.get("type")}
            if item not in view["edges"]:
                view["edges"].append(item)
    return view


def team_view(state: Dict[str, Any], team: str) -> Dict[str, Any]:
    """One team unfolded: its nodes, its internal edges, its boundary edges."""
    keep = set()
    for node_id, node in (state.get("nodes") or {}).items():
        home = node.get("home") if isinstance(node.get("home"), dict) else {}
        if any(str(o.get("instance")) == str(team) for o in home.values() if isinstance(o, dict)):
            keep.add(node_id)
    nodes = {k: v for k, v in (state.get("nodes") or {}).items() if k in keep}
    internal = [e for e in (state.get("edges") or []) if str(e["from"]) in keep and str(e["to"]) in keep]
    boundary = [e for e in (state.get("edges") or []) if (str(e["from"]) in keep) != (str(e["to"]) in keep)]
    return {"team": team, "nodes": nodes, "internal": internal, "boundary": boundary,
            "status": {k: v for k, v in (state.get("status") or {}).items() if k in keep}}


def vcs_view(state: Dict[str, Any]) -> Dict[str, Any]:
    """The artifact lineage: artifact nodes and the produces/consumes edges."""
    nodes = {k: v for k, v in (state.get("nodes") or {}).items() if str(v.get("type")) == "artifact"}
    edges = [e for e in (state.get("edges") or []) if str(e.get("type")) in ("produces", "consumes")]
    return {"nodes": nodes, "edges": edges}


def why(state: Dict[str, Any], node: str) -> Dict[str, Any]:
    """The machine-readable cause of a node's state."""
    status = str((state.get("status") or {}).get(node) or "open")
    closed = S._closed(state)
    needs = [e["to"] for e in (state.get("edges") or [])
             if str(e.get("from")) == node and str(e.get("type")) == "needs"]
    waiting = [d for d in needs if str(d) not in closed]
    out = {"node": node, "status": status}
    if status in FINAL:
        out.update(ready=False, cause="closed")
    elif waiting:
        out.update(ready=False, cause="waiting_on", waiting_on=waiting)
    elif status == "blocked":
        out.update(ready=False, cause="blocked")
    else:
        out.update(ready=True, cause="ready")
    return out


def impact(state: Dict[str, Any], node: str) -> Dict[str, Any]:
    """What a change to ``node`` reaches: the transitive dependants."""
    loads = S.load_scores(state)
    needs = S._needs(state)
    dependants: Dict[str, List[str]] = {}
    for dependent, targets in needs.items():
        for target in targets:
            dependants.setdefault(target, []).append(dependent)
    seen, stack = set(), list(dependants.get(node, []))
    while stack:
        cur = stack.pop()
        if cur in seen:
            continue
        seen.add(cur)
        stack.extend(dependants.get(cur, []))
    return {"node": node, "reaches": sorted(seen), "count": loads.get(node, 0)}


def metrics(state: Dict[str, Any]) -> Dict[str, Any]:
    nodes = state.get("nodes") or {}
    types: Dict[str, int] = {}
    for node in nodes.values():
        types[str(node.get("type"))] = types.get(str(node.get("type")), 0) + 1
    waits: Dict[str, List[str]] = {}
    for edge in state.get("edges") or []:
        if str(edge.get("type")) == "waits_for":
            waits.setdefault(str(edge["from"]), []).append(str(edge["to"]))
    from herdr_team.mcd import propagation as _PG
    return {"nodes": len(nodes), "edges": len(state.get("edges") or []), "by_type": types,
            "ready": len(S.ready_set(state)),
            "closed": len(S._closed(state)),
            "deadlocks": len(_PG.find_wait_cycles(waits))}


def drift(observed: Dict[str, Any], recorded: Dict[str, Any]) -> List[Dict[str, Any]]:
    """Fields where an observation disagrees with the record.

    A field that was not observed is UNKNOWN and is not reported as a difference.
    """
    out: List[Dict[str, Any]] = []
    for key, value in (observed or {}).items():
        if key not in (recorded or {}):
            continue
        if recorded[key] != value:
            out.append({"field": key, "observed": value, "recorded": recorded[key]})
    return out
