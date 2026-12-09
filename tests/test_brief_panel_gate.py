"""W-58 acceptance line: the brief panel must gate `work claim`.

The row's acceptance reads "dispositions required before claimable". Until now the whole
tree had no test naming `work_brief_panel_pending`: the gate worked, and would have kept
working only by luck. These three tests make the promise falsifiable.

Each one fails if the corresponding piece is removed:

  * `test_brief_panel_alone_seats_members`      fails if the `--brief-panel` flag stops
                                                appending `adversarial:brief-panel`
                                                to the review specs (cmd_work.py:633-635)
  * `test_claim_refused_while_pending`          fails if the claim gate is removed
                                                (cmd_work.py:933-941)
  * `test_claim_allowed_once_all_dispose`       fails if the gate never clears

Verified as a real negative control: stripping the gate region turns the refusal test red
and leaves the other two green.
"""
from __future__ import annotations

import unittest

from support import FAKE_AGENTS, TempState
from test_cmd_roster import env_no_daemon, json_out, live_api, run_cli

from herdr_team import store

REVIEWER = "alpha-reviewer"
WORKER = "alpha-worker"

PANEL_KEY = "brief-panel"


class BriefPanelClaimGate(unittest.TestCase):
    """`work add --brief-panel` seats the panel and blocks the claim until it disposes."""

    def setUp(self):
        self.ts = TempState()
        self.addCleanup(self.ts.cleanup)
        self.api = live_api(list(FAKE_AGENTS))

    def cli(self, argv, pane=None, **env):
        overrides = dict(env)
        if pane:
            overrides["HERDR_PANE_ID"] = pane
        return json_out(run_cli(["--json"] + list(argv), env_no_daemon(self.ts, **overrides), self.api))

    def human(self, *argv):
        return self.cli(argv)

    def reviewer(self, *argv):
        return self.cli(argv, pane="w2:p1")

    def ok(self, result):
        code, payload, err = result
        self.assertEqual(code, 0, err)
        return payload

    def _configure_panel(self, members):
        doc = store.read_json(self.ts.team.team_json)
        doc.setdefault("config", {}).setdefault("work", {}).setdefault(
            "adversarial_panels", {})[PANEL_KEY] = {"members": list(members)}
        store.write_json(self.ts.team.team_json, doc)

    def _panel_item(self, members=(REVIEWER,)):
        """Add an item using the documented invocation, with no adversarial reviewer."""
        self._configure_panel(members)
        payload = self.ok(self.human("work", "add", "Panel item", "--to", WORKER,
                                    "--quick", "--brief-panel"))
        return payload["work"]["id"]

    def test_brief_panel_alone_seats_members(self):
        item_id = self._panel_item()
        item = self.ok(self.human("work", "show", item_id))["work"]
        self.assertTrue(
            item.get("brief_panel_members"),
            "--brief-panel used alone seated no members: the flag's own documented "
            "invocation is inert, and the item is claimable at once",
        )
        self.assertIn(REVIEWER, item["brief_panel_members"])

    def test_claim_refused_while_pending(self):
        item_id = self._panel_item()
        code, _payload, err = self.cli(("work", "claim", item_id), pane="w2:p2")
        self.assertNotEqual(code, 0, "claim allowed while a disposition is still pending")
        self.assertIn("brief_panel", str(err).lower(),
                      "the refusal must name the brief panel, not fail generically")

    def test_claim_allowed_once_all_dispose(self):
        item_id = self._panel_item()
        self.ok(self.reviewer("work", "brief-panel-disposition", item_id,
                              "--disposition", "approved"))
        self.ok(self.cli(("work", "claim", item_id), pane="w2:p2"))

    def test_disposition_requires_panel_membership(self):
        """A non-member cannot clear the panel by disposing."""
        item_id = self._panel_item()
        code, _payload, _err = self.cli(
            ("work", "brief-panel-disposition", item_id, "--disposition", "approved"),
            pane="w2:p2",
        )
        self.assertNotEqual(code, 0, "a non-member was allowed to submit a disposition")


if __name__ == "__main__":
    unittest.main()
