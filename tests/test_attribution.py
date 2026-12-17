"""Tests for ``herdr_team.attribution`` - the pane-rename forensic records.

Covers the four follow-ups this module implements:

1. burst capture carries a daemon fingerprint (pid + code_digest) and every team's
   naming flags;
2. restart history records ``code_digest`` on every start;
3. the CLI sends under its own request-id prefix;
4. restart churn is classified (deploy / replace / stop-file / takeover / start)
   rather than assumed to be a crash loop;
6. the roaming duplicate plugin root is surfaced, never silently accepted.

Follow-up 5 (``agent.get`` outcome="error" noise) is measurement, not code, and is
recorded in the investigation README instead.
"""

from __future__ import annotations

import json

import pytest

from herdr_team import attribution, store
from herdr_team.paths import SessionPaths


@pytest.fixture()
def session(tmp_path):
    root = tmp_path / "sessions" / "default"
    (root / "teams" / "alpha").mkdir(parents=True)
    (root / "teams" / "beta").mkdir(parents=True)
    store.write_json(root / "teams" / "alpha" / "team.json", {"config": {"agent_names": True, "pane_labels": True}})
    store.write_json(root / "teams" / "beta" / "team.json", {"config": {"agent_names": "true", "pane_labels": False}})
    return SessionPaths(root, "default")


def _rows(path):
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


# --------------------------------------------------------------------------
# Burst counter


def test_burst_counter_reports_once_per_window():
    counter = attribution.BurstCounter(threshold=3, window_s=2.0)
    assert counter.note(0.0, "agent.rename") is False
    assert counter.note(0.5, "agent.rename") is False
    assert counter.note(1.0, "pane.rename") is True
    # Another send inside the same window does not re-report the same burst.
    assert counter.note(1.2, "agent.rename") is False
    # Old sends drain out of the window, and a fresh cluster reports again.
    assert counter.note(3.5, "agent.rename") is False
    assert counter.note(3.6, "agent.rename") is False
    assert counter.note(3.7, "agent.rename") is True


def test_burst_counter_counts_only_window():
    counter = attribution.BurstCounter(threshold=100, window_s=2.0)
    counter.note(0.0, "x")
    counter.note(10.0, "x")
    assert counter.counts() == {"naming_sends": 1}


# --------------------------------------------------------------------------
# Restart classification (follow-up 4)


@pytest.mark.parametrize(
    "kwargs,expected",
    [
        ({"resumed_after_manifest_change": True}, "deploy"),
        ({"replace": True}, "replace"),
        ({"replaced": True}, "replace"),
        ({"stop_file_present": True}, "stop-file"),
        ({"holder": {"pid": 1}}, "takeover"),
        ({}, "start"),
    ],
)
def test_classify_restart_reason(kwargs, expected):
    args = dict(replace=False, replaced=False, holder=None, stop_file_present=False)
    args.update(kwargs)
    assert attribution.classify_restart_reason(**args) == expected


def test_manifest_change_beats_replace():
    # The daemon's own upgrade path is named 'deploy' even when --replace was also given.
    assert (
        attribution.classify_restart_reason(
            replace=True, replaced=True, holder={"pid": 9}, stop_file_present=True, resumed_after_manifest_change=True
        )
        == "deploy"
    )


# --------------------------------------------------------------------------
# Restart history (follow-up 2)


def test_record_restart_writes_digest_and_reason(session):
    attribution.record_restart(
        session,
        pid=1234,
        start_time="2026-12-09T10:00:00Z",
        code_digest="f57164d9ea961e3d",
        manifest_version="0.23.0",
        reason="deploy",
        replaced_pid=999,
        socket="C:/sock/herdr.sock",
        plugin_root="C:/plugins/herdr-synapse",
    )
    rows = _rows(attribution.restart_history_path(session))
    assert len(rows) == 1
    row = rows[0]
    assert row["pid"] == 1234
    assert row["code_digest"] == "f57164d9ea961e3d"
    assert row["reason"] == "deploy"
    assert row["replaced_pid"] == 999


def test_restart_history_is_appended_not_overwritten(session):
    for pid in (1, 2, 3):
        attribution.record_restart(
            session, pid=pid, start_time="t", code_digest="d", manifest_version="v", reason="start"
        )
    assert [row["pid"] for row in _rows(attribution.restart_history_path(session))] == [1, 2, 3]


def test_record_restart_never_raises_on_unwritable_path(tmp_path):
    # A session root that is a file, not a directory, must not take a daemon down.
    blocker = tmp_path / "blocker"
    blocker.write_text("not a dir", encoding="utf-8")
    broken = SessionPaths(blocker, "broken")
    attribution.record_restart(
        broken, pid=1, start_time="t", code_digest=None, manifest_version=None, reason="start"
    )


# --------------------------------------------------------------------------
# Team flag snapshot (follow-up 1)


def test_team_flag_snapshot_reads_stored_values(session):
    snapshot = attribution.team_flag_snapshot(session)
    by_team = {row["team"]: row for row in snapshot}
    assert by_team["alpha"] == {"team": "alpha", "agent_names": True, "pane_labels": True}
    # agent_names is True only when literally True - the string "true" is not a licence to rename.
    assert by_team["beta"]["agent_names"] is False
    assert by_team["beta"]["pane_labels"] is False


def test_team_flag_snapshot_missing_teams_dir(tmp_path):
    assert attribution.team_flag_snapshot(SessionPaths(tmp_path / "nowhere", "nowhere")) == []


# --------------------------------------------------------------------------
# Burst capture (follow-up 1)


def test_record_burst_carries_daemon_fingerprint_and_teams(session):
    attribution.record_burst(
        session,
        window_s=2.0,
        counts={"naming_sends": 7},
        daemon_pid=4242,
        code_digest="f57164d9ea961e3d",
        manifest_version="0.23.0",
        trigger="pane.rename",
    )
    rows = _rows(attribution.burst_capture_path(session))
    assert len(rows) == 1
    row = rows[0]
    assert row["counts"] == {"naming_sends": 7}
    assert row["trigger"] == "pane.rename"
    assert row["daemon"]["pid"] == 4242
    assert row["daemon"]["code_digest"] == "f57164d9ea961e3d"
    assert {t["team"] for t in row["teams"]} == {"alpha", "beta"}


# --------------------------------------------------------------------------
# CLI client registration (follow-up 3)


def test_cli_prefix_is_distinct_from_daemon_prefix():
    assert attribution.CLI_PREFIX != attribution.DAEMON_PREFIX
    assert attribution.CLI_PREFIX == "herdr-synapse-cli"


def test_record_cli_client_writes_prefix_and_command(session):
    attribution.record_cli_client(session, argv=["who", "--json"])
    rows = _rows(attribution.cli_clients_path(session))
    assert len(rows) == 1
    assert rows[0]["prefix"] == "herdr-synapse-cli"
    assert rows[0]["command"] == "who --json"
    assert isinstance(rows[0]["pid"], int)


# --------------------------------------------------------------------------
# JSONL trimming


def test_trim_keeps_last_rows(session):
    path = attribution.restart_history_path(session)
    path.parent.mkdir(parents=True, exist_ok=True)
    for i in range(10):
        attribution._append_jsonl(path, {"i": i}, keep=3)
    assert [row["i"] for row in _rows(path)] == [7, 8, 9]


# --------------------------------------------------------------------------
# Plugin root guard (follow-up 6)


def test_check_plugin_root_flags_roaming_duplicate():
    roaming = r"C:\Users\LOU\AppData\Roaming\herdr\plugins\github\herdr-synapse-d2a8b237b19c"
    violation = attribution.check_plugin_root(roaming)
    assert violation is not None
    assert violation["reason"] == "roaming_duplicate"
    assert violation["plugin_root"] == roaming


def test_check_plugin_root_accepts_intended_root():
    assert attribution.check_plugin_root(r"C:\Users\LOU\AppData\Local\Programs\herdr-synapse") is None


# The live registry spells every path twice: ``plugin_root`` plain and ``manifest_path``
# with the Win32 long-path ``\\?\`` prefix. PANE-RENAME-20261209-03 measured the real
# file (35 entries) and both forms occur, so a marker that only matched one of them
# would read the duplicate as the intended root. A duplicate directory is also
# hash-suffixed per install, so the suffix must never be matched literally.


def test_check_plugin_root_flags_the_long_path_form():
    violation = attribution.check_plugin_root(
        r"\\?\C:\Users\LOU\AppData\Roaming\herdr\plugins\github\herdr-synapse-d2a8b237b19c"
    )
    assert violation is not None
    assert violation["reason"] == "roaming_duplicate"


def test_check_plugin_root_flags_any_hash_suffix():
    """The duplicate directory is hash-suffixed per install, so the suffix must never be matched."""
    for suffix in ("d2a8b237b19c", "abc123", "0", "zzz", ""):
        root = r"C:\Users\LOU\AppData\Roaming\herdr\plugins\github\herdr-synapse-" + suffix
        violation = attribution.check_plugin_root(root)
        assert violation is not None, suffix
        assert violation["plugin_root"] == root


def test_check_plugin_root_accepts_the_state_dir_not_the_code_tree():
    """The plugin's *state* legitimately lives under Roaming; only the code tree is a duplicate."""
    assert (
        attribution.check_plugin_root(r"C:\Users\LOU\AppData\Roaming\herdr\plugins\herdr-synapse") is None
    )


def test_check_plugin_root_reads_plugins_json_registration(tmp_path):
    plugins = tmp_path / "plugins.json"
    store.write_json(
        plugins,
        [
            {
                "plugin_id": "herdr-synapse",
                "plugin_root": r"C:\Users\LOU\AppData\Roaming\herdr\plugins\github\herdr-synapse-abc123",
            }
        ],
    )
    violation = attribution.check_plugin_root(None, plugins)
    assert violation is not None
    assert violation["reason"] == "roaming_duplicate"


def test_check_plugin_root_ignores_other_plugins(tmp_path):
    plugins = tmp_path / "plugins.json"
    store.write_json(
        plugins,
        [{"plugin_id": "something-else", "plugin_root": r"C:\Users\LOU\AppData\Roaming\herdr\plugins\github\other-1"}],
    )
    assert attribution.check_plugin_root(None, plugins) is None
