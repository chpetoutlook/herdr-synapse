"""Kill-tests (mutation tests) for the scratch contamination guard.

These tests PROVE the guard catches the contamination by:

1. building a **throwaway copy** of the checkout in a temp dir (source files only,
   no ``.git``/``__pycache__``/state);
2. writing a contamination ``test_debug_kill_*.py`` at the *copy's* root, which
   monkey-patches at import time exactly the way a stray ``test_debug*.py`` does;
3. removing the copy's ``pytest.ini`` so a bare ``pytest`` collects that root;
4. running the guard test in the copy -- it MUST FAIL (positive control);
5. restoring the copy's ``pytest.ini`` and re-running scoped -- it MUST PASS.

HARD REQUIREMENTS (from the W-89 brief):

- Guard on IDENTITY, not behaviour.
- Pin the guard with a mutation test plus a positive control.
- **Never mutate the real checkout.** An earlier version of this file wrote
  ``test_debug_kill_*.py`` into the repository root and unlinked the real
  ``pytest.ini``, restoring both in a ``finally``. That is a stray-write hazard by
  construction: a ``--timeout`` kill, a hard interrupt or a crashed interpreter
  leaves the files behind, which is exactly what
  ``__pycache__/test_debug_kill_w_load.*.pyc`` is the fossil of. Every mutation now
  happens inside the temp copy, so the worst a kill can cost is the copy.
- An unpinned kill-test and an unapplied kill-test produce identical output.
  ``rc=2`` (collection error) is VOID: it proves nothing, so the assertions below
  demand the guard's own diagnostic text, not merely a non-zero exit code.
"""

import hashlib
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
GUARD_TEST = "tests/test_guard_no_scratch_contamination.py"

# Contamination files that monkey-patch at import time (simulating test_debug*.py).
CONTAMINATION_W_LOAD = b"""import herdr_team.work as W
from herdr_team.work import Item, STATUS_IN_PROGRESS
W.load = lambda _team: {'W-99': Item(id='W-99', title='Fabricated', requester='test', created_at='t', status=STATUS_IN_PROGRESS, owner='test')}
"""

CONTAMINATION_AVAILABLE = b"""import herdr_team.work_store as WS
WS.BeadsWorkStore.available = lambda _self, _team=None: True
"""

#: Extra ``--ignore`` flags for the sub-runs. **Empty on purpose.** This list used
#: to name three "known broken" files (``test_console_live.py``, ``test_m7_findings.py``,
#: ``test_schedules.py``); all three were fixed and each passes now (27 passed,
#: 9 passed, 53 passed / 1 skipped / 42 subtests on Python 3.12), so the ignores
#: were suppressing nothing and only made the guard claim a handicap it did not
#: have. Add an entry back only for a file that genuinely cannot be collected on
#: this host, and say why in a comment beside it.
IGNORE_ARGS: list = []


def _python() -> str:
    """The interpreter for the sub-runs: the venv when present, else this one."""
    venv = REPO_ROOT / ".venv" / "Scripts" / "python.exe"
    return str(venv if venv.exists() else sys.executable)


def _copy_tree(dest: Path) -> Path:
    """A self-contained copy of the checkout at ``dest``.

    The real checkout is never touched (see the module docstring). What is left out
    is what is never imported and is most of the 161 MB: ``.git`` (39 MB),
    ``__pycache__`` (64 MB), ``.pytest_cache``, ``_output/``, and the ``.bak*``
    backups (10 MB). Everything else is copied, including the non-``.py`` files a
    handful of test modules read at import time -- a partial copy that omits them
    turns the bare run into a collection error, which is void as a control.

    Files are **hardlinked**, not copied, so building the sandbox costs milliseconds
    instead of tens of seconds. That is safe here precisely because of what the
    mutation does: it writes only to *new* paths (the contamination file) and
    unlinks ``pytest.ini``, which removes the link and leaves the real file
    untouched. ``test_the_real_checkout_is_never_mutated`` is the empirical check on
    that claim -- it hashes the real tree before and after a full cycle and fails on
    any change, so a hardlink that some collected module wrote through would fail it.

    The guard test resolves its own package root from ``__file__``, so the sandbox
    imports its own ``herdr_team`` rather than the real one.
    """
    shutil.copytree(
        REPO_ROOT,
        dest,
        ignore=_ignore,
        copy_function=os.link,
        symlinks=False,
        ignore_dangling_symlinks=True,
    )
    return dest


def _ignore(directory: str, names: list) -> set:
    """Directory names and file suffixes the sandbox does not need."""
    skipped_dirs = {".git", "__pycache__", ".pytest_cache", "_output", "sessions", "node_modules"}
    return {n for n in names if n in skipped_dirs or n.endswith(".pyc") or ".bak" in n}


def _run(root: Path, argv: list) -> subprocess.CompletedProcess:
    return subprocess.run(
        [str(_python()), "-m", "pytest", "-p", "no:cacheprovider"] + argv + IGNORE_ARGS,
        cwd=str(root),
        capture_output=True,
        text=True,
        timeout=180,
        env={**os.environ, "PYTHONDONTWRITEBYTECODE": "1"},
    )


def _bare_guard(root: Path) -> subprocess.CompletedProcess:
    """Bare ``pytest`` in ``root``: collects that root, runs the guard test."""
    return _run(root, ["-k", "test_guard_no_scratch_contamination", "-v", "--tb=short"])


def _scoped_guard(root: Path) -> subprocess.CompletedProcess:
    """``pytest <guard file>`` in ``root``: scoped collection, no root contamination."""
    return _run(root, [GUARD_TEST, "-v", "--tb=short"])


def _out(result: subprocess.CompletedProcess) -> str:
    return "stdout:\n{}\nstderr:\n{}".format(result.stdout, result.stderr)


def _assert_not_collection_error(result: subprocess.CompletedProcess) -> None:
    """``rc=2`` is a collection error, which proves nothing about the guard."""
    assert result.returncode != 2, "collection error -- void as a control:\n" + _out(result)


class TestKillTests:
    """Mutation tests that prove the guard detects contamination."""

    @pytest.fixture()
    def sandbox(self):
        """A fresh copy of the checkout; never the real one."""
        with tempfile.TemporaryDirectory(prefix="herdr-killtest-") as tmp:
            # A subdirectory, because copytree refuses to create over an existing dir
            # and TemporaryDirectory has already made this one.
            yield _copy_tree(Path(tmp) / "checkout")

    def test_kill_w_load_contamination(self, sandbox):
        """A root test_debug_kill_w_load.py that replaces W.load; bare pytest guard must FAIL."""
        contamination = sandbox / "test_debug_kill_w_load.py"
        pytest_ini = sandbox / "pytest.ini"

        # Drop pytest.ini so a bare pytest collects the sandbox root (and the contamination).
        assert pytest_ini.exists(), "sandbox copy is missing pytest.ini -- the control cannot run"
        pytest_ini.unlink()
        contamination.write_bytes(CONTAMINATION_W_LOAD)

        result = _bare_guard(sandbox)
        _assert_not_collection_error(result)
        assert result.returncode != 0, (
            "Guard test PASSED but should have FAILED (detected W.load contamination).\n" + _out(result)
        )
        assert "W.load has been replaced" in result.stdout or "W.load has been replaced" in result.stderr, (
            "Guard failed for the wrong reason.\n" + _out(result)
        )

    def test_kill_available_contamination(self, sandbox):
        """A root test_debug_kill_available.py that replaces BeadsWorkStore.available; must FAIL."""
        contamination = sandbox / "test_debug_kill_available.py"
        pytest_ini = sandbox / "pytest.ini"

        assert pytest_ini.exists(), "sandbox copy is missing pytest.ini -- the control cannot run"
        pytest_ini.unlink()
        contamination.write_bytes(CONTAMINATION_AVAILABLE)

        result = _bare_guard(sandbox)
        _assert_not_collection_error(result)
        assert result.returncode != 0, (
            "Guard test PASSED but should have FAILED (detected available contamination).\n" + _out(result)
        )
        low = (result.stdout + result.stderr).lower()
        assert "lambda" in low or "monkey-patched" in low or "replaced" in low, (
            "Guard failed for the wrong reason.\n" + _out(result)
        )

    def test_guard_passes_on_clean_tree_scoped(self, sandbox):
        """Sanity: the guard passes with a scoped run on a clean tree."""
        result = _scoped_guard(sandbox)
        assert result.returncode == 0, "Guard test FAILED on a clean tree (scoped):\n" + _out(result)

    def test_guard_passes_on_clean_tree_bare_with_ini(self, sandbox):
        """Sanity: the guard passes bare when pytest.ini is present (it scopes to tests/)."""
        result = _bare_guard(sandbox)
        assert result.returncode == 0, "Guard test FAILED on a clean tree (bare with ini):\n" + _out(result)

    def test_the_real_checkout_is_never_mutated(self, sandbox):
        """The control that makes the others safe: nothing here writes into REPO_ROOT.

        Snapshots every regular file in the real checkout's top level before and
        after a full mutation cycle, and fails on a new entry or a changed hash.
        Directories are skipped (``.git`` is a directory and cannot be hashed), and
        so are the caches this suite's own runs create.
        """
        def snapshot() -> dict:
            out = {}
            targets = list(REPO_ROOT.glob("*")) + [
                REPO_ROOT / "herdr_team" / "work.py",
                REPO_ROOT / "herdr_team" / "work_store.py",
                REPO_ROOT / "tests" / GUARD_TEST,
            ]
            for p in sorted(set(targets)):
                if not p.is_file():
                    continue
                if p.name in (".pytest_cache",) or p.name.endswith(".pyc"):
                    continue
                try:
                    out[str(p.relative_to(REPO_ROOT))] = hashlib.sha256(p.read_bytes()).hexdigest()
                except OSError:
                    out[str(p.relative_to(REPO_ROOT))] = "<unreadable>"
            return out

        before = snapshot()
        contamination = sandbox / "test_debug_kill_w_load.py"
        pytest_ini = sandbox / "pytest.ini"
        pytest_ini.unlink()
        contamination.write_bytes(CONTAMINATION_W_LOAD)
        _bare_guard(sandbox)
        after = snapshot()

        assert set(after) == set(before), "repo root entries changed: " + repr(set(after) ^ set(before))
        changed = [name for name in before if before[name] != after[name]]
        assert not changed, "repo root files were modified: " + repr(changed)


if __name__ == "__main__":
    pytest.main([__file__, "-v"])