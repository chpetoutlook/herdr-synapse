"""MCD L1 - canonical hashing and the graph adapter (W-290).

One canonical form for every hash, and the adapter between the three shapes
the stack actually uses:

* the **federation graph** - a plain dict ``{"nodes": [...], "edges": [...]}``
  as ``mcd_federation.register`` returns it (the reference bundle);
* the **runtime state** - ``{"nodes": {id: node}, "edges": [...], "status": {}}``
  as the event log folds it;
* the **analyzer shape** - ``{"nodes": {id: {...type...}}, "edges": [...]}``,
  the attribute shape ``mcd_ref.Graph`` reads (``g.nodes[v]["type"]``).

Measured seam: the federation emits a dict while the analyzer expects a
``Graph`` object, so the runtime owns this one-line adapter.
"""
from __future__ import annotations

import hashlib
from typing import Any, Dict, List

from herdr_team.mcd.events import canonical


def content_hash(obj: Any) -> str:
    """``sha256:<hex>`` of the canonical JSON of ``obj`` - the one hash form."""
    return "sha256:" + hashlib.sha256(canonical(obj)).hexdigest()


def federation_to_state(graph: Dict[str, Any]) -> Dict[str, Any]:
    """The federation graph dict -> the runtime state (nodes keyed, edges kept)."""
    nodes: Dict[str, Dict[str, Any]] = {}
    for node in graph.get("nodes") or []:
        if isinstance(node, dict) and node.get("id"):
            nodes[str(node["id"])] = dict(node)
    edges = [dict(e) for e in (graph.get("edges") or []) if isinstance(e, dict) and e.get("from") and e.get("to")]
    return {"nodes": nodes, "edges": edges, "status": {}}


def state_to_analyzer(state: Dict[str, Any]) -> Dict[str, Any]:
    """The runtime state -> the shape ``mcd_ref.Graph`` reads.

    Nodes keep their attributes (``type`` is what the analyzer gates on);
    edges are normalised to ``from``/``to``/``type``.
    """
    nodes = []
    for node_id, node in (state.get("nodes") or {}).items():
        entry = dict(node)
        entry.setdefault("id", str(node_id))
        entry.setdefault("type", "task")
        props = entry.get("props") if isinstance(entry.get("props"), dict) else {}
        if "layer" in props:
            entry.setdefault("layer", props["layer"])  # the analyzer reads the top level
        nodes.append(entry)
    edges = [{"from": str(e["from"]), "to": str(e["to"]), "type": str(e.get("type") or "needs"),
              "props": dict(e.get("props") or {})} for e in (state.get("edges") or [])]
    return {"nodes": nodes, "edges": edges}


def graph_hash(state: Dict[str, Any]) -> str:
    """The canonical hash of a runtime state - order-independent for edges."""
    doc = {"nodes": state.get("nodes") or {},
           "edges": sorted(state.get("edges") or [], key=lambda e: (str(e.get("from")), str(e.get("to")), str(e.get("type")))),
           "status": state.get("status") or {}}
    return content_hash(doc)
