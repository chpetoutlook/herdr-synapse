"""The write boundary for Unblock Packets (W-125).

A packet is validated before it is recorded as a packet or cited by a ruling:
a malformed one never reaches the ledger.
"""
import json
import unittest

from support import TempState
from test_cmd_roster import env_no_daemon, json_out, live_api, run_cli


class PacketWriteBoundaryTests(unittest.TestCase):
    def setUp(self):
        self.ts = TempState()
        self.addCleanup(self.ts.cleanup)
        self.api = live_api()
        self.env = env_no_daemon(self.ts, HERDR_PANE_ID="w2:p1")
        code, payload, err = json_out(run_cli(
            ["--json", "--team", "alpha", "work", "add", "Boundary target", "--to", "alpha-worker"],
            self.env, self.api))
        self.assertEqual(code, 0, err)
        self.wid = payload["work"]["id"]

    def test_a_malformed_packet_cannot_be_recorded_as_a_packet(self):
        code, _payload, err = json_out(run_cli(
            ["--json", "--team", "alpha", "work", "note", "add", self.wid, '{"v": 2}', "--kind", "packet"],
            self.env, self.api))
        self.assertEqual(code, 1)
        self.assertEqual(err["code"], "packet_no_question")

        code, _payload, err = json_out(run_cli(
            ["--json", "--team", "alpha", "work", "note", "add", self.wid, "not a packet", "--kind", "packet"],
            self.env, self.api))
        self.assertEqual(code, 1)
        self.assertEqual(err["code"], "packet_unparseable")

    def test_a_ruling_citing_a_bad_packet_is_refused_and_not_recorded(self):
        bad = json.dumps({"v": 2, "item": self.wid, "ask": {"question": "do it?"}})
        code, _payload, err = json_out(run_cli(
            ["--json", "--team", "alpha", "work", "rule", self.wid,
             "--outcome", "accepted", "--status", "done",
             "--summary", "cites a bad packet", "--packet", bad],
            self.env, self.api))
        self.assertEqual(code, 1)
        self.assertEqual(err["code"], "packet_no_party_map")
        shown = json_out(run_cli(["--json", "--team", "alpha", "work", "show", self.wid],
                                 self.env, self.api))[1]
        self.assertEqual(shown["work"]["rulings"], [], "the refused ruling must not be recorded")


if __name__ == "__main__":
    unittest.main()
