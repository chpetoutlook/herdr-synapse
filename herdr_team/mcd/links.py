"""MCD L1 - addresses, link rules, alias classes, mounts and stubs (W-292).

Three address forms name one home object (seed section 4.1):

    bead://<rig>/<id>        a Beads issue
    synapse://<team>/<id>   a Synapse work item (or fact)
    macro://<graph>/<id>    a node the macro overlay owns

The rules (MCD-INV-20/21):
* a link owns nothing - a ref, mount or stub has no lifecycle: it cannot be
  claimed, assigned, verified or closed; its status is observed from its target;
* one macro node per alias class (addresses that are the same unit), with a
  deterministic primary and divergence reported, never silently resolved;
* a ref's target may dangle or loop - both are DETECTED, not followed;
* a stub is a projection inside a team's system: ``mcd:link`` labelled and
  BLOCKED (a label alone does not keep it out of ``bd ready`` - measured),
  never dispatchable, claimable or closable by an agent.
"""
from __future__ import annotations

import re
from typing import Any, Dict, Iterable, List, Optional, Tuple

from herdr_team.mcd.events import MCDError

ADDRESS_RE = re.compile(r"^(bead|synapse|macro)://([A-Za-z0-9_.-]+)/([A-Za-z0-9_.-]+)$")
STUB_LABEL = "mcd:link"


def parse_address(value: str) -> Dict[str, str]:
    """``{"system", "instance", "id"}`` or ``mcd_bad_address``."""
    match = ADDRESS_RE.match(str(value or ""))
    if not match:
        raise MCDError("mcd_bad_address", "an address is bead://<rig>/<id>, synapse://<team>/<id> or macro://<graph>/<id>",
                       {"address": value})
    return {"system": match.group(1), "instance": match.group(2), "id": match.group(3)}


def format_address(system: str, instance: str, item_id: str) -> str:
    return "{}://{}/{}".format(system, instance, item_id)


class AliasClass:
    """Addresses that are one work unit. One node per class, deterministic primary."""

    def __init__(self, addresses: Iterable[str]) -> None:
        self.addresses = sorted({str(a) for a in addresses})
        if not self.addresses:
            raise MCDError("mcd_empty_alias", "an alias class needs at least one address")
        for address in self.addresses:
            parse_address(address)  # every member is valid

    @property
    def primary(self) -> str:
        """Deterministic: a macro address wins, else the sorted first."""
        macro = [a for a in self.addresses if a.startswith("macro://")]
        return macro[0] if macro else self.addresses[0]

    def merge(self, other: "AliasClass") -> "AliasClass":
        return AliasClass(set(self.addresses) | set(other.addresses))

    def divergence(self, homes: Dict[str, Dict[str, Any]]) -> List[Dict[str, Any]]:
        """Addresses in the class whose home fields disagree - reported, never resolved.

        ``homes`` maps address -> observed fields. Missing observations are skipped
        (a home that was not read is unknown, not different).
        """
        observed = [(a, homes[a]) for a in self.addresses if isinstance(homes.get(a), dict)]
        out: List[Dict[str, Any]] = []
        if len(observed) < 2:
            return out
        base_addr, base = observed[0]
        for address, fields in observed[1:]:
            diff = {k: (base.get(k), fields.get(k)) for k in set(base) | set(fields) if base.get(k) != fields.get(k)}
            if diff:
                out.append({"primary": base_addr, "other": address, "fields": diff})
        return out


def ref_node(address: str, node_id: str, props: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """A non-owning macro node pointing at one home object."""
    parse_address(address)
    return {"id": str(node_id), "type": "ref", "target": address, "props": dict(props or {}),
            "owns_work": False}


def _resolve(address: str, by_id: Dict[str, Dict[str, Any]],
             exclude: Optional[Dict[str, Any]] = None) -> Optional[Dict[str, Any]]:
    """The OTHER node an address names: a macro id, or a ref carrying that target."""
    tail = str(address).rsplit("/", 1)[-1]
    if tail in by_id and by_id[tail] is not exclude:
        return by_id[tail]
    for node in by_id.values():
        if node is exclude:
            continue
        if str(node.get("target")) == str(address):
            return node
    return None


def dangling_refs(nodes: Iterable[Dict[str, Any]], known: Optional[Iterable[str]] = None) -> List[str]:
    """Ref node ids whose target resolves neither to a node nor to a known home address."""
    nodes = [n for n in nodes if isinstance(n, dict)]
    by_id = {str(n.get("id")): n for n in nodes}
    known_set = {str(k) for k in (known or [])}
    out = []
    for node in nodes:
        if node.get("type") != "ref":
            continue
        target = str(node.get("target") or "")
        if target and target not in known_set and _resolve(target, by_id, exclude=node) is None:
            out.append(str(node.get("id")))
    return sorted(out)


def ref_loops(nodes: Iterable[Dict[str, Any]]) -> List[List[str]]:
    """Cycles among ref nodes (a ref whose address resolves back to an earlier ref).

    Returns each cycle once, as the ids in order.
    """
    by_id = {str(n.get("id")): n for n in nodes if isinstance(n, dict)}
    seen: set = set()
    cycles: List[List[str]] = []
    for start in sorted(by_id):
        if by_id[start].get("type") != "ref":
            continue
        path: List[str] = []
        cur = start
        while cur in by_id and by_id[cur].get("type") == "ref":
            if cur in path:
                cycle = path[path.index(cur):]
                key = frozenset(cycle)
                if key not in seen:
                    seen.add(key)
                    cycles.append(cycle)
                break
            path.append(cur)
            nxt = _resolve(str(by_id[cur].get("target") or ""), by_id)
            cur = str(nxt.get("id")) if nxt else ""
    return cycles


def mount(container_id: str, team: str, exports: Iterable[str]) -> Dict[str, Any]:
    """A container standing for a team composite; others see its exports."""
    return {"id": str(container_id), "type": "mount", "team": str(team),
            "exports": sorted({str(e) for e in exports}), "owns_work": False}


def stub_spec(address: str) -> Dict[str, Any]:
    """How a projection stub must be created inside a team's system.

    Measured: a ``mcd:link`` label alone does not keep a bead out of ``bd ready``;
    an open blocker does. So the spec always carries ``blocked: true``.
    """
    parsed = parse_address(address)
    return {"title": "mcd link to {}".format(address), "labels": [STUB_LABEL],
            "blocked": True, "dispatchable": False, "claimable": False, "closable_by_agent": False,
            "status_from": address, "home": parsed}


def may_own_work(node_type: str) -> bool:
    """Refs, mounts and stubs own no work (MCD-INV-21)."""
    return node_type not in ("ref", "mount")


def refuse_owning_action(node: Dict[str, Any], action: str) -> None:
    """Raise when a non-owning node is asked to be claimed, assigned, verified or closed."""
    if str(node.get("type")) in ("ref", "mount") or node.get("owns_work") is False:
        raise MCDError("mcd_link_owns_nothing",
                       "a {} node cannot be {}".format(node.get("type"), action),
                       {"node": node.get("id"), "action": action})
