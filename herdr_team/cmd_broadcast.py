"""``broadcast``: the operator's one announcement to many teams, roles or seats.

A designated superuser is the operator's stand-in, so when the operator directs
it, it may speak once to many seats at once. Every delivered record carries an
``operator_broadcast`` object naming the issuer and the targets, and it is
written to each target team's own board (the same channel a link delivery
uses) -- never to their roster, work store or panes. The record is urgent:
an operator announcement must not sit behind the broadcast hold.
"""
from __future__ import annotations

import argparse
import os
from typing import Any, Dict, List

from herdr_team import cmd_board as _board
from herdr_team import roster as _roster
from herdr_team import store
from herdr_team.cli import Command, api_for, emit, layout_for
from herdr_team.cmd_roster import _author
from herdr_team.errors import EXIT_REFUSED, HerdrTeamError, UsageError
from herdr_team.identity import audit


def _add_broadcast_arguments(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("text", help="the announcement")
    parser.add_argument("--all-teams", dest="all_teams", action="store_true", help="every team in the session")
    parser.add_argument("--teams", action="append", default=[], metavar="TEAM", help="one team (repeatable)")
    parser.add_argument("--role", action="append", default=[], metavar="ROLE", help="members holding this role (repeatable)")
    parser.add_argument("--agent", action="append", default=[], metavar="NAME", help="a named seat, team-qualified if ambiguous (repeatable)")
    parser.add_argument("--kind", default="note", choices=("note", "request", "question", "done"))


def _targets(layout: Any, all_teams: bool, teams: List[str], roles: List[str],
             agents: List[str]) -> Dict[str, List[str]]:
    """``{team: [member, ...]}`` -- an empty list means the whole team."""
    every = list(layout.session.list_teams())
    chosen: Dict[str, List[str]] = {}
    if all_teams:
        for name in every:
            chosen.setdefault(name, [])
    for name in teams:
        if name not in every:
            raise UsageError("no team {!r} in this session ({})".format(name, ", ".join(every)))
        chosen.setdefault(name, [])
    for role in roles:
        wanted = str(role).lower()
        for name in every:
            for member in _roster.load_team(layout.team(name)).members:
                if member.kind != "human" and member.status != "left" and str(member.role or "").lower() == wanted:
                    chosen.setdefault(name, []).append(member.name)
    for raw in agents:
        found = None
        for name in every:
            member = _roster.load_team(layout.team(name)).find(raw)
            if member is not None and member.kind != "human" and member.status != "left":
                if found is not None:
                    raise UsageError("agent name {!r} exists in {} and {}; qualify it".format(raw, found[0], name))
                found = (name, member.name)
        if found is None:
            raise UsageError("no agent {!r} in this session".format(raw))
        chosen.setdefault(found[0], []).append(found[1])
    return chosen


def _run_broadcast(args: argparse.Namespace) -> int:
    layout = layout_for(args)
    api = api_for(args, layout)
    author = _author(args, layout, api, require_server=False)
    if not getattr(author, "superuser", False):
        audit(layout, author.team or "", "author_mismatch", author, {"action": "broadcast"})
        raise HerdrTeamError(
            "author_mismatch",
            "an operator broadcast is the designated superuser's alone; this is {!r} ({})".format(author.name, author.via),
            EXIT_REFUSED, {"author": author.name, "via": author.via})
    chosen = _targets(layout, args.all_teams, args.teams, args.role, args.agent)
    if not chosen:
        raise UsageError("name at least one target: --all-teams, --team, --role or --agent")
    issuer = author.attribution or author.name
    text = "[operator broadcast] {}".format(args.text)
    results: Dict[str, Any] = {}
    for team_name, members in sorted(chosen.items()):
        _board.check_write_session(args, layout, team_name)
        to = members or ["all"]
        record = _board.build_record(author, to, args.kind, text, urgent=True,
                                     socket_path=os.fspath(layout.socket))
        record["operator_broadcast"] = {"issuer": issuer, "issuer_via": author.via,
                                        "directed_by": "operator", "targets": to,
                                        "teams": sorted(chosen)}
        seq = store.BoardStore(layout.team(team_name)).append(record)
        results[team_name] = {"seq": seq, "to": to}
    first = sorted(chosen)[0]
    audit(layout, first, "operator_broadcast", author, {"teams": results})
    return emit(args, {"issuer": issuer, "via": author.via, "teams": results},
                lambda: "operator broadcast delivered: " + ", ".join(
                    "{} #{} to {}".format(t, r["seq"], ",".join(r["to"])) for t, r in results.items()))


COMMANDS: List[Command] = [
    Command("broadcast", "the operator's one announcement to teams, roles or seats (a designated superuser, when the operator directs it)",
            _add_broadcast_arguments, _run_broadcast),
]
