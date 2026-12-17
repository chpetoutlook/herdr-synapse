"""Work references (W-144): a dependent item points at another team's item.

The reference lives in the dependent team's item only -- it stores (team, id,
role), never a copy of the owner's state (ADR-X-03) -- and it rides the same
event log both work-store backends read.
"""
from __future__ import annotations

import unittest

from support import FAKE_AGENTS, TempState
from test_cmd_roster import env_no_daemon, json_out, live_api, run_cli

from herdr_team import work as W

WORKER = "alpha-worker"      # w2:p2
REVIEWER = "alpha-reviewer"  # w2:p1


class Rig(unittest.TestCase):
    def setUp(self):
        self.ts = TempState()
        self.addCleanup(self.ts.cleanup)
        self.api = live_api(list(FAKE_AGENTS))

    def cli(self, argv, pane=None, **env):
        overrides = dict(env)
        if pane:
            overrides["HERDR_PANE_ID"] = pane
        return json_out(run_cli(["--json"] + list(argv), env_no_daemon(self.ts, **overrides), self.api))

    def ok(self, result):
        code, payload, err = result
        self.assertEqual(code, 0, err)
        return payload

    def add_item(self, title="Dependent work", to=WORKER):
        return self.ok(self.cli(["work", "add", title, "--to", to, "--quick"]))["work"]["id"]

    def refs(self, wid):
        return W.load(self.ts.team)[wid].refs


class WorkRefTests(Rig):
    def test_add_records_owner_role_and_provenance(self):
        wid = self.add_item()
        self.ok(self.cli(["work", "ref", wid, "add", "beta/W-2", "--role", "blocks"], pane="w2:p2"))
        refs = self.refs(wid)
        self.assertEqual(len(refs), 1)
        self.assertEqual((refs[0]["team"], refs[0]["id"], refs[0]["role"]), ("beta", "W-2", "blocks"))
        self.assertEqual(refs[0]["added_by"], WORKER)
        self.assertTrue(refs[0]["added_at"])

    def test_the_default_role_is_informs(self):
        wid = self.add_item()
        self.ok(self.cli(["work", "ref", wid, "add", "beta/W-2"], pane="w2:p2"))
        self.assertEqual(self.refs(wid)[0]["role"], "informs")

    def test_a_duplicate_reference_is_refused(self):
        wid = self.add_item()
        self.ok(self.cli(["work", "ref", wid, "add", "beta/W-2"], pane="w2:p2"))
        code, _p, err = self.cli(["work", "ref", wid, "add", "beta/W-2"], pane="w2:p2")
        self.assertEqual((code, err["code"]), (1, "ref_exists"))

    def test_remove_deletes_only_that_reference(self):
        wid = self.add_item()
        self.ok(self.cli(["work", "ref", wid, "add", "beta/W-2"], pane="w2:p2"))
        self.ok(self.cli(["work", "ref", wid, "add", "gamma/W-3"], pane="w2:p2"))
        self.ok(self.cli(["work", "ref", wid, "remove", "beta/W-2"], pane="w2:p2"))
        self.assertEqual([(r["team"], r["id"]) for r in self.refs(wid)], [("gamma", "W-3")])

    def test_removing_an_absent_reference_is_refused(self):
        wid = self.add_item()
        code, _p, err = self.cli(["work", "ref", wid, "remove", "beta/W-2"], pane="w2:p2")
        self.assertEqual((code, err["code"]), (1, "ref_absent"))

    def test_the_role_is_a_closed_set(self):
        wid = self.add_item()
        code, _p, err = self.cli(["work", "ref", wid, "add", "beta/W-2", "--role", "owns"], pane="w2:p2")
        self.assertEqual(code, 2)

    def test_the_target_team_name_is_validated(self):
        wid = self.add_item()
        code, _p, err = self.cli(["work", "ref", wid, "add", "bad name/W-2"], pane="w2:p2")
        self.assertNotEqual(code, 0)

    def test_only_the_owner_manager_or_operator_edits_the_refs(self):
        wid = self.add_item(to=REVIEWER)  # owned by the reviewer
        code, _p, err = self.cli(["work", "ref", wid, "add", "beta/W-2"], pane="w2:p2")
        self.assertEqual((code, err["code"]), (1, "author_mismatch"))
        self.ok(self.cli(["work", "ref", wid, "add", "beta/W-2"], pane="w2:p1"))

    def test_the_item_json_carries_the_refs(self):
        wid = self.add_item()
        self.ok(self.cli(["work", "ref", wid, "add", "beta/W-2"], pane="w2:p2"))
        payload = self.ok(self.cli(["work", "show", wid], pane="w2:p2"))
        self.assertEqual(payload["work"]["refs"][0]["team"], "beta")

    def test_the_event_log_replays_to_the_same_refs(self):
        wid = self.add_item()
        self.ok(self.cli(["work", "ref", wid, "add", "beta/W-2"], pane="w2:p2"))
        first = self.refs(wid)
        second = W.load(self.ts.team)[wid].refs  # fresh replay of the same events
        self.assertEqual(first, second)


class NativeBackendTests(unittest.TestCase):
    """The beads backend carries refs as structured comments (W-144)."""

    def test_the_ref_comment_round_trips(self):
        from herdr_team import work_store as WS

        line = WS._native_comment(
            {"op": W.OP_REF, "action": "add",
             "ref": {"team": "beta", "id": "W-2", "role": "blocks"},
             "by": "alice", "at": "2026-12-13T00:00:00.000Z"}, "alice")
        self.assertTrue(str(line).startswith("REF: "))
        parsed = WS.parse_native_comments(
            [{"text": line, "author": "alice", "created_at": "2026-12-13T00:00:00Z"}])
        self.assertEqual([(r["team"], r["id"], r["role"], r["added_by"]) for r in parsed["refs"]],
                         [("beta", "W-2", "blocks", "alice")])

    def test_a_remove_comment_drops_the_reference(self):
        from herdr_team import work_store as WS

        parsed = WS.parse_native_comments([
            {"text": "REF: action=add team=beta id=W-2 role=blocks by=alice at=2026-12-13T00:00:00Z",
             "author": "alice", "created_at": "2026-12-13T00:00:00Z"},
            {"text": "REF: action=remove team=beta id=W-2 role=- by=alice at=2026-12-13T00:05:00Z",
             "author": "alice", "created_at": "2026-12-13T00:05:00Z"}])
        self.assertEqual(parsed["refs"], [])


if __name__ == "__main__":
    unittest.main()
