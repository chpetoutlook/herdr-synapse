"""Attribution records: which daemon instance was running when a pane-rename burst happened.

The 2026-12-09 pane-rename investigation could not close its last hypothesis because
``sessions/default/daemon.json`` is a single overwritten snapshot and ``daemon.log`` rotates.
A burst was observed at 07:16:17, but by the time anyone looked the pid that wrote it, the
``code_digest`` it was running and the per-team ``agent_names``/``pane_labels`` flags at that
instant were all gone.

This module keeps three durable, append-only records under ``<session>/state/``:

* ``restart-history.jsonl`` - one row per daemon start: pid, start time, ``code_digest``,
  manifest version, and a classified restart reason (``deploy`` / ``replace`` / ``stop-file`` /
  ``crash`` / ``start``). Written once at startup, before the event loop runs.
* ``burst-captures.jsonl`` - one row per naming burst: the window's send counts, and a snapshot
  of the running daemon (pid + digest) and every team's naming flags at capture time. Written
  by the daemon when it observes a burst of ``agent.rename`` / ``pane.rename`` sends.
* ``cli-clients.jsonl`` - one row per CLI process: pid, start time, argv summary and the
  request-id prefix it used. Written by the CLI on start so a ``herdr-server.log`` line under
  ``herdr-synapse-cli:<pid>`` can be tied back to the command that issued it.

All three are observation only: nothing here gates, blocks, renames or labels. The daemon's
naming guards (``_apply_name``, ``_apply_label``, ``_clear_stale_label``) are untouched; this
module is only called from inside a path that has already decided to send.

Records are UTF-8 JSONL and go through ``store.append_line`` so a torn write is truncated back
rather than read as a record. The two history files are trimmed to a row cap on each append.
"""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path
from typing import Any, Dict, Iterable, List, Mapping, Optional

from . import store
from .paths import SessionPaths

#: The request-id prefix the daemon sends under (``api.HerdrApi`` default).
DAEMON_PREFIX = "herdr-synapse"
#: The request-id prefix a CLI invocation sends under, so the server log separates the two.
CLI_PREFIX = "herdr-synapse-cli"

#: How many rows each history file keeps. Small: it is a forensic tail, not an archive.
RESTART_HISTORY_ROWS = 500
BURST_CAPTURE_ROWS = 500
CLI_CLIENT_ROWS = 500

#: A burst is this many naming sends inside ``BURST_WINDOW_S`` seconds.
BURST_THRESHOLD = 5
BURST_WINDOW_S = 2.0


# --------------------------------------------------------------------------
# Paths


def state_dir(session: SessionPaths) -> Path:
    return session.root / "state"


def restart_history_path(session: SessionPaths) -> Path:
    return state_dir(session) / "restart-history.jsonl"


def burst_capture_path(session: SessionPaths) -> Path:
    return state_dir(session) / "burst-captures.jsonl"


def cli_clients_path(session: SessionPaths) -> Path:
    return state_dir(session) / "cli-clients.jsonl"


# --------------------------------------------------------------------------
# Writing


def _append_jsonl(path: Path, obj: Dict[str, Any], keep: int) -> None:
    """Append one JSON record and trim the file to *keep* rows. Never raises."""
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        line = (json.dumps(obj, ensure_ascii=False, separators=(",", ":"), sort_keys=False) + "\n").encode("utf-8")
        store.append_line(path, line, fsync=False)
        _trim_jsonl(path, keep)
    except OSError:
        # A forensic record that cannot be written must never take a daemon down.
        pass


def _trim_jsonl(path: Path, keep: int) -> None:
    """Keep only the last *keep* lines when the file has grown past that."""
    try:
        with path.open("r", encoding="utf-8") as handle:
            lines = handle.readlines()
    except OSError:
        return
    if len(lines) <= keep:
        return
    tail = lines[-keep:]
    try:
        store.atomic_write(path, "".join(tail).encode("utf-8"), fsync=False)
    except OSError:
        pass


# --------------------------------------------------------------------------
# Restart history


def classify_restart_reason(
    *,
    replace: bool,
    replaced: bool,
    holder: Optional[Mapping[str, Any]],
    stop_file_present: bool,
    resumed_after_manifest_change: bool = False,
) -> str:
    """Name why this daemon is starting.

    The order matters: a manifest-version self-restart is the daemon's own upgrade path, a
    ``--replace`` takeover is a deliberate deploy, a stop file left by ``daemon stop`` is the
    operator, and a start with neither is either the first start or a crash-replacement by
    Herdr's startup hook (there is no crash detector that survives the process, so a bare
    start with no evidence of the others is reported as ``start`` and left for the operator
    to read alongside the previous row's exit).
    """
    if resumed_after_manifest_change:
        return "deploy"
    if replace or replaced:
        return "replace"
    if stop_file_present:
        return "stop-file"
    if holder is not None:
        # A holder that is no longer alive was replaced without --replace and without a stop
        # file: the identity-differs takeover path, or a crash the hook then restarted.
        return "takeover"
    return "start"


def record_restart(
    session: SessionPaths,
    *,
    pid: int,
    start_time: str,
    code_digest: Optional[str],
    manifest_version: Optional[str],
    reason: str,
    replaced_pid: Optional[int] = None,
    socket: Optional[str] = None,
    plugin_root: Optional[str] = None,
) -> None:
    from .daemon import now_iso

    _append_jsonl(
        restart_history_path(session),
        {
            "at": now_iso(),
            "pid": int(pid),
            "start_time": start_time,
            "code_digest": code_digest,
            "manifest_version": manifest_version,
            "reason": reason,
            "replaced_pid": replaced_pid,
            "socket": socket,
            "plugin_root": plugin_root,
        },
        RESTART_HISTORY_ROWS,
    )


# --------------------------------------------------------------------------
# Team flag snapshot and burst capture


def team_flag_snapshot(session: SessionPaths) -> List[Dict[str, Any]]:
    """``[{team, agent_names, pane_labels}]`` read from each live ``team.json`` config.

    ``agent_names`` is only true when the stored value is literally ``True`` (matches
    ``Team.agent_names``). ``pane_labels`` defaults on when absent (matches ``Team.pane_labels``),
    but its stored value is reported as-is here so a capture shows what was written, not what
    was inferred.
    """
    snapshot: List[Dict[str, Any]] = []
    teams_dir = session.teams_dir
    try:
        names = [entry for entry in os.listdir(teams_dir) if (teams_dir / entry / "team.json").is_file()]
    except OSError:
        return snapshot
    for name in sorted(names):
        config = None
        try:
            doc = store.read_json(teams_dir / name / "team.json", default={})
            if isinstance(doc, dict):
                config = doc.get("config")
        except Exception:  # noqa: BLE001 - a forensic read never breaks the caller
            config = None
        config = config if isinstance(config, dict) else {}
        snapshot.append(
            {
                "team": name,
                "agent_names": config.get("agent_names") is True,
                "pane_labels": config.get("pane_labels"),
            }
        )
    return snapshot


def record_burst(
    session: SessionPaths,
    *,
    window_s: float,
    counts: Mapping[str, int],
    daemon_pid: int,
    code_digest: Optional[str],
    manifest_version: Optional[str],
    trigger: Optional[str] = None,
) -> None:
    """Write one burst capture with the daemon identity and team flags at this instant."""
    from .daemon import now_iso, read_daemon_info

    info = read_daemon_info(session)
    _append_jsonl(
        burst_capture_path(session),
        {
            "at": now_iso(),
            "window_s": window_s,
            "counts": dict(counts),
            "trigger": trigger,
            "daemon": {
                "pid": daemon_pid,
                "code_digest": code_digest,
                "manifest_version": manifest_version,
                "daemon_json_pid": info.pid if info is not None else None,
                "daemon_json_digest": info.code_digest if info is not None else None,
                "started_at": info.started_at if info is not None else None,
            },
            "teams": team_flag_snapshot(session),
        },
        BURST_CAPTURE_ROWS,
    )


class BurstCounter:
    """Counts naming sends in a sliding window and reports the window once it crosses the threshold.

    The daemon holds one of these; each ``_apply_name`` / ``_apply_label`` send that actually
    went out calls ``note``. It never blocks or changes a send - it only decides whether to
    write a capture after the send has happened.
    """

    def __init__(self, threshold: int = BURST_THRESHOLD, window_s: float = BURST_WINDOW_S) -> None:
        self.threshold = int(threshold)
        self.window_s = float(window_s)
        self._sends: List[float] = []
        self._reported_at: Optional[float] = None

    def note(self, now_s: float, method: str) -> bool:
        """Record one send; True when this send completed a burst not yet reported."""
        self._sends.append(now_s)
        cutoff = now_s - self.window_s
        self._sends = [t for t in self._sends if t >= cutoff]
        if len(self._sends) < self.threshold:
            return False
        # Report a burst once per window: the next send after the window has drained reports
        # a fresh burst, not the tail of the one already captured.
        if self._reported_at is not None and now_s - self._reported_at < self.window_s:
            return False
        self._reported_at = now_s
        return True

    def counts(self) -> Dict[str, int]:
        return {"naming_sends": len(self._sends)}


# --------------------------------------------------------------------------
# CLI client registration


def record_cli_client(session: SessionPaths, *, argv: Optional[Iterable[str]] = None, prefix: str = CLI_PREFIX) -> None:
    """Record this CLI process so a ``herdr-server.log`` prefix can be tied to a command."""
    from .daemon import now_iso, process_start_time

    pid = os.getpid()
    command = " ".join(str(a) for a in (argv if argv is not None else sys.argv[1:]))[:200]
    _append_jsonl(
        cli_clients_path(session),
        {
            "at": now_iso(),
            "pid": pid,
            "start_time": process_start_time(pid),
            "prefix": prefix,
            "command": command,
        },
        CLI_CLIENT_ROWS,
    )


# --------------------------------------------------------------------------
# Plugin root guard


#: Any registered plugin root under this subtree is the stale roaming duplicate.
ROAMING_PLUGIN_MARKER = os.path.join(os.sep, "Roaming", "herdr", "plugins", "github", "herdr-synapse-")


def check_plugin_root(plugin_root: Optional[str], plugins_json: Optional[Path] = None) -> Optional[Dict[str, Any]]:
    """Return a violation row when a registered herdr-synapse root is the roaming duplicate.

    Reads ``plugins.json`` if given (else the caller passes a root directly). Reads only; never
    edits or deletes anything. Returns None when the active root is the intended one, or when
    no herdr-synapse entry is registered.
    """
    roots: List[Optional[str]] = []
    if plugin_root is not None:
        roots.append(plugin_root)
    if plugins_json is not None:
        doc = store.read_json(plugins_json, default=None)
        if isinstance(doc, list):
            for entry in doc:
                if isinstance(entry, dict) and entry.get("plugin_id") == "herdr-synapse":
                    root = entry.get("plugin_root")
                    roots.append(root if isinstance(root, str) else None)
    for root in roots:
        if not root:
            continue
        normalized = os.path.normpath(root)
        if ROAMING_PLUGIN_MARKER.lower() in normalized.lower():
            return {"plugin_root": root, "reason": "roaming_duplicate", "marker": ROAMING_PLUGIN_MARKER}
    return None
