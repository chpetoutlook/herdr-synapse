"""MCD L4 - invalidation, failure routing and deadlock detection (W-300).

* **Stale propagation**: a node that consumes a changed artifact, or pins a
  changed fact, is stale; staleness flows to what depends on it. **Early
  cutoff**: when a stale node's rebuild yields the same digest it had, the
  propagation stops there - nothing downstream is invalidated (MCD-INV-24:
  an observation is a cache with an age).
* **Failure routing**: ``on_failure`` edges name where a failure goes
  (compensation, quarantine). No edge is a plain failure.
* **Deadlock**: a cycle in the wait-for graph is a deadlock, reported with the
  cycle, never waited on.
"""
from __future__ import annotations

from typing import Any, Callable, Dict, Iterable, List, Optional, Sequence, Set


def _edges(state: Dict[str, Any], kind: str) -> List[Dict[str, Any]]:
    return [e for e in (state.get("edges") or []) if str(e.get("type")) == kind]


def _dependants(state: Dict[str, Any]) -> Dict[str, List[str]]:
    out: Dict[str, List[str]] = {}
    for edge in (state.get("edges") or []):
        if str(edge.get("type")) in ("needs", "produces", "consumes", "depends_on_fact", "validates"):
            out.setdefault(str(edge["to"]), []).append(str(edge["from"]))
    return out


def propagate_stale(state: Dict[str, Any], changed_artifacts: Iterable[str] = (),
                    changed_facts: Optional[Dict[str, int]] = None,
                    rebuild: Optional[Callable[[str], Optional[str]]] = None) -> Set[str]:
    """The set of nodes invalidated by the changes (with the early cutoff applied).

    ``rebuild(node)`` returns the node's new digest, or None when it cannot be
    rebuilt here (then the cutoff does not apply and propagation continues).
    """
    seeds: Set[str] = set()
    artifacts = {str(a) for a in changed_artifacts}
    for edge in _edges(state, "consumes"):
        if str(edge.get("to")) in artifacts:
            seeds.add(str(edge["from"]))
    facts = {k: int(v) for k, v in (changed_facts or {}).items()}
    if facts:
        for node_id, node in (state.get("nodes") or {}).items():
            pinned = (node.get("props") or {}).get("fact_pins") or {}
            if any(str(k) in pinned and int(pinned[str(k)]) < v for k, v in facts.items()):
                seeds.add(str(node_id))
    dependants = _dependants(state)
    stale: Set[str] = set()
    queue = list(seeds)
    while queue:
        node = queue.pop()
        if node in stale:
            continue
        stale.add(node)
        if rebuild is not None:
            before = ((state.get("nodes") or {}).get(node) or {}).get("props", {}).get("digest")
            after = rebuild(node)
            if after is not None and after == before:
                continue  # early cutoff: same result, nothing downstream is invalid
        queue.extend(dependants.get(node, []))
    return stale


def route_failure(state: Dict[str, Any], failed_node: str) -> Optional[str]:
    """Where a failure goes: the first ``on_failure`` target, or None (plain failure)."""
    for edge in _edges(state, "on_failure"):
        if str(edge.get("from")) == str(failed_node):
            return str(edge.get("to"))
    return None


def find_wait_cycles(waits: Dict[str, Sequence[str]]) -> List[List[str]]:
    """Every cycle in the wait-for graph, each once (a deadlock is a cycle)."""
    cycles: List[List[str]] = []
    seen: Set[frozenset] = set()
    colour: Dict[str, int] = {}
    path: List[str] = []

    def visit(node: str) -> None:
        colour[node] = 1
        path.append(node)
        for nxt in waits.get(node, []) or []:
            nxt = str(nxt)
            if colour.get(nxt) == 1:
                cycle = path[path.index(nxt):]
                key = frozenset(cycle)
                if key not in seen:
                    seen.add(key)
                    cycles.append(cycle + [nxt])
            elif nxt not in colour:
                visit(nxt)
        path.pop()
        colour[node] = 2

    for start in list(waits):
        if start not in colour:
            visit(start)
    return cycles


def deadlocked(state: Dict[str, Any]) -> List[List[str]]:
    """Wait cycles derived from the graph's ``waits_for`` edges."""
    waits: Dict[str, List[str]] = {}
    for edge in _edges(state, "waits_for"):
        waits.setdefault(str(edge["from"]), []).append(str(edge["to"]))
    return find_wait_cycles(waits)
