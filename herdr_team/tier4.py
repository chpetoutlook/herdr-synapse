"""Tier 4 feature helpers: formulas, async gates, federation and tracker sync.

Every helper here is a thin, evidence-preserving wrapper over ``bd`` (or over
an operator-configured external tracker).  Nothing in this module rewrites the
team config: paths and settings are read, never mutated, and every mutation a
caller asks for goes through an explicit command with a recorded result.
"""
from __future__ import annotations

import json
import os
import re
import subprocess
import time
from typing import Any, Dict, List, Optional, Tuple

from herdr_team import work_store as WS
from herdr_team.platform_compat import no_window_creation_flags

_NO_WINDOW = no_window_creation_flags()

# ---------------------------------------------------------------------------
# shared plumbing


def _bd(args: List[str], team: Any, timeout: int = 30) -> Tuple[int, str, str]:
    return WS._run_bd(args, timeout=timeout, db_path=WS.get_db_path(team))


def _json_or_none(text: str) -> Any:
    if not text:
        return None
    try:
        return json.loads(text)
    except (json.JSONDecodeError, TypeError):
        return None


def _team_dir(team: Any) -> Optional[str]:
    """The team's directory, for co-located state files."""
    paths = getattr(team, "paths", None)
    for owner in (paths, team):
        if owner is None:
            continue
        value = getattr(owner, "team_json", None)
        if value:
            return os.path.dirname(str(value))
        for attr in ("team_dir", "dir"):
            value = getattr(owner, attr, None)
            if value:
                return str(value)
    return None


def _state_file(team: Any, name: str) -> Optional[str]:
    base = _team_dir(team)
    return os.path.join(base, name) if base else None


def _read_state(path: Optional[str], default: Any) -> Any:
    if not path or not os.path.exists(path):
        return default
    try:
        with open(path, "r", encoding="utf-8") as handle:
            return json.load(handle)
    except (OSError, ValueError):
        return default


def _write_state(path: Optional[str], value: Any) -> bool:
    if not path:
        return False
    try:
        with open(path, "w", encoding="utf-8") as handle:
            json.dump(value, handle, indent=2, sort_keys=True)
        return True
    except OSError:
        return False


def _config(team: Any, key: str) -> Dict[str, Any]:
    config = {}
    if hasattr(team, "config") and isinstance(team.config, dict):
        config = team.config
    elif isinstance(team, dict):
        raw = team.get("config")
        config = raw if isinstance(raw, dict) else {}
    value = config.get(key)
    return value if isinstance(value, dict) else {}


def _bead_id_for(team: Any, work_id: str) -> Optional[str]:
    return WS.BeadsWorkStore()._bead_id_for_work_id(team, work_id)


def _comment(team: Any, bead_id: str, text: str) -> bool:
    rc, _out, _err = _bd(["comment", bead_id, text], team)
    return rc == 0


def _duplicate_work_ids(beads: Any) -> List[Dict[str, Any]]:
    """Work ids carried by more than one bead.

    A bead that inherits its parent's ``synapse-work-id:`` label answers to the
    parent's W-ID, so N tasks collapse into one register row and every reader
    (list, verify, sync) sees one item where the board has N. Observed on the
    git team: 32 children of `W-428` all carried `synapse-work-id:W-428`,
    produced by a bulk `bd create --parent` that did not pass
    `--no-inherit-labels`. `verify` reported it only as 108 status/assignee
    mismatches against the one W-428 row; this names the cause.
    """
    by_wid: Dict[str, List[str]] = {}
    for bead in beads if isinstance(beads, list) else []:
        if not isinstance(bead, dict):
            continue
        labels = bead.get("labels") or []
        for label in labels:
            if isinstance(label, str) and label.startswith("synapse-work-id:"):
                wid = label.split(":", 1)[1].strip()
                if wid:
                    by_wid.setdefault(wid, []).append(str(bead.get("id")))
                break
    return [{"work_id": wid, "beads": ids, "count": len(ids)}
            for wid, ids in sorted(by_wid.items()) if len(ids) > 1]


def verify_residue(team: Any) -> Dict[str, Any]:
    """Report cache-adjacent residue that work-item verification cannot see.

    Covers the classes an adversarial review actually found: open gates, stale
    tracker mappings, work beads missing a team label, open probe beads, and
    work ids carried by more than one bead. This is advisory — it does not
    change the work-state divergence counts.
    """
    out: Dict[str, Any] = {
        "open_gates": [], "stale_tracker_maps": [],
        "unlabelled_work_beads": [], "open_probe_beads": [],
        "duplicate_work_ids": [],
        "merge_slot": None, "issues": 0, "errors": [],
    }
    try:
        gates = gate_list(team)
        if gates.get("available"):
            out["open_gates"] = [
                str(g.get("id")) for g in (gates.get("gates") or [])
                if isinstance(g, dict) and g.get("status") != "closed"
            ]
    except Exception as exc:  # noqa: BLE001
        out["errors"].append("gates: {}".format(exc))
    try:
        out["stale_tracker_maps"] = tracker_status(team).get("stale") or []
    except Exception as exc:  # noqa: BLE001
        out["errors"].append("tracker: {}".format(exc))
    try:
        rc, raw, _err = _bd(["list", "--label-pattern", "synapse-work-id:*",
                             "--all", "--json", "-n", "0"], team)
        if rc == 0 and raw:
            data = _json_or_none(raw) or []
            for bead in data if isinstance(data, list) else []:
                if not isinstance(bead, dict):
                    continue
                labels = bead.get("labels") or []
                if not any(isinstance(l, str) and l.startswith("team:") for l in labels):
                    out["unlabelled_work_beads"].append(str(bead.get("id")))
                title = str(bead.get("title") or "")
                if (bead.get("status") != "closed" and
                        ("probe" in title.lower() or
                         any(isinstance(l, str) and "probe" in l.lower() for l in labels))):
                    out["open_probe_beads"].append(str(bead.get("id")))
            out["duplicate_work_ids"] = _duplicate_work_ids(data)
    except Exception as exc:  # noqa: BLE001
        out["errors"].append("beads: {}".format(exc))
    try:
        rc, raw, _err = _bd(["merge-slot", "check", "--json"], team)
        parsed = _json_or_none(raw)
        out["merge_slot"] = (parsed.get("error") or "available") if isinstance(parsed, dict) \
            else ("unavailable" if rc != 0 else "unknown")
    except Exception as exc:  # noqa: BLE001
        out["errors"].append("merge-slot: {}".format(exc))
    out["issues"] = (len(out["open_gates"]) + len(out["stale_tracker_maps"]) +
                     len(out["unlabelled_work_beads"]) + len(out["open_probe_beads"]) +
                     len(out["duplicate_work_ids"]))
    return out


def gate_blocked_bead(gate: Any) -> Optional[str]:
    """The bead an open gate blocks, from any of bd's gate row shapes."""
    if not isinstance(gate, dict):
        return None
    for key in ("blocks", "blocked_issue", "blocked", "blocks_issue"):
        value = gate.get(key)
        if isinstance(value, list) and value:
            return str(value[0])
        if isinstance(value, str) and value:
            return value.split()[-1]
    description = str(gate.get("description") or "")
    match = re.search(r"blocking\s+([A-Za-z0-9][\w.-]*)", description)
    return match.group(1) if match else None


# ---------------------------------------------------------------------------
# Tier 4c — formulas and molecules


def formula_dirs(team: Any) -> List[str]:
    """The formula search paths, in shadowing order (project first)."""
    dirs: List[str] = []
    db = WS.get_db_path(team)
    if db:
        # ``beads_db`` is the .beads directory itself; formulas live inside it.
        dirs.append(os.path.join(str(db), "formulas"))
    project = _config(team, "project_dir") or (_team_dir(team) and os.path.dirname(_team_dir(team)))
    if project:
        dirs.append(os.path.join(str(project), ".beads", "formulas"))
    dirs.append(os.path.join(os.path.expanduser("~"), ".beads", "formulas"))
    out: List[str] = []
    for path in dirs:
        if path not in out:
            out.append(path)
    return out


def _parse_formula(path: str) -> Optional[Dict[str, Any]]:
    ext = os.path.splitext(path)[1].lower()
    try:
        if ext == ".toml":
            import tomllib
            with open(path, "rb") as handle:
                raw = handle.read()
            # PowerShell's -Encoding UTF8 writes a BOM; tomllib rejects it.
            text = raw.decode("utf-8-sig", errors="replace")
            data = tomllib.loads(text)
        elif ext == ".json":
            with open(path, "r", encoding="utf-8-sig") as handle:
                data = json.load(handle)
        elif ext in (".yaml", ".yml"):
            import yaml
            with open(path, "r", encoding="utf-8-sig") as handle:
                data = yaml.safe_load(handle)
        else:
            return None
    except (OSError, ValueError, ImportError):
        return None
    return data if isinstance(data, dict) else None


def formula_files(team: Any) -> Dict[str, Tuple[str, Dict[str, Any]]]:
    """All formulas visible to this team; later paths never shadow earlier ones."""
    found: Dict[str, Tuple[str, Dict[str, Any]]] = {}
    for directory in formula_dirs(team):
        if not os.path.isdir(directory):
            continue
        for name in sorted(os.listdir(directory)):
            if not name.endswith((".formula.toml", ".toml", ".yaml", ".yml", ".json")):
                continue
            path = os.path.join(directory, name)
            data = _parse_formula(path)
            if not data:
                continue
            key = str(data.get("name") or os.path.splitext(name)[0].replace(".formula", ""))
            if key not in found:
                found[key] = (path, data)
    return found


def list_formulas(team: Any) -> List[Dict[str, Any]]:
    out = []
    for name, (path, data) in formula_files(team).items():
        steps = data.get("steps") or []
        out.append({
            "name": name,
            "description": data.get("description", ""),
            "steps": len(steps) if isinstance(steps, list) else 0,
            "path": path,
        })
    return out


def show_formula(team: Any, name: str) -> Optional[Dict[str, Any]]:
    entry = formula_files(team).get(name)
    if not entry:
        return None
    path, data = entry
    return {"name": name, "path": path, "formula": data}


def _substitute(text: Any, variables: Dict[str, str]) -> Any:
    if not isinstance(text, str):
        return text

    def repl(match: "re.Match[str]") -> str:
        return variables.get(match.group(1), match.group(0))

    # bd's native {{key}} first, then the spec's {key}.
    text = re.sub(r"\{\{\s*([\w-]+)\s*\}\}", repl, text)
    return re.sub(r"\{\s*([\w-]+)\s*\}", repl, text)


def compile_formula(team: Any, name: str, variables: Dict[str, str]) -> Optional[Dict[str, Any]]:
    """Resolve a formula's variables into concrete, ordered step specs.

    Each step carries ``name``, ``title``, ``assignee``, ``brief``, ``deps``
    (already remapped from step names to 0-based step indexes) and ``gate``.
    """
    entry = formula_files(team).get(name)
    if not entry:
        return None
    _path, data = entry
    raw_steps = data.get("steps") or []
    if isinstance(raw_steps, dict):
        raw_steps = [dict(v, name=k) for k, v in raw_steps.items()]
    if not isinstance(raw_steps, list):
        return None
    steps = []
    by_name: Dict[str, int] = {}
    for index, raw in enumerate(raw_steps):
        if not isinstance(raw, dict):
            continue
        step_name = str(_substitute(raw.get("name") or "step-{}".format(index + 1), variables))
        by_name[step_name] = index
        brief = {}
        raw_brief = raw.get("brief") or {}
        if isinstance(raw_brief, dict):
            for key, value in raw_brief.items():
                brief[str(key)] = str(_substitute(value, variables))
        steps.append({
            "name": step_name,
            "title": str(_substitute(raw.get("title") or step_name, variables)),
            "assignee": _substitute(raw.get("assignee") or raw.get("owner"), variables),
            "brief": brief,
            "raw_deps": [_substitute(d, variables) for d in (raw.get("deps") or [])
                         if isinstance(d, str)],
            "gate": _substitute(raw.get("gate"), variables),
        })
    for step in steps:
        step["deps"] = [by_name[d] for d in step.pop("raw_deps") if d in by_name]
    return {"name": name, "description": _substitute(data.get("description", ""), variables),
            "steps": steps}


# ---------------------------------------------------------------------------
# Tier 4d — async gates


_GATE_TYPES = {
    "ci": "gh:run",       # a pipeline run is the beads-native gh:run gate
    "approval": "human",
    "time": "timer",
    "custom": "human",    # a scripted condition is recorded in the reason
}


def gate_add(team: Any, work_id: str, gate_type: str, condition: Optional[str] = None,
             reason: Optional[str] = None, timeout: Optional[str] = None,
             await_id: Optional[str] = None) -> Dict[str, Any]:
    bead_id = _bead_id_for(team, work_id)
    if not bead_id:
        return {"success": False, "error": "{} has no bead yet".format(work_id)}
    native = _GATE_TYPES.get(gate_type, gate_type)
    args = ["gate", "create", "--blocks", bead_id, "--type", native]
    if reason or condition:
        args += ["--reason", reason or "condition: {}".format(condition)]
    if timeout:
        args += ["--timeout", timeout]
    elif gate_type == "time" and condition:
        args += ["--timeout", condition]
    if await_id or (condition and native.startswith("gh:")):
        args += ["--await-id", await_id or str(condition)]
    rc, out, err = _bd(args, team)
    result = {"success": rc == 0, "work_id": work_id, "bead_id": bead_id,
              "gate_type": gate_type, "native_type": native,
              "condition": condition, "raw_output": out,
              "error": None if rc == 0 else (err or out)}
    if rc == 0:
        _comment(team, bead_id,
                 "GATE: type={} condition={} native={}".format(
                     gate_type, condition or "-", native))
    return result


def gate_list(team: Any, work_id: Optional[str] = None) -> Dict[str, Any]:
    bead_id = _bead_id_for(team, work_id) if work_id else None
    if work_id and not bead_id:
        return {"available": False, "gates": [], "error": "{} has no bead yet".format(work_id)}
    args = ["gate", "list"]
    if bead_id:
        args.append(bead_id)
    args.append("--json")
    rc, out, err = _bd(args, team)
    if rc != 0:
        return {"available": False, "gates": [], "error": err or out}
    parsed = _json_or_none(out)
    gates = parsed if isinstance(parsed, list) else (parsed.get("gates", []) if isinstance(parsed, dict) else [])
    return {"available": True, "work_id": work_id, "gates": gates, "raw_output": out, "error": None}


def gate_check(team: Any, gate_type: Optional[str] = None) -> Dict[str, Any]:
    args = ["gate", "check", "--json"]
    if gate_type:
        args += ["--type", gate_type]
    rc, out, err = _bd(args, team, timeout=30)
    return {"success": rc == 0, "gate_type": gate_type, "raw_output": out,
            "parsed": _json_or_none(out), "error": None if rc == 0 else (err or out)}


def gate_resolve(team: Any, gate_id: str, reason: Optional[str] = None) -> Dict[str, Any]:
    args = ["gate", "resolve", gate_id]
    if reason:
        args += ["--reason", reason]
    rc, out, err = _bd(args, team)
    return {"success": rc == 0, "gate_id": gate_id, "raw_output": out,
            "error": None if rc == 0 else (err or out)}


def gated_work_ids(team: Any, items: Any = None) -> set:
    """W-IDs currently held behind an open gate, so the daemon never nudges them.

    P2-10: when the caller already has the authoritative items, map bead->W-ID
    from them directly instead of the derived JSON cache (which can be stale or
    lack `bead_id` for beads created outside `mirror_add`).
    """
    rc, out, _err = _bd(["gate", "list", "--json", "-n", "0"], team)
    if rc != 0:
        return set()
    data = _json_or_none(out)
    gates = data if isinstance(data, list) else (data.get("gates", []) if isinstance(data, dict) else [])
    result = set()
    # Prefer the caller's authoritative items; fall back to the local cache.
    if items is None:
        try:
            items = WS.JsonWorkStore().load(getattr(team, "paths", team))
        except Exception:  # noqa: BLE001 - a cache read must not stop the sweep
            items = {}
    by_bead = {getattr(i, "bead_id", None): i.id for i in items.values() if getattr(i, "bead_id", None)}
    for gate in gates:
        blocked = gate_blocked_bead(gate)
        if blocked:
            wid = by_bead.get(blocked)
            if wid:
                result.add(wid)
    return result


# ---------------------------------------------------------------------------
# Tier 4e — cross-repo federation


def federation_status(team: Any) -> Dict[str, Any]:
    rc, out, err = _bd(["federation", "status", "--json"], team)
    return {"available": rc == 0, "parsed": _json_or_none(out),
            "raw_output": out, "error": None if rc == 0 else (err or out)}


def federation_peers(team: Any) -> List[Dict[str, Any]]:
    rc, out, _err = _bd(["federation", "list-peers", "--json"], team)
    data = _json_or_none(out)
    if isinstance(data, list):
        return data
    if isinstance(data, dict):
        for key in ("peers", "remotes"):
            if isinstance(data.get(key), list):
                return data[key]
    if rc == 0 and out:
        return [{"raw": line} for line in out.splitlines() if line.strip()]
    return []


def federation_add(team: Any, name: str, url: str, user: Optional[str] = None,
                   password: Optional[str] = None) -> Dict[str, Any]:
    args = ["federation", "add-peer", name, url]
    if user:
        args += ["--user", user]
    if password:
        args += ["--password", password]
    rc, out, err = _bd(args, team)
    return {"success": rc == 0, "name": name, "url": url,
            "raw_output": out, "error": None if rc == 0 else (err or out)}


def federation_remove(team: Any, name: str) -> Dict[str, Any]:
    rc, out, err = _bd(["federation", "remove-peer", name], team)
    return {"success": rc == 0, "name": name, "raw_output": out,
            "error": None if rc == 0 else (err or out)}


def federation_sync(team: Any, peer: Optional[str] = None) -> Dict[str, Any]:
    args = ["federation", "sync"]
    if peer:
        args.append(peer)
    rc, out, err = _bd(args, team, timeout=120)
    return {"success": rc == 0, "peer": peer, "raw_output": out,
            "error": None if rc == 0 else (err or out)}


def repo_add(team: Any, url: str) -> Dict[str, Any]:
    """Hydration entry point: a repo URL becomes a federation peer name."""
    name = re.sub(r"[^A-Za-z0-9_.-]+", "-", url.strip().rstrip("/")).strip("-") or "repo"
    return federation_add(team, name, url)


def all_repo_work(team: Any) -> List[Dict[str, Any]]:
    """Every bead carrying a herdr work id, across federated repos."""
    rc, out, _err = _bd(["list", "--label-pattern", "synapse-work-id:*", "--all", "--json", "-n", "0"], team)
    if rc != 0 or not out:
        return []
    data = _json_or_none(out)
    rows = []
    for bead in data if isinstance(data, list) else []:
        if not isinstance(bead, dict):
            continue
        rows.append({
            "bead_id": bead.get("id"), "title": bead.get("title"),
            "status": bead.get("status"), "assignee": bead.get("assignee"),
            "work_id": WS.BeadsWorkStore._work_id_from_labels(bead.get("labels", [])),
            "labels": bead.get("labels", []),
        })
    return rows


# ---------------------------------------------------------------------------
# Tier 4f — external tracker sync


def _tracker_paths(team: Any) -> Tuple[Optional[str], Optional[str]]:
    return (_state_file(team, "tracker-map.json"),
            _state_file(team, "tracker-state.json"))


def tracker_status(team: Any) -> Dict[str, Any]:
    map_path, state_path = _tracker_paths(team)
    mapping = _read_state(map_path, {})
    state = _read_state(state_path, {})
    mapping = mapping if isinstance(mapping, dict) else {}
    # A mapping to a closed or missing bead is residue, not an active link.
    stale: List[Dict[str, Any]] = []
    for bead_id, entry in mapping.items():
        if not isinstance(entry, dict):
            continue
        rc, out, _err = _bd(["show", str(bead_id), "--json"], team, timeout=10)
        if rc != 0 or not out:
            stale.append({"bead_id": bead_id, "reason": "bead missing",
                          "work_id": entry.get("work_id")})
            continue
        data = _json_or_none(out)
        bead = data[0] if isinstance(data, list) and data else (data if isinstance(data, dict) else {})
        if bead.get("status") == "closed":
            stale.append({"bead_id": bead_id, "reason": "bead closed",
                          "work_id": entry.get("work_id")})
    return {
        "config": {k: _config(team, "tracker_sync").get(k, {}) for k in ("github", "jira", "linear")},
        "mapped": len(mapping),
        "stale_count": len(stale),
        "stale": stale,
        "last_sync": state,
        "map_path": map_path,
    }


def tracker_map(team: Any, work_id: str, issue_url: str,
                provider: Optional[str] = None) -> Dict[str, Any]:
    """Bind a work item to an external issue URL."""
    map_path, _state_path = _tracker_paths(team)
    if provider is None:
        lowered = issue_url.lower()
        provider = ("github" if "github.com" in lowered else
                    "jira" if "atlassian.net" in lowered or "/browse/" in lowered else
                    "linear" if "linear.app" in lowered else "custom")
    bead_id = _bead_id_for(team, work_id)
    mapping = _read_state(map_path, {})
    if not isinstance(mapping, dict):
        mapping = {}
    mapping[str(bead_id or work_id)] = {
        "work_id": work_id, "provider": provider, "url": issue_url,
        "mapped_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
    }
    saved = _write_state(map_path, mapping)
    if saved and bead_id:
        _comment(team, bead_id, "TRACKER: {} {}".format(provider, issue_url))
    return {"success": saved, "work_id": work_id, "bead_id": bead_id,
            "provider": provider, "url": issue_url}


def _gh(args: List[str], timeout: int = 30) -> Tuple[int, str, str]:
    try:
        result = subprocess.run(["gh"] + args, capture_output=True, text=True, timeout=timeout,
                                creationflags=_NO_WINDOW)
        return result.returncode, result.stdout.strip(), result.stderr.strip()
    except (FileNotFoundError, subprocess.TimeoutExpired, OSError) as exc:
        return 1, "", str(exc)


def _github_issues(team: Any, cfg: Dict[str, Any]) -> Tuple[List[Dict[str, Any]], Optional[str]]:
    repo = cfg.get("repo")
    if not repo:
        return [], "github tracker_sync.repo is not configured"
    args = ["issue", "list", "--repo", str(repo), "--state", "all",
            "--json", "number,title,state,url", "--limit", "100"]
    label = cfg.get("label_filter")
    if label:
        args += ["--label", str(label)]
    rc, out, err = _gh(args)
    if rc != 0:
        return [], err or out
    data = _json_or_none(out)
    return (data if isinstance(data, list) else []), None


def _github_create(team: Any, cfg: Dict[str, Any], title: str, body: str) -> Tuple[Optional[str], Optional[str]]:
    repo = cfg.get("repo")
    if not repo:
        return None, "github tracker_sync.repo is not configured"
    rc, out, err = _gh(["issue", "create", "--repo", str(repo), "--title", title,
                        "--body", body])
    if rc != 0:
        return None, err or out
    return out.strip(), None


def _http_json(method: str, url: str, token: Optional[str], payload: Optional[Dict[str, Any]] = None) -> Tuple[Any, Optional[str]]:
    import urllib.request
    headers = {"Accept": "application/json", "Content-Type": "application/json"}
    if token:
        headers["Authorization"] = "Bearer {}".format(token)
    body = json.dumps(payload).encode("utf-8") if payload is not None else None
    request = urllib.request.Request(url, data=body, headers=headers, method=method)
    try:
        with urllib.request.urlopen(request, timeout=20) as response:
            return json.loads(response.read().decode("utf-8")), None
    except Exception as exc:  # noqa: BLE001 - network/parse errors are data here
        return None, str(exc)


def tracker_sync(team: Any, provider: str, dry_run: bool = False,
                 push: bool = True, pull: bool = True) -> Dict[str, Any]:
    """Bounded bidirectional sync for one provider.

    GitHub is implemented with the ``gh`` CLI.  Jira and Linear use the
    operator's configured ``api_base``/``token``; without them the run fails
    closed with a clear message instead of pretending to sync.
    """
    cfg_all = _config(team, "tracker_sync")
    cfg = cfg_all.get(provider, {})
    if not isinstance(cfg, dict) or not cfg:
        return {"success": False, "provider": provider,
                "error": "{} is not configured in team config (tracker_sync)".format(provider)}
    if not cfg.get("enabled", True):
        return {"success": False, "provider": provider, "error": "{} is disabled".format(provider)}
    map_path, state_path = _tracker_paths(team)
    mapping = _read_state(map_path, {})
    if not isinstance(mapping, dict):
        mapping = {}
    result: Dict[str, Any] = {"provider": provider, "dry_run": dry_run,
                              "created_beads": [], "created_issues": [],
                              "linked": [], "errors": [], "success": True}

    issues: List[Dict[str, Any]] = []
    if provider == "github":
        issues, error = _github_issues(team, cfg)
        if error:
            return {"success": False, "provider": provider, "error": error}
    elif provider in ("jira", "linear"):
        base = cfg.get("api_base")
        if not base:
            return {"success": False, "provider": provider,
                    "error": "tracker_sync.{}.api_base is not configured".format(provider)}
        data, error = _http_json("GET", str(base), cfg.get("token"))
        if error:
            return {"success": False, "provider": provider, "error": error}
        raw = data if isinstance(data, list) else (
            data.get("issues") or data.get("results") or [] if isinstance(data, dict) else [])
        for item in raw if isinstance(raw, list) else []:
            if not isinstance(item, dict):
                continue
            issues.append({
                "number": item.get("key") or item.get("id") or item.get("number"),
                "title": item.get("title") or item.get("summary") or "",
                "state": item.get("state") or item.get("status"),
                "url": item.get("url") or item.get("html_url") or item.get("self"),
            })
    else:
        return {"success": False, "provider": provider,
                "error": "unsupported tracker provider: {}".format(provider)}

    # Pull: an external issue with no mapping becomes a bead.
    known_urls = {str(v.get("url")) for v in mapping.values() if isinstance(v, dict)}
    if pull:
        for issue in issues:
            url = str(issue.get("url") or "")
            if not url or url in known_urls:
                continue
            number = str(issue.get("number") or "")
            entry = {"title": str(issue.get("title") or url), "url": url,
                     "provider": provider, "number": number, "state": issue.get("state")}
            if not dry_run:
                rc, out, err = _bd(
                    ["create", entry["title"], "--description",
                     "synapse-tracker:{}:{}\nTracker: {}".format(provider, number, url),
                     "--label", "synapse-tracker:{}:{}".format(provider, number),
                     "--json"],
                    team,
                )
                if rc == 0:
                    parsed = _json_or_none(out)
                    bead_id = str(parsed.get("id")) if isinstance(parsed, dict) else None
                    if bead_id:
                        mapping[bead_id] = entry
                        entry["bead_id"] = bead_id
                else:
                    result["errors"].append("pull {}: {}".format(url, err or out))
            result["created_beads"].append(entry)

    # Push: a bead for this team with no mapping becomes an external issue.
    if push:
        rc, out, _err = _bd(["list", "--label", WS._team_label(team), "--all", "--json", "-n", "0"], team)
        beads = _json_or_none(out)
        for bead in beads if isinstance(beads, list) else []:
            if not isinstance(bead, dict):
                continue
            bead_id = str(bead.get("id"))
            if bead_id in mapping or bead.get("status") == "closed":
                continue
            title = str(bead.get("title") or bead_id)
            body = "Synapse work item {}\n{}".format(bead_id, bead.get("description") or "")
            if not dry_run:
                if provider == "github":
                    url, error = _github_create(team, cfg, title, body)
                else:
                    base = str(cfg.get("api_base")).rstrip("/")
                    if provider == "jira":
                        url, error = _http_json("POST", base + "/issue", cfg.get("token"),
                                                {"summary": title, "description": body})
                    else:
                        url, error = _http_json("POST", base + "/issues", cfg.get("token"),
                                                {"title": title, "description": body})
                    if isinstance(url, dict):
                        url = url.get("url") or url.get("self") or url.get("key")
                if error:
                    result["errors"].append("push {}: {}".format(bead_id, error))
                    continue
                mapping[bead_id] = {"title": title, "url": str(url), "provider": provider,
                                    "number": str(url).rstrip("/").split("/")[-1]}
            result["created_issues"].append({"bead_id": bead_id, "title": title})

    if not dry_run:
        _write_state(map_path, mapping)
        _write_state(state_path, {
            "provider": provider,
            "synced_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            "mapped": len(mapping), "issues": len(issues),
        })
    result["mapped"] = len(mapping)
    result["success"] = not result["errors"]
    return result
