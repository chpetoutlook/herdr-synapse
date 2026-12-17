"""Named gates (W-310): a gated item is not ready, the verb records who, the bead round-trips."""
import unittest

from support import TempState
from test_cmd_roster import env_no_daemon, json_out, live_api, run_cli

from herdr_team import work as W, work_store as WS


def item(**over):
    base = dict(id="W-1", title="t", requester="r", created_at="x", status=W.STATUS_OPEN)
    base.update(over)
    return W.Item(**base)


class ReadyTests(unittest.TestCase):
    def test_a_gated_item_is_not_ready(self):
        gated = item(gates=[{"slug": "license", "by": "a", "at": "t"}])
        # mutation control: if is_ready ignored the gates this would be True
        self.assertFalse(W.is_ready(gated, {"W-1": gated}))

    def test_an_unreadable_gate_list_is_gated(self):
        weird = item(gates="license")
        self.assertFalse(W.is_ready(weird, {"W-1": weird}))
        self.assertFalse(W.is_ready(item(gates=[{"no": "slug"}]), {}))

    def test_no_gates_is_ready(self):
        plain = item()
        self.assertTrue(W.is_ready(plain, {"W-1": plain}))


class VerbTests(unittest.TestCase):
    def setUp(self):
        self.ts = TempState()
        self.addCleanup(self.ts.cleanup)
        self.api = live_api()
        self.env = env_no_daemon(self.ts, HERDR_PANE_ID="w2:p1")  # alpha-reviewer

    def cli(self, *argv):
        return json_out(run_cli(["--json", "--team", "alpha", *argv], self.env, self.api))

    def add(self, *extra):
        code, payload, err = self.cli("work", "add", "gated thing", *extra)
        self.assertEqual(code, 0, err)
        return payload["work"]["id"]

    def test_add_list_remove_records_who(self):
        wid = self.add("--to", "alpha-reviewer")
        code, payload, err = self.cli("work", "hold", wid, "add", "license")
        self.assertEqual(code, 0, err)
        gate = payload["gates"][0]
        self.assertEqual((gate["slug"], gate["by"]), ("license", "alpha-reviewer"))
        self.assertTrue(payload["gated"])
        code, listed, err = self.cli("work", "hold", wid, "list")
        self.assertTrue(listed["gated"])
        code, ready, err = self.cli("work", "list", "--ready")
        self.assertNotIn(wid, [r["id"] for r in ready["work"]], "a gated item earns no claim nudge")
        code, payload, err = self.cli("work", "hold", wid, "remove", "license")
        self.assertEqual(code, 0, err)
        self.assertFalse(payload["gated"])

    def test_a_bad_slug_is_refused(self):
        wid = self.add("--to", "alpha-reviewer")
        code, _payload, err = self.cli("work", "hold", wid, "add", "Not A Slug")
        self.assertEqual(code, 2)

    def test_a_peer_cannot_hold_anothers_item(self):
        # created AND owned by alpha-worker, so alpha-reviewer is a neutral peer
        code, payload, err = json_out(run_cli(
            ["--json", "--team", "alpha", "work", "add", "x", "--to", "alpha-worker"],
            env_no_daemon(self.ts, HERDR_PANE_ID="w2:p2"), self.api))
        wid = payload["work"]["id"]
        code, _payload, _err = self.cli("work", "hold", wid, "add", "license")
        self.assertEqual(code, 1)

    def test_a_duplicate_and_a_missing_gate_are_refused(self):
        wid = self.add("--to", "alpha-reviewer")
        self.cli("work", "hold", wid, "add", "license")
        code, _p, err = self.cli("work", "hold", wid, "add", "license")
        self.assertEqual(err["code"], "gate_exists")
        code, _p, err = self.cli("work", "hold", wid, "remove", "security")
        self.assertEqual(err["code"], "gate_absent")


class BeadRoundTripTests(unittest.TestCase):
    def test_labels_round_trip(self):
        it = item(gates=[{"slug": "license", "by": "a", "at": "t"}, {"slug": "security", "by": "a", "at": "t"}])
        self.assertEqual(WS.gate_labels(it), ["gate:license", "gate:security"])
        self.assertEqual(WS.gate_labels(item()), [])

    def test_an_unreadable_list_emits_no_labels(self):
        self.assertEqual(WS.gate_labels(item(gates="license")), [])


if __name__ == "__main__":
    unittest.main()

