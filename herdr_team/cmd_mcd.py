"""The ``mcd`` command: the macro composite DAG, as the product sees it.

    herdr-synapse mcd status             # the team's macro graph at a glance
    herdr-synapse mcd register           # compose this team's work items into it
    herdr-synapse mcd register --beads-dir <attach-dir>   # and a Beads store
    herdr-synapse mcd plan               # the next conflict-aware dispatch batch
    herdr-synapse mcd view [team|program|vcs]
    herdr-synapse mcd audit              # verify the event chain

The graph is the team's own overlay (``<team>/mcd/events.jsonl``); nothing is
written into another team's system.
"""
from __future__ import annotations

import argparse
from typing import Any, Dict, List

from herdr_team.cli import Command, api_for, emit, layout_for
from herdr_team import mcd as M
from herdr_team import cmd_roster as R


def _add_mcd_arguments(parser: argparse.ArgumentParser) -> None:
    sub = parser.add_subparsers(dest="mcd_action", metavar="<action>")
    sub.add_parser("status", help="the macro graph at a glance: nodes, edges, ready, metrics, hash")
    p = sub.add_parser("register", help="compose this team's work items (and a Beads store) into the graph")
    p.add_argument("--beads-dir", metavar="DIR", help="a Beads attach dir to register too (read-only)")
    p = sub.add_parser("plan", help="the next dispatch batch (conflict-aware, WIP bounded)")
    p.add_argument("--wip", type=int, default=4)
    p = sub.add_parser("view", help="the team, program or VCS view")
    p.add_argument("which", nargs="?", choices=("team", "program", "vcs"), default="team")
    sub.add_parser("audit", help="verify the event chain and report the state hash")


def _run_mcd(args: argparse.Namespace) -> int:
    layout = layout_for(args)
    api = api_for(args, layout)
    author = R._author(args, layout, api)
    team_name = R.resolve_team(args, layout, author)
    assert team_name is not None
    team = layout.team(team_name)
    action = getattr(args, "mcd_action", None) or "status"
    graph = M.GraphStore(team)

    if action == "audit":
        payload = M.audit_replay(team)
        return emit(args, {"team": team_name, **payload},
                    "chain {}: {} events, epoch {}, state {}".format(
                        payload["chain"], payload["events"], payload["epoch"], payload["state_hash"][:19]))

    if action == "register":
        report = M.refresh_team(team, beads_dir=getattr(args, "beads_dir", None))
        return emit(args, {"team": team_name, **{k: v for k, v in report.items() if k != "team"}},
                    "registered {} operations ({} unresolved externals)".format(report["ops"], len(report["unresolved"])))

    state = graph.state()
    if action == "plan":
        payload = M.dispatch_batch(state, wip=getattr(args, "wip", 4))
        return emit(args, {"team": team_name, **payload}, payload["summary"])
    if action == "view":
        which = getattr(args, "which", "team")
        payload = {"team": M.team_view(state, team_name), "program": M.program_view(state), "vcs": M.vcs_view(state)}[which]
        return emit(args, {"team": team_name, "view": which, "graph": payload},
                    "{} view: {} nodes".format(which, len(payload.get("nodes") or {})))
    metrics = M.metrics(state)
    payload = {"team": team_name, "hash": graph.hash(), "ready": M.ready_set(state), "metrics": metrics}
    return emit(args, payload, "{}: {} nodes, {} edges, {} ready, hash {}".format(
        team_name, metrics["nodes"], metrics["edges"], len(payload["ready"]), payload["hash"][:19]))


COMMANDS = [
    Command(
        name="mcd",
        help="the macro composite DAG: status, register, plan, view, audit",
        description="The team's macro graph over its work items and Beads by reference (its own overlay store). "
                    "register composes read-only snapshots into it; plan is the scheduler's next batch.",
        add_arguments=_add_mcd_arguments,
        run=_run_mcd,
    ),
]
