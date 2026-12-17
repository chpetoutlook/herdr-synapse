"""Policy adoption: adopt a versioned universal set, list it, and drop restores the charter exactly."""
from __future__ import annotations

import os
import shutil
import tempfile
import unittest

from herdr_team import store
from support import TempState
from test_cmd_roster import env_no_daemon, json_out, live_api, run_cli


class PolicyAdoptionTests(unittest.TestCase):
    def universal(self):
        root = tempfile.mkdtemp(prefix="universal-")
        self.addCleanup(shutil.rmtree, root, True)
        with open(os.path.join(root, "VERSION"), "w", encoding="utf-8") as handle:
            handle.write("v1 2026-12-12\n")
        with open(os.path.join(root, "CHARTER_UNIVERSAL.md"), "w", encoding="utf-8") as handle:
            handle.write("# Universal Synapse Charter\n\nStanding text.\n")
        with open(os.path.join(root, "POLICIES_UNIVERSAL.md"), "w", encoding="utf-8") as handle:
            handle.write("# Universal Synapse Policies\n\nU-01.\n")
        os.makedirs(os.path.join(root, "knowledge"))
        with open(os.path.join(root, "knowledge", "README.md"), "w", encoding="utf-8") as handle:
            handle.write("# Knowledge\n")
        return root

    def test_adopt_list_drop_restores_exactly(self):
        with TempState() as ts:
            env = env_no_daemon(ts)
            api = live_api()
            code, _, err = json_out(run_cli(["--json", "--team", "alpha", "charter", "set", "local mission"], env, api))
            self.assertEqual(code, 0, err)
            before = store.read_json(ts.team.team_json)["charter"]["text"]
            source = self.universal()
            code, payload, err = json_out(run_cli(["--json", "--team", "alpha", "policy", "adopt", source], env, api))
            self.assertEqual(code, 0, err)
            doc = store.read_json(ts.team.team_json)
            self.assertIn("Universal Synapse Charter", doc["charter"]["text"])
            self.assertTrue(os.path.exists(os.path.join(ts.team.root, "universal", "policy.json")))
            self.assertTrue(os.path.exists(os.path.join(ts.team.root, "universal", "knowledge", "README.md")))
            code, payload, err = json_out(run_cli(["--json", "--team", "alpha", "policy", "list"], env, api))
            self.assertEqual(code, 0, err)
            self.assertEqual(payload["adopted"]["version"], "v1 2026-12-12")
            self.assertEqual(payload["adopted"]["adopted_by"], "human")
            self.assertTrue(payload["charter_states_it"])
            code, payload, err = json_out(run_cli(["--json", "--team", "alpha", "policy", "drop"], env, api))
            self.assertEqual(code, 0, err)
            self.assertEqual(store.read_json(ts.team.team_json)["charter"]["text"], before,
                             "drop restores the exact charter it replaced")
            self.assertFalse(os.path.exists(os.path.join(ts.team.root, "universal")))


if __name__ == "__main__":
    unittest.main()
