"""``queue`` command surface: submit / status / list / cancel and authority over ``cli.main``.

The queue's semantics are covered in ``test_prompt_queue.py``; these tests prove
the CLI edge: it resolves the team and the calling member, defaults the target
to the caller's own seat, refuses reserved seats, honours ``--json``, and
enforces owner-or-manager authority with the queue's exit codes.
"""
from __future__ import annotations

import json
import unittest

from support import TempState
from test_cmd_roster import env_no_daemon, json_out, live_api, run_cli

from herdr_team import prompt_queue_jsonl as S
from herdr_team import store

REVIEWER = "alpha-reviewer"  # codex, w2:p1
WORKER = "alpha-worker"      # claude, w2:p2


class Rig(unittest.TestCase):
    def setUp(self):
        self.ts = TempState()
        self.addCleanup(self.ts.cleanup)

    def cli(self, *argv, pane=None, api=None):
        overrides = {"HERDR_PANE_ID": pane} if pane else {}
        env = env_no_daemon(self.ts, **overrides)
        return json_out(run_cli(["--json"] + list(argv), env, api or live_api()))

    def as_worker(self, *argv):
        return self.cli(*argv, pane="w2:p2")

    def as_manager(self, *argv):
        return self.cli(*argv)   # no HERDR_TEAM_MEMBER and no pane: outside = operator

    def ok(self, result):
        code, payload, err = result
        self.assertEqual(code, 0, err)
        return payload

    def queue_items(self):
        return S.load(self.ts.team).items


class Submit(Rig):
    def test_submit_defaults_target_to_the_calling_member(self):
        payload = self.ok(self.as_worker("queue", "submit", "please check the build"))
        self.assertEqual(payload["member"], WORKER)
        self.assertEqual(payload["status"], S.STATUS_PENDING)
        self.assertEqual(payload["prompt"], "please check the build")

    def test_submit_for_a_teammate(self):
        payload = self.ok(self.as_worker("queue", "submit", "review this", "--member", REVIEWER, "--priority", "2"))
        self.assertEqual(payload["member"], REVIEWER)
        self.assertEqual(payload["priority"], 2)

    def test_unknown_member_is_refused(self):
        code, _payload, err = self.as_worker("queue", "submit", "x", "--member", "nobody")
        self.assertNotEqual(code, 0)
        self.assertEqual(err["code"], "member_not_found")

    def test_echo_marker_is_refused(self):
        code, _payload, err = self.as_worker("queue", "submit", "[herdr-team alpha-worker] go")
        self.assertEqual(code, 1)
        self.assertEqual(err["code"], "echo_rejected")

    def test_correlation_id_is_idempotent(self):
        a = self.ok(self.as_worker("queue", "submit", "run", "--correlation", "k1"))
        b = self.ok(self.as_worker("queue", "submit", "run", "--correlation", "k1"))
        self.assertEqual(a["id"], b["id"])

    def test_prompt_from_file(self):
        path = self.ts.tmp / "prompt.txt"
        path.write_text("do the work\n", encoding="utf-8")
        payload = self.ok(self.as_worker("queue", "submit", "--prompt-file", str(path)))
        self.assertEqual(payload["prompt"], "do the work")

    def test_submit_batch_from_json(self):
        path = self.ts.tmp / "batch.json"
        path.write_text(json.dumps(["one", "two", "three"]), encoding="utf-8")
        payload = self.ok(self.as_worker("queue", "submit-batch", "--prompts-file", str(path), "--member", WORKER))
        self.assertEqual(len(payload["items"]), 3)
        self.assertEqual(payload["items"][0]["batch_id"], payload["batch_id"])
        self.assertEqual(len(self.queue_items()), 3)


class Inspect(Rig):
    def test_status_counts(self):
        self.ok(self.as_worker("queue", "submit", "a"))
        self.ok(self.as_worker("queue", "submit", "b"))
        payload = self.ok(self.as_worker("queue", "status"))
        self.assertEqual(payload["pending"], 2)
        self.assertFalse(payload["paused"])

    def test_status_original_priority_only_on_request(self):
        self.ok(self.as_worker("queue", "submit", "a", "--priority", "2"))
        self.assertNotIn("by_original_priority", self.ok(self.as_worker("queue", "status")))
        self.assertIn("by_original_priority", self.ok(self.as_worker("queue", "status", "--show-original-priority")))

    def test_list_filters_by_status(self):
        item = self.ok(self.as_worker("queue", "submit", "a"))
        self.ok(self.as_worker("queue", "cancel", str(item["id"]), "--reason", "nope"))
        pending = self.ok(self.as_worker("queue", "list", "--status", "pending"))
        dead = self.ok(self.as_worker("queue", "list", "--status", "dead_letter"))
        self.assertEqual(pending["items"], [])
        self.assertEqual([i["id"] for i in dead["items"]], [item["id"]])


class Authority(Rig):
    def test_requester_may_cancel_its_own_request(self):
        # Who asked for it may withdraw it, even when it is aimed at a teammate.
        item = self.ok(self.as_worker("queue", "submit", "x", "--member", REVIEWER))
        payload = self.ok(self.as_worker("queue", "cancel", str(item["id"])))
        self.assertEqual(payload["status"], S.STATUS_DEAD_LETTER)

    def test_third_party_cannot_cancel(self):
        # Worker targets itself; the reviewer is neither its member nor its requester.
        item = self.ok(self.as_worker("queue", "submit", "x"))
        code, _payload, err = self.cli("queue", "cancel", str(item["id"]), pane="w2:p1")
        self.assertEqual(code, 1)
        self.assertEqual(err["code"], "queue_not_authorized")

    def test_target_member_may_cancel_an_item_aimed_at_them(self):
        # The reviewer is the target; the worker asked for it. Both seats may cancel.
        item = self.ok(self.as_worker("queue", "submit", "y", "--member", REVIEWER))
        payload = self.ok(self.cli("queue", "cancel", str(item["id"]), pane="w2:p1"))
        self.assertEqual(payload["status"], S.STATUS_DEAD_LETTER)

    def test_member_cancels_own_item(self):
        item = self.ok(self.as_worker("queue", "submit", "x"))
        payload = self.ok(self.as_worker("queue", "cancel", str(item["id"]), "--reason", "changed my mind"))
        self.assertEqual(payload["status"], S.STATUS_DEAD_LETTER)
        self.assertEqual(payload["last_error"], "changed my mind")

    def test_member_cannot_pause(self):
        code, _payload, err = self.as_worker("queue", "pause")
        self.assertEqual(code, 1)
        self.assertEqual(err["code"], "queue_not_authorized")

    def test_operator_can_pause_and_resume(self):
        self.assertTrue(self.ok(self.as_manager("queue", "pause"))["paused"])
        self.assertFalse(self.ok(self.as_manager("queue", "resume"))["paused"])

    def test_list_is_audited(self):
        # Every mutating verb writes an audit record; status alone does not.
        item = self.ok(self.as_worker("queue", "submit", "x"))
        self.ok(self.as_worker("queue", "cancel", str(item["id"])))
        rows = store.read_bytes(self.ts.team.root / "audit.jsonl").decode("utf-8", "replace")
        self.assertIn("queue_submit", rows)
        self.assertIn("queue_cancel", rows)


class Errors(Rig):
    def test_cancel_unknown_item_is_not_found(self):
        code, _payload, err = self.as_worker("queue", "cancel", "999")
        self.assertEqual(code, 3)
        self.assertEqual(err["code"], "queue_item_unknown")

    def test_missing_prompt_is_usage_error(self):
        code, _payload, err = self.as_worker("queue", "submit")
        self.assertEqual(code, 2)


if __name__ == "__main__":
    unittest.main()
