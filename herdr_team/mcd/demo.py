"""A self-demo of the MCD runtime (W-306): every layer on one small graph.

Run it: ``python -m herdr_team.mcd.demo``. It builds a throwaway team dir,
drives each layer and prints one line per step; every step must be PASS.
"""
from __future__ import annotations

import tempfile
import time
from pathlib import Path
from typing import Any, Dict, List

from herdr_team import paths, store
from herdr_team.mcd import (canonical as C, events as E, federation as F, graph as G,
                           library as LB, lifecycle as L, links as K, microloop as ML,
                           policy as P, scheduler as S, surgery as SG, types as T,
                           validation as V, verification as VF, views as VW, writer as WR)


def _team(root: Path):
    return paths.TeamPaths(root=root, name="demo")


def _step(steps: List[Dict[str, Any]], name: str, ok: bool, detail: str = "") -> None:
    steps.append({"step": name, "result": "PASS" if ok else "FAIL", "detail": detail})


def run() -> List[Dict[str, Any]]:
    steps: List[Dict[str, Any]] = []
    with tempfile.TemporaryDirectory(prefix="mcd-demo-") as tmp:
        team = _team(Path(tmp))
        store.write_json(team.team_json, {"team": "demo", "members": []})
        writer = WR.Writer(team)

        # L0/L1 - the event log and the graph
        writer.apply_batch([{"op": "add_node", "id": "build", "type": "task"},
                            {"op": "add_node", "id": "test", "type": "task"},
                            {"op": "add_edge", "from": "test", "to": "build"}])
        _step(steps, "L0 event log", E.EventLog(team).verify_chain() is None and True, "hash chain verified")
        state = G.GraphStore(team).state()
        _step(steps, "L1 graph fold", len(state["nodes"]) == 2 and len(state["edges"]) == 1, G.state_hash(state))

        # the federation composes two snapshots by reference
        snaps = [{"system": "beads", "instance": "demo", "items": [{"id": "b1", "deps": ["b2"]}, {"id": "b2"}]},
                 {"system": "synapse", "instance": "demo", "items": [{"id": "W-1", "correlates": ["bead://demo/b1"]}]}]
        fed = {"nodes": {}, "edges": [], "status": {}}
        for snap in snaps:
            fed, _report = F.register(fed, snap)
        _step(steps, "L4 federation register", len(fed["nodes"]) == 2, "b1+W-1 are one node, b2 another")
        _fed, unresolved = F.link_externals(fed)
        _step(steps, "L4 link externals", unresolved == [], "nothing unresolved")

        # the scheduler and the micro-loop
        batch = S.dispatch_batch(state, wip=4)
        _step(steps, "L4 scheduler", [r["id"] for r in batch["batch"]] == ["build"], batch["summary"])
        envelope = L.Envelope(id="build", verify={"method": "command"})
        envelope.advance("ready")
        answers = iter([{"outcome": "failed", "fingerprint": "f1"}, {"outcome": "ok", "digest": "d1"}])
        loop = ML.run(envelope, lambda n, prev: next(answers))
        _step(steps, "L3/L2 micro-loop", loop.succeeded and len(loop.attempts) == 2, envelope.state)

        # verification: an error is not a pass
        verdict = VF.Verdict(node="build", verdict=VF.PASS, by="seat-b",
                             evidence=[VF.Evidence(kind="command", detail="pytest rc=0", by="seat-b")])
        _step(steps, "L2 verification", verdict.closes, "PASS with evidence")

        # the library
        comp = LB.release(LB.sign(LB.check(LB.Component(
            id="c", version="1.0.0", params={"x": {"kind": "string"}},
            body={"nodes": [{"id": "n", "v": "{{x}}"}], "edges": []})), by="lead"))
        inst = LB.instantiate(comp, "i1", {"x": "v"})
        _step(steps, "L2 component library", inst["nodes"][0]["id"] == "i1.n", comp.state)

        # a link, a contraction, a policy audit
        ref = K.ref_node("bead://demo/b2", "ref:b2")
        _step(steps, "L1 link rules", ref["owns_work"] is False and K.dangling_refs([ref]) == ["ref:b2"], "non-owning, dangling detected")
        contracted = SG.contract({"nodes": {"a": {"id": "a"}, "b": {"id": "b"}, "c": {"id": "c"}},
                                  "edges": [{"from": "b", "to": "a", "type": "needs"}, {"from": "c", "to": "b", "type": "needs"}],
                                  "status": {}}, ["a", "b"], "ab")
        _step(steps, "L4 contraction", "ab" in contracted["nodes"], "convex set collapsed")
        audit = P.audit_replay(team)
        _step(steps, "L7 integrity audit", audit["chain"] == "ok", "{} events, epoch {}".format(audit["events"], audit["epoch"]))

        # the views
        view = VW.program_view(fed)
        _step(steps, "L6 program view", len(view["nodes"]) >= 1, "{} team nodes".format(len(view["nodes"])))
    return steps


def main() -> int:
    steps = run()
    for step in steps:
        print("{result:4}  {step:26} {detail}".format(**step))
    failed = [s for s in steps if s["result"] != "PASS"]
    print("\n{} of {} steps PASS".format(len(steps) - len(failed), len(steps)))
    return 0 if not failed else 1


if __name__ == "__main__":
    raise SystemExit(main())
