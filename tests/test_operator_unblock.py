"""Operator-held gates: the ask is honest, deduped, and the answer never invents authority."""
import unittest

from herdr_team import operator_unblock as OU


class ClassifyTests(unittest.TestCase):
    def test_a_block_reason_names_its_gate(self):
        self.assertEqual(OU.classify("push wall freeze 99769/99953"), "push_wall_freeze")
        self.assertEqual(OU.classify("snapshot-ref cleanup pending"), "ref_delete")
        self.assertEqual(OU.classify("mint-25 apply awaits the operator"), "packet_apply")
        self.assertIsNone(OU.classify("waiting for a builder"))
        self.assertIsNone(OU.classify(None))


class AskTests(unittest.TestCase):
    def body(self, gate="push_wall_freeze", measured="12 commits ahead; freeze present"):
        return OU.compose("W-503", "synapse", gate, measured, "2026-12-13T00:00:00Z")

    def test_the_ask_names_everything_the_operator_needs(self):
        body = self.body()
        text = OU.render(body)
        for part in ("synapse/W-503", "push_wall_freeze", "irreversible", "LIFT the freeze", "safe default: STAY HELD"):
            self.assertIn(part, text)
        self.assertEqual(body["safe_default"], OU.SAFE_DEFAULT)

    def test_one_ask_per_measured_state(self):
        body = self.body()
        self.assertFalse(OU.needs_ask(body, [body["state_digest"]], 10_000_000.0, 0.0))
        self.assertTrue(OU.needs_ask(self.body(measured="freeze cleared"), [body["state_digest"]], 10_000_000.0, 0.0))

    def test_a_young_park_is_not_asked(self):
        self.assertFalse(OU.needs_ask(self.body(), [], 1000.0, 0.0))
        self.assertTrue(OU.needs_ask(self.body(), [], 901000.0, 0.0))

    def test_open_digests_close_on_reply_or_retract(self):
        ask = {"seq": 10, "event": OU.OPERATOR_ASK_EVENT, "operator_ask": self.body()}
        digest = ask["operator_ask"]["state_digest"]
        self.assertEqual(OU.open_ask_digests([ask]), {digest})
        self.assertEqual(OU.open_ask_digests([ask, {"seq": 11, "reply_to": 10, "from": "human"}]), set())
        self.assertEqual(OU.open_ask_digests([ask, {"seq": 12, "retracts": 10}]), set())

    def test_config_is_read_leniently(self):
        self.assertEqual(OU.config_of(None), OU.DEFAULT_CONFIG)
        self.assertEqual(OU.config_of({"after_ms": 1000})["after_ms"], 1000.0)
        self.assertEqual(OU.config_of({"after_ms": "soon"})["after_ms"], OU.DEFAULT_CONFIG["after_ms"])


class AnswerTests(unittest.TestCase):
    def test_an_irreversible_ask_is_never_approved(self):
        body = OU.compose("W-503", "synapse", "push_wall_freeze", "freeze present", "2026-12-13T00:00:00Z")
        text = OU.answer_text({"seq": 10, "from": "system", "operator_ask": body})
        self.assertIn("NOT approving", text)
        self.assertIn("only the operator rules", text)
        self.assertIn("git push --dry-run", text)
        self.assertIn("STAY HELD", text)

    def test_a_reversible_ask_gets_the_delegation_path(self):
        body = OU.compose("W-9", "synapse", "authority_grant", "asks for operator", "2026-12-13T00:00:00Z")
        text = OU.answer_text({"seq": 10, "operator_ask": body})
        self.assertIn("may proceed by delegation", text)
        self.assertIn("name the verifier", text)

    def test_a_plain_member_ask_gets_no_hardcoded_dialogue(self):
        text = OU.answer_text({"seq": 7, "from": "alpha-worker", "kind": "question", "to": ["human"]}, lead="synapse-leader")
        self.assertNotIn("adversarial", text)
        self.assertIn("synapse-leader", text)
        self.assertIn("carries no grant", text)


if __name__ == "__main__":
    unittest.main()
