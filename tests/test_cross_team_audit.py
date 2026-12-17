"""WC-6: a cross-team action's audit row lands in the ACTING team's audit, not the target's (W-307)."""
import json
import unittest

from herdr_team import cmd_board, identity
from support import TempState
from test_workspace_team import add_team


class CrossTeamAuditAttributionTests(unittest.TestCase):
    def test_the_action_row_lands_in_the_acting_teams_audit(self):
        with TempState() as ts:
            add_team(ts, "beta", "w7")
            author = identity.Author("alpha-reviewer", "codex", identity.VIA_CLI, True, team="alpha")
            author.origin = {"cross_team_coordination": True, "team": "alpha",
                             "via": identity.VIA_CLI, "verified": True}
            basis = cmd_board._board_cross_team_gate(ts.layout, "beta", author, "board-post")
            self.assertEqual(basis, "cross_team_manager")

            def rows(team):
                path = ts.session.team(team).audit_jsonl
                if not path.exists():
                    return []
                return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]

            self.assertTrue([r for r in rows("alpha") if r.get("event") == "cross_team_action"],
                            "the acting team's audit must carry the row")
            self.assertFalse([r for r in rows("beta") if r.get("event") == "cross_team_action"],
                             "the target team's audit must not carry it")


if __name__ == "__main__":
    unittest.main()
