"""MCD L1 - the writer service: one batch, one cycle check, all or nothing (W-293).

A batch of operations is validated against the WHOLE graph before anything is
written, then appended in one locked span:

* every node/edge type is in the registry (MCD-INV-03);
* an edge names existing nodes;
* the precedence plane stays acyclic - checked once over the whole simulated
  graph, not per edge (the per-edge check cannot finish on molecule-sized
  graphs; the embedder runs one whole-graph check before commit - the Beads
  Go package note the seed records);
* the epoch fence refuses a writer that read an older chain.

A refused batch writes nothing: the log length is unchanged.
"""
from __future__ import annotations

import copy
from typing import Any, Dict, Iterable, List, Optional

from herdr_team import store
from herdr_team.mcd import graph as G, types as T
from herdr_team.mcd.events import EventLog, MCDError, canonical, event_hash, mcd_dir, replay


def _needs_cycle(edges: Iterable[Dict[str, Any]]) -> Optional[List[str]]:
    """A cycle among ``needs`` edges as a path, or None (three-colour DFS)."""
    adj: Dict[str, List[str]] = {}
    for edge in edges:
        if edge.get("type") == "needs":
            adj.setdefault(str(edge["from"]), []).append(str(edge["to"]))
    colour: Dict[str, int] = {}
    stack: List[str] = []

    def visit(node: str) -> Optional[List[str]]:
        colour[node] = 1  # grey
        stack.append(node)
        for nxt in adj.get(node, []):
            if colour.get(nxt) == 1:
                return stack[stack.index(nxt):] + [nxt]
            if nxt not in colour:
                found = visit(nxt)
                if found:
                    return found
        stack.pop()
        colour[node] = 2  # black
        return None

    for start in list(adj):
        if start not in colour:
            found = visit(start)
            if found:
                return found
    return None


class Writer:
    """The only mutation surface of the macro graph."""

    def __init__(self, team_paths: Any) -> None:
        self.team = team_paths
        self.log = EventLog(team_paths)

    def _validate(self, state: Dict[str, Any], op: str, payload: Dict[str, Any]) -> None:
        if op == "add_node":
            T.validate_node_type(str(payload.get("type") or "task"))
            if str(payload.get("id")) in state["nodes"]:
                raise MCDError("mcd_node_exists", "{} is already a node".format(payload.get("id")))
        elif op == "add_edge":
            T.validate_edge_type(str(payload.get("type") or "needs"))
            for end in ("from", "to"):
                if str(payload.get(end)) not in state["nodes"]:
                    raise MCDError("mcd_node_missing",
                                   "edge {} names no node {}".format(op, payload.get(end)),
                                   {"node": payload.get(end)})
        elif op == "set_status":
            if str(payload.get("id")) not in state["nodes"]:
                raise MCDError("mcd_node_missing", "no node {}".format(payload.get("id")))
        elif op in ("remove_edge", "set_node"):
            pass
        else:
            raise MCDError("mcd_unknown_op", "{} is not an operation".format(op))

    def apply_batch(self, operations: List[Dict[str, Any]],
                    expected_epoch: Optional[int] = None) -> List[Dict[str, Any]]:
        """Validate the whole batch, then append it atomically under the fence.

        ``operations`` is ``[{"op": "add_node", "id": ..., ...}, ...]``. Returns
        the stored events. Raises (with nothing written) on any refusal.
        """
        with store.team_lock(self.team):
            epoch, prev = self.log.head()
            if expected_epoch is not None and int(expected_epoch) != epoch:
                raise MCDError("epoch_fenced",
                               "the log is at epoch {}; this writer expected {}".format(epoch, expected_epoch),
                               {"current": epoch, "expected": expected_epoch})
            state = replay(self.log.read(), G._fold, G._state())
            simulated = copy.deepcopy(state)
            for operation in operations:
                op = str(operation.get("op") or "")
                payload = {k: v for k, v in operation.items() if k != "op"}
                self._validate(simulated, op, payload)
                G._fold(simulated, {"op": op, "payload": payload})
            cycle = _needs_cycle(simulated["edges"])
            if cycle:
                raise MCDError("mcd_cycle", "the batch would close a cycle: {}".format(" -> ".join(cycle)),
                               {"cycle": cycle})
            # nothing can fail between here and the writes: append all events.
            stored: List[Dict[str, Any]] = []
            lines = []
            for operation in operations:
                op = str(operation.get("op") or "")
                payload = {k: v for k, v in operation.items() if k != "op"}
                event = {"v": 1, "epoch": epoch + 1, "at": store.now_iso(), "op": op,
                         "payload": payload, "prev": prev}
                event["hash"] = event_hash(event)
                lines.append(canonical(event) + b"\n")
                stored.append(event)
                epoch, prev = epoch + 1, event["hash"]
            mcd_dir(self.team).mkdir(parents=True, exist_ok=True)
            store.append_line(self.log.path, b"".join(lines), fsync=False)
        return stored
