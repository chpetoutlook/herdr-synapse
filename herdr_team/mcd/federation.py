"""MCD L4 - the federation runtime: register, unify, mount, gap, project, diverge (W-302).

It composes existing work by reference (MCD-INV-20: one macro node per work unit,
no duplication):

* **register** takes a snapshot (``adapters``) and, per item, finds or creates one
  ref node at its address; addresses that are the same unit (an item's
  ``correlates``) join one alias class, so a bead and its work item are ONE node;
  same-system dependencies become edges with their origin recorded. Idempotent:
  the same snapshots in any order give the same graph hash.
* **link_externals** turns an external dependency into an overlay edge to the
  provider's node when it is known; an unknown provider is returned, not invented.
* **mount_team** stands a team composite inside the universal graph.
* **gap_analysis** proposes (never applies) the missing structure: a layer for a
  node that has none, a wire for an unwired requirement, a milestone for a
  cross-team need that lands on a non-milestone.
* **projection_plan** proposes the reversible projections a team's own tools
  need: a blocked stub per cross-team requirement.
* **divergence** reports alias classes whose homes disagree.
"""
from __future__ import annotations

from typing import Any, Dict, Iterable, List, Optional, Tuple

from herdr_team.mcd import links as K
from herdr_team.mcd.canonical import federation_to_state, graph_hash
from herdr_team.mcd.events import MCDError


def _addr(system: str, instance: str, item_id: str) -> str:
    return K.format_address(system, instance, item_id)


def register(state: Dict[str, Any], snapshot: Dict[str, Any]) -> Tuple[Dict[str, Any], Dict[str, Any]]:
    """Register one snapshot; returns (state, report). Idempotent and order-independent."""
    system = str(snapshot.get("system") or "beads")
    # the snapshot names the system "beads"; the address scheme is bead://
    address_system = "bead" if system == "beads" else system
    instance = str(snapshot.get("instance") or snapshot.get("team") or "team")
    nodes = state.setdefault("nodes", {})
    edges = state.setdefault("edges", [])
    by_address: Dict[str, str] = {}
    for node in nodes.values():
        props = node.get("props") if isinstance(node.get("props"), dict) else {}
        primary = node.get("target") or props.get("target")
        aliases = list(node.get("aliases") or props.get("aliases") or [])
        for address in [primary] + aliases:
            if address:
                by_address[str(address)] = str(node["id"])
    created, refreshed, aliased = [], [], []
    classes: Dict[str, K.AliasClass] = {}
    for item in snapshot.get("items") or []:
        address = _addr(address_system, instance, str(item.get("id")))
        correlates = [str(c) for c in (item.get("correlates") or [])]
        try:
            cls = K.AliasClass([address] + correlates)
        except MCDError:
            cls = K.AliasClass([address])
        node_id = next((by_address[a] for a in cls.addresses if a in by_address), None)
        observation = {"system": system, "instance": instance, "title": item.get("title"),
                       "status": item.get("status"), "owner": item.get("owner")}
        # A home object that is a CONTAINER (an epic) registers as one: its
        # children's child_of edges need a container parent (the analyzer's
        # containment rule). Every other item is a non-owning ref (MCD-INV-21).
        home_kind = {"epic": "container", "milestone": "milestone", "decision": "decision"}.get(
            str(item.get("type") or ""), "ref")
        if node_id is None:
            node_id = "n{}".format(len(nodes) + 1)
            nodes[node_id] = {"id": node_id, "type": home_kind, "target": cls.primary,
                              "aliases": cls.addresses, "home": {address: dict(observation)},
                              "props": {}}
            created.append(cls.primary)
        else:
            node = nodes[node_id]
            props = node.setdefault("props", {})
            current_aliases = list(props.get("aliases") or node.get("aliases") or [])
            merged = K.AliasClass(current_aliases + cls.addresses)
            if sorted(merged.addresses) != sorted(current_aliases):
                aliased.append(merged.primary)
            node["aliases"] = merged.addresses
            props["aliases"] = merged.addresses
            node["target"] = merged.primary
            props["target"] = merged.primary
            home = node.setdefault("home", {})
            # per-address observations: order-independent, and divergence stays visible
            home[address] = dict(observation)
            refreshed.append(node_id)
        for a in cls.addresses:
            by_address[a] = node_id
        classes[node_id] = cls
        for dep in item.get("deps") or []:
            target_address = _addr(address_system, instance, str(dep))
            edge = {"from": node_id, "to": by_address.get(target_address, target_address), "type": "needs",
                    "props": {"origins": ["{}:{}".format(system, instance)]}}
            if edge not in edges:
                edges.append(edge)
        for parent in item.get("containment") or []:
            target_address = _addr(address_system, instance, str(parent))
            edge = {"from": node_id, "to": by_address.get(target_address, target_address), "type": "child_of",
                    "props": {"origins": ["{}:{}".format(system, instance)]}}
            if edge not in edges:
                edges.append(edge)
    # resolve edges that pointed at an address registered later in this pass
    for edge in edges:
        if edge["to"] in by_address:
            edge["to"] = by_address[edge["to"]]
    # SP-1 (owner decision 2026-12-15): containment owns the ordering inside a
    # tree. A blocking edge that duplicates a child_of pair (either direction)
    # is not precedence - it is the same relation said twice, and the analyzer
    # rightly calls it a hierarchy deadlock. Drop it; the containment edge stays.
    containment_pairs = {(e["from"], e["to"]) for e in edges if e.get("type") == "child_of"}
    containment_pairs |= {(b, a) for a, b in containment_pairs}
    edges = [e for e in edges if not (e.get("type") == "needs" and (e["from"], e["to"]) in containment_pairs)]
    # A node that is a containment parent IS a container, structurally (its home
    # observation stays). Otherwise the analyzer rightly refuses the child.
    for edge in edges:
        if edge.get("type") == "child_of":
            parent = nodes.get(str(edge["to"]))
            if parent is not None and parent.get("type") == "ref":
                parent["type"] = "container"
    unique: List[Dict[str, Any]] = []
    for edge in edges:
        if edge not in unique:
            unique.append(edge)
    state["edges"] = unique
    return state, {"created": created, "refreshed": refreshed, "aliased": aliased,
                   "edges_added": len(edges)}


def link_externals(state: Dict[str, Any]) -> Tuple[Dict[str, Any], List[str]]:
    """An external dependency becomes an overlay edge when the provider is known."""
    nodes = state.get("nodes") or {}
    by_address = {}
    for node in nodes.values():
        for a in [node.get("target")] + list(node.get("aliases") or []):
            if a:
                by_address[str(a)] = str(node["id"])
    unresolved: List[str] = []
    for edge in state.get("edges") or []:
        target = str(edge.get("to"))
        if target.startswith("external:") or target not in nodes:
            if target in by_address:
                edge["to"] = by_address[target]
                edge.setdefault("props", {})["origins"] = ["overlay"]
            else:
                unresolved.append(target)
    # An unresolved external is NOT a node: keeping the edge would make the graph
    # dangle. It is reported, and the edge waits for a provider to appear.
    if unresolved:
        state["edges"] = [e for e in state.get("edges") or [] if str(e.get("to")) not in set(unresolved)]
    return state, unresolved


def mount_team(state: Dict[str, Any], team: str, exports: Iterable[str] = ()) -> Dict[str, Any]:
    nodes = state.setdefault("nodes", {})
    node_id = "mount:{}".format(team)
    nodes[node_id] = K.mount(node_id, team, exports or [n for n in nodes if str(n).startswith(team + ":")])
    return state


def gap_analysis(state: Dict[str, Any]) -> List[Dict[str, Any]]:
    """Proposals only - it never applies real work into a team system."""
    proposals: List[Dict[str, Any]] = []
    for node_id, node in (state.get("nodes") or {}).items():
        if str(node.get("type")) in ("task", "milestone", "decision", "join", "gate") and not (node.get("props") or {}).get("layer"):
            proposals.append({"kind": "set_layer", "node": node_id, "layer": "FU",
                              "why": "a work node with no layer reads as unplaced"})
    for edge in state.get("edges") or []:
        if str(edge.get("to")) not in (state.get("nodes") or {}):
            proposals.append({"kind": "wire", "from": edge.get("from"), "to": edge.get("to"),
                              "why": "a dependency points at no known node"})
    for edge in state.get("edges") or []:
        target = (state.get("nodes") or {}).get(str(edge.get("to"))) or {}
        if target and str(target.get("type")) != "milestone" and (edge.get("props") or {}).get("origins") == ["overlay"]:
            proposals.append({"kind": "new_milestone", "around": edge.get("to"),
                              "why": "a cross-team need lands on a non-milestone"})
    return proposals


def apply_proposal(state: Dict[str, Any], proposal: Dict[str, Any]) -> Dict[str, Any]:
    kind = proposal.get("kind")
    nodes = state.setdefault("nodes", {})
    if kind == "set_layer" and proposal.get("node") in nodes:
        nodes[proposal["node"]].setdefault("props", {})["layer"] = proposal.get("layer") or "FU"
    elif kind == "new_milestone" and proposal.get("around") in nodes:
        original = nodes[proposal["around"]]
        mid = "ms:{}".format(proposal["around"])
        nodes[mid] = {"id": mid, "type": "milestone", "props": {"layer": (original.get("props") or {}).get("layer") or "FU"}}
        for edge in state.get("edges") or []:
            if str(edge.get("to")) == proposal["around"] and (edge.get("props") or {}).get("origins") == ["overlay"]:
                edge["to"] = mid
    return state


def projection_plan(state: Dict[str, Any]) -> Dict[str, Any]:
    """The reversible projections a team's own tools need: blocked stubs, no writes."""
    stubs = []
    for edge in state.get("edges") or []:
        if (edge.get("props") or {}).get("origins") == ["overlay"]:
            stubs.append(K.stub_spec(str(edge["to"]) if str(edge["to"]).startswith(("bead://", "synapse://", "macro://"))
                                     else "macro://universal/{}".format(edge["to"])))
    return {"create": stubs, "remove": [], "note": "proposals only; the team system is written by its own manager"}


def divergence(state: Dict[str, Any]) -> List[Dict[str, Any]]:
    """Alias classes whose observed home fields disagree (reported, never resolved)."""
    out: List[Dict[str, Any]] = []
    for node in (state.get("nodes") or {}).values():
        home = node.get("home") or {}
        aliases = list(node.get("aliases") or [])
        if len(aliases) < 2 or not isinstance(home, dict):
            continue
        out.extend(K.AliasClass(aliases).divergence({a: home.get(a) or {} for a in aliases}))
    return out
