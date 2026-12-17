"""Work-store abstraction for herdr-synapse.

Provides a backend-agnostic interface over the team work system so that
beads (bd) can be adopted in tiers without disrupting the existing
JSON-based implementation.

Modes (per-team config key ``work_backend``):
    json          (default) existing behavior, untouched.
    beads:tier1   one-way export: herdr-synapse stays source of truth,
                  beads is a rigorous mirror (audit trail, dependency graph).
    beads:tier2   bidirectional sync (status propagates both ways).
    beads:tier3   beads-backed: beads is primary, JSON is cache.
    beads:tier4   full integration (gates, swarms, formulas, federation).

Every Beads*Store method falls back to JsonWorkStore on failure, so a Dolt
outage never blocks work tracking.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

from herdr_team import work as W
from herdr_team.errors import EXIT_REFUSED, HerdrTeamError
from herdr_team.platform_compat import no_window_creation_flags

# Windows: prevent `bd` CLI (console subsystem) from flashing a visible console
# window on every call. Shared helper mirrors upstream opencode windowsHide fix.
_CREATE_NO_WINDOW = no_window_creation_flags()


# ---------------------------------------------------------------------------
# Mode constants
# ---------------------------------------------------------------------------

MODE_JSON = "json"
MODE_BEADS_TIER1 = "beads:tier1"
MODE_BEADS_TIER2 = "beads:tier2"
MODE_BEADS_TIER3 = "beads:tier3"
MODE_BEADS_TIER4 = "beads:tier4"
MODE_BEADS_TIER4_PARALLEL = "beads:tier4:parallel"

BEADS_MODES = {MODE_BEADS_TIER1, MODE_BEADS_TIER2, MODE_BEADS_TIER3, MODE_BEADS_TIER4, MODE_BEADS_TIER4_PARALLEL}

VALID_MODES = {MODE_JSON} | BEADS_MODES


def is_beads_mode(mode: str) -> bool:
    return mode in BEADS_MODES


def native_enabled(team) -> bool:
    """Opt-in beads-native mode: parallel backend AND config.beads_native true."""
    if get_mode(team) != MODE_BEADS_TIER4_PARALLEL:
        return False
    return bool(_team_config(team).get("beads_native", False))


class NativeWriteError(HerdrTeamError):
    """A bead mutation succeeded but its lifecycle comment did not (CC-01).

    It subclasses HerdrTeamError so the CLI emits the one-JSON-object-on-stderr
    contract (exit 1, stable ``code``) instead of a Python traceback. It used to
    subclass RuntimeError, which ``cli.main`` does not catch: a clean, expected
    refusal -- "cannot reassign cima-65i: held by synapse-runner3 (in_progress)"
    -- escaped as a traceback with no machine-readable code, so no caller could
    branch on the condition. ``cli.py`` already states the principle for OSError:
    name the condition instead of dumping a traceback (2026-12-08, W-71).
    """

    def __init__(self, message: str, code: str = "native_write_failed",
                 details: Optional[Dict[str, Any]] = None) -> None:
        super().__init__(code, str(message), EXIT_REFUSED, details)


def beads_tier(mode: str) -> int:
    """Return the tier number (1-4) for a beads mode, or 0 for json."""
    if mode == MODE_JSON:
        return 0
    if mode == MODE_BEADS_TIER4_PARALLEL:
        return 4
    try:
        return int(mode.split(":tier")[-1])
    except (ValueError, IndexError):
        return 1


# ---------------------------------------------------------------------------
# Store interface
# ---------------------------------------------------------------------------

class WorkStore:
    """Abstract interface for a team work store."""

    def load(self, team) -> Dict[str, W.Item]:
        raise NotImplementedError

    def ready(self, team) -> List[W.Item]:
        raise NotImplementedError

    def blocked(self, team) -> List[W.Item]:
        raise NotImplementedError

    def add_mirror(self, team, item: W.Item) -> Optional[str]:
        """Mirror a herdr work item to beads. Returns bead_id or None."""
        return None

    def done_mirror(self, team, item: W.Item, outcome: str, summary: str, evidence: str) -> None:
        pass

    def claim_mirror(self, team, item: W.Item, owner: str) -> None:
        pass

    def cancel_mirror(self, team, item: W.Item) -> None:
        pass

    def reopen_mirror(self, team, item: W.Item, defect: str) -> None:
        pass

    def sync_pull(self, team) -> List[str]:
        """Pull beads status into herdr. Returns list of changed item IDs."""
        return []

    def bead_statuses(self, team) -> Optional[Dict[str, str]]:
        """Bead id -> stored status, or None when there is no native backend.

        The batch read `work sync` uses to compare every item in one call. A
        cache-only store has no native statuses; the default keeps every verb
        working when a beads-native team's backend is momentarily unreachable.
        """
        return None

    def load_item_native(self, team, wid: str) -> Optional[W.Item]:
        """One item reconstructed from the native backend, or None when there is none.

        Only a beads store can answer this; a cache-only store has no native
        item to read. The base default is what keeps every item verb working
        when a beads-native team's backend is momentarily unreachable: without
        it the fallback store raised AttributeError on every verb (incident
        2026-12-02, W-349 and all 15 open items).
        """
        return None

    def available(self, team=None) -> bool:
        """Whether the beads backend is reachable."""
        return False


# ---------------------------------------------------------------------------
# JsonWorkStore (default, wraps existing _work module)
# ---------------------------------------------------------------------------

class JsonWorkStore(WorkStore):
    """Default store: delegates to herdr_team.work (JSON). Zero behavior change."""

    def load(self, team) -> Dict[str, W.Item]:
        return W.load(team)

    def ready(self, team) -> List[W.Item]:
        items = W.load(team)
        return [i for i in W.sorted_items(items) if W.is_ready(i, items)]

    def blocked(self, team) -> List[W.Item]:
        items = W.load(team)
        return [i for i in W.sorted_items(items) if i.status == W.STATUS_BLOCKED]

    def available(self, team=None) -> bool:
        return True


# ---------------------------------------------------------------------------
# Beads helpers
# ---------------------------------------------------------------------------

_BEADS_AVAILABLE_CACHE: Dict[str, Tuple[bool, float]] = {}
_BEADS_CACHE_TTL = 30.0  # seconds

# Positive-only per-team availability cache. One CLI call asked `available`
# several times (display, nudges, then per write), paying a `bd ping` each time.
# Only successes are cached: a failure is never hidden, so the retry/second-miss
# fallback in get_store still really re-checks the backend.
_TEAM_AVAILABLE_CACHE: Dict[str, float] = {}
_TEAM_AVAILABLE_TTL = 10.0  # seconds


def _beads_available() -> bool:
    """Check if bd CLI is reachable (cached)."""
    now = time.time()
    cached = _BEADS_AVAILABLE_CACHE.get("global")
    if cached and (now - cached[1]) < _BEADS_CACHE_TTL:
        return cached[0]
    try:
        r = subprocess.run(["bd", "--ignore-schema-skew", "ping"],
                           capture_output=True, text=True, timeout=5,
                           creationflags=_CREATE_NO_WINDOW)
        ok = r.returncode == 0
    except (FileNotFoundError, subprocess.TimeoutExpired, OSError):
        ok = False
    _BEADS_AVAILABLE_CACHE["global"] = (ok, now)
    return ok


def _team_config(team) -> Dict[str, Any]:
    """Read team config from a doc dict, a TeamPaths, or a daemon TeamState."""
    if hasattr(team, "config") and isinstance(team.config, dict):
        return team.config
    if isinstance(team, dict):
        raw = team.get("config")
        return raw if isinstance(raw, dict) else {}
    tj = None
    paths = getattr(team, "paths", None)
    if paths is not None and hasattr(paths, "team_json"):
        tj = paths.team_json
    elif hasattr(team, "team_json"):
        tj = team.team_json
    elif hasattr(team, "team_dir"):
        import os
        tj = os.path.join(str(team.team_dir), "team.json")
    if tj:
        try:
            import json as _j
            import os
            if os.path.exists(tj):
                with open(tj, "r", encoding="utf-8") as handle:
                    doc = _j.load(handle)
                raw = doc.get("config")
                return raw if isinstance(raw, dict) else {}
        except Exception:  # noqa: BLE001 - an unreadable config means "no config"
            pass
    return {}


def get_db_path(team) -> Optional[str]:
    """Read beads_db from team config (per-team DB path). Returns None for default."""
    config = _team_config(team)
    return config.get("beads_db") if isinstance(config.get("beads_db"), str) else None


def _run_bd(args: List[str], timeout: int = 15, db_path: Optional[str] = None) -> Tuple[int, str, str]:
    """Run a bd command. Returns (returncode, stdout, stderr).

    If db_path is given, passes --db <path> so each team can use its own
    beads database (multi-team, one repo).
    """
    cmd = ["bd"]
    # This host's stable bd 1.3.1 knows schema v66 while the synapse DB has
    # been migrated to v74 (the newer bd was later reverted by another
    # process). Reading with the skew guard refuses every command, so pass
    # the CLI's explicit ignore flag on every invocation. Environment
    # variables are not inherited reliably by watchdog-spawned daemons.
    if "--ignore-schema-skew" not in args:
        cmd += ["--ignore-schema-skew"]
    if db_path:
        cmd += ["--db", db_path]
    cmd += args
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout,
                           creationflags=_CREATE_NO_WINDOW)
        return r.returncode, r.stdout.strip(), r.stderr.strip()
    except (FileNotFoundError, subprocess.TimeoutExpired, OSError) as e:
        return 1, "", str(e)


def _warn_native(team, message: str) -> None:
    """Append a WARNING line to the session daemon.log (spec §5 step 0).

    Best-effort and never raises: an observability warning must not break a read.
    """
    try:
        from herdr_team import paths as _paths
        layout = None
        team_json = None
        if hasattr(team, "team_json"):
            team_json = team.team_json
            layout = getattr(team, "paths", None)
        if layout is None and team_json:
            # SessionPaths is the parent of the teams dir: .../sessions/<name>/teams/<team>/team.json
            teams_dir = os.path.dirname(str(team_json))
            session_dir = os.path.dirname(teams_dir)
            layout = _paths.SessionPaths(session_dir)
        log_path = layout.daemon_log if layout is not None else None
        if log_path is not None:
            from datetime import datetime, timezone
            stamp = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
            with open(str(log_path), "a", encoding="utf-8") as handle:
                handle.write("{} WARN beads-native: {}\n".format(stamp, message))
    except Exception:
        pass


def _team_label(team) -> str:
    """Derive a beads label for a team."""
    name = getattr(team, "name", None) or str(team)
    # TeamPaths has .team or .name; handle both
    if hasattr(team, "team"):
        name = team.team
    return "team:{}".format(name)


def item_type_labels(item: W.Item) -> List[str]:
    """The bead labels for an item's task type and fill (item_type, W-225).

    One label per fact: ``task_type:<t>``, ``fill_role:<r>`` (sorted), and
    ``fill_team:<t>``. Sorted so the same item always yields the same list.
    """
    out: List[str] = []
    if getattr(item, "task_type", None):
        out.append("task_type:{}".format(item.task_type))
    fill = item.fill if isinstance(getattr(item, "fill", None), dict) else {}
    if str(fill.get("by") or "open") == "role":
        for role in sorted({str(r) for r in (fill.get("roles") or []) if r}):
            out.append("fill_role:{}".format(role))
    if fill.get("team"):
        out.append("fill_team:{}".format(fill.get("team")))
    return out


def gate_labels(item: W.Item) -> List[str]:
    """``gate:<slug>`` for each named hold (W-310) - the bead's round-trip form."""
    gates = getattr(item, "gates", None)
    if not isinstance(gates, list):
        return []
    out: List[str] = []
    for gate in gates:
        slug = gate.get("slug") if isinstance(gate, dict) else gate
        if isinstance(slug, str) and slug:
            out.append("gate:{}".format(slug))
    return out


def item_type_label_divergence(item: W.Item, labels: Iterable[str]) -> List[str]:
    """The disagreements between an item and its bead labels (empty = clean).

    The comparison is on SETS: a missing label, an extra one, or a duplicate is
    a divergence - a bead with two ``task_type:`` labels says two things.
    """
    want = set(item_type_labels(item))
    have = [str(l) for l in labels or [] if str(l).startswith(("task_type:", "fill_role:", "fill_team:"))]
    out: List[str] = []
    for label, count in {l: have.count(l) for l in set(have)}.items():
        if count > 1:
            out.append("duplicate {}".format(label))
    if set(have) != want:
        out.append("bead {} != item {}".format(sorted(set(have)), sorted(want)))
    return out


def _status_to_beads(status: str) -> str:
    mapping = {
        W.STATUS_OPEN: "open",
        W.STATUS_ASSIGNED: "open",  # beads encodes "assigned" as open + assignee
        W.STATUS_IN_PROGRESS: "in_progress",
        W.STATUS_IN_REVIEW: "in_progress",
        W.STATUS_DONE: "closed",
        W.STATUS_BLOCKED: "blocked",
        W.STATUS_CANCELLED: "closed",
        W.STATUS_FAILED: "closed",
        W.STATUS_PARTIAL: "in_progress",
    }
    return mapping.get(status, "open")


def _make_description(item: W.Item) -> str:
    """Build a structured bead description from a herdr work item."""
    parts = []
    if getattr(item, "brief", None):
        b = item.brief
        if isinstance(b, dict):
            for key in ("target", "deliverable", "constraints", "ownership", "acceptance"):
                val = b.get(key)
                if val:
                    parts.append("{}: {}".format(key.capitalize(), val))
    parts.append("synapse-work-id: {}".format(item.id))
    return "\n".join(parts)


def _brief_from_description(desc: str) -> Dict[str, str]:
    """Read a brief out of a bead description written by ``_make_description``.

    The one reader for the one format. Keys are capitalised and line-anchored;
    a write that joins them into one lowercase line is invisible here, which
    is exactly the ``work update`` defect this function exists to keep fixed
    (a single owner for both halves of the round trip).
    """
    brief: Dict[str, str] = {}
    for line in (desc or "").splitlines():
        line = line.strip()
        for key in W.BRIEF_FIELDS:
            prefix = "{}:".format(key.capitalize())
            if line.startswith(prefix):
                brief[key] = line.split(":", 1)[1].strip()
                break
    return brief


# ---------------------------------------------------------------------------
# BeadsWorkStore (Tier 1: one-way export, beads as mirror)
# ---------------------------------------------------------------------------

class BeadsWorkStore(WorkStore):
    """Tier 1+ store: herdr-synapse stays source of truth, beads is a rigorous
    mirror (audit trail, dependency graph, priority). Falls back to JSON on
    any beads failure."""

    def __init__(self, tier: int = 1):
        self.tier = tier
        self._json = JsonWorkStore()

    def available(self, team=None) -> bool:
        # Deterministic test hook (F-4): force the fail-closed path without
        # mutating team config or waiting for a manager-nudge cycle.
        if os.environ.get("HERDR_TEAM_FORCE_BEADS_UNAVAILABLE"):
            return False
        if team is not None:
            db_path = get_db_path(team)
            if db_path:
                key = str(db_path)
                cached = _TEAM_AVAILABLE_CACHE.get(key)
                if cached is not None and (time.monotonic() - cached) < _TEAM_AVAILABLE_TTL:
                    return True
                # bd can be momentarily slow under concurrent agent load. A
                # single timeout must not silently demote a beads-mode team to
                # its cache, so retry a few times before declaring it down.
                for attempt in range(3):
                    try:
                        r = subprocess.run(["bd", "--ignore-schema-skew", "--db", db_path, "ping"],
                                           capture_output=True, text=True, timeout=10,
                                           creationflags=_CREATE_NO_WINDOW)
                        if r.returncode == 0:
                            _TEAM_AVAILABLE_CACHE[key] = time.monotonic()
                            return True
                    except (FileNotFoundError, subprocess.TimeoutExpired, OSError):
                        pass
                    if attempt < 2:
                        time.sleep(0.3)
                return False
        return _beads_available()

    @staticmethod
    def _work_id_from_labels(labels: Any) -> Optional[str]:
        """The herdr work id a bead's labels carry, preferring the child's own id."""
        work_labels: List[str] = []
        epic_id = None
        for label in labels or []:
            if not isinstance(label, str):
                continue
            if label.startswith("synapse-work-id:"):
                work_labels.append(label.split(":", 1)[1].strip())
            elif label.startswith("synapse-epic:"):
                epic_id = label.split(":", 1)[1].strip()
        if not work_labels:
            return None
        # A child created before --no-inherit-labels may carry its epic's id too:
        # the child's own id is the one that is not the epic.
        return next((x for x in work_labels if x != epic_id), work_labels[-1])

    def _bead_to_item(self, bead: dict, team, bead_to_w: Optional[Dict[str, str]] = None) -> Optional[W.Item]:
        """Convert a bead JSON dict to a W.Item for Tier 3."""
        bead_id = bead.get("id", "")
        title = bead.get("title", "")
        status_map = {
            "open": W.STATUS_OPEN,
            "in_progress": W.STATUS_IN_PROGRESS,
            "closed": W.STATUS_DONE,
            "blocked": W.STATUS_BLOCKED,
            "deferred": W.STATUS_OPEN,
        }
        bead_status = bead.get("status", "open")
        status = status_map.get(bead_status, W.STATUS_OPEN)

        # Extract W-ID from labels or description
        w_id = self._work_id_from_labels(bead.get("labels", []))
        epic_id = None
        for label in bead.get("labels") or []:
            if isinstance(label, str) and label.startswith("synapse-epic:"):
                epic_id = label.split(":", 1)[1].strip()
                break
        if not w_id:
            # Try to extract from description
            desc = bead.get("description", "")
            for line in desc.splitlines():
                if line.startswith("synapse-work-id:"):
                    w_id = line.split(":", 1)[1].strip()
                    break

        # Build brief from description
        brief = _brief_from_description(bead.get("description", ""))

        # Parse dates
        created_at = bead.get("created_at", "")
        updated_at = bead.get("updated_at", "")

        # Assignee only — ``owner`` on a bead row is the Dolt/database owner
        # (e.g. test@test.local), not the team member who owns the work.
        owner = bead.get("assignee", None)
        if bead_status == "open" and owner:
            # An open bead with an assignee is a herdr "assigned" item: the
            # daemon must nudge its owner to claim, not the manager to assign.
            status = W.STATUS_ASSIGNED

        # Dependencies: the bead graph carries them, so no extra round-trip is needed.
        deps: List[str] = []
        for dep in bead.get("dependencies") or []:
            if not isinstance(dep, dict):
                continue
            if dep.get("type") not in ("blocks", "blocked-by", "depends-on"):
                continue
            other = str(dep.get("depends_on_id") or "")
            if not other or other == str(bead.get("id") or ""):
                continue
            other_w = (bead_to_w or {}).get(other)
            if other_w and other_w != (w_id or bead.get("id")):
                deps.append(other_w)

        rank: Optional[int] = None
        anchor = any(str(lab) == "synapse-anchor" for lab in (bead.get("labels") or []))
        requester_override = next(
            (str(lab).split(":", 1)[1].strip() for lab in (bead.get("labels") or [])
             if isinstance(lab, str) and lab.startswith("synapse-requester:")), None)
        for label in bead.get("labels") or []:
            if isinstance(label, str) and label.startswith("synapse-rank:"):
                try:
                    rank = int(label.split(":", 1)[1])
                except ValueError:
                    rank = None
                break

        # A bead with no work id is not a herdr work item. It is beads-side
        # bookkeeping -- a mint epic, a manual row, a container for rows that
        # are -- and keying it by its raw bead id projected it into the work
        # list under an id the work-id grammar rejects, so `work ready`
        # advertised it while `work claim`/`work show` refused it (RC=2,
        # "a work id looks like W-4"). Measured 2026-12-13 on team git: 355
        # team-labelled beads, 354 carrying synapse-work-id, exactly 1 not --
        # demolith-py6u, the epic Git-Executor created 2026-12-12 to hold the
        # 25 provenance-repair beads (W-554..W-583) as dependents under the
        # GIT-PLAN-RULING-MINT-20261211-0340 ruling, whose own description
        # says "Dry-run only - operator applies". Six projection sites in
        # this file already carry this guard; the ones below did not, so one
        # bead read as work in one path and as nothing in another. None is
        # the refusal every caller of this projection already handles.
        if not w_id:
            return None

        item = W.Item(
            id=w_id,
            title=title,
            requester=requester_override or bead.get("created_by", "human"),
            created_at=created_at,
            brief=brief,
            owner=owner,
            priority=_priority_of_bead(bead),
            rank=rank,
            anchor=anchor,
            deps=deps,
            review_by=[label.split(":", 1)[1].strip()
                       for label in (bead.get("labels") or [])
                       if isinstance(label, str) and label.startswith("synapse-review-by:")],
            status=status,
            updated_at=updated_at,
            updated_by=bead.get("updated_by", None),
            block_reason=None,
            blocked_from=None,
            attempts=[],
            reviews=[],
            history=[],
            rulings=[],
            bead_id=bead_id,
            epic=epic_id,
        )
        return item

    def load_beads(self, team) -> Optional[Dict[str, W.Item]]:
        """Beads-only read. Returns None on any failure — never the JSON cache.

        Manager decisions must fail closed: falling back to a cache that says
        "assigned" when beads says "closed" generates false claim nudges.
        """
        if not self.available(team):
            return None
        db_path = get_db_path(team)
        label = _team_label(team)
        rc, out, err = _run_bd(["list", "--label", label, "--all", "--json"], db_path=db_path)
        if rc != 0 or not out:
            return None
        try:
            beads = json.loads(out)
        except json.JSONDecodeError:
            return None
        if not isinstance(beads, list):
            return None
        bead_to_w: Dict[str, str] = {}
        for bead in beads:
            if not isinstance(bead, dict):
                continue
            wid = self._work_id_from_labels(bead.get("labels", []))
            if wid:
                bead_to_w[str(bead.get("id"))] = wid
        items: Dict[str, W.Item] = {}
        for bead in beads:
            if not isinstance(bead, dict):
                continue
            # Fast projection only: full native reconstruction is reserved for
            # single-item detail paths (R2 §5 "Performance"). Doing it here makes
            # work list / verify / show pay one bd round-trip per bead.
            item = self._bead_to_item(bead, team, bead_to_w)
            if item is None:
                continue
            items[item.id] = item
        return items or None

    def load_beads_with_comments(self, team) -> Optional[List[Dict[str, Any]]]:
        """One bd read: this team's beads with each row's comments populated.

        The batch counterpart of ``load_beads`` plus per-item
        ``load_item_native``. ``--include-comments`` puts the comment bodies on
        the row inside the same process, so a native reconstruction needs no
        per-item `bd state` / `bd comments` / collision round-trips.
        Returns None on any failure (never the JSON cache).
        """
        if not self.available(team):
            return None
        rc, out, _err = _run_bd(
            ["list", "--label", _team_label(team), "--all", "--json",
             "--include-comments", "-n", "0"],
            db_path=get_db_path(team),
        )
        if rc != 0 or not out:
            return None
        try:
            beads = json.loads(out)
        except json.JSONDecodeError:
            return None
        if not isinstance(beads, list):
            return None
        return [b for b in beads if isinstance(b, dict)]

    def load_beads_native(self, team) -> Optional[Dict[str, W.Item]]:
        """Full native reconstruction of every bead (rebuild-cache only)."""
        fast = self.load_beads(team)
        if fast is None:
            return None
        db = get_db_path(team)
        rc, out, _err = _run_bd(["list", "--label", _team_label(team), "--all", "--json"], db_path=db)
        if rc != 0 or not out:
            return None
        try:
            beads = json.loads(out)
        except Exception:
            return None
        wid_map = {}
        for bead in beads if isinstance(beads, list) else []:
            if isinstance(bead, dict):
                wid = self._work_id_from_labels(bead.get("labels", []))
                if wid:
                    wid_map[str(bead.get("id"))] = wid
        items: Dict[str, W.Item] = {}
        for bead in beads if isinstance(beads, list) else []:
            if not isinstance(bead, dict):
                continue
            item = bead_to_item(team, bead, wid_map)
            if item is None:
                return None
            items[item.id] = item
        return items or None

    def _dep_wid_map(self, team, bead: Dict[str, Any]) -> Dict[str, str]:
        """Resolve this bead's dependency BEAD ids to their work ids.

        ``_bead_to_item`` keeps a dependency only when the map resolves it, so a
        missing map is indistinguishable from "no dependencies". The detail read
        therefore has to resolve them: passing ``{}`` made the per-item view
        report ``deps=[]`` while the bulk view reported the real edges, so
        ``_native_append``'s pre-check passed and ``W.append`` refused -- the
        one-sided write window W-61 diagnosed, reproduced live on W-56
        (2026-12-08: a claim was recorded on the bead and refused by the cache).
        """
        dep_ids: List[str] = []
        for dep in (bead.get("dependencies") or []):
            if not isinstance(dep, dict):
                continue
            if (dep.get("dependency_type") or dep.get("type")) not in _BEAD_DEP_TYPES:
                continue
            dep_id = str(dep.get("depends_on_id") or dep.get("id") or "")
            if dep_id and dep_id != str(bead.get("id") or ""):
                dep_ids.append(dep_id)
        mapping: Dict[str, str] = {}
        if not dep_ids:
            return mapping
        db = get_db_path(team)
        for dep_id in dep_ids:
            # One read per edge, the same cost profile this detail path already
            # pays for `bd state` and `bd comments`. Dependencies are few.
            rc, out, _err = _run_bd(["show", dep_id, "--json"], db_path=db)
            if rc != 0 or not out:
                continue
            try:
                row = json.loads(out)
            except Exception:
                continue
            if isinstance(row, list):
                row = row[0] if row else None
            if not isinstance(row, dict):
                continue
            dep_wid = self._work_id_from_labels(row.get("labels", []))
            if dep_wid:
                mapping[dep_id] = dep_wid
        return mapping

    def load_item_native(self, team, wid: str) -> Optional[W.Item]:
        """Reconstruct ONE work item from beads (the only native detail read)."""
        db = get_db_path(team)
        rc, out, _err = _run_bd(
            ["list", "--label", "synapse-work-id:{}".format(wid), "--all", "--json"], db_path=db)
        if rc != 0 or not out:
            return None
        try:
            rows = json.loads(out)
        except Exception:
            return None
        for bead in rows if isinstance(rows, list) else []:
            if not isinstance(bead, dict):
                continue
            item = bead_to_item(team, bead, self._dep_wid_map(team, bead))
            if item is not None and item.id == wid:
                return item
        return None

    def load(self, team) -> Dict[str, W.Item]:
        if self.tier >= 3 and self.available(team):
            loaded = self.load_beads(team)
            if loaded:
                return loaded
        # Fallback to JSON (Tier 1-2 or beads unavailable)
        return self._json.load(team)

    def ready(self, team) -> List[W.Item]:
        if self.tier >= 3 and self.available(team):
            db_path = get_db_path(team)
            label = _team_label(team)
            rc, out, err = _run_bd(["ready", "--label", label, "--json"], db_path=db_path)
            if rc == 0 and out:
                try:
                    beads = json.loads(out)
                    if isinstance(beads, list):
                        items = {}
                        for bead in beads:
                            item = self._bead_to_item(bead, team)
                            if item is None:
                                continue
                            items[item.id] = item
                        if items:
                            return [i for i in W.sorted_items(items) if W.is_ready(i, items)]
                except (json.JSONDecodeError, KeyError, TypeError):
                    pass
        return self._json.ready(team)

    def blocked(self, team) -> List[W.Item]:
        if self.tier >= 3 and self.available(team):
            db_path = get_db_path(team)
            label = _team_label(team)
            rc, out, err = _run_bd(["blocked", "--label", label, "--json"], db_path=db_path)
            if rc == 0 and out:
                try:
                    beads = json.loads(out)
                    if isinstance(beads, list):
                        items = {}
                        for bead in beads:
                            item = self._bead_to_item(bead, team)
                            if item is None:
                                continue
                            items[item.id] = item
                        if items:
                            return [i for i in W.sorted_items(items) if i.status == W.STATUS_BLOCKED]
                except (json.JSONDecodeError, KeyError, TypeError):
                    pass
        return self._json.blocked(team)

    def _bead_id_for_work_id(self, team, work_id: str) -> Optional[str]:
        """Resolve a herdr work id to its bead id: local cache first, then beads."""
        if not work_id:
            return None
        try:
            items = self._json.load(team)
        except Exception:  # noqa: BLE001 - a cache read must not break the mirror
            items = {}
        local = items.get(work_id)
        if local is not None and getattr(local, "bead_id", None):
            return str(local.bead_id)
        if not self.available(team):
            return None
        rc, out, err = _run_bd(
            ["list", "--label", "synapse-work-id:{}".format(work_id), "--all", "--json"],
            db_path=get_db_path(team),
        )
        if rc != 0 or not out:
            return None
        try:
            data = json.loads(out)
        except json.JSONDecodeError:
            return None
        if isinstance(data, list):
            for bead in data:
                if isinstance(bead, dict) and bead.get("id"):
                    return str(bead["id"])
        return None

    def add_mirror(self, team, item: W.Item) -> Optional[str]:
        """Create a bead mirroring a herdr work item. Returns bead_id or None."""
        if not self.available(team):
            return None
        # Idempotent create. A JSON row can lose its ``bead_id`` while beads
        # still holds the bead; creating unconditionally mirrors the same W-ID
        # twice, and readers with a collision guard then refuse the item. This
        # protects every caller, not just `work sync --push` (2026-12-05).
        existing = self._bead_id_for_work_id(team, item.id)
        if existing:
            return existing
        label = _team_label(team)
        desc = _make_description(item)
        args = ["create", item.title, "--description", desc, "--label", label,
                "--label", "synapse-work-id:{}".format(item.id)]
        for extra in item_type_labels(item) + gate_labels(item):
            args += ["--label", extra]
        if W.priority_of(item) != W.DEFAULT_PRIORITY:
            args += ["--priority", str(W.priority_of(item))]
        if getattr(item, "run", None):
            slug = str(item.run)
            if slug.startswith("run:"):
                slug = slug[4:]
            args += ["--label", "run:{}".format(slug)]
        if item.owner:
            args += ["--assignee", item.owner]
        # Tier 4b: a child of an epic is created under the epic's bead, and the
        # parent is promoted to type=epic so bd's own epic/swarm machinery sees it.
        if item.epic:
            parent_bead = self._bead_id_for_work_id(team, item.epic)
            if parent_bead:
                # --no-inherit-labels: a child must not inherit the epic's own
                # synapse-work-id label, or the child would answer to the epic's id.
                args += ["--parent", parent_bead, "--no-inherit-labels",
                         "--label", "synapse-epic:{}".format(item.epic)]
                _run_bd(["update", parent_bead, "--type", "epic"], db_path=get_db_path(team))
        # priority: herdr has no priority; default to 2 (medium)
        args += ["-p", "2"]
        if item.deps:
            # deps added after creation
            pass
        rc, out, err = _run_bd(args, db_path=get_db_path(team))
        if rc != 0:
            return None
        # Parse bead ID from output (bd create prints "Created issue: <id>")
        bead_id = None
        for line in out.splitlines():
            if "Created" in line or "created" in line.lower():
                parts = line.split()
                for p in parts:
                    if p.startswith("bd-") or "-" in p and len(p) > 4:
                        bead_id = p.strip(".,:")
                        break
            # Also try: output might just be the ID
            if bead_id is None and line.strip() and " " not in line.strip():
                bead_id = line.strip()
        # Add dependencies
        if bead_id and item.deps:
            items = self._json.load(team)
            for dep_id in item.deps:
                dep_item = items.get(dep_id)
                if dep_item and getattr(dep_item, "bead_id", None):
                    _run_bd(["dep", "add", bead_id, dep_item.bead_id], db_path=get_db_path(team))
        return bead_id

    def _resolve_bead_id(self, team, item: W.Item) -> Optional[str]:
        """The item's bead, resolving legacy items that never stored a bead_id."""
        stored = getattr(item, "bead_id", None)
        if stored:
            return str(stored)
        return self._bead_id_for_work_id(team, item.id)

    def done_mirror(self, team, item: W.Item, outcome: str, summary: str, evidence: str, owner: str = None) -> None:
        bead_id = self._resolve_bead_id(team, item)
        if not bead_id or not self.available(team):
            return
        args = ["close", bead_id, "--force"]
        if owner:
            args += ["--actor", owner]
        _run_bd(args, db_path=get_db_path(team))
        comment = "outcome: {}\nsummary: {}\nevidence: {}".format(outcome, summary, evidence)
        _run_bd(["comment", bead_id, comment], db_path=get_db_path(team))

    @staticmethod
    def _update_assignee(bead_id: str, owner: str, status: str,
                         db_path: Optional[str]) -> None:
        """Set status + assignee, retrying with --force for a stale live claim.

        `bd update --assignee` refuses to overwrite an in_progress claim held by
        another actor. A herdr `work assign` is an explicit, audited reassignment
        (it posts an unassign note to the previous owner), so retrying with
        --force is the faithful mirror of that decision. Without this the bead
        keeps the old assignee/status and `work verify` reports a critical
        divergence on every reassignment.
        """
        args = ["update", bead_id, "--status", status, "--assignee", owner]
        rc, _out, err = _run_bd(args, db_path=db_path)
        if rc != 0 and "held by" in str(err or "").lower():
            _run_bd(args + ["--force"], db_path=db_path)

    def claim_mirror(self, team, item: W.Item, owner: str) -> None:
        bead_id = self._resolve_bead_id(team, item)
        if not bead_id or not self.available(team):
            return
        self._update_assignee(bead_id, owner, "in_progress", get_db_path(team))

    def assign_mirror(self, team, item: W.Item, owner: str) -> None:
        """Update bead assignee AND status when work is (re)assigned.

        A reassignment closes the previous attempt, so the authoritative bead
        must go back to open + new assignee, not stay in_progress under the old
        owner. Without the status write, verify sees both a status and an
        assignee divergence.
        """
        bead_id = self._resolve_bead_id(team, item)
        if not bead_id or not self.available(team):
            return
        self._update_assignee(bead_id, owner, _status_to_beads(W.STATUS_ASSIGNED),
                              get_db_path(team))

    def cancel_mirror(self, team, item: W.Item, owner: str = None) -> None:
        bead_id = self._resolve_bead_id(team, item)
        if not bead_id or not self.available(team):
            return
        args = ["close", bead_id, "--reason", "cancelled", "--force"]
        if owner:
            args += ["--actor", owner]
        _run_bd(args, db_path=get_db_path(team))

    def rule_mirror(self, team, item: W.Item, outcome: str, status: str,
                    summary: str, evidence: List[str], owner: str = None) -> None:
        """Mirror an operator ruling into beads so a ruled item is not read
        back as still open by the authoritative store."""
        bead_id = self._resolve_bead_id(team, item)
        if not bead_id or not self.available(team):
            return
        comment = "RULING: outcome={} status={}\nsummary: {}\nevidence: {}".format(
            outcome, status, summary, "; ".join(evidence or []))
        _run_bd(["comment", bead_id, comment], db_path=get_db_path(team))
        if status in (W.STATUS_DONE, W.STATUS_CANCELLED, W.STATUS_FAILED):
            args = ["close", bead_id, "--reason", "ruled {} ({})".format(outcome, status), "--force"]
            if owner:
                args += ["--actor", owner]
            _run_bd(args, db_path=get_db_path(team))
        elif status == W.STATUS_BLOCKED:
            _run_bd(["update", bead_id, "--status", "blocked"], db_path=get_db_path(team))

    def reopen_mirror(self, team, item: W.Item, defect: str, owner: str = None) -> None:
        bead_id = self._resolve_bead_id(team, item)
        if not bead_id or not self.available(team):
            return
        args = ["reopen", bead_id, "--force"]
        if owner:
            args += ["--actor", owner]
        _run_bd(args, db_path=get_db_path(team))
        _run_bd(["comment", bead_id, "reopened: {}".format(defect)], db_path=get_db_path(team))

    def bead_statuses(self, team) -> Optional[Dict[str, str]]:
        """Bead id -> stored status, from ONE `bd list`. None when beads is down.

        `work sync` used to read every bead with its own `bd show`; one list
        carries every status the pull comparison needs.
        """
        if not self.available(team):
            return None
        rc, out, _err = _run_bd(
            ["list", "--label", _team_label(team), "--all", "--json"],
            db_path=get_db_path(team),
        )
        if rc != 0 or not out:
            return None
        try:
            beads = json.loads(out)
        except json.JSONDecodeError:
            return None
        if not isinstance(beads, list):
            return None
        statuses: Dict[str, str] = {}
        for bead in beads:
            if isinstance(bead, dict) and bead.get("id"):
                statuses[str(bead["id"])] = str(bead.get("status") or "")
        return statuses

    def beads_by_work_id(self, team) -> Dict[str, str]:
        """W-ID -> bead id, from ONE `bd list`.

        ``work sync --push`` used to create a bead for every item whose JSON row
        had lost its ``bead_id``, so an item that already had a bead got a
        second one (2026-12-05: 6 of 7 active bead-less items already had their
        bead). Resolving the whole team in one read keeps the guard off the
        per-item ``bd show`` path. First bead wins, matching ``sync_pull``.
        """
        if not self.available(team):
            return {}
        rc, out, _err = _run_bd(
            ["list", "--label", _team_label(team), "--all", "--json"],
            db_path=get_db_path(team),
        )
        if rc != 0 or not out:
            return {}
        try:
            beads = json.loads(out)
        except json.JSONDecodeError:
            return {}
        if not isinstance(beads, list):
            return {}
        mapping: Dict[str, str] = {}
        for bead in beads:
            if not isinstance(bead, dict) or not bead.get("id"):
                continue
            wid = self._work_id_from_labels(bead.get("labels", []))
            if wid:
                mapping.setdefault(wid, str(bead["id"]))
        return mapping

    def sync_pull(self, team, adopt_missing: bool = False) -> List[str]:
        """Pull bead status into herdr work items. Returns changed IDs.

        One `bd list` replaces the per-item `bd show` this used to run (a
        ~120-bead team took 150s; the batch takes about a second). A legacy
        item that still has no bead_id, or whose bead sits outside this team
        label, falls back to the single-item resolution, so coverage is
        unchanged.

        ``adopt_missing`` closes the create half of the rebuild-window gap: a
        bead minted after the last rebuild is authoritative but has no cache
        row, so this pull reported nothing and only another rebuild could adopt
        it (W-437..W-446, 2026-12-05). The same `bd list` already names those
        beads, so adopting them costs no extra round-trip. Adopted IDs are left
        out of the returned list (they are already at bead truth) and recorded
        on ``self.last_adopted``.
        """
        self.last_adopted: List[str] = []
        if not self.available(team):
            return []
        changed: List[str] = []
        items = self._json.load(team)
        if not items:
            return []
        db_path = get_db_path(team)
        rc, out, _err = _run_bd(
            ["list", "--label", _team_label(team), "--all", "--json"],
            db_path=db_path,
        )
        statuses: Dict[str, str] = {}
        wid_to_bead: Dict[str, str] = {}
        bead_rows: List[Dict[str, Any]] = []
        if rc == 0 and out:
            try:
                beads = json.loads(out)
            except json.JSONDecodeError:
                beads = None
            for bead in beads if isinstance(beads, list) else []:
                if not isinstance(bead, dict) or not bead.get("id"):
                    continue
                bead_rows.append(bead)
                bead_id = str(bead["id"])
                statuses[bead_id] = str(bead.get("status") or "")
                wid = self._work_id_from_labels(bead.get("labels", []))
                if wid:
                    wid_to_bead.setdefault(wid, bead_id)
        mapping = {
            "open": W.STATUS_OPEN,
            "in_progress": W.STATUS_IN_PROGRESS,
            "closed": W.STATUS_DONE,
            "blocked": W.STATUS_BLOCKED,
        }
        for item in items.values():
            bead_id = str(getattr(item, "bead_id", None) or wid_to_bead.get(item.id) or "")
            bead_status = statuses.get(bead_id) if bead_id else None
            if bead_status is None:
                # Fallback: a stored bead the team-label list did not carry, or
                # a legacy item the label index could not resolve.
                resolved = self._resolve_bead_id(team, item)
                if not resolved:
                    continue
                rc2, out2, _err2 = _run_bd(["show", str(resolved), "--json"], db_path=db_path)
                if rc2 != 0 or not out2:
                    continue
                try:
                    data = json.loads(out2)
                except json.JSONDecodeError:
                    continue
                bead = data[0] if isinstance(data, list) and data else data
                if not isinstance(bead, dict):
                    continue
                bead_status = str(bead.get("status") or "")
            mapped = mapping.get(bead_status)
            if mapped and mapped != item.status:
                changed.append(item.id)
        if adopt_missing and bead_rows:
            for bead in bead_rows:
                wid = self._work_id_from_labels(bead.get("labels", []))
                if not wid or wid in items:
                    continue
                item = bead_to_item(team, bead, {})
                if item is None:
                    continue
                try:
                    if adopt_item_events(team, item):
                        self.last_adopted.append(item.id)
                except Exception:  # noqa: BLE001 - one bead must not fail the pull
                    continue
        return changed

    def repair_terminal(self, team) -> List[str]:
        """Settle every cached row whose bead is already closed or cancelled.

        Returns the repaired W-IDs. This is the incremental form of the terminal
        branch in ``rebuild_cache``: without it the only reconciler for a row
        that closes between rebuilds is another rebuild (W-427).
        """
        if not self.available(team):
            return []
        statuses = self.bead_statuses(team) or {}
        if not statuses:
            return []
        try:
            wid_to_bead = self.beads_by_work_id(team) or {}
        except Exception:  # noqa: BLE001 - resolution is best-effort; stored ids still work
            wid_to_bead = {}
        try:
            items = self._json.load(team)
        except Exception:  # noqa: BLE001 - an unreadable cache is a rebuild's job
            return []
        repaired: List[str] = []
        for item in items.values():
            if item.status in W.FINAL:
                continue
            bead_id = str(getattr(item, "bead_id", None) or wid_to_bead.get(item.id) or "")
            if not bead_id:
                continue
            bead_status = statuses.get(bead_id)
            if bead_status not in ("closed", "cancelled"):
                continue
            if append_repair_event(team, item, bead_status):
                repaired.append(item.id)
        return repaired

    def repair_deps(self, team) -> List[str]:
        """Align a live row's dependency set with the bead's edges.

        `sync --pull` reconciles status and ownership only, so a dependency the
        bead gained after the row was created never reached the cache: `work
        verify` reported `deps_mismatch` for W-437 and W-441..W-446 (2026-12-05)
        and no verb could clear it short of a full rebuild. Beads is
        authoritative for the graph, so replay the difference cache-side from
        one `bd list`, the way `repair_terminal` replays a terminal status.
        """
        if not self.available(team):
            return []
        db_path = get_db_path(team)
        rc, out, _err = _run_bd(
            ["list", "--label", _team_label(team), "--all", "--json"], db_path=db_path)
        if rc != 0 or not out:
            return []
        try:
            rows = json.loads(out)
        except json.JSONDecodeError:
            return []
        if not isinstance(rows, list):
            return []
        # Bead id -> work id, the direction the dependency edges need (a dep
        # names a bead). The item's own bead resolves the other way.
        bead_to_wid: Dict[str, str] = {}
        wid_to_bead: Dict[str, str] = {}
        by_bead: Dict[str, Dict[str, Any]] = {}
        for row in rows:
            if not isinstance(row, dict) or not row.get("id"):
                continue
            bead_id = str(row["id"])
            by_bead[bead_id] = row
            wid = self._work_id_from_labels(row.get("labels", []))
            if wid:
                bead_to_wid.setdefault(bead_id, wid)
                wid_to_bead.setdefault(wid, bead_id)
        try:
            items = self._json.load(team)
        except Exception:  # noqa: BLE001 - an unreadable cache is a rebuild's job
            return []
        repaired: List[str] = []
        for item in items.values():
            if item.status in W.FINAL:
                continue
            bead_id = str(getattr(item, "bead_id", None) or wid_to_bead.get(item.id) or "")
            row = by_bead.get(bead_id)
            if row is None:
                continue
            bead_deps = set()
            for dep in (row.get("dependencies") or []):
                if not isinstance(dep, dict):
                    continue
                if (dep.get("dependency_type") or dep.get("type")) not in _BEAD_DEP_TYPES:
                    continue
                dep_wid = bead_to_wid.get(str(dep.get("id") or dep.get("depends_on_id") or ""))
                if dep_wid:
                    bead_deps.add(dep_wid)
            if bead_deps == set(str(d) for d in (item.deps or [])):
                continue
            if append_deps_repair(team, item, bead_deps, bead_id):
                repaired.append(item.id)
        return repaired

    def repair_review_by(self, team) -> List[str]:
        """Align a row's reviewer list with the bead's `synapse-review-by:` labels.

        The reviewer list is native truth, so `verify` compares the cache's
        `review_by` against the bead labels for every row -- a final row
        included. A row whose create event carried no reviewer while its bead
        names one is therefore reported `cache_fresh:false` for the rest of its
        life, and no verb updates a settled row (W-439, 2026-12-05). The repair
        is a cache update carrying the labels, the same one a rebuild emits.
        """
        if not self.available(team):
            return []
        db_path = get_db_path(team)
        rc, out, _err = _run_bd(
            ["list", "--label", _team_label(team), "--all", "--json"], db_path=db_path)
        if rc != 0 or not out:
            return []
        try:
            rows = json.loads(out)
        except json.JSONDecodeError:
            return []
        if not isinstance(rows, list):
            return []
        by_wid: Dict[str, tuple] = {}
        for row in rows:
            if not isinstance(row, dict) or not row.get("id"):
                continue
            wid = self._work_id_from_labels(row.get("labels", []))
            if not wid:
                continue
            reviewers = sorted({
                str(lab).split(":", 1)[1]
                for lab in (row.get("labels") or [])
                if str(lab).startswith("synapse-review-by:")})
            by_wid.setdefault(wid, (str(row["id"]), reviewers))
        try:
            items = self._json.load(team)
        except Exception:  # noqa: BLE001 - an unreadable cache is a rebuild's job
            return []
        repaired: List[str] = []
        for item in items.values():
            hit = by_wid.get(item.id)
            if hit is None:
                continue
            bead_id, reviewers = hit
            if sorted(str(r) for r in (item.review_by or [])) == reviewers:
                continue
            if append_review_by_repair(team, item, reviewers, bead_id):
                repaired.append(item.id)
        return repaired

    def repair_status_owner(self, team) -> List[str]:
        """Adopt bead status/assignee for live rows where cache lacks owner.

        `verify` reports `assignee_mismatch` when a bead has an assignee but the
        cache row's owner is empty or differs. This repair syncs both status and
        owner from the bead to the cache in a single update event, the same way
        a rebuild would. Returns repaired W-IDs.
        """
        if not self.available(team):
            return []
        db_path = get_db_path(team)
        rc, out, _err = _run_bd(
            ["list", "--label", _team_label(team), "--all", "--json"],
            db_path=db_path,
        )
        if rc != 0 or not out:
            return []
        try:
            rows = json.loads(out)
        except json.JSONDecodeError:
            return []
        if not isinstance(rows, list):
            return []

        # Build maps: bead_id -> (status, assignee), work_id -> bead_id
        bead_info: Dict[str, Tuple[str, str]] = {}
        wid_to_bead: Dict[str, str] = {}
        for row in rows:
            if not isinstance(row, dict) or not row.get("id"):
                continue
            bead_id = str(row["id"])
            bead_status = str(row.get("status") or "")
            assignee = str(row.get("assignee") or "")
            if bead_status or assignee:
                bead_info[bead_id] = (bead_status, assignee)
            wid = self._work_id_from_labels(row.get("labels", []))
            if wid:
                wid_to_bead.setdefault(wid, bead_id)

        # Map bead status to herdr status
        mapping = {
            "open": W.STATUS_OPEN,
            "in_progress": W.STATUS_IN_PROGRESS,
            "closed": W.STATUS_DONE,
            "blocked": W.STATUS_BLOCKED,
        }

        try:
            items = self._json.load(team)
        except Exception:  # noqa: BLE001
            return []

        repaired: List[str] = []
        for item in items.values():
            if item.status in W.FINAL:
                continue
            bead_id = str(getattr(item, "bead_id", None) or wid_to_bead.get(item.id) or "")
            info = bead_info.get(bead_id)
            if not info:
                continue
            bead_status, assignee = info
            if not assignee:
                continue  # No assignee to adopt

            mapped_status = mapping.get(bead_status)
            needs_status = mapped_status and mapped_status != item.status
            needs_owner = assignee and assignee != (item.owner or "")

            if not needs_status and not needs_owner:
                continue

            # Apply status if bead has one, otherwise keep current
            target_status = mapped_status if mapped_status else item.status
            target_owner = assignee

            if append_status_owner_repair(team, item, target_status, target_owner, bead_id):
                repaired.append(item.id)
        return repaired

    def clear_resolved_fault(self, team) -> Optional[str]:
        """Clear a recorded CC-01 fault whose cause no longer reproduces.

        A fault is only cleared by a full rebuild, so a write that failed before
        the resolution fix kept `cache_fresh:false` for the rest of the team's
        life (`no bead for W-441 (op=settle)`, recorded 2026-12-05 20:55 and
        still reported at 21:01 although the bead existed by then). The recorded
        fault names the work id; when that row now resolves to a bead through
        the same path the write takes, the condition has been repaired and the
        fault is stale. Returns the cleared text, or None when nothing is safe
        to clear.
        """
        fault = native_fault(team)
        if not fault:
            return None
        match = re.search(r"W-\d+", fault)
        if not match:
            return None  # a fault that names no row is not ours to judge
        try:
            items = self._json.load(team)
        except Exception:  # noqa: BLE001 - an unreadable cache is a rebuild's job
            return None
        item = items.get(match.group(0))
        if item is None:
            return None
        bead_id = str(getattr(item, "bead_id", None) or "")
        if not bead_id:
            try:
                bead_id = str(self.beads_by_work_id(team).get(item.id) or "")
            except Exception:  # noqa: BLE001 - unresolved is not cleared
                bead_id = ""
        if not bead_id:
            bead_id = str(self._resolve_bead_id(team, item) or "")
        if not bead_id:
            return None
        clear_native_fault(team)
        return fault.strip()

    # ------------------------------------------------------------------
    # Merge-Slot Methods (Tier 4a)
    # ------------------------------------------------------------------

    def merge_slot_status(self, team) -> Dict[str, Any]:
        """Check merge slot availability.

        Returns:
            {"available": bool, "holder": Optional[str], "raw_output": str}
        """
        if not self.available(team):
            return {"available": False, "holder": None, "raw_output": ""}
        rc, out, err = _run_bd(["merge-slot", "check", "--json"], db_path=get_db_path(team))
        if rc != 0:
            # Try text output if --json not supported
            rc, out, err = _run_bd(["merge-slot", "check"], db_path=get_db_path(team))
            if rc != 0:
                return {"available": False, "holder": None, "raw_output": err or out}
        try:
            data = json.loads(out)
            if "not found" in str(data.get("error") or "").lower():
                return {
                    "available": True, "holder": None, "initialized": False,
                    "note": "merge slot has not been created yet", "raw_output": out
                }
            return {
                "available": data.get("available", False),
                "holder": data.get("holder"),
                "initialized": True,
                "raw_output": out
            }
        except json.JSONDecodeError:
            # Parse text output
            text = out.strip()
            if "available" in text.lower():
                return {"available": True, "holder": None, "raw_output": text}
            elif "held by" in text.lower():
                # Extract holder from "held by <name>"
                import re
                match = re.search(r"held by ([\w\-]+)", text)
                holder = match.group(1) if match else None
                return {"available": False, "holder": holder, "raw_output": text}
            return {"available": False, "holder": None, "raw_output": text}

    def merge_slot_acquire(self, team, holder: str, wait: bool = False) -> Dict[str, Any]:
        """Acquire merge slot.

        Returns:
            {"success": bool, "error": Optional[str], "raw_output": str}
        """
        if not self.available(team):
            return {"success": False, "error": "beads unavailable", "raw_output": ""}
        args = ["merge-slot", "acquire", "--holder", holder]
        if wait:
            args.append("--wait")
        rc, out, err = _run_bd(args, db_path=get_db_path(team))
        return {
            "success": rc == 0,
            "error": err if rc != 0 else None,
            "raw_output": out
        }

    def merge_slot_release(self, team, holder: str) -> Dict[str, Any]:
        """Release merge slot.

        Returns:
            {"success": bool, "error": Optional[str], "raw_output": str}
        """
        if not self.available(team):
            return {"success": False, "error": "beads unavailable", "raw_output": ""}
        args = ["merge-slot", "release", "--holder", holder]
        rc, out, err = _run_bd(args, db_path=get_db_path(team))
        return {
            "success": rc == 0,
            "error": err if rc != 0 else None,
            "raw_output": out
        }

    # ------------------------------------------------------------------
    # Epic Methods (Tier 4b)
    # ------------------------------------------------------------------

    def _epic_children_beads(self, team, bead_id: str) -> List[Dict[str, Any]]:
        """The bead rows that are children of ``bead_id`` (closed ones included)."""
        if not bead_id or not self.available(team):
            return []
        rc, out, err = _run_bd(["children", bead_id, "--json"], db_path=get_db_path(team))
        if rc != 0 or not out:
            return []
        try:
            data = json.loads(out)
        except json.JSONDecodeError:
            return []
        return [b for b in data if isinstance(b, dict)] if isinstance(data, list) else []

    @staticmethod
    def _epic_waves(children: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        """Bucket children into waves by ``blocks`` depth (wave 1 = nothing blocks it).

        ``bd children --json`` carries each child's dependency rows, so the wave
        is computed from the bead graph itself and never from a local guess.
        """
        child_ids = {str(c.get("id")) for c in children}
        blockers: Dict[str, List[str]] = {}
        for child in children:
            cid = str(child.get("id"))
            deps = []
            for dep in child.get("dependencies") or []:
                if not isinstance(dep, dict):
                    continue
                if dep.get("type") not in ("blocks", "blocked-by", "depends-on"):
                    continue
                other = str(dep.get("depends_on_id") or "")
                if other in child_ids and other != cid:
                    deps.append(other)
            blockers[cid] = deps
        depth: Dict[str, int] = {}

        def _depth(cid: str, seen: frozenset) -> int:
            if cid in depth:
                return depth[cid]
            if cid in seen:
                return 0  # a cycle: count it as a root instead of recursing forever
            deps = blockers.get(cid, [])
            value = 0 if not deps else 1 + max(_depth(d, seen | {cid}) for d in deps)
            depth[cid] = value
            return value

        buckets: Dict[int, List[Dict[str, Any]]] = {}
        for child in children:
            cid = str(child.get("id"))
            if child.get("status") == "closed":
                continue
            buckets.setdefault(_depth(cid, frozenset()), []).append(child)
        out = []
        for index in sorted(buckets):
            wave = buckets[index]
            out.append({
                "wave": index + 1,
                "total": len(wave),
                "active": sum(1 for c in wave if c.get("status") == "in_progress"),
                "ids": [str(c.get("id")) for c in wave],
            })
        return out

    def epic_status(self, team, epic_id: str) -> Dict[str, Any]:
        """Completion status for one epic, computed from beads.

        Counts are bead truth (``bd children`` + ``bd ready --parent``), not the
        local cache: an epic that is done in beads reads done here.
        """
        result: Dict[str, Any] = {
            "epic": epic_id, "bead_id": None, "available": False,
            "total": 0, "done": 0, "active": 0, "ready": 0, "blocked": 0,
            "remaining": 0, "complete": False, "waves": [], "children": [],
            "error": None,
        }
        if not self.available(team):
            result["error"] = "beads unavailable"
            return result
        bead_id = self._bead_id_for_work_id(team, epic_id)
        result["bead_id"] = bead_id
        if not bead_id:
            result["error"] = "epic {} has no bead yet".format(epic_id)
            return result
        result["available"] = True
        beads = self._epic_children_beads(team, bead_id)

        ready_ids = set()
        rc, out, err = _run_bd(["ready", "--parent", bead_id, "--json", "-n", "0"],
                               db_path=get_db_path(team))
        if rc == 0 and out:
            try:
                data = json.loads(out)
                if isinstance(data, list):
                    ready_ids = {str(b.get("id")) for b in data if isinstance(b, dict)}
            except json.JSONDecodeError:
                pass

        children = []
        for bead in beads:
            cid = str(bead.get("id"))
            w_ids = []
            for label in bead.get("labels") or []:
                if isinstance(label, str) and label.startswith("synapse-work-id:"):
                    w_ids.append(label.split(":", 1)[1])
            w_id = next((x for x in w_ids if x != epic_id), w_ids[-1] if w_ids else None)
            children.append({
                "id": cid,
                "work_id": w_id,
                "title": bead.get("title"),
                "status": bead.get("status"),
                "assignee": bead.get("assignee"),
                "ready": cid in ready_ids,
                "bead_id": cid,
            })

        done = [c for c in children if c["status"] == "closed"]
        active = [c for c in children if c["status"] == "in_progress"]
        ready = [c for c in children if c["ready"]]
        blocked = [c for c in children
                   if c["status"] == "blocked" or
                   (c["status"] in ("open", "deferred") and not c["ready"])]
        result.update({
            "total": len(children),
            "done": len(done),
            "active": len(active),
            "ready": len(ready),
            "blocked": len(blocked),
            "remaining": len(children) - len(done),
            "complete": bool(children) and all(c["status"] == "closed" for c in children),
            "waves": self._epic_waves(beads),
            "children": children,
        })
        return result

    def epic_list(self, team) -> List[Dict[str, Any]]:
        """This team's epic beads, as rows with their work id resolved."""
        if not self.available(team):
            return []
        rc, out, err = _run_bd(
            ["list", "--label", _team_label(team), "--type", "epic", "--all", "--json", "-n", "0"],
            db_path=get_db_path(team),
        )
        if rc != 0 or not out:
            return []
        try:
            data = json.loads(out)
        except json.JSONDecodeError:
            return []
        rows = []
        for bead in data if isinstance(data, list) else []:
            if not isinstance(bead, dict):
                continue
            w_id = None
            for label in bead.get("labels") or []:
                if isinstance(label, str) and label.startswith("synapse-work-id:"):
                    w_id = label.split(":", 1)[1]
                    break
            rows.append({"bead_id": bead.get("id"), "work_id": w_id,
                         "title": bead.get("title"), "status": bead.get("status")})
        return rows

    def epic_close_eligible(self, team, dry_run: bool = False) -> Dict[str, Any]:
        """Close (or preview closing) this team's epics whose children are all closed."""
        if not self.available(team):
            return {"available": False, "eligible": [], "closed": 0, "error": "beads unavailable"}
        label = _team_label(team)
        rc, out, err = _run_bd(
            ["list", "--label", label, "--type", "epic", "--all", "--json", "-n", "0"],
            db_path=get_db_path(team),
        )
        if rc != 0:
            return {"available": True, "eligible": [], "closed": 0, "error": err or out}
        try:
            epics = json.loads(out) if out else []
        except json.JSONDecodeError:
            epics = []
        eligible: List[Dict[str, Any]] = []
        closed = 0
        for epic in epics if isinstance(epics, list) else []:
            if not isinstance(epic, dict) or epic.get("status") == "closed":
                continue
            bead_id = str(epic.get("id"))
            children = self._epic_children_beads(team, bead_id)
            if not children:
                continue
            if not all(c.get("status") == "closed" for c in children):
                continue
            w_id = None
            for lab in epic.get("labels") or []:
                if isinstance(lab, str) and lab.startswith("synapse-work-id:"):
                    w_id = lab.split(":", 1)[1]
                    break
            entry = {"bead_id": bead_id, "work_id": w_id, "title": epic.get("title"),
                     "children": len(children), "closed": False}
            if not dry_run:
                rc2, out2, err2 = _run_bd(
                    ["close", bead_id, "--reason", "All children completed", "--force"],
                    db_path=get_db_path(team),
                )
                entry["closed"] = rc2 == 0
                if rc2 != 0:
                    entry["error"] = err2 or out2
                else:
                    closed += 1
            eligible.append(entry)
        return {"available": True, "dry_run": dry_run, "eligible": eligible,
                "count": len(eligible), "closed": closed, "error": None}

    # ------------------------------------------------------------------
    # Swarm Methods (Tier 4b)
    # ------------------------------------------------------------------

    def swarm_create(self, team, epic_id: str, coordinator: Optional[str] = None) -> Dict[str, Any]:
        """Create a swarm molecule over the epic's bead."""
        if not self.available(team):
            return {"success": False, "error": "beads unavailable", "raw_output": ""}
        bead_id = self._bead_id_for_work_id(team, epic_id)
        if not bead_id:
            return {"success": False, "error": "epic {} has no bead yet".format(epic_id),
                    "raw_output": ""}
        args = ["swarm", "create", bead_id]
        if coordinator:
            args += ["--coordinator", coordinator]
        rc, out, err = _run_bd(args, db_path=get_db_path(team), timeout=30)
        return {"success": rc == 0, "bead_id": bead_id, "raw_output": out,
                "error": err if rc != 0 else None}

    def swarm_status(self, team, epic_id: str) -> Dict[str, Any]:
        """Wave/state status of the epic's swarm, computed by bd from beads."""
        if not self.available(team):
            return {"available": False, "error": "beads unavailable", "raw_output": ""}
        bead_id = self._bead_id_for_work_id(team, epic_id)
        if not bead_id:
            return {"available": False, "error": "epic {} has no bead yet".format(epic_id),
                    "raw_output": ""}
        rc, out, err = _run_bd(["swarm", "status", bead_id, "--json"],
                               db_path=get_db_path(team), timeout=30)
        if rc != 0:
            return {"available": False, "error": err or out, "raw_output": out}
        try:
            data = json.loads(out)
        except json.JSONDecodeError:
            return {"available": True, "bead_id": bead_id, "raw_output": out,
                    "parsed": None, "error": None}
        return {"available": True, "bead_id": bead_id, "raw_output": out,
                "parsed": data, "error": None}

    def swarm_validate(self, team, epic_id: str, verbose: bool = False) -> Dict[str, Any]:
        """Validate the epic's dependency structure and report the ready fronts."""
        if not self.available(team):
            return {"available": False, "error": "beads unavailable", "raw_output": ""}
        bead_id = self._bead_id_for_work_id(team, epic_id)
        if not bead_id:
            return {"available": False, "error": "epic {} has no bead yet".format(epic_id),
                    "raw_output": ""}
        args = ["swarm", "validate", bead_id]
        if verbose:
            args.append("--verbose")
        rc, out, err = _run_bd(args, db_path=get_db_path(team), timeout=30)
        return {"available": True, "bead_id": bead_id, "valid": rc == 0,
                "raw_output": out, "error": None if rc == 0 else (err or out)}



# ---------------------------------------------------------------------------
# Tier 4 Parallel — Dual-write Mode (beads:tier4:parallel)
# ---------------------------------------------------------------------------

class Tier4ParallelWorkStore(BeadsWorkStore):
    """
    Tier 4 Parallel Mode — Beads-primary with parallel JSON write.

    Like BeadsWorkStore (Tier 3) but also writes every operation to the local
    JSON cache for verification. The daemon runs periodic verification
    comparing beads vs JSON. Safe cutover to beads-only (beads:tier4) when
    verification shows zero critical divergences.
    """

    def __init__(self):
        super().__init__(tier=4)

    # ------------------------------------------------------------------
    # Dual-write helpers
    # ------------------------------------------------------------------

    def _json_sync_update(self, team, item: W.Item, status: str = None,
                          owner: str = None, outcome: str = None,
                          summary: str = None, evidence: str = None) -> None:
        """Update JSON cache for verification purposes."""
        try:
            from herdr_team import store as _store
            with _store.team_lock(team):
                items = W.load(team)
                if item.id in items:
                    updated = items[item.id]
                    if status:
                        updated.status = status
                    if owner:
                        updated.owner = owner
                    if outcome:
                        updated.outcome = outcome
                    if summary:
                        updated.summary = summary
                    if evidence:
                        updated.evidence = evidence
                    # Append update event
                    event = {
                        "id": item.id,
                        "op": "update",
                        "status": status,
                        "owner": owner,
                        "outcome": outcome,
                        "summary": summary,
                        "evidence": evidence,
                        "parallel_write": True,
                    }
                    W.append(team, event)
        except Exception:
            pass  # JSON write is best-effort in parallel mode

    # ------------------------------------------------------------------
    # Override BeadsWorkStore methods for dual-write
    # ------------------------------------------------------------------

    def add_mirror(self, team, item: W.Item) -> Optional[str]:
        """Override: create bead AND write to JSON."""
        bead_id = super().add_mirror(team, item)
        if bead_id:
            self._json_sync_update(team, item)
        return bead_id

    def claim_mirror(self, team, item: W.Item, owner: str) -> None:
        """Override: claim in beads AND write to JSON."""
        super().claim_mirror(team, item, owner)
        self._json_sync_update(team, item, status=W.STATUS_IN_PROGRESS, owner=owner)

    def done_mirror(self, team, item: W.Item, outcome: str, summary: str,
                    evidence: str, owner: str = None) -> None:
        """Override: mark done in beads AND write to JSON."""
        super().done_mirror(team, item, outcome, summary, evidence, owner)
        self._json_sync_update(team, item, status=W.STATUS_DONE,
                               outcome=outcome, summary=summary, evidence=evidence)

    def cancel_mirror(self, team, item: W.Item, owner: str = None) -> None:
        """Override: cancel in beads AND write to JSON."""
        super().cancel_mirror(team, item, owner)
        self._json_sync_update(team, item, status=W.STATUS_CANCELLED, owner=owner)

    def reopen_mirror(self, team, item: W.Item, defect: str, owner: str = None) -> None:
        """Override: reopen in beads AND write to JSON."""
        super().reopen_mirror(team, item, defect, owner)
        self._json_sync_update(team, item, status=W.STATUS_OPEN, owner=owner)

    # ------------------------------------------------------------------
    # Verification
    # ------------------------------------------------------------------

    def verify(self, team, verbose: bool = False) -> Dict[str, Any]:
        """
        Compare beads vs JSON to detect divergences.

        Returns: {
            "total": int,           # Total items in beads
            "divergent": int,       # Items with divergence
            "critical": int,        # High-severity divergences
            "warning": int,         # Medium/Low-severity divergences
            "divergences": [...],   # List of divergent items
            "errors": [...]         # Verification errors
        }
        """
        result = {
            "total": 0,
            "divergent": 0,
            "critical": 0,
            "warning": 0,
            "divergences": [],
            "errors": [],
            "residue": {"issues": 0},
            "beads_native": native_enabled(team),
            "cache_fresh": True,
            "stale_items": [],
            "unprojected": [],
            "unprojected_count": 0,
        }

        if not self.available(team):
            result["errors"].append("beads not available")
            return result

        try:
            # Query beads directly (not via load() which returns Items). The
            # comment bodies ride on the same rows (``--include-comments``), so
            # the native-status reads below resolve from this one process
            # instead of paying ``bd state`` + ``bd comments`` per bead: on the
            # synapse team that was 30 rows x 2 calls x ~1s = the 40-55s that
            # blocked the daemon's tick every five minutes (measured
            # 2026-12-09). ``-n 0`` keeps the projection complete past bd's
            # default limit; a row without a ``comments`` key simply has none.
            db_path = get_db_path(team)
            label = _team_label(team)
            rc, out, err = _run_bd(
                ["list", "--label", label, "--all", "--json", "--include-comments", "-n", "0"],
                db_path=db_path)
            if rc != 0 or not out:
                result["errors"].append("bd list failed: {}".format(err))
                return result

            beads = json.loads(out)
            if not isinstance(beads, list):
                result["errors"].append("unexpected bd list output format")
                return result
            
            result["total"] = len(beads)
            if not beads:
                # An empty bead list while the cache has items is a broken read,
                # not a clean team. `work verify` used to print "clean!" here.
                try:
                    cached = W.load(team)
                except Exception:
                    cached = {}
                if cached:
                    result["errors"].append(
                        "bd list returned no beads but the cache has {} items".format(len(cached)))
                    result["cache_fresh"] = False
                return result

            # Load JSON
            try:
                json_items = W.load(team)
            except Exception as e:
                result["errors"].append(f"JSON load error: {e}")
                return result

            # Build map: W-N -> json_item for easy lookup
            json_by_w_id = {item.id: item for item in json_items.values()}
            # Bead id -> W-N, so dependency edges can be compared as work ids.
            bead_to_wid: Dict[str, str] = {}
            for row in beads:
                if not isinstance(row, dict):
                    continue
                for lab in (row.get("labels") or []):
                    if isinstance(lab, str) and lab.startswith("synapse-work-id:"):
                        bead_to_wid[str(row.get("id"))] = lab.split(":", 1)[1].strip()
                        break

            # Compare each bead
            # W-647: a team-labelled bead with no `synapse-work-id:` label is
            # unprojectable, so it never reaches the comparison below. `total`
            # already counts it; collecting the names here is what stops the
            # skip from being silent.
            unprojected: List[Dict[str, Any]] = []
            for bead in beads:
                # Get W-N ID from label
                w_id = None
                for label_val in bead.get("labels", []):
                    if label_val.startswith("synapse-work-id:"):
                        w_id = label_val.replace("synapse-work-id:", "")
                        break

                if not w_id:
                    unprojected.append({
                        "bead_id": bead.get("id"),
                        "title": str(bead.get("title") or "")[:120],
                    })
                    continue  # No matching JSON item

                # Find JSON item
                json_item = json_by_w_id.get(w_id)
                if not json_item:
                    result["divergences"].append({
                        "w_id": w_id,
                        "bead_id": bead.get("id"),
                        "beads_status": bead.get("status", ""),
                        "json_status": "MISSING",
                        "severity": "medium",
                        "type": "json_missing"
                    })
                    result["divergent"] += 1
                    result["warning"] += 1
                    continue

                # Compare status
                beads_status = bead.get("status", "")
                json_status = json_item.status

                # Normalize status comparison. bd has no `in_review` status: the
                # authoritative native dimension (awaiting/changes) carries it.
                # Comparing raw bead status alone reported a permanent
                # `closed vs in_review` divergence for every reviewable item.
                beads_normalized = self._normalize_status_for_verify(bead)
                json_normalized = json_status
                # Only pay for the native state read where the raw comparison
                # disagrees; doing it for every bead made verify take minutes.
                if (beads_normalized != json_normalized and native_enabled(team)
                        and any(str(lab).startswith("synapse-review-by:")
                                for lab in (bead.get("labels") or []))):
                    derived = _bead_native_status(team, bead, inline_comments=True)
                    if derived:
                        beads_normalized = derived

                # beads has no distinct "cancelled" state: a closed bead is
                # the authoritative equivalent of a cancelled herdr item.
                already_aligned = (bead.get("status") == "closed" and
                                   json_item.status == W.STATUS_CANCELLED)
                if beads_normalized != json_normalized and not already_aligned:
                    result["divergences"].append({
                        "w_id": w_id,
                        "bead_id": bead.get("id"),
                        "beads_status": beads_status,
                        "json_status": json_status,
                        "severity": "high",
                        "type": "status_mismatch"
                    })
                    result["divergent"] += 1
                    result["critical"] += 1

                # Compare the dependency graph too. Before this, an unwired
                # graph (deps present in cache, absent in bd) was invisible to
                # work verify -- exactly the silent dep-bridge defect.
                # Dependency edges only schedule open work: on a terminal item
                # they are inert history, and a non-native mirror cannot be
                # corrected through the CLI (work update is refused on final
                # items). Comparing them there produced a permanent, unfixable
                # divergence (model-experts W-211).
                bead_deps = set()
                cache_deps = set(str(d) for d in (json_item.deps or []))
                if json_item.status not in W.FINAL:
                    for dep in (bead.get("dependencies") or []):
                        if not isinstance(dep, dict):
                            continue
                        if (dep.get("dependency_type") or dep.get("type")) not in _BEAD_DEP_TYPES:
                            continue
                        dep_bead = str(dep.get("id") or dep.get("depends_on_id") or "")
                        wid_dep = bead_to_wid.get(dep_bead)
                        if wid_dep:
                            bead_deps.add(wid_dep)
                if json_item.status not in W.FINAL and bead_deps != cache_deps:
                    result["divergences"].append({
                        "w_id": w_id,
                        "bead_id": bead.get("id"),
                        "beads_deps": sorted(bead_deps),
                        "json_deps": sorted(cache_deps),
                        "severity": "high",
                        "type": "deps_mismatch"
                    })
                    result["divergent"] += 1
                    result["critical"] += 1

                # Compare assignee. On a settled item the owner is historical
                # metadata, not actionable state — a legacy mismatch there is
                # not a divergence that should block cutover.
                beads_assignee = bead.get("assignee", "")
                json_assignee = json_item.owner or ""
                if (beads_assignee and json_assignee and
                        beads_assignee != json_assignee and
                        json_item.status not in W.FINAL):
                    result["divergences"].append({
                        "w_id": w_id,
                        "bead_id": bead.get("id"),
                        "beads_assignee": beads_assignee,
                        "json_assignee": json_assignee,
                        "severity": "high",
                        "type": "assignee_mismatch"
                    })
                    result["divergent"] += 1
                    result["critical"] += 1

            # W-647: name the beads this run could not project. Without this,
            # `total` counts a row that no divergence, no residue class and no
            # cache comparison ever mentions -- the invisible phantom.
            result["unprojected"] = unprojected[:10]
            result["unprojected_truncated"] = len(unprojected) > 10
            result["unprojected_count"] = len(unprojected)

            # Advisory residue check (F-8): gate/label/tracker/probe clutter that
            # work-item comparison cannot see. Never changes divergence counts.
            try:
                from herdr_team import tier4 as _t4
                result["residue"] = _t4.verify_residue(team)
            except Exception as exc:  # noqa: BLE001 - advisory only
                result["residue"] = {"issues": 0, "errors": [str(exc)]}

            # Native mode: beads is authoritative; a bead/cache disagreement is a
            # fault (CC-01), not a benign divergence.
            if native_enabled(team):
                try:
                    # Fast projection plus a state read only for items whose
                    # cache says "in review": review state lives in the native
                    # dimension, which the projection cannot see. Full
                    # reconstruction here cost one bd round-trip per bead, and
                    # ``load_beads`` paid its own ``bd list`` for rows verify had
                    # already read; projecting from the rows in hand removes that
                    # whole subprocess (2026-12-09).
                    native_items: Dict[str, W.Item] = {}
                    for bead in beads:
                        if not isinstance(bead, dict):
                            continue
                        nitem = self._bead_to_item(bead, team, bead_to_wid)
                        if nitem is None:
                            continue
                        native_items[nitem.id] = nitem
                    cache_items = W.load(team)
                    stale = []
                    bead_by_wid = {}
                    for row in beads:
                        if not isinstance(row, dict):
                            continue
                        wid_row = bead_to_wid.get(str(row.get("id")))
                        if wid_row:
                            bead_by_wid[wid_row] = row
                    equivalent = (frozenset(("cancelled", "done")),
                                  frozenset(("open", "assigned")),
                                  frozenset(("done", "closed")))
                    for wid, nitem in native_items.items():
                        citem = cache_items.get(wid)
                        if citem is None:
                            # A cache-missing bead is already reported by the normal
                            # divergence pass (e.g. the accepted W-TEST warning).
                            continue
                        if citem.status != nitem.status:
                            # The fast projection cannot see native state or
                            # attempt outcomes. Resolve only where it disagrees
                            # with the cache: that keeps verify to seconds.
                            row = bead_by_wid.get(wid)
                            if row is not None:
                                derived = _bead_native_status(team, row, inline_comments=True)
                                if derived:
                                    nitem.status = derived
                        statuses_equal = (citem.status == nitem.status or
                                          frozenset((citem.status, nitem.status)) in equivalent)
                        if not statuses_equal or \
                           set(getattr(citem, "review_by", [])) != set(nitem.review_by):
                            stale.append(wid)
                    # Live seats write while verify runs; a single read can see
                    # a bead mid-write and call the cache stale. Re-check each
                    # candidate against a fresh cache snapshot before reporting.
                    if stale:
                        fresh_cache = W.load(team)
                        still_stale = []
                        for wid in stale:
                            citem = fresh_cache.get(wid)
                            row = bead_by_wid.get(wid)
                            if citem is None or row is None:
                                still_stale.append(wid)
                                continue
                            derived = _bead_native_status(team, row, inline_comments=True)
                            native_status = derived or self._normalize_status_for_verify(row)
                            equal = (citem.status == native_status or
                                     frozenset((citem.status, native_status)) in equivalent)
                            label_reviewers = {
                                str(lab).split(":", 1)[1]
                                for lab in (row.get("labels") or [])
                                if str(lab).startswith("synapse-review-by:")}
                            if not equal or set(getattr(citem, "review_by", [])) != label_reviewers:
                                still_stale.append(wid)
                        stale = still_stale
                    fault = native_fault(team)
                    result["cache_fresh"] = not stale and not fault
                    result["stale_items"] = stale
                    if fault:
                        result["errors"].append("native write fault: " + fault)
                except Exception as exc:  # noqa: BLE001 - report, never crash verify
                    result["cache_fresh"] = False
                    result["errors"].append("native cache check failed: {}".format(exc))

            # A real divergence means the derived cache cannot be trusted, even
            # when the narrow native status/review check found no staleness.
            if result["divergent"] > 0:
                result["cache_fresh"] = False

            # Update verify state
            self._save_verify_state(team, result)

        except Exception as e:
            result["errors"].append(f"verification error: {e}")

        return result

    @staticmethod
    def _normalize_status_for_verify(bead_or_status: Any) -> str:
        """Map a bead (or status string) to herdr's status for comparison.

        A bead that is ``open`` with an assignee is herdr's ``assigned`` —
        ignoring the assignee reports a false status divergence on every
        reassignment.
        """
        if isinstance(bead_or_status, dict):
            bead_status = bead_or_status.get("status", "open")
            # A settle outcome bd cannot express lives in the outcome label and
            # the ATTEMPT comment. PARTIAL/FAILED are still "the owner has it"
            # in bd (in_progress), so comparing raw status alone reports a
            # permanent status_mismatch (W-359, 2026-12-02).
            outcome = ""
            for lab in (bead_or_status.get("labels") or []):
                if str(lab).startswith("synapse-outcome:"):
                    outcome = str(lab).split(":", 1)[1].strip()
                    break
            if bead_status in ("open", "in_progress"):
                if outcome == "partial":
                    return W.STATUS_PARTIAL
                if outcome == "failed":
                    return W.STATUS_FAILED
            if bead_status == "open" and bead_or_status.get("assignee"):
                return W.STATUS_ASSIGNED
        else:
            bead_status = bead_or_status
        mapping = {
            "open": W.STATUS_OPEN,
            "in_progress": W.STATUS_IN_PROGRESS,
            "closed": W.STATUS_DONE,
            "blocked": W.STATUS_BLOCKED,
            "cancelled": W.STATUS_CANCELLED,
        }
        return mapping.get(bead_status, W.STATUS_OPEN)

    def _save_verify_state(self, team, result: Dict[str, Any]) -> None:
        """Save verification state to work.verify.json."""
        try:
            from herdr_team import store as _store
            verify_file = W.work_jsonl(team).parent / "work.verify.json"
            state = {
                "last_verify": _store.now_iso(),
                "total": result["total"],
                "divergent": result["divergent"],
                "critical": result["critical"],
                "warning": result["warning"],
                "divergences": result["divergences"][:10],  # Keep top 10
                "beads_native": result.get("beads_native", False),
                "cache_fresh": result.get("cache_fresh", True),
                "stale_items": result.get("stale_items", []),
                "unprojected_count": result.get("unprojected_count", 0),
            }
            _store.write_json(verify_file, state)
            # The live file is overwritten on every run, so a count quoted in a
            # report could not be re-derived after the next verify (the 108-run
            # of 2026-12-05 is unrecoverable for exactly this reason). Keep one
            # compact line per run.
            history = {
                "last_verify": state["last_verify"],
                "total": state["total"],
                "divergent": state["divergent"],
                "critical": state["critical"],
                "warning": state["warning"],
                "cache_fresh": state["cache_fresh"],
                "stale_items": state["stale_items"],
            }
            _store.append_line(
                verify_file.parent / "work.verify.history.jsonl",
                json.dumps(history, sort_keys=True, ensure_ascii=False).encode("utf-8"))
        except Exception:
            pass  # Best-effort

    def get_verify_state(self, team) -> Dict[str, Any]:
        """Read verification state from work.verify.json."""
        try:
            from herdr_team import store as _store
            verify_file = W.work_jsonl(team).parent / "work.verify.json"
            return _store.read_json(verify_file, default={})
        except Exception:
            return {}


# ---------------------------------------------------------------------------
# Store factory
# ---------------------------------------------------------------------------

def get_mode(team) -> str:
    """Read work_backend from team config (doc, TeamPaths or daemon TeamState)."""
    config = _team_config(team)
    wb = config.get("work_backend", MODE_JSON) if isinstance(config, dict) else MODE_JSON
    if wb not in VALID_MODES:
        wb = MODE_JSON
    return wb


def get_store(team) -> WorkStore:
    """Return the appropriate WorkStore for a team based on config."""
    mode = get_mode(team)
    if mode == MODE_JSON:
        return JsonWorkStore()
    if mode not in BEADS_MODES:
        return JsonWorkStore()
    if mode == MODE_BEADS_TIER4_PARALLEL:
        store = Tier4ParallelWorkStore()
        if native_enabled(team):
            # A beads-native team is never handed the cache-only store: its
            # authority is the bead, and every item verb reads the native item
            # (load_item_native) and writes through native_write. The native
            # store itself already degrades READS to the cache while bd is down
            # and fails WRITES closed with NativeWriteError, so the contract
            # survives an outage instead of dying with an AttributeError.
            return store
        if not store.available(team):
            # A single timed-out ping under load must not silently switch the
            # team to the cache: retry once before falling back.
            time.sleep(0.5)
            _BEADS_AVAILABLE_CACHE.clear()
            if not store.available(team):
                return JsonWorkStore()
        return store
    tier = beads_tier(mode)
    store = BeadsWorkStore(tier=tier)
    if not store.available(team):
        time.sleep(0.5)
        _BEADS_AVAILABLE_CACHE.clear()
        if not store.available(team):
            return JsonWorkStore()  # auto-fallback after a verified second miss
    return store


# ---------------------------------------------------------------------------
# Convenience: mirror a work item to beads (Tier 1+)
# ---------------------------------------------------------------------------

def mirror_deps(team, wid: str, desired_wids: Sequence[str], mode: str = None) -> None:
    """Mirror a work item's dependency set into beads in non-native modes."""
    if mode is None:
        mode = get_mode(team)
    if mode == MODE_JSON or native_enabled(team):
        return  # native_write already applied it before the cache event
    bead_id = _native_bead_id(team, str(wid))
    if not bead_id:
        return
    _sync_bead_deps(team, bead_id, desired_wids)


def mirror_add(team, item: W.Item, mode: str = None) -> Optional[str]:
    """Mirror a newly created work item to beads if in beads mode."""
    if mode is None:
        mode = get_mode(team)
    if mode == MODE_JSON:
        return None
    if native_enabled(team):
        return None
    store = get_store(team)
    if not isinstance(store, BeadsWorkStore):
        return None
    return store.add_mirror(team, item)


def mirror_done(team, item: W.Item, outcome: str, summary: str, evidence: str, owner: str = None, mode: str = None) -> None:
    if mode is None:
        mode = get_mode(team)
    if mode == MODE_JSON:
        return
    if native_enabled(team):
        return
    store = get_store(team)
    if isinstance(store, BeadsWorkStore):
        store.done_mirror(team, item, outcome, summary, evidence, owner=owner)


def mirror_claim(team, item: W.Item, owner: str, mode: str = None) -> None:
    if mode is None:
        mode = get_mode(team)
    if mode == MODE_JSON:
        return
    if native_enabled(team):
        return
    store = get_store(team)
    if isinstance(store, BeadsWorkStore):
        store.claim_mirror(team, item, owner)


def mirror_assign(team, item: W.Item, owner: str, mode: str = None) -> None:
    if mode is None:
        mode = get_mode(team)
    if mode == MODE_JSON:
        return
    if native_enabled(team):
        return
    store = get_store(team)
    if isinstance(store, BeadsWorkStore):
        store.assign_mirror(team, item, owner)


def mirror_cancel(team, item: W.Item, owner: str = None, mode: str = None) -> None:
    if mode is None:
        mode = get_mode(team)
    if mode == MODE_JSON:
        return
    if native_enabled(team):
        return
    store = get_store(team)
    if isinstance(store, BeadsWorkStore):
        store.cancel_mirror(team, item, owner=owner)


def mirror_reopen(team, item: W.Item, defect: str, owner: str = None, mode: str = None) -> None:
    if mode is None:
        mode = get_mode(team)
    if mode == MODE_JSON:
        return
    if native_enabled(team):
        return
    store = get_store(team)
    if isinstance(store, BeadsWorkStore):
        store.reopen_mirror(team, item, defect, owner=owner)


def mirror_rule(team, item: W.Item, outcome: str, status: str,
                summary: str, evidence: List[str], owner: str = None,
                mode: str = None) -> None:
    if native_enabled(team):
        return
    if mode is None:
        mode = get_mode(team)
    if mode == MODE_JSON:
        return
    store = get_store(team)
    if isinstance(store, BeadsWorkStore):
        store.rule_mirror(team, item, outcome, status, summary, evidence, owner=owner)


# ---------------------------------------------------------------------------
# Beads-native mode implementation (CC-01..CC-05)
# ---------------------------------------------------------------------------

NATIVE_DIMENSION = "synapse_review"
_NATIVE_STATES = frozenset({"awaiting", "changes", "none"})
_NATIVE_FAULT_FILE = "work.native-fault.json"


def _native_fault_path(team) -> Optional[Path]:
    try:
        return W.work_jsonl(team).parent / _NATIVE_FAULT_FILE
    except Exception:
        return None


def native_fault(team) -> Optional[str]:
    """Return the recorded CC-01 fault text, if any."""
    try:
        path = _native_fault_path(team)
        return path.read_text(encoding="utf-8") if path is not None and path.exists() else None
    except Exception:
        return None


def mark_native_fault(team, detail: str) -> None:
    """Persist a CC-01 fault so work verify can report cache_fresh:false."""
    try:
        path = _native_fault_path(team)
        if path is None:
            return
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(str(detail)[:1000], encoding="utf-8")
    except Exception:
        pass


def clear_native_fault(team) -> None:
    try:
        path = _native_fault_path(team)
        if path is not None:
            path.unlink(missing_ok=True)
    except Exception:
        pass


def _nf(event: Dict[str, Any], key: str) -> Optional[str]:
    value = event.get(key)
    return None if value in (None, "") else str(value)


def _nlist(value: Any) -> str:
    """Join a list into one structured-comment token, losslessly.

    W-67 (F6): the token is space-delimited at the top level, so an item that
    contains whitespace, ``;`` or ``%`` cannot be written raw without the reader
    losing part of it. Percent-escaping the three characters that would otherwise
    be structural makes ``_split_items`` an exact inverse. A path's ``/`` is NOT
    escaped: it is ordinary data, and the old reader wrongly treated it as a
    separator (which is the defect this pair now closes).
    """
    if not value:
        return "-"
    if isinstance(value, (list, tuple)):
        return ";".join(_nescape(str(v)) for v in value) or "-"
    return _nescape(str(value))


#: Characters that carry structure in a space-delimited ``key=`` token.
_NSTRUCTURAL = (("%", "%25"), (";", "%3B"), (" ", "%20"), ("\t", "%09"),
                ("\n", "%0A"), ("\r", "%0D"))
_NUNESCAPE = {code: char for char, code in _NSTRUCTURAL}


def _nescape(text: str) -> str:
    for char, code in _NSTRUCTURAL:
        text = text.replace(char, code)
    return text


def _nunescape(text: str) -> str:
    # Single left-to-right pass: decoding %25 to '%' first would let a later
    # pass reinterpret the bytes of an item that legitimately contained "%3B".
    return re.sub(r"%([0-9A-Fa-f]{2})",
                  lambda m: _NUNESCAPE.get("%" + m.group(1).upper(), m.group(0)),
                  text)


def _native_bead_id(team, wid: str) -> str:
    rc, out, _err = _run_bd(["list", "--label", "synapse-work-id:{}".format(wid), "--all", "--json"],
                            db_path=get_db_path(team))
    if rc == 0 and out:
        try:
            rows = json.loads(out)
            if isinstance(rows, list) and rows:
                return str(rows[0].get("id") or "")
        except Exception:
            pass
    return ""


def _native_comment(event: Dict[str, Any], actor: str) -> Optional[str]:
    """Build the §4.2 structured comment for one event. None means no comment token exists."""
    op = str(event.get("op") or "").lower()
    at = _nf(event, "at") or ""
    by = _nf(event, "by") or actor or "human"
    if op == W.OP_CLAIM:
        # Carry n (attempt number) so reconstruction keys the attempt correctly;
        # gen is the member generation, a distinct field (W-48/49, 2026-11-25).
        return "CLAIM: owner={} n={} gen={} at={}".format(
            by, event.get("n", 1), event.get("gen", 0), at)
    if op == W.OP_ASSIGN:
        # runner3 A12: ownership changes must be reconstructable (CC-01).
        return "ASSIGN: owner={} by={} at={}".format(_nf(event, "owner") or "-", by, at)
    if op == W.OP_UPDATE:
        # runner3 A13: title/brief/deps/reviewer edits must reach beads. Include
        # the new title value so the event is observably reconstructable.
        # W-60: also carry proposed_brief and rev so a native read can reconstruct
        # a staged proposal (work brief --propose) and show rev+1 with the
        # proposed field.
        # W-58: also carry brief_panel_members so a native read can reconstruct
        # the brief panel at creation.
        fields = sorted(k for k in ("title", "brief", "deps", "review_by", "brief_panel_members", "priority") if event.get(k) is not None)
        parts = ["UPDATE: fields={} title={} by={} at={}".format(
            _nlist(fields) or "-", _nf(event, "title") or "-", by, at)]
        if event.get("priority") is not None:
            parts.append("priority={}".format(event["priority"]))
        if event.get("proposed_brief") is not None:
            # proposed_brief is a dict; serialize compactly for the comment.
            import json
            parts.append("proposed_brief={}".format(json.dumps(event["proposed_brief"], separators=(",", ":"))))
        if event.get("rev") is not None:
            parts.append("rev={}".format(event["rev"]))
        if event.get("brief_panel_members") is not None:
            # brief_panel_members is a list; serialize compactly for the comment.
            import json
            parts.append("brief_panel_members={}".format(json.dumps(event["brief_panel_members"], separators=(",", ":"))))
        if event.get("brief_panel_dispositions") is not None:
            # brief_panel_dispositions is a dict; serialize compactly for the comment.
            import json
            parts.append("brief_panel_dispositions={}".format(json.dumps(event["brief_panel_dispositions"], separators=(",", ":"))))
        return " ".join(parts)
    if op == W.OP_REF:
        # A cross-team reference is herdr-local metadata with provenance; the
        # bead comment is what carries it across a native rebuild (W-144).
        ref = event.get("ref") if isinstance(event.get("ref"), dict) else {}
        return "REF: action={} team={} id={} role={} by={} at={}".format(
            event.get("action") or "add", _nf(ref, "team") or "-", _nf(ref, "id") or "-",
            _nf(ref, "role") or "-", by, at)
    if op == W.OP_NOTE:
        # An annotation, not movement: the comment carries the text so a native
        # read and a rebuild can both reconstruct it. Escaped like a summary so
        # free text cannot impersonate a structured token.
        line = "NOTE: {}: {}".format(by, _nescape(_nf(event, "text") or ""))
        refs = _nlist(event.get("refs"))
        return line + ("\nrefs: {}".format(refs) if refs else "")
    if op == W.OP_SETTLE:
        # ATTEMPT #<n> must use the attempt number (event["n"]), not the member
        # generation (event["gen"]). The parser keys attempts by this n; using
        # gen produced "ATTEMPT #8" for attempt #1 (W-48, 2026-11-25).
        n = event.get("n", event.get("gen", 1))
        # W-90: the kinds must survive this round-trip. A beads-native team reads
        # attempts back from THESE comments, not from the JSON event stream, so a
        # kind written only to the event is lost on every production read -- the
        # reviewer then sees an unlabelled deliverable list, which is exactly the
        # evidence/deliverable ambiguity W-90 exists to remove. Written as a
        # positional list parallel to ``deliverables``: a length mismatch is
        # caught on the parse side, never guessed at.
        kinds = event.get("deliverable_kinds")
        # W-92: escape the free-text summary so it cannot impersonate structured tokens.
        # Uses the same _nescape/_nunescape pair as _nlist/_split_items for paths.
        # Backward compatible: old comments have raw summaries, _nunescape is a no-op on plain text.
        summary = _nescape(_nf(event, "summary") or "-")
        line = ("ATTEMPT #{}: owner={} gen={} claimed={} settled={} outcome={} summary={} "
                "deliverables={} evidence={} submissions={} closed=true").format(
                    n, by, event.get("gen", 0), _nf(event, "claimed_at") or "-", at,
                    _nf(event, "outcome") or "-", summary,
                    _nlist(event.get("deliverables")), _nlist(event.get("evidence")),
                    int(event.get("submissions") or 1))
        if isinstance(kinds, list) and kinds:
            line += " kinds={}".format(_nlist(kinds))
        return line
    if op == W.OP_REVIEW:
        verdict = _nf(event, "verdict") or "approved"
        head = "REVIEW APPROVED" if verdict == "approved" else "REVIEW CHANGES"
        # W-92 follow-up: escape the free-text note (same escaping as summary).
        # Backward compatible: old comments have raw notes, _nunescape is a no-op on plain text.
        note = _nescape(_nf(event, "note") or "-")
        return "{}: by={} at={} note={}".format(head, by, at, note)
    if op == W.OP_RULE:
        # W-92: escape the free-text summary (same escaping as ATTEMPT comments).
        summary = _nescape(_nf(event, "summary") or "-")
        return "RULING: outcome={} status={} by={} at={}\nsummary: {}\nevidence: {}".format(
            _nf(event, "outcome") or "-", _nf(event, "status") or "-", by, at,
            summary, _nlist(event.get("evidence")))
    if op == W.OP_REOPEN:
        # W-93: escape the free text, the same _nescape/_nunescape pair W-90/W-92
        # gave the APPROVED, ATTEMPT-summary and RULING emitters. These three
        # were the only free-text emitters still writing raw.
        # Backward compatible: old comments carry raw text, and _nunescape is a
        # no-op on anything without a %XX sequence.
        return "REOPENED: defect={} by={} at={}".format(
            _nescape(_nf(event, "reason") or "-"), by, at)
    if op == W.OP_CLOSE:
        return "CLOSED: note={} by={} at={}".format(
            _nescape(_nf(event, "note") or "-"), by, at)
    if op == W.OP_CANCEL:
        return "CANCELLED: reason={} by={} at={}".format(
            _nescape(_nf(event, "reason") or "-"), by, at)
    if op == W.OP_BLOCK:
        return "BLOCKED: reason={} by={} at={} blocked_from={}".format(
            _nf(event, "reason") or "-", by, at, _nf(event, "blocked_from") or "-")
    if op == W.OP_UNBLOCK:
        return "UNBLOCKED: by={} at={} blocked_from={}".format(
            by, at, _nf(event, "blocked_from") or "-")
    if op == W.OP_BRIEF_PANEL:
        # Generate an UPDATE comment carrying the brief panel state so a native
        # read can reconstruct it. This mirrors the OP_UPDATE comment format.
        fields = ["brief_panel_members", "brief_panel_dispositions"]
        parts = ["UPDATE: fields={} title={} by={} at={}".format(
            _nlist(fields) or "-", _nf(event, "title") or "-", by, at)]
        if event.get("brief_panel_members") is not None:
            import json
            parts.append("brief_panel_members={}".format(json.dumps(event["brief_panel_members"], separators=(",", ":"))))
        if event.get("brief_panel_dispositions") is not None:
            import json
            parts.append("brief_panel_dispositions={}".format(json.dumps(event["brief_panel_dispositions"], separators=(",", ":"))))
        return " ".join(parts)
    return None


_BEAD_DEP_TYPES = frozenset({"blocks", "blocked-by", "depends-on"})


def _sync_bead_deps(team, bead_id: str, desired_wids: Sequence[str]) -> None:
    """Make the authoritative bead's dependency set match the work item.

    A native `work update --deps` used to be a no-op: only a comment was
    written, so `bd show` still reported dependency_count=0 while the derived
    cache claimed the edges existed. Any failed `bd dep add/remove` raises
    NativeWriteError so the cache event is NOT appended and the fault marker
    is set -- never a silent rc=0 with an unwired graph.
    """
    db = get_db_path(team)
    rc, out, err = _run_bd(["show", bead_id, "--json"], db_path=db)
    if rc != 0 or not out:
        raise NativeWriteError("cannot read bead {} deps: {}".format(bead_id, (err or out)[:200]))
    try:
        rows = json.loads(out)
    except Exception:
        raise NativeWriteError("unparseable bead {} for deps".format(bead_id))
    bead = rows[0] if isinstance(rows, list) and rows else (rows if isinstance(rows, dict) else {})
    current = set()
    for dep in (bead.get("dependencies") or []):
        if not isinstance(dep, dict):
            continue
        # bd 1.3.1 returns different shapes from different commands:
        #   bd show --json : {"id": ..., "dependency_type": "blocks", ...}
        #   bd list --json : {"depends_on_id": ..., "type": "blocks", ...}
        # Reading only one shape made `current` always empty, so dep removals
        # were dead code while adds looked fine.
        dep_type = dep.get("dependency_type") or dep.get("type")
        if dep_type not in _BEAD_DEP_TYPES:
            continue  # parent-child edges belong to epics, not work deps
        dep_id = str(dep.get("id") or dep.get("depends_on_id") or "")
        if dep_id and dep_id != bead_id:
            current.add(dep_id)
    desired = set()
    for wid in (desired_wids or []):
        dep_bead = _native_bead_id(team, str(wid))
        if not dep_bead:
            raise NativeWriteError("no bead for dependency {} (parent {})".format(wid, bead_id))
        desired.add(dep_bead)
    for dep_bead in sorted(desired - current):
        rc, out, err = _run_bd(["dep", "add", bead_id, dep_bead], db_path=db)
        if rc != 0:
            raise NativeWriteError("dep add {} -> {} failed: {}".format(
                bead_id, dep_bead, (err or out)[:200]))
    for dep_bead in sorted(current - desired):
        rc, out, err = _run_bd(["dep", "remove", bead_id, dep_bead], db_path=db)
        if rc != 0:
            raise NativeWriteError("dep remove {} -> {} failed: {}".format(
                bead_id, dep_bead, (err or out)[:200]))


def sync_bead_deps(team, wid: str, desired_wids: Sequence[str]) -> None:
    """Wire a work item's dependency edges in bd after a native create.

    ``add_mirror`` resolves dependencies through the *derived cache's*
    ``item.bead_id`` field. Native mode never writes that field (the bead is
    found by its ``synapse-work-id`` label), so a bead created natively with
    ``--deps`` had ``dependency_count=0`` while the cache claimed an ordered
    graph -- and a native formula's step chain was created unordered. Resolve
    the bead by label and make its edges match the item.
    """
    bead_id = _native_bead_id(team, str(wid))
    if not bead_id:
        raise NativeWriteError("no bead for {} when wiring deps".format(wid))
    _sync_bead_deps(team, bead_id, desired_wids)


def _native_bead_labels(team, bead_id: str) -> List[str]:
    """Labels on one bead (used to decide whether a submit awaits review)."""
    return [str(x) for x in (_native_bead(team, bead_id).get("labels") or []) if isinstance(x, str)]


def _native_bead(team, bead_id: str) -> Dict[str, Any]:
    """One bead row from `bd show`, or {} when it cannot be read."""
    rc, out, _err = _run_bd(["show", bead_id, "--json"], db_path=get_db_path(team))
    if rc != 0 or not out:
        return {}
    try:
        rows = json.loads(out)
    except Exception:
        return {}
    return rows[0] if isinstance(rows, list) and rows else (rows if isinstance(rows, dict) else {})


def _bead_native_status(team, bead: Dict[str, Any], inline_comments: bool = False) -> Optional[str]:
    """Status implied by the native model: state dimension first, then comments.

    The state dimension *is* the ``synapse_review:<value>`` label — ``bd state``
    only extracts that label — so it is read off the row when the row carries
    labels, which every ``bd list`` / ``bd show --json`` row does (measured 95/95
    agreement with the CLI, 2026-12-09). ``inline_comments`` says the row came
    from a read that streamed the comment bodies (``--include-comments``), so a
    missing ``comments`` key means "no comments" rather than "not fetched"; only
    the CLI fallback then costs a subprocess.
    """
    bead_id = str(bead.get("id") or "")
    if not bead_id:
        return None
    db = get_db_path(team)
    state = ""
    for lab in (bead.get("labels") or []):
        if isinstance(lab, str) and lab.startswith(NATIVE_DIMENSION + ":"):
            state = lab.split(":", 1)[1].strip()
            break
    if not state:
        rc, out, _err = _run_bd(["state", bead_id, NATIVE_DIMENSION], db_path=db)
        state = out.strip() if rc == 0 else ""
        # bd 1.3.1 prints "(no synapse_review state set)" with rc=0; that sentence is
        # not a state and must not suppress comment-derived status.
        if state.startswith("(no ") or "no " + NATIVE_DIMENSION + " state" in state:
            state = ""
    if state == "awaiting":
        return W.STATUS_IN_REVIEW
    if state == "changes":
        return W.STATUS_CHANGES
    if inline_comments:
        comments = bead.get("comments") or []
    else:
        rc, out, _err = _run_bd(["comments", bead_id, "--json"], db_path=db)
        if rc != 0 or not out:
            return None
        try:
            comments = json.loads(out)
        except Exception:
            return None
    return parse_native_comments(comments).get("status")


def _priority_of_bead(bead: Dict[str, Any]) -> int:
    """The bead's rank on the 0-4 scale, or the default when absent or unreadable."""
    value = bead.get("priority") if isinstance(bead, dict) else None
    if isinstance(value, bool) or not isinstance(value, int):
        return W.DEFAULT_PRIORITY
    return min(max(value, W.PRIORITIES[0]), W.PRIORITIES[-1])


def native_write(team, event: Dict[str, Any], actor: Optional[str] = None) -> Optional[str]:
    """CC-01: bead mutation + structured comment as one logical event.

    On comment/state failure raises NativeWriteError. The caller must then NOT
    append the derived work.jsonl event, and must call mark_native_fault().
    """
    op = str(event.get("op") or "")
    wid = str(event.get("id") or "")
    db = get_db_path(team)
    bead_id = ""
    if op == W.OP_CREATE:
        # The brief has to travel with the create event. It used to be omitted
        # here, so `add_mirror` wrote a description with no brief fields and
        # every created row read back `brief {}` in native mode - the twin of
        # the update defect, and silent: the event stream kept the real brief
        # while the bead, which is what a native read loads, did not.
        item = W.Item(
            id=wid, title=str(event.get("title") or ""), requester=str(actor or "human"),
            created_at=str(event.get("at") or ""), owner=event.get("owner"),
            deps=list(event.get("deps") or []), review_by=list(event.get("review_by") or []),
            epic=event.get("epic"), run=event.get("run"),
            brief={k: str(v) for k, v in (event.get("brief") or {}).items()
                   if k in W.BRIEF_FIELDS and v},
            brief_panel_members=list(event.get("brief_panel_members") or []),
            task_type=event.get("task_type"), fill=dict(event.get("fill") or {}),
            gates=event.get("gates") if isinstance(event.get("gates"), list) else [])
        bead_id = BeadsWorkStore().add_mirror(team, item) or ""
        for reviewer in (event.get("review_by") or []):
            _run_bd(["label", "add", bead_id, "synapse-review-by:{}".format(reviewer)], db_path=db)
        if event.get("anchor"):
            # Ownerless by design: the label is what a native rebuild reads.
            _run_bd(["label", "add", bead_id, "synapse-anchor"], db_path=db)
    else:
        bead_id = _native_bead_id(team, wid)
    if not bead_id:
        raise NativeWriteError("no bead for {} (op={})".format(wid, op))

    # 1. authoritative bead mutation
    rc, out, err = 0, "", ""
    settle_waiting = False
    if op == W.OP_CLAIM:
        # A closed bead is finished work. `bd update --status in_progress` will
        # happily reopen it (probed 2026-12-05), so the claim has to refuse on
        # the bead's own status before asking bd to change it. This is what
        # resurrected approved W-418 as in_progress after its review.
        bead_row = _native_bead(team, bead_id)
        if str(bead_row.get("status") or "") in ("closed", "done"):
            raise HerdrTeamError(
                "work_not_claimable",
                "{} is closed; reopen it first: herdr-synapse work reopen {} \"why\"".format(wid, wid),
                EXIT_REFUSED, {"id": wid, "status": W.STATUS_DONE},
            )
        argv = ["update", bead_id, "--status", "in_progress",
                "--assignee", str(event.get("by") or actor or "")]
        rc, out, err = _run_bd(argv, db_path=db)
        if rc == 0:
            # A new attempt starts clean: a stale awaiting/changes state would
            # make a working item read back as still in review.
            _run_bd(["set-state", bead_id, "{}={}".format(NATIVE_DIMENSION, "none"),
                     "--reason", "work claim {}".format(wid)], db_path=db)
    elif op == W.OP_SETTLE:
        outcome = _nf(event, "outcome") or "succeeded"
        labels = _native_bead_labels(team, bead_id)
        reviewer_labels = [lab.split(":", 1)[1] for lab in labels
                           if lab.startswith("synapse-review-by:")]
        # A reviewer named at create time can be missing from the bead label
        # list (failed/omitted label write). Closing on that absence made a
        # submitted item read back as finished; trust the item's declared
        # reviewers and repair the label so the bead self-describes the gate.
        if not reviewer_labels:
            try:
                cached_item = W.load(team).get(wid)
                reviewer_labels = list(getattr(cached_item, "review_by", None) or [])
            except Exception:  # noqa: BLE001 - cache is advisory here
                reviewer_labels = []
            for reviewer in reviewer_labels:
                _run_bd(["label", "add", bead_id,
                         "synapse-review-by:{}".format(reviewer)], db_path=db)
        settle_waiting = outcome == "succeeded" and bool(reviewer_labels)
        if settle_waiting:
            # `work done` submits for review; it is NOT approval. Closing the
            # bead here made an in-review item indistinguishable from a
            # finished one, so reconstruction read it back as done and work
            # verify reported a permanent `closed vs in_review` divergence.
            rc, out, err = _run_bd(["update", bead_id, "--status", "in_progress"], db_path=db)
            if rc != 0:
                _run_bd(["reopen", bead_id], db_path=db)
                rc, out, err = _run_bd(["update", bead_id, "--status", "in_progress"], db_path=db)
        elif outcome == "partial":
            rc, out, err = _run_bd(["update", bead_id, "--status", "in_progress"], db_path=db)
        else:
            rc, out, err = _run_bd(["close", bead_id, "--force"], db_path=db)
    elif op in (W.OP_CLOSE, W.OP_CANCEL):
        rc, out, err = _run_bd(["close", bead_id, "--force"], db_path=db)
    elif op == W.OP_RULE:
        # A ruling decides the item, so it must move the bead too. Writing only
        # the RULING comment left `bd ready` listing an item herdr considered
        # decided (work rule had no native status branch).
        ruled_status = _nf(event, "status") or ""
        target = _status_to_beads(ruled_status)
        if target == "closed":
            rc, out, err = _run_bd(["close", bead_id, "--force"], db_path=db)
        elif target:
            rc, out, err = _run_bd(["update", bead_id, "--status", target], db_path=db)
    elif op == W.OP_REOPEN:
        # bd 1.3.1 'reopen' accepts only -r/--reason; --force is invalid
        # (runner3 A08, 2026-11-25). Legacy mirror used --force; native must not.
        reason = _nf(event, "reason") or _nf(event, "defect")
        argv = ["reopen", bead_id]
        if reason:
            argv += ["--reason", reason]
        rc, out, err = _run_bd(argv, db_path=db)
    elif op == W.OP_BLOCK:
        rc, out, err = _run_bd(["update", bead_id, "--status", "blocked"], db_path=db)
    elif op == W.OP_UNBLOCK:
        # Restore the standing the block interrupted, not a guess. `in_progress`
        # was hardcoded here while W._apply restored `blocked_from`; a row
        # blocked before any attempt (cache `assigned`, e.g. W-51/W-54) came
        # back as in_progress on the bead and assigned in the cache, which is a
        # permanent status_mismatch that no verb could fix.
        target = _nf(event, "blocked_from")
        if target in (W.STATUS_IN_PROGRESS, W.STATUS_ASSIGNED, W.STATUS_CHANGES):
            bead_status = _status_to_beads(target)
        else:
            bead_status = "in_progress"
        rc, out, err = _run_bd(["update", bead_id, "--status", bead_status], db_path=db)
    elif op == W.OP_ASSIGN:
        # Parity with the legacy BeadsWorkStore._update_assignee: an assign
        # resets the bead to the assigned state AND survives a claim still held
        # by the previous owner. Writing only --assignee left a reassigned item's
        # bead in_progress under the old holder, so work verify reported a status
        # divergence on every reassignment -- and the write failed outright with
        # "held by <name>" whenever the previous attempt was still live. A herdr
        # `work assign` is an explicit, audited reassignment (cmd_work._assign
        # posts an unassign note to the previous owner), so --force is the
        # faithful mirror of that decision, not a bypass (2026-12-08, W-71).
        assign_args = ["update", bead_id,
                       "--status", _status_to_beads(W.STATUS_ASSIGNED),
                       "--assignee", str(event.get("owner") or "")]
        rc, out, err = _run_bd(assign_args, db_path=db)
        if rc != 0 and "held by" in str(err or "").lower():
            rc, out, err = _run_bd(assign_args + ["--force"], db_path=db)
    elif op == W.OP_UPDATE:
        # runner3 A13: native update was a no-op. Apply title via bd update,
        # brief via description, deps/reviewers via labels. Best-effort per field
        # so a partial update still records the rest; failures surface as errors.
        if event.get("title") is not None:
            rc, out, err = _run_bd(["update", bead_id, "--title", str(event["title"])], db_path=db)
            if rc != 0:
                raise NativeWriteError("update title failed for {}: {}".format(wid, (err or out)[:200]))
        if event.get("priority") is not None:
            # The rank is a property of the bead too, so a native read must see
            # the same value the cache was just given.
            rc, out, err = _run_bd(["update", bead_id, "--priority", str(event["priority"])], db_path=db)
            if rc != 0:
                raise NativeWriteError("update priority failed for {}: {}".format(wid, (err or out)[:200]))
        brief = event.get("brief")
        if isinstance(brief, dict) and brief:
            # A brief edit is a MERGE (work._apply: keys in the event win, the
            # rest of the brief survives), so the bead description must be
            # written from the whole post-event brief. Writing only the event's
            # keys erased every field it did not mention; joining them into one
            # lowercase line ("target: ...; acceptance: ...") made the result
            # unreadable, because the reader matches capitalised, line-anchored
            # keys. Both halves of the round trip now share _make_description /
            # _brief_from_description - the pair the create path already used.
            current: Optional[W.Item] = None
            try:
                current = W.load(team).get(wid)
            except Exception:  # noqa: BLE001 - the cache is a hint, not a gate
                current = None
            if current is None:
                # Cache miss: the bead is the only other complete view of the
                # brief. Reading it is what keeps a partial event from erasing
                # the fields it does not mention.
                bead_now = _native_bead(team, bead_id)
                desc_now = bead_now.get("description") if isinstance(bead_now, dict) else None
                if desc_now:
                    current = W.Item(id=wid, title="", requester="", created_at="",
                                     brief=_brief_from_description(desc_now))
            if current is None:
                # Neither the cache nor the bead gave a complete brief. Writing
                # the event alone would replace a brief we could not see, so do
                # nothing and say so: a missing mirror is recoverable from the
                # event stream, an erased brief is not.
                _warn_native(team, "update brief for {} not mirrored: no current brief readable".format(wid))
            else:
                merged: Dict[str, str] = {k: str(v) for k, v in (current.brief or {}).items() if v}
                for key, value in brief.items():
                    if key not in W.BRIEF_FIELDS:
                        continue
                    if value:
                        merged[key] = str(value)
                    else:
                        merged.pop(key, None)
                desc = _make_description(
                    W.Item(id=wid, title="", requester="", created_at="", brief=merged)
                )
                rc, out, err = _run_bd(["update", bead_id, "--description", desc], db_path=db)
                if rc != 0:
                    _warn_native(team, "update description failed for {}: {}".format(wid, (err or out)[:200]))
        # Reviewer labels must track the event as a REPLACEMENT, because the cache
        # replaces them (work.py: `item.review_by = _strs(event["review_by"])`).
        # Writing only the additions left removed reviewers on the bead forever,
        # and the next settle then decided from two different truths: the cache
        # saw no reviewers and set `done`, while the bead still carried a
        # `synapse-review-by:` label and was kept `in_progress`. That split is
        # exactly W-74 (2026-12-08): cache done, bead in_progress, verify
        # reporting status_mismatch. `work assign` triggers it by handing an item
        # to its own reviewer -- `_reviewable` drops the reviewer and writes
        # `review_by=[]`.
        #
        # Guarded on the KEY being present: an owner-only update omits review_by
        # and must never be read as "no reviewers left".
        if "rank" in event:
            # The order of operations survives the bead: a synapse-rank: label
            # is replaced (not appended) exactly like the reviewer labels, so a
            # native rebuild reads the same rank back. No bead status change.
            wanted_rank = event.get("rank")
            current_labels = _native_bead_labels(team, bead_id)
            have_rank = {lab.split(":", 1)[1] for lab in current_labels
                         if isinstance(lab, str) and lab.startswith("synapse-rank:")}
            if isinstance(wanted_rank, int) and not isinstance(wanted_rank, bool):
                if have_rank != {str(wanted_rank)}:
                    for old in sorted(have_rank - {str(wanted_rank)}):
                        _run_bd(["label", "remove", bead_id, "synapse-rank:{}".format(old)], db_path=db)
                    if str(wanted_rank) not in have_rank:
                        _run_bd(["label", "add", bead_id, "synapse-rank:{}".format(wanted_rank)], db_path=db)
            else:
                for old in sorted(have_rank):
                    _run_bd(["label", "remove", bead_id, "synapse-rank:{}".format(old)], db_path=db)
        if "anchor" in event:
            # Anchor survives the bead as one presence label, replaced like
            # the reviewer labels so a native rebuild reads the same state.
            current_labels = _native_bead_labels(team, bead_id)
            has = any(lab == "synapse-anchor" for lab in current_labels)
            want = bool(event.get("anchor"))
            if want and not has:
                _run_bd(["label", "add", bead_id, "synapse-anchor"], db_path=db)
            elif has and not want:
                _run_bd(["label", "remove", bead_id, "synapse-anchor"], db_path=db)
        if isinstance(event.get("requester"), str) and event["requester"]:
            # A corrected requester is mirrored as one label, so a native
            # rebuild reads the correction instead of the bead's created_by.
            current_labels = _native_bead_labels(team, bead_id)
            have = {lab.split(":", 1)[1] for lab in current_labels
                    if isinstance(lab, str) and lab.startswith("synapse-requester:")}
            if have != {event["requester"]}:
                for old in sorted(have - {event["requester"]}):
                    _run_bd(["label", "remove", bead_id, "synapse-requester:{}".format(old)], db_path=db)
                if event["requester"] not in have:
                    _run_bd(["label", "add", bead_id, "synapse-requester:{}".format(event["requester"])], db_path=db)
        if "review_by" in event:
            wanted = {str(r) for r in (event.get("review_by") or []) if r}
            current_labels = _native_bead_labels(team, bead_id)
            have = {lab.split(":", 1)[1] for lab in current_labels
                    if isinstance(lab, str) and lab.startswith("synapse-review-by:")}
            for reviewer in sorted(have - wanted):
                _run_bd(["label", "remove", bead_id,
                         "synapse-review-by:{}".format(reviewer)], db_path=db)
            for reviewer in sorted(wanted - have):
                _run_bd(["label", "add", bead_id,
                         "synapse-review-by:{}".format(reviewer)], db_path=db)
        # A deps update must reach bd's dependency graph, not just the cache and
        # an UPDATE comment. _sync_bead_deps is idempotent and raises on any
        # failed dep add/remove, so a silently unwired graph is impossible.
        if "deps" in event:
            _sync_bead_deps(team, bead_id, event.get("deps") or [])
        rc, out, err = 0, "", ""  # update success defined by individual field ops above
    if rc != 0:
        detail = (err or out)[:200]
        # A claim held by another actor is its own condition: the caller can
        # branch on it (coordinate, or pass --force for an abandoned claim)
        # without parsing prose. Everything else stays the generic write fault.
        code = "claim_held_by_other" if "held by" in detail.lower() else "native_write_failed"
        raise NativeWriteError(
            "bead mutation failed for {} ({}): {}".format(wid, op, detail),
            code=code, details={"id": wid, "op": op})

    # 2. CC-04: native review state dimension (atomic, with event bead).
    # On approval the item is settled: close the bead and clear review state to
    # 'none'; on changes the owner gets it back (reopened, in progress) with
    # state=changes (runner3 A05).
    if op == W.OP_REVIEW:
        verdict = _nf(event, "verdict") or "approved"
        if verdict == "approved":
            rc, out, err = _run_bd(["close", bead_id, "--force"], db_path=db)
            if rc != 0:
                raise NativeWriteError("review approval close failed for {}: {}".format(
                    wid, (err or out)[:200]))
            value = "none"
        else:
            # `changes` returns the item to its owner. Leaving the bead closed
            # made the next `work claim` fail and hid the item from bd ready.
            upd_rc, _o, _e = _run_bd(["update", bead_id, "--status", "in_progress"], db_path=db)
            if upd_rc != 0:
                _run_bd(["reopen", bead_id], db_path=db)
                _run_bd(["update", bead_id, "--status", "in_progress"], db_path=db)
            value = "changes"
        rc, out, err = _run_bd(["set-state", bead_id, "{}={}".format(NATIVE_DIMENSION, value),
                                "--reason", "work review {}".format(wid)], db_path=db)
        if rc != 0:
            raise NativeWriteError("review state failed for {}: {}".format(wid, (err or out)[:200]))
    elif op == W.OP_SETTLE:
        # The native state dimension is what makes "submitted" recoverable:
        # awaiting = in review, none = finished. Without it a submitted item
        # and a finished item look identical in bd.
        value = "awaiting" if settle_waiting else "none"
        rc, out, err = _run_bd(["set-state", bead_id, "{}={}".format(NATIVE_DIMENSION, value),
                                "--reason", "work done {}".format(wid)], db_path=db)
        if rc != 0:
            raise NativeWriteError("settle state failed for {}: {}".format(wid, (err or out)[:200]))
    elif op == W.OP_BRIEF_PANEL:
        # Brief panel disposition: update the item's dispositions and write an
        # UPDATE comment carrying the full dispositions dict so a native read
        # can reconstruct the panel state.
        # The event from cmd_work.py uses 'panel_member' (str) and 'disposition' (str).
        # We convert to the internal format: brief_panel_members (list) and
        # brief_panel_dispositions (dict).
        panel_member = event.get("panel_member")
        disposition = event.get("disposition")
        current: Optional[W.Item] = None
        try:
            current = W.load(team).get(wid)
        except Exception:  # noqa: BLE001 - the cache is a hint, not a gate
            current = None
        if current is None:
            # Cache miss: the bead is the only other complete view of the
            # dispositions. Read the bead's comments to reconstruct panel state.
            comments = []
            rc_comments, out_comments, _err_comments = _run_bd(["comments", bead_id, "--json"], db_path=db)
            if rc_comments == 0 and out_comments:
                try:
                    comments = json.loads(out_comments)
                except Exception:
                    comments = []
            parsed = parse_native_comments(comments)
            panel_members = parsed.get("brief_panel_members") or []
            panel_dispositions = parsed.get("brief_panel_dispositions") or {}
            current = W.Item(id=wid, title="", requester="", created_at="",
                             brief={}, brief_panel_members=panel_members,
                             brief_panel_dispositions=panel_dispositions)
        # Merge existing dispositions with the new one from the event.
        existing_disp = dict(getattr(current, "brief_panel_dispositions", None) or {})
        existing_members = list(getattr(current, "brief_panel_members", None) or [])
        merged_disp = {**existing_disp}
        if panel_member and disposition:
            merged_disp[panel_member] = disposition
        # Ensure the panel member is in the members list
        if panel_member and panel_member not in existing_members:
            existing_members.append(panel_member)
        event["brief_panel_dispositions"] = merged_disp
        event["brief_panel_members"] = existing_members
        # No bead mutation for disposition; the UPDATE comment carries the state.
        rc, out, err = 0, "", ""
    elif op in (W.OP_CLOSE, W.OP_CANCEL):
        # Terminal: never leave a stale `awaiting` state behind.
        s_rc, s_out, s_err = _run_bd(
            ["set-state", bead_id, "{}={}".format(NATIVE_DIMENSION, "none"),
             "--reason", "work {}".format(op)], db_path=db)
        if s_rc != 0:
            _warn_native(team, "state clear failed for {}: {}".format(wid, (s_err or s_out)[:120]))

    # 2b. runner3 A03/A04: non-success outcomes need their synapse-outcome label.
    if op == W.OP_SETTLE:
        outcome = _nf(event, "outcome") or ""
        if outcome in ("failed", "partial"):
            _run_bd(["label", "add", bead_id, "synapse-outcome:{}".format(outcome)], db_path=db)

    # 3. CC-01: lifecycle comment. Failure is an explicit error, never a silent success.
    comment = _native_comment(event, str(actor or "human"))
    if comment:
        rc, out, err = _run_bd(["comments", "add", bead_id, comment], db_path=db)
        if rc != 0:
            raise NativeWriteError("lifecycle comment failed after bead mutation for {}: {}".format(
                wid, (err or out)[:200]))
    return bead_id


def _split_value(text: str, key: str) -> Optional[str]:
    """Read a space-delimited key=value token from a structured comment line.

    Uses a lookahead to find the LAST occurrence (the real structured token at
    end of line), not an impersonated token in the free-text summary field.
    """
    # Pattern matches key=value up to the next key= or end of line.
    # This mirrors _split_tail's lookahead but for single-valued tokens.
    pattern = r"(?:^|[\s;])" + re.escape(key) + r"=([^\s;]*?)(?=\s+[A-Za-z_][A-Za-z0-9_]*=|$)"
    m = re.search(pattern, text or "")
    if not m:
        return None
    value = m.group(1).strip()
    return None if value in ("", "-") else value


# Known structured token names across all comment types (for lookahead in _split_tail).
# Only these are valid as the "next token" after a free-text field.
# This prevents backward-compatibility issues where old raw notes containing
# arbitrary "word=" patterns (e.g., "rc=1") were incorrectly treated as the
# start of the next structured token.
_KNOWN_TOKENS = frozenset({
    # ATTEMPT
    "owner", "gen", "claimed", "settled", "outcome", "summary",
    "deliverables", "evidence", "submissions", "closed", "kinds",
    # REVIEW
    "by", "at", "note", "verdict",
    # RULING
    "status", "evidence",
    # UPDATE / BRIEF_PANEL
    "fields", "title", "proposed_brief", "rev",
    "brief_panel_members", "brief_panel_dispositions",
    # CLAIM
    "n",
    # ASSIGN
    # REOPEN
    "defect",
    # CLOSE / CANCEL / BLOCK / UNBLOCK
    "reason", "blocked_from",
})


def _split_tail(text: str, key: str) -> Optional[str]:
    """Read a free-text key= value that runs to the end of the line.

    Uses a lookahead restricted to KNOWN structured token names. This preserves
    backward compatibility: old comments with raw notes containing arbitrary
    "word=" (e.g., "rc=1") are read to end-of-line because "rc" is not a
    known token name.
    """
    # Build lookahead pattern from known token names only
    token_alts = "|".join(re.escape(t) for t in _KNOWN_TOKENS)
    pattern = (
        r"(?:^|[\s;])" + re.escape(key) +
        r"=([^\n]*?)(?=\s+(?:" + token_alts + r")=|$)"
    )
    m = re.search(pattern, text or "")
    if not m:
        return None
    value = m.group(1).strip()
    return None if value in ("", "-") else value


def _colon_value(text: str, key: str) -> Optional[str]:
    """Read a `key: value` continuation line (RULING summary/evidence)."""
    m = re.search(r"(?:^|\n)\s*" + re.escape(key) + r":\s*([^\n]*)", text or "")
    if not m:
        return None
    value = m.group(1).strip()
    return None if value in ("", "-") else value


def _split_list_value(text: str, key: str) -> Optional[str]:
    """Read a semicolon-separated list token (delimiters are part of the value).

    Two patterns, tried in order, because an escaped token and a legacy
    unescaped one need different rules:

    1. The structured shape. The real token ends at the next ``word=`` or end
       of line, so a free-text field that merely *mentions* this token name is
       not mistaken for it. The writer percent-escapes whitespace, ``;`` and
       ``%`` (``_nlist``), so an escaped value is one non-space run and this
       pattern always terminates on it.
    2. The legacy shape. Old comments carry the value raw, so its prose runs
       past the next word and pattern 1 finds no boundary at all -- which used
       to make the reader return nothing for a field it can still partly read.
       The token is then its first non-space run, the documented legacy limit
       (see ``LegacyDataLimitTests``): the first word survives instead of the
       whole field silently vanishing.

    A literal ``;`` stays inside the run under both patterns; only
    ``_split_items`` treats ``;`` as a separator, which is the rest of that
    documented limit.
    """
    for pattern in (
        # Structured: up to the next ``word=`` or end of line.
        r"(?:^|[\s;])" + re.escape(key) + r"=([^\s]*?)(?=\s+[A-Za-z_][A-Za-z0-9_]*=|$)",
        # Legacy fallback: the first non-space run, so prose still yields a word.
        r"(?:^|[\s;])" + re.escape(key) + r"=([^\s]*)",
    ):
        m = re.search(pattern, text or "")
        if m:
            value = m.group(1).strip()
            return None if value in ("", "-") else value
    return None


def _split_items(value: Optional[str]) -> List[str]:
    if not value:
        return []
    # W-67 (F6): the writer (_nlist) joins with ";", so we split ONLY on ";".
    # Path slashes are data, not separators. Then unescape each element.
    return [_nunescape(part.strip()) for part in value.split(";") if part.strip()]


def _split_ruling_evidence(value: Optional[str]) -> List[str]:
    """Split RULING evidence on ' / ' (spaced slash) only.

    The colon-continuation evidence line uses ' / ' as a human-readable separator.
    This is a different grammar from the structured-comment token and must not
    treat bare path slashes as separators.
    """
    if not value:
        return []
    return [part.strip() for part in value.split(" / ") if part.strip()]


#: Comment prefixes that record a real movement of the work item. Only these
#: may advance the reconstructed ``updated_at``: a free-form or supervisor note
#: is not movement, and letting it move the clock postponed the very deadline
#: the note was escalating (S2-7 rehearsal, 2026-12-05).
_LIFECYCLE_PREFIXES = (
    "ASSIGN:", "UPDATE:", "CLAIM:", "ATTEMPT #",
    "REVIEW REQUESTED:", "REVIEW APPROVED:", "REVIEW CHANGES:",
    "RULING:", "BLOCKED:", "UNBLOCKED:",
    "CLOSED:", "REOPENED:", "CANCELLED:",
    # A note is activity: it bumps the row clock in replay (updated_at) and must
    # do the same in reconstruction, or the quiet lane reads two different ages
    # depending on the backend.
    "NOTE:",
)


def parse_native_comments(comments: Any) -> Dict[str, Any]:
    """Parse §4.2 structured comments into reconstruction fields (R2 §5)."""
    out: Dict[str, Any] = {
        "attempts": [], "reviews": [], "rulings": [], "history": [], "notes": [], "refs": [],
        "review_by": [], "block_reason": None, "blocked_from": None,
        "submissions": 0, "closed": False, "status": None, "priority": None,
    }
    rows = comments if isinstance(comments, list) else []
    for row in sorted(rows, key=lambda c: str(c.get("created_at") or "") if isinstance(c, dict) else ""):
        if not isinstance(row, dict):
            continue
        text = str(row.get("text") or "")
        line = text.splitlines()[0] if text.splitlines() else ""
        by = _split_value(line, "by") or str(row.get("author") or "human")
        at = _split_value(line, "at") or str(row.get("created_at") or "")
        try:
            if line.startswith("ASSIGN:"):
                # runner3 A12: ownership change visible in reconstruction.
                out["history"].append({"op": "assigned", "owner": _split_value(line, "owner"),
                                       "at": at, "by": by})
            elif line.startswith("UPDATE:"):
                # runner3 A13: record that an edit happened (fields named).
                out["history"].append({"op": "updated", "fields": _split_value(line, "fields"),
                                       "at": at, "by": by})
                # W-60: parse proposed_brief and rev from the UPDATE comment so a
                # native read can reconstruct a staged proposal (work brief --propose).
                # proposed_brief is a JSON object; extract it by matching braces.
                pb_match = re.search(r"(?:^|[\s;])proposed_brief=(\{.*?\})(?=\s+[A-Za-z_][A-Za-z0-9_]*=|$)", line)
                if pb_match:
                    import json
                    try:
                        out["proposed_brief"] = json.loads(pb_match.group(1))
                    except Exception:
                        out["proposed_brief"] = None
                rv = _split_value(line, "rev")
                if rv:
                    try:
                        out["rev"] = int(rv)
                    except Exception:
                        out["rev"] = 0
                pv = _split_value(line, "priority")
                if pv:
                    try:
                        out["priority"] = int(pv)
                    except Exception:
                        out["priority"] = None
                # W-58: parse brief_panel_members and brief_panel_dispositions from
                # UPDATE comments so a native read reconstructs the panel state.
                bpm_match = re.search(r"(?:^|[\s;])brief_panel_members=(\[.*?\])(?=\s+[A-Za-z_][A-Za-z0-9_]*=|$)", line)
                if bpm_match:
                    import json
                    try:
                        out["brief_panel_members"] = json.loads(bpm_match.group(1))
                    except Exception:
                        out["brief_panel_members"] = None
                bpd_match = re.search(r"(?:^|[\s;])brief_panel_dispositions=(\{.*?\})(?=\s+[A-Za-z_][A-Za-z0-9_]*=|$)", line)
                if bpd_match:
                    import json
                    try:
                        out["brief_panel_dispositions"] = json.loads(bpd_match.group(1))
                    except Exception:
                        out["brief_panel_dispositions"] = None
            elif line.startswith("CLAIM:"):
                gen = int(_split_value(line, "gen") or 0)
                # ATTEMPT #N is keyed by the attempt number (n), not the member
                # generation. New comments carry n= explicitly; old ones (W-48)
                # did not, so fall back to gen for backward compatibility.
                n = int(_split_value(line, "n") or 0) or gen or len(out["attempts"]) + 1
                existing = next((a for a in out["attempts"] if a["n"] == n), None)
                owner = _split_value(line, "owner") or by
                if existing is not None:
                    # The bead comment is written before the event is validated
                    # (CC-01), so a refused re-claim can leave a claim for an
                    # attempt number that already exists. A claim naming a
                    # *settled* attempt is a phantom -- it never moved the item
                    # (W-418 collected two after its review approved). A claim
                    # on an attempt still open is a real re-claim: keep the
                    # newest claimed_at and do not duplicate the attempt
                    # (W-425 read back as three attempts numbered 1).
                    if existing.get("settled_at"):
                        out["history"].append({"op": "claim_ignored", "n": n, "at": at, "by": by})
                    else:
                        existing["claimed_at"] = at
                        existing["owner"] = owner
                        existing["gen"] = gen or existing.get("gen")
                        out["status"] = W.STATUS_IN_PROGRESS
                    continue
                out["attempts"].append({
                    "n": n, "owner": owner,
                    "gen": gen, "claimed_at": at,
                    "settled_at": None, "outcome": None, "summary": None,
                    "deliverables": [], "evidence": [], "submissions": 0, "closed": False,
                })
                # A real claim starts a new attempt: it is newer truth than an
                # earlier REVIEW CHANGES and the bead's state label is reset to
                # "none" by the same write. Without this the comment-derived
                # status stayed changes_requested, the supervisor re-claimed on
                # every pass, and each pass appended another CLAIM comment
                # (W-425, 2026-12-05). A claim_ignored phantom (settled attempt)
                # deliberately does NOT reach this line.
                out["status"] = W.STATUS_IN_PROGRESS
            elif line.startswith("ATTEMPT #"):
                match = re.match(r"ATTEMPT #(\d+)", line)
                if not match:
                    continue
                n = int(match.group(1))
                attempt = next((a for a in out["attempts"] if a["n"] == n), None)
                if attempt is None:
                    attempt = {"n": n, "owner": by, "gen": 0, "claimed_at": at,
                               "settled_at": None, "outcome": None, "summary": None,
                               "deliverables": [], "evidence": [], "submissions": 0, "closed": False}
                    out["attempts"].append(attempt)
                # W-92: unescape the summary (backward compatible with old raw summaries).
                raw_summary = _split_tail(line, "summary")
                summary = _nunescape(raw_summary) if raw_summary is not None else None
                attempt.update({
                    "settled_at": _split_value(line, "settled"),
                    "outcome": _split_value(line, "outcome"),
                    "summary": summary,
                    "deliverables": _split_items(_split_list_value(line, "deliverables")),
                    "evidence": _split_items(_split_list_value(line, "evidence")),
                    "deliverable_kinds": _split_items(_split_list_value(line, "kinds")),
                    "submissions": int(_split_value(line, "submissions") or 0),
                    "closed": str(_split_value(line, "closed")).lower() == "true",
                })
                # A settle is the newer truth: it supersedes an earlier verdict.
                # W-359 was reviewed "changes" at 17:34 and then settled PARTIAL
                # at 21:27; keeping the review status reported changes_requested
                # when the item was in fact waiting on a ruling (2026-12-02).
                if attempt.get("settled_at"):
                    out["status"] = None
            elif line.startswith("REVIEW REQUESTED:"):
                out["reviews"].append({"op": "requested", "by": by, "at": at})
                if by not in out["review_by"]:
                    out["review_by"].append(by)
                out["status"] = W.STATUS_IN_REVIEW
            elif line.startswith("REVIEW APPROVED:") or line.startswith("REVIEW CHANGES:"):
                approved = line.startswith("REVIEW APPROVED:")
                # W-92 follow-up: unescape the note (backward compatible with old raw notes).
                raw_note = _split_tail(line, "note")
                note = _nunescape(raw_note) if raw_note is not None else None
                out["reviews"].append({"op": "approved" if approved else "changes", "by": by, "at": at,
                                       "note": note})
                out["status"] = W.STATUS_DONE if approved else W.STATUS_CHANGES
            elif line.startswith("RULING:"):
                # W-92: unescape the summary (backward compatible with old raw summaries).
                raw_summary = _split_tail(text, "summary") or _colon_value(text, "summary")
                summary = _nunescape(raw_summary) if raw_summary is not None else None
                out["rulings"].append({
                    "outcome": _split_value(line, "outcome"), "status": _split_value(line, "status"),
                    "summary": summary,
                    "by": by, "at": at,
                    "evidence": _split_ruling_evidence(_split_list_value(text, "evidence") or _colon_value(text, "evidence")),
                })
                state = _split_value(line, "status")
                if state in W.RULING_STATUSES:
                    out["status"] = state
            elif line.startswith("BLOCKED:"):
                out["block_reason"] = _split_tail(line, "reason") or ""
                out["blocked_from"] = _split_value(line, "blocked_from")
                out["status"] = W.STATUS_BLOCKED
                out["history"].append({"op": "blocked", "reason": out["block_reason"], "at": at, "by": by,
                                       "blocked_from": out["blocked_from"]})
            elif line.startswith("UNBLOCKED:"):
                out["block_reason"] = None
                # Preserve blocked_from from the comment so a native read knows
                # what standing the unblock restored. The BLOCKED comment recorded
                # it; the UNBLOCKED comment now echoes it (W-59, 2026-12-08).
                bf = _split_value(line, "blocked_from")
                if bf:
                    out["blocked_from"] = bf
                out["status"] = None  # the bead's own status is authoritative again
                out["history"].append({"op": "unblocked", "at": at, "by": by,
                                       "blocked_from": bf})
            elif line.startswith(("CLOSED:", "REOPENED:", "CANCELLED:")):
                op_name = line.split(":")[0].lower()
                if op_name == "closed":
                    out["status"] = W.STATUS_DONE
                elif op_name == "cancelled":
                    out["status"] = W.STATUS_CANCELLED
                else:
                    out["status"] = W.STATUS_IN_PROGRESS if out["attempts"] else None
                # W-93: read back the free text the writer records. 'by=' and
                # 'at=' follow it on the same line, so the value must be taken as
                # everything up to the LAST ' by='/' at=' -- a plain split(' by=')
                # truncates any reason that itself contains ' by=', which is the
                # case the writer's escaping exists to make safe.
                hist = {"op": op_name, "at": at, "by": by}
                _field = {"closed": "note", "reopened": "defect",
                          "cancelled": "reason"}.get(op_name)
                if _field:
                    _val = _split_tail(line, _field)
                    if _val:
                        hist[_field] = _nunescape(_val)
                out["history"].append(hist)
            elif line.startswith("REF: "):
                # A cross-team reference (W-144): keep (team, id, role) with
                # its provenance; a remove drops exactly that pair.
                action = _split_value(line, "action") or "add"
                ref_team = _split_value(line, "team")
                ref_id = _split_value(line, "id")
                if ref_team and ref_id and ref_team != "-" and ref_id != "-":
                    if action == "remove":
                        out["refs"] = [r for r in out["refs"]
                                       if not (r.get("team") == ref_team and r.get("id") == ref_id)]
                    elif not any(r.get("team") == ref_team and r.get("id") == ref_id for r in out["refs"]):
                        role = _split_value(line, "role")
                        out["refs"].append({"team": ref_team, "id": ref_id,
                                            "role": role if role and role != "-" else "informs",
                                            "added_by": by, "added_at": at})
            elif line.startswith("NOTE: "):
                # An annotation: author and text from the line itself (the row
                # author is the mirror's actor, not the note's), refs from the
                # second line. Positional numbering happens at the end.
                body = line[len("NOTE: "):]
                note_author, sep, note_text = body.partition(": ")
                if sep and note_text:
                    refs: List[str] = []
                    for extra in text.splitlines()[1:]:
                        if extra.startswith("refs: "):
                            refs = [r.strip() for r in extra[len("refs: "):].split(",") if r.strip()]
                    out["notes"].append({"at": at, "by": _nunescape(note_author),
                                         "text": _nunescape(note_text), "refs": refs})
        except (ValueError, TypeError):
            continue  # malformed line: skip, never fail the read
    # Derive a status when no explicit status comment exists. This is the
    # difference between "submitted, awaiting review" and "approved": native
    # `work done` closes the bead (see native_write), so a closed bead with a
    # settled attempt and no verdict is IN_REVIEW, not DONE. Without this,
    # every submitted item read back as done and work verify reported a
    # permanent `closed vs in_review` divergence.
    if out["status"] is None:
        # The newest of the two terminal-ish events decides. Comment order is
        # not enough: attempts are keyed by number, not time, so a review can
        # sort after a later settle in the list (W-359, 2026-12-02).
        timeline: List[Any] = []
        for rev in out["reviews"]:
            timeline.append((str(rev.get("at") or ""), "review", rev))
        for att in out["attempts"]:
            if att.get("settled_at"):
                timeline.append((str(att.get("settled_at") or ""), "settle", att))
        timeline.sort(key=lambda e: e[0])
        last_review = ""
        last_settle = None
        if timeline:
            kind, payload = timeline[-1][1], timeline[-1][2]
            if kind == "review":
                last_review = payload.get("op") or ""
            else:
                last_settle = payload
        if last_review == "approved":
            out["status"] = W.STATUS_DONE
        elif last_review == "changes":
            out["status"] = W.STATUS_CHANGES
        else:
            if last_settle is not None:
                outcome = str(last_settle.get("outcome") or "").strip()
                if outcome == "partial":
                    out["status"] = W.STATUS_PARTIAL
                elif outcome in ("failed", "cancelled"):
                    out["status"] = W.STATUS_FAILED
                # A successful settle is deliberately NOT derived here: the
                # native state dimension (awaiting) carries "in review", and a
                # closed bead with no state and no verdict is genuinely done.
            elif out["attempts"]:
                out["status"] = W.STATUS_IN_PROGRESS
    # Number notes positionally over the sorted comment order: the number is a
    # display handle, never identity, and the rebuild numbers the same list the
    # same way.
    for index, note in enumerate(out["notes"], 1):
        note["n"] = index
    return out


def bead_to_item(team, bead: Dict[str, Any], bead_to_w: Optional[Dict[str, str]] = None,
                 snapshot: bool = False,
                 wid_counts: Optional[Dict[str, int]] = None) -> Optional[W.Item]:
    """R2 §5 reconstruction: bd state -> comments -> labels -> bead status.

    ``snapshot=True`` means ``bead`` came from a single
    ``load_beads_with_comments`` read: the review state is taken from the row's
    synapse_review label (``bd state`` is documented as a label query) and the
    comments from the row, so one batch read reconstructs every item with no
    per-item bd call.
    """
    if not isinstance(bead, dict):
        return None
    base = BeadsWorkStore()._bead_to_item(bead, team, bead_to_w or {})
    if base is None:
        # the projection refused it: a bead with no work id, not a work item
        return None
    bead_id = str(bead.get("id") or "")
    db = get_db_path(team)

    # W-ID collision guard: fail closed on ambiguous labels (R2 §5 step 1).
    wid = base.id
    if snapshot:
        if (wid_counts or {}).get(wid, 0) > 1 and not str(getattr(base, "bead_id", "") or ""):
            return None
    else:
        rc, out, _err = _run_bd(["list", "--label", "synapse-work-id:{}".format(wid), "--all", "--json"], db_path=db)
        if rc == 0 and out:
            try:
                rows = json.loads(out)
                if isinstance(rows, list) and len(rows) > 1:
                    if not str(getattr(base, "bead_id", "") or ""):
                        return None
            except Exception:
                pass

    # Authoritative native review state first (CC-04 / R2 precedence).
    _label_review = ""
    for _lab in (bead.get("labels") or []):
        if str(_lab).startswith(NATIVE_DIMENSION + ":"):
            _label_review = str(_lab).split(":", 1)[1].strip()
            break
    if snapshot:
        # bd state is "the current value of a state dimension from an issue's
        # labels", so the snapshot row's label IS the authoritative value.
        state = _label_review
        if state.startswith("(no "):
            state = ""
    else:
        rc, out, _err = _run_bd(["state", bead_id, NATIVE_DIMENSION], db_path=db)
        state = out.strip() if rc == 0 else ""
        # bd 1.3.1 prints "(no synapse_review state set)" with rc=0 instead of
        # returning empty. Treating that sentence as a real state blocked every
        # comment-derived status (a partial/failed attempt read back as done).
        if state.startswith("(no ") or "no " + NATIVE_DIMENSION + " state" in state:
            state = ""
        # Spec §5 step 0: warn (never silently pick) when the label cache
        # disagrees with the authoritative bd state (runner2 D5, 2026-11-25).
        if _label_review and state and _label_review != state:
            _warn_native(team, "{} label {}={} disagrees with bd state={}".format(
                bead_id, NATIVE_DIMENSION, _label_review, state))
    if state == "awaiting":
        base.status = W.STATUS_IN_REVIEW
    elif state == "changes":
        base.status = W.STATUS_CHANGES

    if snapshot:
        comments = bead.get("comments")
        if not isinstance(comments, list):
            comments = []
        if bead.get("comments_omitted"):
            # A snapshot that omitted comment bodies is not authoritative:
            # fetch that one row rather than reconstructing it as commentless.
            rc, out, _err = _run_bd(["comments", bead_id, "--json"], db_path=db)
            comments = []
            if rc == 0 and out:
                try:
                    comments = json.loads(out)
                except Exception:
                    comments = []
    else:
        rc, out, _err = _run_bd(["comments", bead_id, "--json"], db_path=db)
        # A transient bd/proxy hiccup during a bulk rebuild used to yield zero
        # attempts, so an in_progress bead came back as assigned with no CLAIM
        # event in the reconstructed cache. Retry once before accepting emptiness.
        if rc != 0 and base.status in (W.STATUS_IN_PROGRESS, W.STATUS_IN_REVIEW,
                                       W.STATUS_CHANGES, W.STATUS_BLOCKED):
            rc, out, _err = _run_bd(["comments", bead_id, "--json"], db_path=db)
        comments = []
        if rc == 0 and out:
            try:
                comments = json.loads(out)
            except Exception:
                comments = []
    parsed = parse_native_comments(comments)
    # Notes travel with the reconstruction so a native read (which never
    # replays work.jsonl) still sees them. Numbered positionally by the parser.
    base.notes = [dict(note) for note in (parsed.get("notes") or [])]
    if parsed.get("priority") is not None:
        # The bead row carries the rank natively; the comment is the fallback
        # when a row was read without it.
        base.priority = W.priority_of({"priority": parsed["priority"]})
    base.refs = [dict(ref) for ref in (parsed.get("refs") or [])]
    # A `bd comments add` does not bump the bead's `updated_at` (probed
    # 2026-12-05), so an item whose only recent movement is a lifecycle comment
    # read as hours quiet and the daemon nudged it on a loop (W-425 "quiet for
    # 6 h" minutes after its owner claimed it). The newest comment is the
    # truest activity stamp -- but only a LIFECYCLE comment. A free-form or
    # supervisor note (``SUPERVISOR: present ...``) is not movement of the
    # item, and counting it moved the row clock under the supervisor's own
    # presentation notes, postponing the deadline the note was trying to
    # escalate (S2-7 rehearsal, 2026-12-05: a 7-minute deadline measured 417s
    # because three presentation notes had advanced the clock).
    newest = ""
    for row in comments:
        if isinstance(row, dict):
            text = str(row.get("text") or "")
            line = text.splitlines()[0] if text.splitlines() else ""
            if not line.startswith(_LIFECYCLE_PREFIXES):
                continue
            stamp = str(row.get("created_at") or "")
            if stamp > newest:
                newest = stamp
    if newest and str(getattr(base, "updated_at", "") or "") < newest:
        base.updated_at = newest
    # Spec §5 step 0 hard precedence: bd state (authoritative native dimension)
    # wins over comment-derived status. Apply a comment status only when there
    # is NO native state for the dimension. Previously a REVIEW APPROVED comment
    # could overwrite awaiting -> done (runner2 D3, 2026-11-25).
    # "none" is an explicit absence of awaiting/changes, not a status: it must
    # not suppress a comment-derived standing the bead status cannot express
    # (W-359: bead in_progress, comments say the latest attempt settled
    # PARTIAL, 2026-12-02).
    if parsed["status"] and state in ("", "none"):
        base.status = parsed["status"]
    reviewers = [str(label).split(":", 1)[1] for label in (bead.get("labels") or [])
                 if str(label).startswith("synapse-review-by:")]
    base.review_by = parsed["review_by"] or reviewers
    base.block_reason = parsed["block_reason"]
    base.blocked_from = parsed["blocked_from"]
    # W-60: apply proposed_brief and rev from parsed UPDATE comments so a native
    # read reconstructs a staged proposal (work brief --propose) with rev+1.
    if parsed.get("proposed_brief"):
        base.proposed_brief = parsed["proposed_brief"]
    if parsed.get("rev") is not None:
        base.rev = parsed["rev"]
    # W-58: apply brief_panel_members and brief_panel_dispositions from parsed
    # UPDATE comments so a native read reconstructs the panel state.
    if parsed.get("brief_panel_members"):
        base.brief_panel_members = parsed["brief_panel_members"]
    if parsed.get("brief_panel_dispositions"):
        base.brief_panel_dispositions = parsed["brief_panel_dispositions"]
    attempts = []
    for row in parsed["attempts"]:
        # W-90: keep the kinds parallel to the deliverables. A comment written by
        # an older build carries no ``kinds`` token, and a truncated one could
        # carry a shorter list; either way the labels must not be shifted onto
        # the wrong path, so a length mismatch degrades to "no kinds" rather
        # than to a guess.
        deliverables = list(row.get("deliverables") or [])
        kinds = list(row.get("deliverable_kinds") or [])
        if len(kinds) != len(deliverables):
            kinds = []
        attempts.append(W.Attempt(
            n=int(row["n"]), owner=str(row["owner"]), gen=int(row["gen"]),
            claimed_at=str(row["claimed_at"]), settled_at=row.get("settled_at"),
            outcome=row.get("outcome"), summary=row.get("summary"),
            deliverables=deliverables, evidence=list(row.get("evidence") or []),
            deliverable_kinds=kinds,
            submissions=int(row.get("submissions") or 0), closed=bool(row.get("closed"))))
    base.attempts = attempts
    base.reviews = parsed["reviews"]
    base.rulings = parsed["rulings"]
    base.history = parsed["history"]
    # item_type (W-228 read side): the labels written by mirror_add are the
    # authoritative copy in native mode - reconstruct the fields from them.
    labels = [str(l) for l in (bead.get("labels") or [])]
    base.task_type = next((l.split(":", 1)[1] for l in labels if l.startswith("task_type:") and l.split(":", 1)[1]), None)
    roles = sorted({l.split(":", 1)[1] for l in labels if l.startswith("fill_role:") and l.split(":", 1)[1]})
    team_scope = next((l.split(":", 1)[1] for l in labels if l.startswith("fill_team:") and l.split(":", 1)[1]), None)
    fill: Dict[str, Any] = {}
    if roles:
        fill = {"by": "role", "roles": roles}
    elif team_scope:
        fill = {"by": "open"}
    if team_scope:
        fill["team"] = team_scope
    base.fill = fill
    # W-310: the named gates round-trip as gate:<slug> labels.
    base.gates = [{"slug": str(l).split(":", 1)[1], "by": None, "at": None}
                  for l in labels if l.startswith("gate:") and l.split(":", 1)[1]]
    return base


def _replay_events(item) -> List[Dict[str, Any]]:
    """The event stream that reproduces one authoritative bead as a cache item.

    Shared by the whole-file rebuild and by single-item adoption, so both agree
    on what a bead means. Order is the item's real history: create, attempts,
    rulings, reviews, blocks, the authoritative owner, and a terminal ruling for
    a bead that carries no structured attempt.

    The stream is emitted in CHRONOLOGICAL order, which matters more than it
    looks: ``W.append``/``W.load`` replay a log in file order, so the stream's
    order IS the resulting status. Emitting by kind (all attempts, then all
    reviews) replays an older review after a newer claim, and the older verdict
    wins -- a row that was sent back and then re-claimed read as
    ``changes_requested`` while under active work (W-55, 2026-12-08: bead
    ``in_progress``, cache ``changes_requested``, verify reporting a
    high-severity divergence). The bead was right; the rebuild corrupted it.
    ``parse_native_comments`` already sorts comments by ``created_at`` for the
    same reason -- this keeps the derived stream faithful to that order.
    """
    out: List[Dict[str, Any]] = []
    out.append({"op": W.OP_CREATE, "id": item.id, "title": item.title,
                "owner": item.owner, "deps": list(item.deps),
                "review_by": list(item.review_by), "epic": item.epic,
                "run": item.run, "bead_id": item.bead_id,
                "at": item.created_at or ""})
    # Everything below is HISTORY and is sorted by its own timestamp before it
    # is emitted. Grouping by kind was the defect: replay is file-order, so an
    # 11:43 REVIEW CHANGES emitted after a 15:38 CLAIM made the row read
    # changes_requested while it was in progress.
    history: List[Dict[str, Any]] = []
    for attempt in item.attempts:
        history.append({"op": W.OP_CLAIM, "id": item.id, "by": attempt.owner,
                        "gen": attempt.gen, "at": attempt.claimed_at})
        if attempt.outcome or attempt.settled_at:
            history.append({"op": W.OP_SETTLE, "id": item.id, "by": attempt.owner,
                            "gen": attempt.gen, "outcome": attempt.outcome,
                            "summary": attempt.summary, "deliverables": attempt.deliverables,
                            "evidence": attempt.evidence, "submissions": attempt.submissions,
                            "deliverable_kinds": list(attempt.deliverable_kinds),
                            "at": attempt.settled_at or ""})
    for ruling in item.rulings:
        history.append({"op": W.OP_RULE, "id": item.id, "outcome": ruling.get("outcome"),
                        "status": ruling.get("status"), "summary": ruling.get("summary"),
                        "evidence": ruling.get("evidence") or [], "by": ruling.get("by"),
                        "at": ruling.get("at")})
    # Reviews are part of the item's real history. Omitting them made a
    # later REVIEW CHANGES invisible to the rebuilt cache, which replayed an
    # older RULING(status=done) and reported the item as done.
    for review in item.reviews:
        history.append({"op": W.OP_REVIEW, "id": item.id,
                        "verdict": "approved" if review.get("op") == "approved" else "changes",
                        "note": review.get("note"), "by": review.get("by"),
                        "at": review.get("at")})
    # Replay BLOCK/UNBLOCK history so the rebuilt cache reflects the
    # bead's real standing (W-350: blocked at 22:46 after a partial settle).
    for h in getattr(item, "history", []):
        if h.get("op") == "blocked":
            history.append({"op": W.OP_BLOCK, "id": item.id,
                            "reason": h.get("reason"), "at": h.get("at"),
                            "blocked_from": h.get("blocked_from"),
                            "by": h.get("by")})
        elif h.get("op") == "unblocked":
            history.append({"op": W.OP_UNBLOCK, "id": item.id,
                            "at": h.get("at"), "by": h.get("by")})
    # The rank is not in the bead's structured history, but a rebuilt cache must
    # keep it or the queue silently reverts to the default.
    if getattr(item, "priority", W.DEFAULT_PRIORITY) != W.DEFAULT_PRIORITY:
        history.append({"op": W.OP_UPDATE, "id": item.id, "priority": item.priority,
                        "by": "beads-rebuild", "at": item.updated_at or ""})
    # Notes are history too: a rebuild that drops them leaves the ledger without
    # the annotations the bead still carries.
    for note in getattr(item, "notes", None) or []:
        history.append({"op": W.OP_NOTE, "id": item.id,
                        "text": note.get("text"), "refs": note.get("refs") or [],
                        "by": note.get("by"), "at": note.get("at")})
    # Stable sort: equal timestamps keep the emission order above, so a claim
    # and its own settle at the same instant still replay in that order. An
    # event with no timestamp sorts first, which is what an un-dated claim
    # should do (it cannot be newer than a dated review).
    history.sort(key=lambda e: str(e.get("at") or ""))
    out.extend(history)
    # The bead's assignee is authoritative for ownership, but replaying the
    # attempt comments can leave the last claimant as the owner after the
    # bead was reassigned (W-359/W-354: last attempt Git-Executor, assignee
    # git-helper2/git-helper1). Close with an owner-only update so the
    # rebuilt cache cannot report an assignee the bead does not have.
    # These two are CURRENT TRUTH, not history, so they stay last regardless
    # of clock skew between the bead and its comments.
    if item.owner:
        out.append({"op": W.OP_UPDATE, "id": item.id, "owner": item.owner,
                    "bead_id": item.bead_id, "by": "beads-rebuild",
                    "at": item.updated_at or ""})
    # A bead can be terminal without a structured attempt/ruling (legacy
    # items). Replay of create+claim would leave it assigned/open, so emit
    # an explicit ruling to make the rebuilt cache reproduce bead truth.
    if item.status in W.RULING_STATUSES:
        out.append({"op": W.OP_RULE, "id": item.id, "outcome": "accepted",
                    "status": item.status,
                    "summary": "cache rebuilt from authoritative bead status",
                    "evidence": ["bead:" + str(item.bead_id or "")],
                    "by": "beads-rebuild", "at": item.updated_at or ""})
    return out


def adopt_item_events(team, item) -> bool:
    """Append one bead's event history to a cache that does not carry the item.

    The create half of the rebuild-window loss: a rebuild cannot adopt a create
    written after its own snapshot (W-437..W-446, 2026-12-05), and `work sync
    --pull` only ever mapped items already in the cache, so nothing could adopt
    it until the next rebuild. This adopts the item without rewriting the file.
    """
    import herdr_team.store as _st
    events = _replay_events(item)
    if not events:
        return False
    try:
        with _st.team_lock(team):
            path = W.work_jsonl(team)
            for event in events:
                _st.append_line(path, json.dumps(event, sort_keys=True, ensure_ascii=False).encode("utf-8"))
    except (OSError, ValueError):
        return False
    return True


def adopt_beads(team, bead_ids: List[str], epic: Optional[str] = None,
                dry_run: bool = False) -> Dict[str, Any]:
    """Give beads that share (or lack) a work id their own id and adopt them.

    The data half of the duplicate-label defect: ``bd create --parent`` without
    ``--no-inherit-labels`` copies the epic's ``synapse-work-id`` onto every
    child, so N beads answer to one W-ID and the register holds one row where
    the board holds N tasks (git team: 32 children of W-428, 2026-12-05).
    Minting by hand races the team's own minting and relabelling by hand races
    the next rebuild; this reads once, assigns the next ids, writes only the
    work-id labels, and replays the same event stream a rebuild would.

    A bead is adoptable when it carries no work id, or when it carries the
    epic's work id *and* is really under that epic (label or parent). Any other
    work id is refused: adopting would steal a row that belongs to someone.
    """
    out: Dict[str, Any] = {"adopted": [], "skipped": [], "errors": [],
                           "dry_run": bool(dry_run)}
    if not bead_ids:
        out["errors"].append("no bead ids given")
        return out
    store = Tier4ParallelWorkStore()
    if not store.available(team):
        out["errors"].append("beads unavailable; cannot adopt beads")
        return out
    db = get_db_path(team)
    rc, raw, err = _run_bd(["list", "--label", _team_label(team), "--all", "--json"],
                           db_path=db)
    if rc != 0 or not raw:
        out["errors"].append("bd list failed: {}".format((err or "").strip()[:200]))
        return out
    try:
        rows = json.loads(raw)
    except json.JSONDecodeError:
        out["errors"].append("bd list returned invalid JSON")
        return out
    by_id = {str(b.get("id")): b for b in (rows if isinstance(rows, list) else [])
             if isinstance(b, dict) and b.get("id")}

    epic_wid = str(epic).strip() if epic else None
    epic_bead = None
    if epic_wid:
        epic_bead = next((b for b in by_id.values()
                          if BeadsWorkStore._work_id_from_labels(b.get("labels")) == epic_wid),
                         None)
        if epic_bead is None:
            out["errors"].append("epic {} has no bead in this team".format(epic_wid))
            return out

    numbers = [int(w[2:]) for w in
               (BeadsWorkStore._work_id_from_labels(b.get("labels")) for b in by_id.values())
               if isinstance(w, str) and w.startswith("W-") and w[2:].isdigit()]
    next_n = max(numbers + [0]) + 1
    taken = set()

    plan: List[Dict[str, Any]] = []
    seen: set = set()
    for bid in bead_ids:
        if str(bid) in seen:
            out["skipped"].append({"bead": bid, "why": "named twice"})
            continue
        seen.add(str(bid))
        bead = by_id.get(str(bid))
        if bead is None:
            out["skipped"].append({"bead": bid, "why": "not in this team"})
            continue
        labels = [l for l in (bead.get("labels") or []) if isinstance(l, str)]
        current = BeadsWorkStore._work_id_from_labels(labels)
        if current and current != epic_wid:
            out["skipped"].append({"bead": bid, "why": "already carries {}".format(current)})
            continue
        under_epic = bool(epic_wid) and (
            any(l == "synapse-epic:{}".format(epic_wid) for l in labels)
            or (epic_bead is not None and str(bead.get("parent_id") or "") == str(epic_bead.get("id")))
        )
        if epic_wid and not under_epic:
            out["skipped"].append({"bead": bid,
                                   "why": "not under epic {}".format(epic_wid)})
            continue
        if not current and not epic_wid:
            out["skipped"].append({"bead": bid, "why": "no work id and no --epic"})
            continue
        while True:
            wid = "W-{}".format(next_n)
            next_n += 1
            if wid not in taken:
                break
        taken.add(wid)
        plan.append({"bead": str(bid), "work_id": wid, "was": current,
                     "add_epic_label": under_epic and not any(
                         l == "synapse-epic:{}".format(epic_wid) for l in labels)})
    out["plan"] = plan
    if dry_run or not plan:
        return out

    # 1. Drop the inherited work-id label once for the whole batch.
    inherited = sorted({p["was"] for p in plan if p["was"]})
    for wid in inherited:
        ids = [p["bead"] for p in plan if p["was"] == wid]
        rc, _out, err = _run_bd(["label", "remove"] + ids + ["synapse-work-id:{}".format(wid)],
                                db_path=db)
        if rc != 0:
            out["errors"].append("label remove {} failed: {}".format(wid, (err or "").strip()[:200]))
            return out

    # 2. Write each bead's own id, plus the epic label when it was missing.
    for entry in plan:
        labels = ["synapse-work-id:{}".format(entry["work_id"])]
        if entry["add_epic_label"]:
            labels.append("synapse-epic:{}".format(epic_wid))
        rc, _out, err = _run_bd(["label", "add", entry["bead"], ",".join(labels)],
                                db_path=db)
        if rc != 0:
            out["errors"].append("label add {} failed: {}".format(
                entry["bead"], (err or "").strip()[:200]))
            continue
        entry["labelled"] = True

    # 3. Adopt: one read with comments, then the same replay a rebuild uses.
    fresh = store.load_beads_with_comments(team)
    if fresh is None:
        out["errors"].append("could not re-read beads after relabelling")
        return out
    by_id = {str(b.get("id")): b for b in fresh if b.get("id")}
    bead_to_w = {bid: BeadsWorkStore._work_id_from_labels(b.get("labels"))
                 for bid, b in by_id.items()}
    wid_counts: Dict[str, int] = {}
    for w in bead_to_w.values():
        if w:
            wid_counts[w] = wid_counts.get(w, 0) + 1
    for entry in plan:
        if not entry.get("labelled"):
            continue
        if wid_counts.get(entry["work_id"], 0) != 1:
            # Another writer minted the same id between our read and our write.
            # Refuse rather than adopt into an ambiguous row: the whole defect
            # being repaired is one id answering for many beads.
            out["errors"].append("collision: {} beads now carry {} ({} asked for it)".format(
                wid_counts.get(entry["work_id"], 0), entry["work_id"], entry["bead"]))
            continue
        bead = by_id.get(entry["bead"])
        if bead is None:
            out["errors"].append("{} vanished after relabelling".format(entry["bead"]))
            continue
        item = bead_to_item(team, bead, bead_to_w, snapshot=True, wid_counts=wid_counts)
        if item is None or item.id != entry["work_id"]:
            out["errors"].append("{} did not reconstruct as {}".format(
                entry["bead"], entry["work_id"]))
            continue
        if adopt_item_events(team, item):
            out["adopted"].append({"bead": entry["bead"], "work_id": entry["work_id"]})
        else:
            out["errors"].append("{} was relabelled but not adopted".format(entry["bead"]))
    return out


def rebuild_cache(team) -> Dict[str, Any]:
    """CC-03: regenerate work.jsonl from beads using bead_to_item()."""
    store = Tier4ParallelWorkStore()
    if not store.available(team):
        raise NativeWriteError("beads unavailable; cannot rebuild cache")
    # Events appended while this rebuild runs must survive it. The rebuild is a
    # whole-file rewrite (beads -> event stream), so anything written between the
    # snapshot below and the swap used to be discarded: W-427's `create` was lost
    # on 2026-12-05, and the next run lost W-437..W-446 (ten items). Capture the
    # byte offset now and replay that tail inside the write lock.
    try:
        carry_from = W.work_jsonl(team).stat().st_size
    except OSError:
        carry_from = 0
    db = get_db_path(team)
    label = _team_label(team)
    rc, out, err = _run_bd(["list", "--label", label, "--all", "--json", "--include-comments", "-n", "0"], db_path=db)
    if rc != 0 or not out:
        raise NativeWriteError("beads list failed: {}".format(err))
    try:
        beads = json.loads(out)
    except json.JSONDecodeError:
        raise NativeWriteError("unparseable bead list")
    if not isinstance(beads, list) or not beads:
        raise NativeWriteError("no beads to reconstruct")
    # Map every bead id to its W-ID, then reconstruct with the NATIVE path
    # (bd state -> structured comments -> labels -> bead status). The base
    # converter drops native comment/state fields and silently collapses
    # duplicate W-ID beads, which caused a failed migration (2026-11-24).
    bead_to_w: Dict[str, str] = {}
    for bead in beads:
        if not isinstance(bead, dict):
            continue
        wid = BeadsWorkStore._work_id_from_labels(bead.get("labels", []))
        if wid:
            bead_to_w[str(bead.get("id"))] = wid
    by_wid: Dict[str, Any] = {}
    duplicates: List[str] = []
    for bead in beads:
        if not isinstance(bead, dict):
            continue
        item = bead_to_item(team, bead, bead_to_w)
        if item is None:
            continue
        existing = by_wid.get(item.id)
        if existing is not None:
            duplicates.append(item.id)
            # Prefer the most recently updated bead as the canonical holder.
            if str(bead.get("updated_at") or "") <= str(getattr(existing, "_updated_at", "") or ""):
                continue
        setattr(item, "_updated_at", str(bead.get("updated_at") or ""))
        by_wid[item.id] = item
    items = by_wid
    import herdr_team.store as _st
    path = W.work_jsonl(team)
    events: List[Dict[str, Any]] = []
    # One replay builder for the whole-file rebuild and for single-item adoption
    # (adopt_item_events). This was duplicated inline here, which is how the
    # rebuild kept emitting a kind-grouped, non-chronological stream long after
    # the shared helper had been introduced -- and why a re-claimed row could
    # rebuild as changes_requested (W-55, 2026-12-08).
    for item in items.values():
        events.extend(_replay_events(item))
    with _st.team_lock(team):
        path.parent.mkdir(parents=True, exist_ok=True)
        # Read the concurrent tail and swap the rebuilt stream in atomically.
        # Truncating in place loses every event written after the snapshot (see
        # carry_from above); a temp file plus os.replace cannot.
        tail: List[bytes] = []
        try:
            with path.open("rb") as fh:
                fh.seek(carry_from)
                for line in fh.read().splitlines():
                    if not line.strip():
                        continue
                    try:
                        replay = json.loads(line)
                    except (json.JSONDecodeError, UnicodeDecodeError):
                        continue
                    if isinstance(replay, dict) and replay.get("op") and replay.get("id"):
                        # A create can race the snapshot: the bead was listed but
                        # its event landed after the offset. The rebuilt stream
                        # already carries that item, so replaying the create would
                        # double-create it; the later ops on it still replay.
                        if replay["op"] == W.OP_CREATE and replay["id"] in items:
                            continue
                        tail.append(line)
        except OSError:
            tail = []
        tmp = path.with_name(path.name + ".rebuild-tmp")
        tmp.write_text("", encoding="utf-8")
        for event in events:
            _st.append_line(tmp, json.dumps(event, sort_keys=True, ensure_ascii=False).encode("utf-8"))
        # The tail is chronological after the snapshot, so it belongs last.
        for line in tail:
            _st.append_line(tmp, line)
        os.replace(tmp, path)
        carried = len(tail)
    clear_native_fault(team)
    return {"rebuilt": len(items), "events": len(events), "carried": carried,
            "beads_seen": len(beads), "duplicate_wids": sorted(set(duplicates))}


# -- native-aware read used by the daemon and CLI displays -------------------------------
# The daemon tails a 1 s loop. A full native reconstruction of every bead would
# issue several `bd` subprocesses per item per pass. The batch read below makes
# that one round-trip, so every W-ID row is reconstructed in memory (closed rows
# included: a failed/partial settle is a closed bead whose real status only the
# comments carry). The result is cached for a few seconds because four nudge
# generators read per pass.
_NUDGE_OVERLAY_CACHE = {}
_NUDGE_CACHE_TTL_S = 120.0  # 2 min: covers all nudge intervals (60s, 300s) so beads query runs once per cycle


def load_beads_for_nudges(team):
    """Authoritative beads read with a bounded native-state overlay.

    Returns None on any beads failure (never the JSON cache), preserving the
    daemon's fail-closed contract. In native mode, active items are replaced by
    their full native reconstruction so review/change/attempt state is visible
    to the nudge generators and to `work list` / `work next`.

    One `bd list --include-comments` feeds the whole read. The previous
    implementation paid a `bd list` + `bd state` + `bd comments` per active
    item (20 items cost ~70s on the git team); the batch is one round-trip.
    """
    import time as _time
    key = str(getattr(team, "name", "?"))
    now = _time.monotonic()
    hit = _NUDGE_OVERLAY_CACHE.get(key)
    if hit is not None and now - float(hit[0]) < _NUDGE_CACHE_TTL_S:
        return hit[1]
    store = BeadsWorkStore()
    beads = store.load_beads_with_comments(team)
    if beads is None:
        # Older bd without --include-comments, or a failed batch read: keep the
        # pre-batch behaviour (fast projection + per-item native overlay)
        # instead of losing the native view or silently reading the cache.
        items = store.load_beads(team)
        if items is None:
            return None
        if native_enabled(team):
            for wid, fast in list(items.items()):
                if fast.status not in (W.STATUS_IN_PROGRESS, W.STATUS_ASSIGNED,
                                       W.STATUS_OPEN, W.STATUS_BLOCKED):
                    continue
                native = store.load_item_native(team, wid)
                if native is not None:
                    items[wid] = native
        _NUDGE_OVERLAY_CACHE[key] = (now, items)
        return items
    bead_to_w: Dict[str, str] = {}
    wid_counts: Dict[str, int] = {}
    for bead in beads:
        wid = store._work_id_from_labels(bead.get("labels", []))
        if wid:
            bead_to_w[str(bead.get("id"))] = wid
            wid_counts[wid] = wid_counts.get(wid, 0) + 1
    # Fast projection for every row (pure in-memory, no extra bd calls).
    items: Dict[str, W.Item] = {}
    for bead in beads:
        item = store._bead_to_item(bead, team, bead_to_w)
        if item is None:
            continue
        items[item.id] = item
    if not items:
        return None
    if native_enabled(team):
        # Reconstruct every row that carries a W-ID, not only the active ones.
        # A failed or partial attempt closes the bead, and the fast projection
        # maps every closed bead to `done`; skipping the reconstruction hid
        # failed work from `work list`, the daemon and the supervisor, so an
        # item that needed adjudication read as finished (S2-7 rehearsal,
        # 2026-12-05). The snapshot read is pure in-memory: the batch already
        # carried every row's comments, so this costs no extra bd call.
        for bead in beads:
            wid = bead_to_w.get(str(bead.get("id")))
            if not wid:
                continue
            native = bead_to_item(team, bead, bead_to_w, snapshot=True,
                                  wid_counts=wid_counts)
            if native is not None:
                items[native.id] = native
    _NUDGE_OVERLAY_CACHE[key] = (now, items)
    return items


def append_repair_event(team, item, bead_status: str) -> bool:
    """Record a terminal transition the bead already holds, cache-side only.

    The bead is authoritative, and the native write seam refuses a transition it
    considers impossible -- so a row whose bead closed between rebuilds could not
    be settled by any verb and kept `work verify` critical forever (W-427,
    2026-12-05). The repair is therefore a cache event, the same ruling a rebuild
    emits, appended under the work lock. Returns True when the event was written.
    """
    import herdr_team.store as _st
    status = W.STATUS_CANCELLED if bead_status == "cancelled" else W.STATUS_DONE
    event = {"op": W.OP_RULE, "id": item.id, "outcome": "accepted", "status": status,
             "summary": "reconciled from authoritative bead status",
             "evidence": ["bead:" + str(getattr(item, "bead_id", "") or "")],
             "by": "beads-repair", "at": _st.now_iso()}
    try:
        with _st.team_lock(team):
            _st.append_line(W.work_jsonl(team),
                            json.dumps(event, sort_keys=True, ensure_ascii=False).encode("utf-8"))
    except (OSError, ValueError):
        return False
    return True


def append_claim_repair(team, item, owner: str, generation: int = 1) -> bool:
    """Adopt a claim the bead already holds, cache-side only.

    `sync --pull` maps a bead that is `in_progress` to a claim, but the event it
    would append is attributed to whoever ran the pull. For a row another seat
    claimed between rebuilds that either gets `work_taken` or -- worse -- lets
    the puller take the bead (W-433, 2026-12-05). The bead already names its
    assignee, so the repair is a cache claim under that owner: no bead write, no
    transition the native seam could refuse. Returns True when written.
    """
    import herdr_team.store as _st
    attempts = list(getattr(item, "attempts", None) or [])
    try:
        generation = int(generation or 1)
    except (TypeError, ValueError):
        generation = 1
    event = {"op": W.OP_CLAIM, "id": item.id, "by": owner,
             "by_via": "beads-repair", "by_gen": generation, "gen": generation,
             "n": len(attempts) + 1, "at": _st.now_iso()}
    try:
        with _st.team_lock(team):
            _st.append_line(W.work_jsonl(team),
                            json.dumps(event, sort_keys=True, ensure_ascii=False).encode("utf-8"))
    except (OSError, ValueError):
        return False
    return True


def _append_repair_update(team, item, bead_id, fields) -> bool:
    """Append a cache-only update carrying state the bead already holds.

    Shared by the metadata repairs: none of them writes to beads, and none may
    depend on the native seam accepting a transition (a settled row would
    refuse one). Returns True when the event was written.
    """
    import herdr_team.store as _st
    event = {"op": W.OP_UPDATE, "id": item.id, "by": "beads-repair",
             "evidence": ["bead:" + str(bead_id or getattr(item, "bead_id", "") or "")],
             "at": _st.now_iso()}
    event.update(fields)
    try:
        with _st.team_lock(team):
            _st.append_line(W.work_jsonl(team),
                            json.dumps(event, sort_keys=True, ensure_ascii=False).encode("utf-8"))
    except (OSError, ValueError):
        return False
    return True


def append_deps_repair(team, item, deps, bead_id: str = "") -> bool:
    """Record the bead's dependency edges on a live row, cache-side only.

    Beads owns the graph; the cache is a projection. A dependency added with
    `bd dep add` after the row was created never reached the projection and
    `work verify` called it a permanent `deps_mismatch` (W-437, W-441..W-446,
    2026-12-05). The repair is an update event carrying the bead's edges, the
    same one a rebuild emits. Returns True when written.
    """
    return _append_repair_update(team, item, bead_id,
                                 {"deps": sorted(str(d) for d in deps)})


def append_review_by_repair(team, item, reviewers, bead_id: str = "") -> bool:
    """Record the bead's reviewer labels on a row, cache-side only.

    `synapse-review-by:` is native truth, and verify compares it against the
    cache for settled rows too. A row created without a reviewer while its bead
    names one could never be aligned by a verb (W-439, 2026-12-05). Returns
    True when written.
    """
    return _append_repair_update(team, item, bead_id,
                                 {"review_by": sorted(str(r) for r in reviewers)})


def append_status_owner_repair(team, item, status: str, owner: str,
                               bead_id: str = "") -> bool:
    """Adopt a bead's status/owner onto a live cache row.

    A bead that is `in_progress` with an assignee is authoritative truth: the
    cache must carry the same owner, or every display keeps telling a seat it
    owns finished work that beads says someone else already claimed
    (SYNAPSE-STALL-20261205-01/02). `sync --pull` reconciles status but not
    owner for existing rows, so an assignee that appears between rebuilds never
    reaches the cache until a rebuild runs. The repair is an update event
    carrying the bead's status and assignee, the same one a rebuild emits.
    Returns True when written.
    """
    return _append_repair_update(team, item, bead_id,
                                 {"status": status, "owner": owner})


class DisplayReadUnavailable(HerdrTeamError):
    """The authoritative work read failed; the cache must not answer instead.

    Display and agent-context surfaces (``work list`` / ``work next``,
    ``who`` / ``orient``, the session brief, the work graph, mission lanes) must
    never present the derived cache as if it were current: a stale answer that
    looks authoritative is exactly the defect those surfaces were repointed to
    fix (SYNAPSE-STALL-20261205-01, SYNAPSE-STALL-20261206-06 residual A).

    Non-display reads keep the store's documented degrade-to-cache contract
    (``get_store``: reads degrade while ``bd`` is down, writes fail closed). Only
    the surface that a seat reads as truth fails closed here.
    """

    def __init__(self, reason: str) -> None:
        super().__init__("work_read_unavailable",
                         "authoritative work read unavailable: {}".format(reason),
                         details={"reason": reason})
        self.reason = reason


def load_for_display(team):
    """Authoritative work read for CLI displays (`list`, `next`, hints).

    In a beads mode a failed authoritative read raises ``DisplayReadUnavailable``
    rather than falling back to the cache. A JSON-mode team's cache *is* its
    authority, so that path is unchanged.
    """
    mode = get_mode(team)
    if not is_beads_mode(mode):
        return JsonWorkStore().load(team)
    try:
        store = get_store(team)
        if not isinstance(store, BeadsWorkStore):
            raise DisplayReadUnavailable("no beads-backed store for mode {}".format(mode))
        if not store.available(team):
            raise DisplayReadUnavailable("beads store unavailable")
        items = load_beads_for_nudges(team)
        if items is None:
            raise DisplayReadUnavailable("beads read returned no items")
        return items
    except DisplayReadUnavailable:
        raise
    except Exception as err:  # noqa: BLE001 - a read failure is not a cache hit
        raise DisplayReadUnavailable("{}: {}".format(type(err).__name__, err)) from err
