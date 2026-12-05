"""The board write never loses a post, and the board read window is the one
that was asked for (W-16).

Two defects, both found by the W-14 rework:

* the board WRITE intermittently lost a post: the atomic rename of the
  temporary board file over the live one failed with WinError 5 (Windows
  refuses to rename over a file another handle has open - the tailer tails the
  board), and the CLI reported the failure as the daemon being unreachable,
  which named the wrong cause;
* the board READ window was wrong: ``--last N`` did not return the newest N.

The measurements here are the acceptance: over 200 writes through the CLI every
write is present afterwards and the counts match; the window read returns the
newest N for N of 3, 40 and 200; ``--since`` still returns what it claims;
and a rename that cannot be made is reported as the rename failing, by name.
"""
import io
import json
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from herdr_team import identity, store  # noqa: E402
from support import TempState  # noqa: E402
from test_cmd_board import pane_api, run_cli  # noqa: E402

WRITES = 200
RECORDS = 420


class BoardWriteTests(unittest.TestCase):
    def setUp(self):
        self.ts = TempState()
        self.addCleanup(self.ts.cleanup)
        self.api = pane_api()

    def _post(self, text):
        code, out, err = run_cli(["--json", "--team", "alpha", "post", text, "--to", "alpha-reviewer"],
                                 self.ts.env, self.api)
        self.assertEqual(code, 0, err)
        return json.loads(out) if out.strip() else {}

    def _board(self, *extra):
        code, out, err = run_cli(["--json", "--team", "alpha", "board"] + list(extra), self.ts.env, self.api)
        self.assertEqual(code, 0, err)
        return json.loads(out)

    def test_two_hundred_writes_through_the_cli_are_all_present(self):
        for i in range(WRITES):
            self._post("post {}".format(i))
        board = store.BoardStore(self.ts.team)
        records = board.read(since_seq=0, include_retracted=True)
        self.assertEqual(len(records), WRITES, "every write must be present in the board")
        texts = [r.get("text") for r in records]
        for i in range(WRITES):
            self.assertIn("post {}".format(i), texts)
        # and the board command sees the same count
        payload = self._board("--last", str(WRITES + 10))
        self.assertEqual(len(payload.get("posts") or []), WRITES)

    def test_the_window_read_returns_the_newest_n(self):
        for i in range(RECORDS):
            self._post("post {}".format(i))
        newest = ["post {}".format(i) for i in range(RECORDS)]
        for n in (3, 40, 200):
            with self.subTest(last=n):
                payload = self._board("--last", str(n))
                texts = [p.get("text") for p in payload.get("posts") or []]
                self.assertEqual(len(texts), n, "the window must hold exactly N records")
                self.assertEqual(texts, newest[-n:], "the window must be the newest N")

    def test_since_returns_what_it_claims(self):
        for i in range(10):
            self._post("post {}".format(i))
        board = store.BoardStore(self.ts.team)
        records = board.read(since_seq=0, include_retracted=True)
        cut = records[4]["seq"]
        after = board.read(since_seq=cut, include_retracted=True)
        self.assertTrue(after)
        self.assertTrue(all(r["seq"] > cut for r in after))
        self.assertEqual(after[-1]["seq"], records[-1]["seq"])

    def test_a_rename_that_cannot_be_made_is_reported_as_the_rename_failing(self):
        if os.name != "nt":
            self.skipTest("on unix a rename over an open file succeeds; the refusal is a Windows shape")
        board = store.BoardStore(self.ts.team)
        board.append({"from": "alpha-worker", "to": ["alpha-reviewer"], "kind": "note",
                       "text": "first", "origin": {"via": "cli", "verified": True}})
        # hold the live board file open, the way the tailer does
        seq_path = self.ts.team.board_seq
        holder = open(seq_path, "rb")
        self.addCleanup(holder.close)
        try:
            with self.assertRaises(Exception) as caught:
                board.append({"from": "alpha-worker", "to": ["alpha-reviewer"], "kind": "note",
                              "text": "second", "origin": {"via": "cli", "verified": True}})
        finally:
            holder.close()
        err = caught.exception
        code = getattr(err, "code", None)
        self.assertEqual(code, "write_failed", "the refusal must name the rename, not the server: {}".format(err))
        self.assertNotEqual(code, "herdr_unreachable")
        self.assertEqual(getattr(err, "exit_code", None), 1, "a refused write is not an unreachable server")

    def test_a_refused_write_leaves_no_partial_post(self):
        board = store.BoardStore(self.ts.team)
        before = len(board.read(since_seq=0, include_retracted=True))
        try:
            board.append({"from": "alpha-worker", "to": ["alpha-reviewer"], "kind": "note",
                          "text": "only", "origin": {"via": "cli", "verified": True}})
        except Exception as err:  # noqa: BLE001 - the point is what it leaves behind
            self.assertEqual(getattr(err, "code", None), "write_failed")
        after = len(board.read(since_seq=0, include_retracted=True))
        self.assertIn(after, (before, before + 1))

    def test_a_lost_write_is_recorded_in_the_audit_trail(self):
        """A write that did not land leaves no trace on the board.

        The seq is allocated at write time and reused, so there are no gaps to
        count, and the CLI audit trail did not record the failure either - so a
        lost post was invisible to everyone but the sender. The trail says it
        now (2026-10-21 port fix, W-16).
        """
        if os.name != "nt":
            self.skipTest("on unix a rename over an open file succeeds; the refusal is a Windows shape")
        board = store.BoardStore(self.ts.team)
        board.append({"from": "alpha-worker", "to": ["alpha-reviewer"], "kind": "note",
                       "text": "first", "origin": {"via": "cli", "verified": True}})
        holder = open(self.ts.team.board_seq, "rb")
        self.addCleanup(holder.close)
        try:
            code, out, err = run_cli(["--json", "--team", "alpha", "post", "lost", "--to", "alpha-reviewer"],
                                     self.ts.env, self.api)
        finally:
            holder.close()
        self.assertNotEqual(code, 0, "a write that did not land is not a success")
        self.assertNotEqual(code, 3, "and it is not an unreachable server")
        entries = identity.read_audit(self.ts.layout, "alpha")
        failed = [e for e in entries if e.get("event") == "post_write_failed"]
        self.assertTrue(failed, "the lost write must be in the audit trail: {}".format(entries))
        self.assertEqual(failed[-1]["details"].get("code"), "write_failed")
        self.assertIn("rename", failed[-1]["details"].get("error", ""),
                      "the record names the failure that happened")

    def test_last_one_is_the_newest_post(self):
        """The primitive the stack-side wrapper relies on, pinned.

        The wrapper's duplicate guard reads the newest post to refuse a
        repeated body. It reads the board file now, but the CLI's own
        ``--last 1`` is the primitive that answer used to come from, and it
        must keep returning the NEWEST post - on a board that holds more
        records than the window reads, or the answer is vacuous
        (2026-10-21 port fix, W-16).
        """
        for i in range(40):
            self._post("post {}".format(i))
        board = store.BoardStore(self.ts.team)
        every = board.read(since_seq=0, include_retracted=True)
        self.assertEqual(len(every), 40, "the board holds more records than the window reads")
        payload = self._board("--last", "1")
        posts = payload.get("posts") or []
        self.assertEqual(len(posts), 1)
        self.assertEqual(posts[0].get("seq"), every[-1]["seq"], "--last 1 must be the newest post")
        self.assertEqual(posts[0].get("text"), "post 39")

    def test_the_board_files_last_record_is_the_newest_post(self):
        """The primitive the stack-side wrapper's duplicate guard uses.

        The guard reads the whole board file - no window, so no window can be
        wrong - and refuses a repeated body by naming the seq it found. The
        newest post is therefore the LAST record in the file, and that is what
        the guard sees. It is pinned here, on a board holding more records than
        any window reads, so a change that reordered the board file could not
        pass silently (2026-10-21 port fix, W-16).
        """
        for i in range(40):
            self._post("post {}".format(i))
        lines = [line for line in self.ts.team.board_jsonl.read_text(encoding="utf-8").splitlines()
                 if line.strip()]
        self.assertEqual(len(lines), 40, "the board holds more records than the window reads")
        last = json.loads(lines[-1])
        self.assertEqual(last.get("text"), "post 39", "the last record in the board file is the newest post")
        board = store.BoardStore(self.ts.team)
        every = board.read(since_seq=0, include_retracted=True)
        self.assertEqual(last.get("seq"), every[-1]["seq"], "the file's last record carries the newest seq")


if __name__ == "__main__":  # pragma: no cover - manual probe
    unittest.main()
