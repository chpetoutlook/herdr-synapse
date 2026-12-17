"""Report what this machine can do, so a skip is never mistaken for a pass.

The reviewer's W-9 finding: the suite was green only where the privilege
exists. A test that skips because symlink creation needs a privilege must be
distinguishable from a test that really ran - so the answer is in the pytest
header, in front of every run, on every machine.
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from support import curses_available, symlink_privilege  # noqa: E402

# --------------------------------------------------------------------------
# the repo-root snapshot guard (opencode-1-dnq.1)
#
# Measured 2026-12-09: a full tests/ run left the checkout dirtier than the
# change under test - a file literally named '-', '_output/',
# 'docs/cpu-analysis-2026-12-09.md' and 'pytest.ini' all appeared as untracked.
# The shape is a test that drives the CLI with a cwd of the repo rather than a
# TempState, so every path that defaults to cwd lands in the checkout. Under
# '-q' those are easy to miss, and a dirty tree is indistinguishable from the
# operator's own edits - which is how a control later reverts the wrong bytes.
#
# This snapshot is taken at session start and compared at session end, so the
# NEXT run names the file that dirtied it. It is a guard, not a fix: it cannot
# say which test did it, only that something did. A run killed mid-suite never
# reaches the comparison at all - the per-test --timeout that makes the
# whole-tree run unrunnable here is also what defeats this check.


#: Tooling caches this suite's own tools legitimately drop at the root. They
#: are not test strays, so the guard does not name them - but they ARE still
#: reported to stderr, so "why is my tree dirty" keeps its answer.
_ROOT_ALLOWED = frozenset({
    ".pytest_cache", ".coverage", "htmlcov", ".hypothesis", ".ruff_cache",
    ".mypy_cache", ".tox", "coverage.xml", ".benchmarks",
})


def _root_entries() -> set:
    # One dirname PAST this file's own directory: tests/conftest.py sits in
    # tests/, and the snapshot is of the REPO root, where a stray lands.
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    try:
        return {name for name in os.listdir(root) if name != "__pycache__"}
    except OSError:
        return set()


# Taken at IMPORT time, not in pytest_sessionstart: conftest is imported after
# that hook has already run, so a "before" set recorded there was always None
# and the guard said nothing (measured 2026-12-10). Import happens before
# collection, so no test has run yet when this is read.
_ROOT_BEFORE = _root_entries()


def pytest_sessionfinish(session, exitstatus):
    before = _ROOT_BEFORE
    after = _root_entries()
    new = sorted(after - before - _ROOT_ALLOWED)
    gone = sorted(before - after - _ROOT_ALLOWED)
    caches = sorted((after - before) & _ROOT_ALLOWED)
    if not new and not gone:
        if caches:
            sys.stderr.write("repo-root tooling caches left behind (not test strays): {}\n".format(", ".join(caches)))
        return
    lines = ["", "the repo root changed during this run (opencode-1-dnq.1): a test wrote, created or removed a top-level entry."]
    lines.extend("  new:     {}".format(name) for name in new)
    lines.extend("  removed: {}".format(name) for name in gone)
    lines.extend("  (tooling cache, not a test stray: {})".format(name) for name in caches)
    lines.append("  Give the culprit an explicit temp cwd/project (a TempState), not the repo.")
    lines.append("")
    sys.stderr.write("\n".join(lines) + "\n")
    if int(exitstatus) == 0 and (new or gone):
        # A green run that dirtied the tree must not be green: the operator's
        # own uncommitted work and a test's stray are the same untracked path.
        session.exitstatus = 1
    sys.stderr.flush()


def pytest_report_header(config):
    lines = []
    available, reason = symlink_privilege()
    if available:
        lines.append("herdr-synapse suite: symlink creation is AVAILABLE - the symlink tests really ran")
    else:
        lines.append("herdr-synapse suite: symlink creation is UNAVAILABLE ({}); the symlink tests "
                    "SKIP with that reason - a skip here is not a pass".format(reason))
    curses_ok, curses_why = curses_available()
    if curses_ok:
        lines.append("herdr-synapse suite: curses imports under this interpreter - the curses tests really ran")
    else:
        lines.append("herdr-synapse suite: curses UNAVAILABLE ({}); curses-dependent tests "
                    "SKIP with that reason - a skip here is not a pass".format(curses_why))
    return "\n".join(lines)
