"""Byte-safe revert controls: back up, mutate, restore, and PROVE the restore.

The trap this exists to prevent
-------------------------------
Three of us wrote a revert control on this repo in one day -- remove a guard,
run the tests, watch them go red, put the guard back -- and two of us corrupted
a file doing it. The mechanism was always the same::

    text = open(path).read()                 # text mode: CRLF -> LF, silently
    ...mutate...
    open(path, "w", newline="").write(text)  # newline="" writes LF as-is

The file is 3666 CRLF and 0 bare LF on disk. After that round trip it is 0 CRLF
and 3666 bare LF. The *content* is identical, every test still passes, and the
damage is invisible until someone compares the worktree's byte profile to HEAD.
On this repo that shows up as a 30-path diff of unrelated rows, or as an
"approved hunks are gone" mystery during a landing.

Why not just "remember to use bytes"?
-------------------------------------
Because remembering is the thing that failed. A rule in a doc is a rule each
person re-implements from scratch, and the failure mode is silent: the control
still does its job -- the guard really is removed and the test really does go
red -- so nothing tells you the file underneath is now wrong. The only fix that
holds is one where the safe path is the easy path.

What this gives you
-------------------
``control(path)`` is a context manager:

    with control("herdr_team/work.py") as ctl:
        ctl.replace(b"if before is None:", b"if before is None or True:")
        assert "work_not_in_review" in run_suite()      # now red, as intended
    # on exit: original bytes restored, sha256 asserted to match, or raises

Everything is bytes. Nothing is ever decoded, so line endings cannot be
normalised by accident. The backup is written *before* the first mutation, so a
crash or an exception mid-control still leaves a recoverable file on disk. The
restore asserts the digest rather than trusting the write.

If a control genuinely needs to work with text, ``replace`` accepts either
bytes or str; a ``str`` is encoded but the surrounding bytes are never touched,
so CRLF outside the replaced span survives.

Refusing to run on a dirty file
-------------------------------
``control`` refuses to start if the target is already modified relative to
``git HEAD`` (when ``require_clean_git=True``, the default). That refusal is
deliberate: restoring to "the bytes I found" is not the same as restoring to
"the bytes that were correct", and if the file was already dirty then a
successful digest check proves only that the control did not make things worse.
Set ``require_clean_git=False`` for the documented exception -- landing flows
where the tree is legitimately dirty and the control is scoped to one span.

Usage from a script
-------------------
    python tools/revert_control.py herdr_team/work.py \
        --replace "if before is None:" "if before is None or True:" \
        --run "pytest tests/test_write_once_agree.py -q"

and it restores even when the suite fails (which is the point of the control).
"""

from __future__ import annotations

import argparse
import hashlib
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Iterable, List, Optional, Tuple, Union


class ControlError(RuntimeError):
    """A revert control could not do its job safely."""


class RestoreMismatch(ControlError):
    """The restore did not reproduce the original bytes. The file is now suspect."""


def sha256_bytes(raw: bytes) -> str:
    return hashlib.sha256(raw).hexdigest()


def file_digest(path: Union[str, Path]) -> str:
    return sha256_bytes(Path(path).read_bytes())


def line_ending_profile(raw: bytes) -> Tuple[int, int]:
    """Return ``(crlf_count, bare_lf_count)`` for a byte blob.

    Bare LF means an LF not preceded by CR. This pair is the cheapest signal
    that a text-mode round trip has flattened a CRLF file: a healthy file on
    this repo reads ``(3666, 0)`` and a corrupted one reads ``(0, 3666)``.
    """
    crlf = raw.count(b"\r\n")
    bare = raw.count(b"\n") - crlf
    return crlf, bare


def _git_porcelain(path: Path) -> str:
    """Porcelain status for one path, or ``""`` when git cannot answer.

    ``cwd`` is the file's own directory, not the process's. Without it, ``git``
    looks for a repository under the *caller's* cwd, so a target anywhere else
    makes git exit non-zero ("is outside repository"), which this function
    reports as "clean". That is a FAIL-OPEN: the safety refusal below is keyed
    on a non-empty string, so a file that is provably modified would sail
    through the guard that exists to stop exactly that (W-88).

    The pathspec must be the *basename* because ``cwd`` is the parent directory.
    Using the full path (absolute or relative) makes git resolve it relative to
    the parent, so ``pkg/mod.py`` from ``pkg/`` becomes ``pkg/pkg/mod.py`` --
    git exits 0 with empty output, and the file is reported clean (W-88).
    """
    try:
        proc = subprocess.run(
            ["git", "status", "--porcelain", "--", path.name],
            capture_output=True, text=True, check=False,
            cwd=str(path.parent),
        )
    except (OSError, ValueError):
        return ""
    if proc.returncode != 0:
        return ""
    return proc.stdout.strip()


class control:
    """Byte-safe mutation with a guaranteed, verified restore.

    ``path``      the file to mutate
    ``backup``    where to write the pre-mutation copy (default: a temp file);
                  pass an explicit path when you want recovery to survive a crash
    ``require_clean_git``
                  refuse to start when the file is already modified vs HEAD
    """

    def __init__(self, path: Union[str, Path], backup: Optional[Union[str, Path]] = None,
                 require_clean_git: bool = True) -> None:
        self.path = Path(path)
        if not self.path.exists():
            raise ControlError("no such file: {}".format(self.path))
        self.original = self.path.read_bytes()
        self.digest_before = sha256_bytes(self.original)
        self.profile_before = line_ending_profile(self.original)
        self._require_clean_git = require_clean_git
        self._dirty_at_start = _git_porcelain(self.path)
        self._mutated = False
        if backup is None:
            fd, name = tempfile.mkstemp(prefix="revert-control-", suffix="-backup")
            Path(name).write_bytes(self.original)
            try:
                import os
                os.close(fd)
            except OSError:
                pass
            self.backup = Path(name)
        else:
            self.backup = Path(backup)
            self.backup.write_bytes(self.original)

    # -- lifecycle ---------------------------------------------------------
    def __enter__(self) -> "control":
        if self._require_clean_git and self._dirty_at_start:
            raise ControlError(
                "{}\n  {} is already modified vs HEAD, so restoring to 'the bytes I "
                "found' would prove nothing about correctness.\n  Commit or stash it "
                "first, or pass require_clean_git=False if you have decided that a "
                "scoped control on a dirty file is the right call.".format(
                    self._dirty_at_start, self.path))
        return self

    def __exit__(self, exc_type, exc, tb) -> bool:
        # Restore unconditionally. The whole value of a control is that the
        # file comes back even when the run fails -- especially then.
        self.restore()
        return False  # never swallow the caller's exception

    # -- mutation ----------------------------------------------------------
    def replace(self, old: Union[bytes, str], new: Union[bytes, str],
                count: int = 1) -> None:
        """Replace ``old`` with ``new`` in the file, asserting it was present.

        Operates on bytes throughout: the rest of the file, including every
        CRLF outside the replaced span, is untouched by construction.
        """
        current = self.path.read_bytes()
        old_b = old.encode() if isinstance(old, str) else old
        new_b = new.encode() if isinstance(new, str) else new
        if current.count(old_b) < 1:
            # A CRLF hint, because this is the mistake this module exists for.
            hint = ""
            if isinstance(old, str) and b"\r\n" in current and b"\n" in old_b and b"\r" not in old_b:
                hint = ("\n  hint: the file uses CRLF. Pass the needle with b'\\r\\n' "
                        "or search on bytes, not on a decoded string.")
            raise ControlError(
                "needle not found in {}{}".format(self.path, hint))
        replaced = current.replace(old_b, new_b, count)
        if replaced == current:
            raise ControlError(
                "replacement produced no change in {} -- the control would prove "
                "nothing".format(self.path))
        self.path.write_bytes(replaced)
        self._mutated = True

    def write_bytes(self, raw: bytes) -> None:
        """Overwrite the file wholesale. Bytes only, on purpose."""
        if not isinstance(raw, (bytes, bytearray)):
            raise ControlError(
                "write_bytes takes bytes; refusing {} so a text-mode round trip "
                "cannot flatten line endings".format(type(raw).__name__))
        self.path.write_bytes(bytes(raw))
        self._mutated = True

    # -- restore -----------------------------------------------------------
    def restore(self) -> None:
        """Put the original bytes back and prove it."""
        self.path.write_bytes(self.original)
        actual = self.path.read_bytes()
        digest_after = sha256_bytes(actual)
        if digest_after != self.digest_before:
            raise RestoreMismatch(
                "RESTORE FAILED for {}\n  expected sha256 {}\n  actual   sha256 {}\n"
                "  a copy of the original is at {}".format(
                    self.path, self.digest_before, digest_after, self.backup))
        # No separate line-ending assertion here. There used to be one, and it
        # was unreachable: it compared the profile of ``actual`` against the
        # profile of ``self.original``, but it could only run after the digest
        # comparison above had already proved the two byte strings identical --
        # and ``line_ending_profile`` is a pure function of its argument, so
        # equal bytes always yield an equal profile. A branch that cannot fire
        # cannot fail, so it protected nothing while reading as protection
        # (W-88). What actually preserves line endings is that nothing in this
        # module ever decodes: every path writes ``bytes``. The digest check is
        # the guard, and it fires on a lossy write too, because flattening CRLF
        # changes the digest.

    # -- reporting ---------------------------------------------------------
    def summary(self) -> str:
        crlf, bare = self.profile_before
        return ("{}  sha256 {}  (crlf={} bare_lf={})  mutated={}".format(
            self.path, self.digest_before[:16], crlf, bare, self._mutated))


def run_control(path: Union[str, Path],
                replacements: Iterable[Tuple[Union[bytes, str], Union[bytes, str]]],
                command: List[str],
                require_clean_git: bool = True) -> int:
    """Apply replacements, run ``command``, restore, return the command's code.

    The command's exit status is returned rather than treated as failure: a
    control is *expected* to make a suite fail, and a script that treated red
    as an error would be unable to express its own success condition.
    """
    with control(path, require_clean_git=require_clean_git) as ctl:
        print("control:", ctl.summary())
        for old, new in replacements:
            ctl.replace(old, new)
        print("mutated; running:", " ".join(command))
        proc = subprocess.run(command, capture_output=True, text=True)
        sys.stdout.write(proc.stdout)
        sys.stderr.write(proc.stderr)
        print("\ncommand exit:", proc.returncode)
    print("restored; sha256 verified")
    return proc.returncode


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        description="Byte-safe revert control: mutate, run, restore, prove.")
    parser.add_argument("path", help="file to mutate")
    parser.add_argument("--replace", nargs=2, action="append", default=[],
                        metavar=("OLD", "NEW"),
                        help="replacement to apply before running (repeatable)")
    parser.add_argument("--run", required=True,
                        help="shell command to run while the file is mutated")
    parser.add_argument("--allow-dirty", action="store_true",
                        help="do not refuse when the file is already modified")
    args = parser.parse_args(argv)

    if not args.replace:
        parser.error("at least one --replace OLD NEW is required")

    # Encode with explicit \r\n awareness: if the file is CRLF and the caller
    # supplied a plain-\n needle, convert so the CLI stays usable without
    # silently failing.
    raw = Path(args.path).read_bytes()
    crlf, _bare = line_ending_profile(raw)
    pairs = []
    for old, new in args.replace:
        if crlf and "\n" in old and "\r" not in old:
            old = old.replace("\n", "\r\n")
        if crlf and "\n" in new and "\r" not in new:
            new = new.replace("\n", "\r\n")
        pairs.append((old.encode(), new.encode()))

    import shlex
    command = shlex.split(args.run) if not args.run.startswith("python") else args.run.split()
    return run_control(args.path, pairs, command,
                       require_clean_git=not args.allow_dirty)


if __name__ == "__main__":
    sys.exit(main())
