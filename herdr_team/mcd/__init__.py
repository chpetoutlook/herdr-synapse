"""The MCD package's public surface (the `mcd` CLI and embedders import it here)."""
from herdr_team.mcd.adapters import beads_snapshot, read_beads, synapse_snapshot
from herdr_team.mcd.events import EventLog, MCDError
from herdr_team.mcd.federation import link_externals, register
from herdr_team.mcd.graph import GraphStore
from herdr_team.mcd.policy import audit_replay
from herdr_team.mcd.refresh import refresh_team
from herdr_team.mcd.scheduler import dispatch_batch, ready_set
from herdr_team.mcd.views import metrics, program_view, team_view, vcs_view
from herdr_team.mcd.writer import Writer

__all__ = [
    "EventLog", "MCDError", "GraphStore", "Writer",
    "register", "link_externals", "audit_replay",
    "dispatch_batch", "ready_set", "metrics", "program_view", "team_view", "vcs_view",
    "beads_snapshot", "read_beads", "synapse_snapshot",
]
