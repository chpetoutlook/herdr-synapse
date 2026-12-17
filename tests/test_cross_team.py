"""Cross-team vocabulary and denylist (WC-1).

No live store: a TempState team directory. Missing = open; invalid = deny-all
with one log line; a deny always wins; an unknown feature is refused.
"""
import json
import unittest

from support import TempState

from herdr_team import cross_team as CT


class DenylistTests(unittest.TestCase):
    def setUp(self):
        self.ts = TempState()
        self.addCleanup(self.ts.cleanup)

    def write(self, doc):
        CT.denylist_path(self.ts.team).write_text(json.dumps(doc), encoding="utf-8")

    def test_a_missing_denylist_is_open(self):
        self.assertIsNone(CT.denied_reason(self.ts.team, "work-assign"))
        CT.cross_team_verdict(self.ts.team, "work-assign")  # no raise

    def test_a_denied_feature_is_refused_and_another_is_not(self):
        self.write({"v": 1, "deny": {"features": ["work-assign"], "members": []}})
        with self.assertRaises(CT.CrossTeamError) as caught:
            CT.cross_team_verdict(self.ts.team, "work-assign")
        self.assertEqual(caught.exception.code, "cross_team_denied")
        self.assertEqual(caught.exception.details.get("feature"), "work-assign")
        CT.cross_team_verdict(self.ts.team, "work-review")  # not denied

    def test_a_member_deny_applies_to_that_member_only(self):
        self.write({"v": 1, "deny": {"features": [], "members": ["git-plan"]}})
        with self.assertRaises(CT.CrossTeamError):
            CT.cross_team_verdict(self.ts.team, "work-add", member="git-plan")
        CT.cross_team_verdict(self.ts.team, "work-add", member="git-pm")

    def test_an_invalid_denylist_denies_all_and_logs_once(self):
        CT.denylist_path(self.ts.team).write_text("{not json", encoding="utf-8")
        for _ in range(3):
            with self.assertRaises(CT.CrossTeamError):
                CT.cross_team_verdict(self.ts.team, "work-read")
        log = (self.ts.team.notifier_dir / "cross-team.log").read_text(encoding="utf-8")
        self.assertEqual(len(log.strip().splitlines()), 1, "the same problem is logged once, not per call")

    def test_an_unknown_feature_is_refused(self):
        with self.assertRaises(CT.CrossTeamError) as caught:
            CT.validate_feature("work-teleport")
        self.assertEqual(caught.exception.code, "cross_team_bad_feature")

    def test_the_write_validates_and_takes_effect(self):
        with self.assertRaises(CT.CrossTeamError):
            CT.write_denylist(self.ts.team, features=["nope"])
        CT.write_denylist(self.ts.team, features=["work-close"], note="x", by="tester")
        with self.assertRaises(CT.CrossTeamError):
            CT.cross_team_verdict(self.ts.team, "work-close")
        doc = json.loads(CT.denylist_path(self.ts.team).read_text(encoding="utf-8"))
        self.assertEqual((doc["updated_by"], doc["deny"]["features"]), ("tester", ["work-close"]))

    def test_the_hard_denials_are_outside_the_vocabulary(self):
        for feature in ("operator-grant", "charter-write", "member-write", "beads-admin"):
            self.assertNotIn(feature, CT.VOCABULARY)
            self.assertIn(feature, CT.HARD_DENIED)


class HomeMemberTests(unittest.TestCase):
    """WC-2: the caller is found by terminal/principal, live only, ambiguous refused."""

    A = [{"name": "a-lead", "role": "lead", "kind": "claude", "status": "active",
          "terminal_id": "t1", "principal_id": "t1", "manager": True}]
    B = [{"name": "b-builder", "role": "builder", "kind": "opencode", "status": "active",
          "terminal_id": "t2", "principal_id": "t2"}]
    STALE = [{"name": "a-old", "role": "manager", "kind": "claude", "status": "left",
              "terminal_id": "t3", "principal_id": "t3", "manager": True}]

    def test_found_by_terminal(self):
        home = CT.home_member([("a", self.A), ("b", self.B)], terminal_id="t1")
        self.assertEqual((home["team"], home["name"]), ("a", "a-lead"))
        self.assertTrue(CT.is_manager_or_lead(home))
        self.assertFalse(CT.is_manager_or_lead(CT.home_member([("b", self.B)], terminal_id="t2")))

    def test_a_stale_row_is_not_standing(self):
        self.assertIsNone(CT.home_member([("a", self.STALE)], terminal_id="t3"))

    def test_a_second_match_is_refused(self):
        twin = [dict(self.A[0])]
        with self.assertRaises(CT.CrossTeamError) as caught:
            CT.home_member([("a", self.A), ("c", twin)], terminal_id="t1")
        self.assertEqual(caught.exception.code, "cross_team_ambiguous")

    def test_a_terminal_the_server_does_not_report_is_not_standing(self):
        self.assertIsNone(CT.home_member([("a", self.A)], terminal_id="t1", live_terminals={"t9"}))

    def test_no_match_is_none(self):
        self.assertIsNone(CT.home_member([("a", self.A)], terminal_id="t9"))


class AuthorizeTests(unittest.TestCase):
    """WC-3: the gate helper consults the denylist only for a cross-team author."""

    class Author:
        def __init__(self, name, cross):
            self.name = name
            self.origin = {"cross_team_coordination": True} if cross else {}

    def setUp(self):
        self.ts = TempState()
        self.addCleanup(self.ts.cleanup)

    def test_an_ordinary_author_is_left_to_the_existing_gates(self):
        self.assertIsNone(CT.cross_team_authorize(self.Author("x", False), self.ts.team, "work-assign"))

    def test_a_cross_team_author_is_allowed_when_open(self):
        self.assertEqual(CT.cross_team_authorize(self.Author("x", True), self.ts.team, "work-assign"),
                         "cross_team_manager")

    def test_a_cross_team_author_is_refused_by_a_denylist(self):
        CT.write_denylist(self.ts.team, features=["work-assign"], by="tester")
        with self.assertRaises(CT.CrossTeamError) as caught:
            CT.cross_team_authorize(self.Author("x", True), self.ts.team, "work-assign")
        self.assertEqual(caught.exception.code, "cross_team_denied")


if __name__ == "__main__":
    unittest.main()


class HealthAndMetricsTests(unittest.TestCase):
    """WC-8: doctor states and the cross-team counters."""

    def setUp(self):
        self.ts = TempState()
        self.addCleanup(self.ts.cleanup)

    def test_open_by_default_is_a_warning(self):
        warn, err = CT.denylist_health(self.ts.team)
        self.assertIn("open by default", warn)
        self.assertIsNone(err)

    def test_a_corrupt_denylist_is_an_error(self):
        CT.denylist_path(self.ts.team).write_text("{bad", encoding="utf-8")
        warn, err = CT.denylist_health(self.ts.team)
        self.assertIsNone(warn)
        self.assertIn("unreadable", err)

    def test_counters_come_from_the_audit(self):
        rows = [
            {"action": "cross_team_action", "details": {"feature": "work-assign"}},
            {"action": "cross_team_action", "details": {"feature": "work-assign"}},
            {"action": "cross_team_denied", "details": {"feature": "board-post"}},
            {"action": "work_claim", "details": {}},
        ]
        self.ts.team.audit_jsonl.write_text("\n".join(json.dumps(r) for r in rows), encoding="utf-8")
        counts = CT.count_actions(self.ts.team)
        self.assertEqual(counts["actions"], {"work-assign": 2})
        self.assertEqual(counts["denied"], {"board-post": 1})
