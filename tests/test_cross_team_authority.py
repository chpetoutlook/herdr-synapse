"""AC-5: no cross-team write touches a team's authority records.

The link is a message channel, never an authority channel (ADR-X-01, INV-X-03).
This harness reads ``operators.json`` before and after each cross-team write and
must be extended by every later task that adds one. W-158 covers the paths built
after the first version: the cross-team work reference and the policy adopt/drop.
"""
from __future__ import annotations

import os
import shutil
import tempfile
import unittest

from herdr_team import work as W
from test_links import Rig


class CrossTeamAuthorityTests(Rig):
    def operators(self):
        path = self.ts.session.operators_json
        return path.read_bytes() if path.exists() else b""

    def universal(self):
        root = tempfile.mkdtemp(prefix="universal-")
        self.addCleanup(shutil.rmtree, root, True)
        with open(os.path.join(root, "VERSION"), "w", encoding="utf-8") as handle:
            handle.write("v1 2026-12-12\n")
        with open(os.path.join(root, "CHARTER_UNIVERSAL.md"), "w", encoding="utf-8") as handle:
            handle.write("# Universal Synapse Charter\n\nStanding text.\n")
        return root

    def test_no_link_or_cross_team_post_changes_operators(self):
        before = self.operators()
        self.link()
        code, payload, err = self.cli(["--team", "alpha", "post", "--to", "team:beta", "hello beta"])
        self.assertEqual(code, 0, err)
        code, payload, err = self.cli(["unlink", "alpha", "beta"])
        self.assertEqual(code, 0, err)
        code, payload, err = self.cli(["link", "alpha", "beta"])
        self.assertEqual(code, 0, err)
        self.assertEqual(self.operators(), before,
                         "a link operation or cross-team post must never write operator grants")

    def test_ref_and_policy_writes_leave_operators_alone(self):
        before = self.operators()
        W.append(self.ts.team, {"op": W.OP_CREATE, "id": "W-1", "by": "human",
                                "at": "2026-10-31T00:00:00Z", "title": "dependent",
                                "owner": "alpha-reviewer"})
        code, payload, err = self.cli(["--team", "alpha", "work", "ref", "W-1", "add", "beta/W-9", "--role", "blocks"])
        self.assertEqual(code, 0, err)
        code, payload, err = self.cli(["--team", "alpha", "work", "ref", "W-1", "remove", "beta/W-9"])
        self.assertEqual(code, 0, err)
        universal = self.universal()
        code, payload, err = self.cli(["--team", "alpha", "policy", "adopt", universal])
        self.assertEqual(code, 0, err)
        code, payload, err = self.cli(["--team", "alpha", "policy", "drop"])
        self.assertEqual(code, 0, err)
        self.assertEqual(self.operators(), before,
                         "a cross-team reference or policy adoption must never write operator grants")


if __name__ == "__main__":
    unittest.main()
