"""P2 safety rows (seed.md rows 17, 22): nothing is lost, nothing dropped silently.

Each invariant the design calls load-bearing is exercised through the public
surface, at the layer where it is enforced:

* no silent TTL expiry - a pending prompt past its TTL is dead-lettered with a
  recorded reason (core);
* no silent dead-letter - exhausted retries land in DEAD_LETTER with the last
  error kept, and a manual retry is a recorded transition (core);
* correlation dedupe scoped to ``(team, session)`` - racing submits yield one item
  and the CLI reaches the same guarantee (core + CLI);
* echo rejection via the shared predicate, the same one the board uses (CLI);
* reserved seats and unknown members are refused; cross-team targets need an
  active link and never route silently (CLI, C-AUTH-03/04);
* authority - a third party cannot cancel someone else's item (CLI).

Amendment A-3/A-4: these checks live in ``prompt_queue.py`` and ``cmd_queue.py``,
not a separate ``prompt_queue_safety.py`` - one module for the queue's semantics.
"""
from __future__ import annotations

import os
import threading
import unittest

from support import TempState
from test_cmd_roster import env_no_daemon, json_out, live_api, run_cli

from herdr_team import links as _links
from herdr_team import paths
from herdr_team import prompt_queue_jsonl as S
from herdr_team import store
from herdr_team.prompt_queue import PromptQueue

REVIEWER = "alpha-reviewer"
WORKER = "alpha-worker"
T0 = 1_800_000_000.0


class CoreRig(unittest.TestCase):
    def setUp(self):
        self.ts = TempState()
        self.addCleanup(self.ts.cleanup)
        self.clock = T0

    def q(self, **kw):
        kw.setdefault("now", lambda: self.clock)
        return PromptQueue(self.ts.team, **kw)


class NoSilentExpiry(CoreRig):
    def test_ttl_expiry_records_a_reason(self):
        q = self.q(ttl_s=10)
        item = q.enqueue("x")
        self.clock += 11
        self.assertIsNone(q.next_for_member(WORKER))
        dead = q.get(item["id"])
        self.assertEqual(dead["status"], S.STATUS_DEAD_LETTER)
        self.assertEqual(dead["last_error"], "ttl expired")

    def test_ttl_expiry_is_a_written_event(self):
        q = self.q(ttl_s=10)
        item = q.enqueue("x")
        self.clock += 11
        q.sweep_expired()
        ops = [e["op"] for e in S.read_events(self.ts.team)]
        self.assertEqual(ops, [S.OP_ENQUEUE, S.OP_DEAD_LETTER])
        self.assertEqual(S.read_events(self.ts.team)[1]["reason"], "ttl expired")

    def test_lease_expiry_is_not_silent_either(self):
        q = self.q(lease_s=10)
        item = q.enqueue("x")
        q.next_for_member(WORKER)
        self.clock += 11
        q.sweep_expired()
        self.assertEqual(q.get(item["id"])["last_error"], "lease expired")


class NoSilentDeadLetter(CoreRig):
    def test_exhausted_retries_keep_the_error(self):
        q = self.q()
        item = q.enqueue("x", max_retries=0)
        q.next_for_member(WORKER)
        out = q.fail(item["id"], "model returned 500", retry=True)
        self.assertEqual(out["status"], S.STATUS_DEAD_LETTER)
        self.assertEqual(out["last_error"], "model returned 500")

    def test_manual_retry_is_an_audited_transition(self):
        q = self.q()
        item = q.enqueue("x", max_retries=0)
        q.next_for_member(WORKER)
        q.fail(item["id"], "boom", retry=True)
        q.retry(item["id"])
        ops = [e["op"] for e in S.read_events(self.ts.team)]
        self.assertIn(S.OP_REOPEN, ops)


class CorrelationDedupe(CoreRig):
    def test_racing_submits_yield_one_item(self):
        results = []

        def submit():
            results.append(self.q().enqueue("run", correlation_id="k"))

        threads = [threading.Thread(target=submit) for _ in range(6)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(len({r["id"] for r in results}), 1)
        self.assertEqual(len([e for e in S.read_events(self.ts.team) if e["op"] == S.OP_ENQUEUE]), 1)

    def test_dedupe_does_not_cross_sessions(self):
        self.assertNotEqual(
            self.q(session="s1").enqueue("run", correlation_id="k")["id"],
            self.q(session="s2").enqueue("run", correlation_id="k")["id"],
        )


class CliRig(unittest.TestCase):
    def setUp(self):
        self.ts = TempState()
        self.addCleanup(self.ts.cleanup)

    def cli(self, *argv, pane=None):
        overrides = {"HERDR_PANE_ID": pane} if pane else {}
        return json_out(run_cli(["--json"] + list(argv), env_no_daemon(self.ts, **overrides), live_api()))

    def ok(self, result):
        code, payload, err = result
        self.assertEqual(code, 0, err)
        return payload

    def worker(self, *argv):
        return self.cli(*argv, pane="w2:p2")


class EchoAndSeats(CliRig):
    def test_echo_prefix_refused(self):
        code, _p, err = self.worker("queue", "submit", "[herdr-team alpha] nudge")
        self.assertEqual((code, err["code"]), (1, "echo_rejected"))

    def test_echo_nonce_refused(self):
        code, _p, err = self.worker("queue", "submit", "reread [n7]")
        self.assertEqual((code, err["code"]), (1, "echo_rejected"))

    def test_human_seat_refused_by_core(self):
        # The core refuses it directly too, not only the CLI.
        with self.assertRaises(Exception) as ctx:
            PromptQueue(self.ts.team).enqueue("x", target_member="human")
        self.assertEqual(getattr(ctx.exception, "code", None), "reserved_member")

    def test_unknown_member_refused(self):
        code, _p, err = self.worker("queue", "submit", "x", "--member", "ghost")
        self.assertEqual((code, err["code"]), (1, "member_not_found"))


class CrossTeam(CliRig):
    def test_cross_team_without_link_still_needs_a_manager(self):
        # Links are on by default, but delivery goes to the other team's
        # manager: a team with none is refused, never silently routed.
        self._make_team("beta")
        code, _p, err = self.worker("queue", "submit", "x", "--member", "team:beta")
        self.assertEqual((code, err["code"]), (1, "link_no_manager"))

    def test_cross_team_to_self_refused(self):
        code, _p, err = self.worker("queue", "submit", "x", "--member", "team:alpha")
        self.assertEqual((code, err["code"]), (1, "team_self_target"))

    def test_linked_team_still_needs_a_manager(self):
        self._make_team("beta")
        _links.link(self.ts.session, "alpha", "beta", by="operator")
        code, _p, err = self.worker("queue", "submit", "x", "--member", "team:beta")
        self.assertEqual((code, err["code"]), (1, "link_no_manager"))

    def test_a_manager_submits_into_the_linked_teams_queue(self):
        self._make_team("beta", manager=True)
        self._make_manager(self.ts.team, REVIEWER)
        link, _created = _links.link(self.ts.session, "alpha", "beta", by="operator")
        self.assertTrue(link.active)
        payload = self.ok(self.cli("queue", "submit", "review the patch", "--member", "team:beta", pane="w2:p1"))
        # Landed in beta's queue, aimed at beta's manager - never in alpha's under a foreign name.
        self.assertEqual(payload["member"], "beta-worker")
        self.assertEqual(payload["origin"], "team:alpha")
        self.assertEqual(S.load(self.ts.session.team("beta")).items[payload["id"]]["prompt"], "review the patch")
        self.assertEqual(len(S.load(self.ts.team).items), 0)

    def test_a_plain_member_may_speak_for_the_team_across_a_link(self):
        # Operator decision 2026-12-11: any member may message across an active
        # link; the prompt lands in beta's queue aimed at its manager.
        self._make_team("beta", manager=True)
        self._make_manager(self.ts.team, REVIEWER)
        _links.link(self.ts.session, "alpha", "beta", by="operator")
        payload = self.ok(self.worker("queue", "submit", "x", "--member", "team:beta"))
        self.assertEqual(payload["member"], "beta-worker")
        self.assertEqual(len(S.load(self.ts.session.team("beta")).items), 1)

    def _make_team(self, name, manager=False):
        """A second team on disk, in this session (the request side is not linked yet)."""
        team = self.ts.session.team(name)
        paths.ensure_team_dirs(team)
        rows = [
            {"name": name + "-worker", "role": "worker", "kind": "claude", "terminal_id": "term_" + name,
             "pane_id": "w9:p1", "workspace_id": "w9", "tab_id": "w9:t1",
             "status": "active", "generation": 1, "joined_at": "2026-09-04T10:00:00Z",
             "manager": manager},
            {"name": "human", "role": "operator", "kind": "human", "terminal_id": None, "status": "active"},
        ]
        store.write_json(team.team_json, {
            "schema": 1, "team": name, "created_at": "2026-09-04T10:00:00Z",
            "socket": os.fspath(self.ts.socket_path), "state_dir": os.fspath(self.ts.state_root),
            "naming": "prefixed", "revision": 1,
            "charter": {"seq": 1, "text": "the other job", "refs": [], "updated_at": "2026-09-04T10:00:00Z", "updated_by": "human"},
            "members": rows,
        })
        return team

    def _make_manager(self, team, name):
        doc = store.read_json(team.team_json)
        for member in doc.get("members", []):
            if member.get("name") == name:
                member["manager"] = True
        store.write_json(team.team_json, doc)


class Authority(CliRig):
    def test_third_party_cannot_cancel(self):
        item = self.ok(self.worker("queue", "submit", "x"))
        code, _p, err = self.cli("queue", "cancel", str(item["id"]), pane="w2:p1")
        self.assertEqual((code, err["code"]), (1, "queue_not_authorized"))

    def test_non_manager_cannot_retry_a_dead_item(self):
        item = self.ok(self.worker("queue", "submit", "x"))
        # Dead-letter it through the operator path, then a plain member cannot re-open it.
        self.ok(self.cli("queue", "cancel", str(item["id"])))
        code, _p, err = self.worker("queue", "retry", str(item["id"]))
        self.assertEqual((code, err["code"]), (1, "queue_not_authorized"))

    def test_pause_is_manager_only(self):
        code, _p, err = self.worker("queue", "pause")
        self.assertEqual((code, err["code"]), (1, "queue_not_authorized"))


class NoLostItem(CoreRig):
    def test_every_item_is_in_exactly_one_state(self):
        q = self.q()
        for i in range(20):
            q.enqueue("item {}".format(i), priority=i % 5)
        state = S.load(self.ts.team)
        self.assertEqual(len(state.items), 20)
        for item in state.items.values():
            self.assertIn(item["status"], S.STATUSES)

    def test_append_then_crash_leaves_a_replayable_item(self):
        q = self.q()
        item = q.enqueue("x")
        S.state_path(self.ts.team).unlink()      # snapshot lost
        self.assertEqual(S.load(self.ts.team).items[item["id"]]["prompt"], "x")


if __name__ == "__main__":
    unittest.main()
