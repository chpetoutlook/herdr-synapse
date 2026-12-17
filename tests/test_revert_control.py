"""The shared revert-control helper must be byte-safe, or it is worse than none.

Context
-------
Three agents independently wrote a "remove the guard, watch the test go red, put
it back" control on this repo in one day. Two of them corrupted a source file
doing it: a control script read in text mode (CRLF -> LF) and wrote back with
``newline=""`` (LF stays LF). Content identical, every test green, byte profile
silently destroyed -- which surfaced later as a 30-path diff of unrelated rows
and as "approved hunks missing" during a landing.

``tools/revert_control.py`` exists so the safe path is the easy path. These
tests are written to fail if it ever regresses, and -- more importantly -- they
include the *corruption itself* as a negative control, so a future reader can
see the failure mode rather than take it on trust.

The negative controls are the point
-----------------------------------
``TheCorruptionItselfTests`` does not test the helper at all. It reproduces the
bug in the obvious way and asserts that the file really does come back with
flattened line endings. If that ever stops reproducing, the protection tests
above it have lost their meaning.
"""

from __future__ import annotations

import importlib.util
import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
HELPER = ROOT / "tools" / "revert_control.py"


def _load_helper():
    """Import tools/revert_control.py by path (tools/ is not a package)."""
    spec = importlib.util.spec_from_file_location("revert_control", HELPER)
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


RC = _load_helper()

CRLF_SAMPLE = b"alpha\r\nbeta\r\ngamma\r\n"


class _Tmp(unittest.TestCase):
    def make(self, raw=CRLF_SAMPLE, name="target.py"):
        d = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, d, True)
        p = d / name
        p.write_bytes(raw)
        return p

    def make_repo(self, raw=CRLF_SAMPLE, name="target.py", dirty=True):
        """A real git repo, with the file either dirty or clean *as git reports*.

        The previous version of the dirty-refusal test depended on the *process*
        cwd being inside a work tree, and skipped on every invocation that did
        not happen to be. A test that never runs pins nothing, so this builds
        the repo itself and states the dirt explicitly.

        No commit is used: ``git_safe`` denies ``git commit`` on this box, and it
        denies it in temp repos too. Both states below are reachable with rc=0
        and are exactly what ``git status --porcelain`` reports on:
          dirty=True   stage the file -> ``A  target.py``
          dirty=False  ignore the file -> ``""``
        """
        d = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, d, True)
        self._git(d, "init", "-q")
        p = d / name
        p.write_bytes(raw)
        if dirty:
            self._git(d, "add", name)
        else:
            (d / ".gitignore").write_text(name + "\n", encoding="utf-8")
        return d, p

    @staticmethod
    def _status(repo, p):
        """Porcelain status by name, not by absolute path.

        An absolute path is not reliably interpreted relative to ``cwd`` here,
        so ask in the form the repo understands.
        """
        return subprocess.run(
            ["git", "status", "--porcelain", "--", Path(p).name],
            cwd=str(repo), capture_output=True, text=True, check=False).stdout.strip()

    @staticmethod
    def _git(repo, *args):
        return subprocess.run(["git", *args], cwd=str(repo),
                              capture_output=True, text=True, check=False)


class TheHelperRestoresBytesTests(_Tmp):
    """The documented contract: bytes back, digest proven, endings intact."""

    def test_a_control_restores_the_exact_bytes(self):
        p = self.make()
        before = p.read_bytes()
        with RC.control(p, require_clean_git=False) as ctl:
            ctl.replace(b"beta", b"BETA")
            self.assertIn(b"BETA", p.read_bytes(), "the mutation must land")
        self.assertEqual(p.read_bytes(), before)
        self.assertEqual(RC.file_digest(p), RC.sha256_bytes(before))

    def test_a_control_restores_even_when_the_body_raises(self):
        """This is the whole point: the file comes back especially on failure."""
        p = self.make()
        before = p.read_bytes()
        with self.assertRaises(ZeroDivisionError):
            with RC.control(p, require_clean_git=False) as ctl:
                ctl.replace(b"beta", b"BETA")
                raise ZeroDivisionError("simulating a failed run")
        self.assertEqual(p.read_bytes(), before,
                         "a failed control must still restore")

    def test_crlf_survives_a_control_untouched_outside_the_replaced_span(self):
        p = self.make()
        with RC.control(p, require_clean_git=False) as ctl:
            ctl.replace(b"beta", b"BETA")
            crlf, bare = RC.line_ending_profile(p.read_bytes())
            self.assertEqual((crlf, bare), (3, 0),
                             "bytes outside the span must keep their CRLF")
            self.assertIn(b"alpha\r\nBETA\r\ngamma\r\n", p.read_bytes())

    def test_the_ending_profile_of_a_crlf_file_is_three_and_zero(self):
        self.assertEqual(RC.line_ending_profile(CRLF_SAMPLE), (3, 0))

    def test_an_lf_file_is_not_turned_into_crlf(self):
        p = self.make(b"alpha\nbeta\n")
        before = p.read_bytes()
        with RC.control(p, require_clean_git=False) as ctl:
            ctl.replace(b"beta", b"BETA")
        self.assertEqual(p.read_bytes(), before)
        self.assertEqual(RC.line_ending_profile(p.read_bytes()), (0, 2))


class TheHelperRefusesUnsafeUseTests(_Tmp):
    """Silent success is the failure mode, so the refusals are load-bearing."""

    def test_a_missing_needle_raises_instead_of_silently_doing_nothing(self):
        p = self.make()
        with RC.control(p, require_clean_git=False) as ctl:
            with self.assertRaises(RC.ControlError) as caught:
                ctl.replace(b"not-in-this-file", b"x")
        self.assertIn("needle not found", str(caught.exception))

    def test_a_missing_needle_hints_at_crlf(self):
        """The specific mistake: an LF needle in a CRLF file."""
        p = self.make()
        with RC.control(p, require_clean_git=False) as ctl:
            with self.assertRaises(RC.ControlError) as caught:
                ctl.replace("beta\ngamma", "x")
        self.assertIn("CRLF", str(caught.exception))

    def test_a_no_op_replacement_is_refused(self):
        """Replacing something with itself would prove nothing."""
        p = self.make()
        with RC.control(p, require_clean_git=False) as ctl:
            with self.assertRaises(RC.ControlError) as caught:
                ctl.replace(b"beta", b"beta")
        self.assertIn("no change", str(caught.exception))

    def test_write_bytes_refuses_str(self):
        p = self.make()
        with RC.control(p, require_clean_git=False) as ctl:
            with self.assertRaises(RC.ControlError) as caught:
                ctl.write_bytes("text not bytes")
        self.assertIn("bytes", str(caught.exception))

    def test_a_dirty_file_is_refused_by_default(self):
        """A dirty target makes a successful digest check meaningless.

        This runs for real. It used to skip on every invocation because it
        probed git from the process cwd for a file in a temp dir, which git
        always reports as "outside repository". W-88: a skip is not evidence.
        """
        repo, p = self.make_repo(dirty=True)
        self.assertNotEqual(
            self._status(repo, p),
            "", "precondition: the file must really be dirty for this to mean anything")
        with self.assertRaises(RC.ControlError) as caught:
            with RC.control(p) as _ctl:
                pass
        self.assertIn("already modified", str(caught.exception))

    def test_a_clean_file_is_allowed_through(self):
        """The other half of the refusal: it must not reject everything."""
        repo, p = self.make_repo(dirty=False)
        self.assertEqual(
            self._status(repo, p), "",
            "precondition: git must report this file as clean")
        with RC.control(p) as ctl:
            ctl.replace(b"beta", b"BETA")
        self.assertEqual(p.read_bytes(), CRLF_SAMPLE)

    def test_the_dirty_check_does_not_fail_open_outside_the_process_cwd(self):
        """W-88: ``_git_porcelain`` must ask git about the FILE's repo.

        The defect this pins: with no ``cwd=``, git resolves the path against
        the process's cwd and exits non-zero, which ``_git_porcelain`` reported
        as ``""`` -- clean. The refusal is keyed on a non-empty string, so a
        provably dirty file sailed through the guard meant to stop it. Asserting
        on the helper directly is deliberate: through ``control()`` alone you
        cannot tell "git said clean" from "git could not answer", and that
        confusion is the bug.
        """
        repo, p = self.make_repo(dirty=True)
        git_says = self._status(repo, p)
        self.assertNotEqual(git_says, "", "precondition: the file is dirty")
        self.assertNotEqual(
            RC._git_porcelain(p), "",
            "_git_porcelain reported clean for a file its own repo calls dirty "
            "-- it is not consulting the file's repository")

    def test_relative_path_in_subdir_does_not_fail_open(self):
        """W-88: _git_porcelain must handle relative pathspec from subdir.

        The defect: when the caller passes a relative path like 'pkg/mod.py'
        from the repo root, _git_porcelain changed cwd to 'pkg/' but passed
        the full relative path 'pkg/mod.py', making git resolve 'pkg/pkg/mod.py'
        and return empty (clean) for a dirty file.
        """
        # Build a repo with a file in a subdirectory
        d = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, d, True)
        self._git(d, "init", "-q")
        subdir = d / "pkg"
        subdir.mkdir()
        p = subdir / "mod.py"
        p.write_bytes(CRLF_SAMPLE)
        self._git(d, "add", "pkg/mod.py")
        # Make it dirty
        p.write_bytes(b"dirty\n")

        # Call _git_porcelain with RELATIVE path from repo root
        # This is the documented CLI usage pattern
        os.chdir(d)
        rel_path = Path("pkg/mod.py")

        # Precondition: git sees it as dirty (use relative path, not basename)
        git_says = subprocess.run(
            ["git", "status", "--porcelain", "--", "pkg/mod.py"],
            cwd=str(d), capture_output=True, text=True, check=False).stdout.strip()
        self.assertNotEqual(git_says, "", "precondition: the file is dirty")

        # _git_porcelain must also see it as dirty (not fail-open)
        self.assertNotEqual(
            RC._git_porcelain(rel_path), "",
            "_git_porcelain reported clean for a dirty file in a subdirectory "
            "when called with a relative path -- the fail-open bug (W-88)")


class ARestoreThatDriftsIsCaughtTests(_Tmp):
    """If the file is changed underneath the control, restore must not lie.

    Simulated by rewriting the file during the body, then restoring. The
    digest check is what turns a silent divergence into an error.
    """

    def test_a_restore_that_does_not_reproduce_the_bytes_raises(self):
        p = self.make()
        ctl = RC.control(p, require_clean_git=False)
        ctl.__enter__()
        ctl.replace(b"beta", b"BETA")
        # Someone else edits the file mid-control, and we hand-roll a restore
        # that cannot reproduce the original: the digest guard must fire.
        ctl.original = ctl.original.replace(b"gamma", b"GAMMA")
        with self.assertRaises(RC.RestoreMismatch) as caught:
            ctl.restore()
        self.assertIn("RESTORE FAILED", str(caught.exception))

    def test_a_lossy_restore_is_caught_by_the_digest(self):
        """W-88: what actually defends line endings is the digest check.

        The helper used to carry a second assertion comparing line-ending
        profiles, but it could only run after the digest had already proved the
        bytes identical, so it could never fire. This test supplies the evidence
        that its job is done elsewhere: a text-mode round trip changes the
        digest, so ``restore`` catches it even though CRLF was never decoded.
        """
        p = self.make()
        ctl = RC.control(p, require_clean_git=False)
        ctl.__enter__()
        # Simulate the corruption: flatten CRLF exactly as a text round trip does.
        flattened = ctl.original.replace(b"\r\n", b"\n")
        self.assertEqual(RC.line_ending_profile(flattened), (0, 3))
        self.assertNotEqual(RC.sha256_bytes(flattened), ctl.digest_before,
                            "flattening line endings must change the digest -- "
                            "that is what makes the digest check sufficient")
        ctl.original = flattened
        with self.assertRaises(RC.RestoreMismatch) as caught:
            ctl.restore()
        self.assertIn("RESTORE FAILED", str(caught.exception))


class TheRecoveryCopyIsWrittenBeforeAnyMutationTests(_Tmp):
    """W-88: the crash-recovery promise is *ordering*, so pin the ordering.

    The docstring promises a recoverable file survives a crash mid-control, and
    that promise is only true because the backup is written in ``__init__`` --
    before the first ``replace``. Nothing observed that before: deleting the
    backup write left the whole suite green, so the promise was documented but
    unproven.
    """

    def test_a_backup_exists_before_the_first_mutation_lands(self):
        p = self.make()
        original = p.read_bytes()
        ctl = RC.control(p, require_clean_git=False)
        # No mutation yet, and the recovery copy must already be on disk.
        self.assertEqual(p.read_bytes(), original, "precondition: nothing mutated")
        self.assertTrue(ctl.backup.exists(),
                        "the recovery copy must exist before anything is mutated")
        self.assertEqual(ctl.backup.read_bytes(), original)

    def test_a_crash_mid_control_leaves_a_recoverable_copy(self):
        """Enter, mutate, then die without restoring -- like a hard crash.

        ``__exit__`` is bypassed on purpose: this is the case the backup exists
        for. The original bytes must still be retrievable from disk.
        """
        p = self.make()
        original = p.read_bytes()
        ctl = RC.control(p, require_clean_git=False)
        ctl.__enter__()
        ctl.replace(b"beta", b"BETA")
        self.assertNotEqual(p.read_bytes(), original, "precondition: file is mutated")
        # ...and here the process would die. Nothing calls __exit__/restore.
        self.assertTrue(ctl.backup.exists())
        self.assertEqual(ctl.backup.read_bytes(), original,
                         "after a crash the recovery copy must still hold the original")

    def test_an_explicit_backup_path_is_honoured(self):
        """The documented escape hatch for recovery that outlives the process."""
        p = self.make()
        dest = p.parent / "explicit-backup.bin"
        original = p.read_bytes()
        RC.control(p, backup=dest, require_clean_git=False)
        self.assertTrue(dest.exists())
        self.assertEqual(dest.read_bytes(), original)

    def test_the_backup_precedes_mutation_and_not_the_reverse(self):
        """Pin the ORDER, not just the existence.

        If the write moved after the first mutation, the copy on disk would hold
        mutated bytes and the "recoverable" claim would be false while still
        passing every test that only checks existence.
        """
        p = self.make()
        original = p.read_bytes()
        dest = p.parent / "ordered-backup.bin"
        ctl = RC.control(p, backup=dest, require_clean_git=False)
        ctl.__enter__()
        ctl.replace(b"beta", b"BETA")
        # The backup must not have picked up the mutation.
        self.assertEqual(dest.read_bytes(), original,
                         "the recovery copy must be the pre-mutation bytes")


class TheDefaultsAreTheSafeOnesTests(_Tmp):
    """W-88: the *default* is the safety property, so assert the default.

    Every call site in this repo passes ``require_clean_git=False``, which means
    the safe value is only ever exercised through the default. Pin it directly:
    flipping it to False must fail, whether or not some caller happens to opt in.
    """

    def test_control_defaults_to_requiring_a_clean_file(self):
        import inspect
        default = inspect.signature(RC.control.__init__).parameters[
            "require_clean_git"].default
        self.assertIs(default, True,
                      "the enforcement default must be the safe one")

    def test_run_control_defaults_to_requiring_a_clean_file(self):
        import inspect
        default = inspect.signature(RC.run_control).parameters[
            "require_clean_git"].default
        self.assertIs(default, True,
                      "the public helper's default must be the safe one")

    def test_the_default_actually_refuses_a_dirty_file(self):
        """The default is not just a value; it must STOP something.

        Constructing with no ``require_clean_git`` on a dirty target must raise.
        Without this, the two signature assertions above could both hold while
        the value was ignored by the enforcement site.
        """
        repo, p = self.make_repo(dirty=True)
        with self.assertRaises(RC.ControlError) as caught:
            with RC.control(p) as _ctl:      # no require_clean_git passed
                pass
        self.assertIn("already modified", str(caught.exception))

    def test_the_default_is_overridable_on_purpose(self):
        repo, p = self.make_repo(dirty=True)
        with RC.control(p, require_clean_git=False) as ctl:
            ctl.replace(b"beta", b"BETA")
        # Restored to the dirty-but-correct bytes it started from, not to HEAD.
        self.assertEqual(p.read_bytes(), CRLF_SAMPLE)


class TheCorruptionItselfTests(_Tmp):
    """Negative control: reproduce the original bug, so the guard has meaning.

    This is what the helper exists to prevent. It is not testing the helper.
    If this test ever fails, the real-world failure mode has changed shape and
    ``TheHelperRestoresBytesTests`` above is no longer proving what it claims.
    """

    def test_a_text_mode_round_trip_flattens_crlf(self):
        """The exact three-agent bug, in six lines."""
        p = self.make()
        self.assertEqual(RC.line_ending_profile(p.read_bytes()), (3, 0))

        # The mistake: read as text, write with newline="".
        text = Path(p).read_text()
        Path(p).write_text(text, newline="")

        crlf, bare = RC.line_ending_profile(p.read_bytes())
        self.assertEqual((crlf, bare), (0, 3),
                         "the round trip should have flattened CRLF to bare LF")
        # And the content is still correct -- which is why nobody noticed.
        self.assertEqual(Path(p).read_text(), "alpha\nbeta\ngamma\n")

    def test_the_helper_is_the_thing_that_does_not_do_that(self):
        """Same file, same mutation, through the helper: profile preserved."""
        p = self.make()
        with RC.control(p, require_clean_git=False) as ctl:
            ctl.replace(b"beta", b"BETA")
        self.assertEqual(RC.line_ending_profile(p.read_bytes()), (3, 0))


if __name__ == "__main__":
    unittest.main()
