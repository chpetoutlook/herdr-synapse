"""The de-stall detectors (W-240): four wait sources, grouped per member, source-isolated."""
import unittest
from types import SimpleNamespace
from unittest import mock

from herdr_team import operator_unblock as OU


def ask(seq, author="git-executor", to=("human",), kind="question"):
    return {"seq": seq, "from": author, "to": list(to), "kind": kind, "text": "may I?"}


def item(wid, owner="git-executor", status="blocked", reason="push wall freeze 99769/99953"):
    return SimpleNamespace(id=wid, owner=owner, status=status, block_reason=reason)


class DetectWaitsTests(unittest.TestCase):
    def test_an_ask_to_the_operator_is_a_wait_for_its_author(self):
        waits = OU.detect_waits(records=[ask(10)], cursors=lambda name: (10, set()))
        self.assertEqual(len(waits), 1)
        self.assertEqual(waits[0]["member"], "git-executor")
        self.assertEqual([w["source"] for w in waits[0]["waits"]], [OU.WAIT_OPERATOR_ASK])

    def test_a_gated_item_is_a_wait_for_its_owner(self):
        waits = OU.detect_waits(items={"W-1": item("W-1")})
        self.assertEqual(waits[0]["member"], "git-executor")
        self.assertEqual(waits[0]["waits"][0]["gate"], "push_wall_freeze")
        self.assertEqual(waits[0]["waits"][0]["item"], "W-1")

    def test_a_read_ask_and_an_unread_ask_are_distinct_sources(self):
        records = [ask(10), ask(11, author="git-plan")]
        waits = {w["member"]: [x["source"] for x in w["waits"]]
                 for w in OU.detect_waits(records=records, cursors=lambda name: (10, set()))}
        self.assertEqual(waits["git-executor"], [OU.WAIT_OPERATOR_ASK])
        self.assertEqual(waits["git-plan"], [OU.WAIT_PEER_ASK_TO_HUMAN])

    def test_a_long_person_shaped_hold_is_a_wait_and_a_short_one_is_not(self):
        old = {"name": "git-deep3", "hold": "draft_present", "hold_since_ms": 0.0}
        young = {"name": "git-head", "hold": "dialog", "hold_since_ms": 990000.0}
        waits = OU.detect_waits(members=[old, young], now_ms=1000000.0)
        self.assertEqual([w["member"] for w in waits], ["git-deep3"])
        self.assertEqual(waits[0]["waits"][0]["source"], OU.WAIT_OPERATOR_HOLD)

    def test_sources_coalesce_into_one_group_per_member(self):
        waits = OU.detect_waits(records=[ask(10)], items={"W-1": item("W-1")})
        self.assertEqual(len(waits), 1)
        self.assertEqual(len(waits[0]["waits"]), 2)
        self.assertEqual({w["source"] for w in waits[0]["waits"]},
                         {OU.WAIT_PEER_ASK_TO_HUMAN, OU.WAIT_OPERATOR_GATE})

    def test_one_corrupt_source_is_one_skipped_line(self):
        with mock.patch.object(OU, "classify", side_effect=[RuntimeError("boom"), "push_wall_freeze"]):
            waits = OU.detect_waits(items={"W-1": item("W-1", owner="a1"), "W-2": item("W-2", owner="a2")},
                                    records=[ask(10)])
        members = {w["member"] for w in waits}
        self.assertIn("a2", members)
        self.assertIn("git-executor", members, "the ask source still ran after the gate source raised")

    def test_the_digest_changes_when_the_measurement_changes(self):
        one = OU.detect_waits(items={"W-1": item("W-1", reason="freeze present")})[0]["state_digest"]
        two = OU.detect_waits(items={"W-1": item("W-1", reason="freeze cleared?")})[0]["state_digest"]
        self.assertNotEqual(one, two)


class ComposeTests(unittest.TestCase):
    def wait(self, **over):
        base = {"member": "git-pm", "source": OU.WAIT_OPERATOR_GATE, "item": "W-1",
                "gate": "push_wall_freeze", "measured": "freeze present", "state_digest": "d"}
        base.update(over)
        return base

    def test_an_irreversible_gate_is_an_override_with_two_named_verifiers(self):
        out = OU.compose_de_stall(self.wait(), team="git")
        self.assertEqual(out["verifiers_required"], 2)
        self.assertTrue(out["override"])
        self.assertIn(OU.POLICY, out["text"], "the policy is quoted verbatim")
        self.assertIn("2 verifiers IN TOTAL", out["text"])
        self.assertIn("the initiator may be one", out["text"])
        self.assertIn("preconditions", out["text"])
        self.assertIn("work rule W-1", out["text"])

    def test_a_recommended_path_needs_one_verifier_besides_you(self):
        out = OU.compose_de_stall(self.wait(source=OU.WAIT_OPERATOR_ASK, item="", gate=None, evidence={"seq": 7}), team="git")
        self.assertEqual(out["verifiers_required"], 1)
        self.assertFalse(out["override"])
        self.assertIn("1 verifier besides you", out["text"])
        self.assertIn("--reply-to 7", out["text"])
        self.assertNotIn("preconditions", out["text"])

    def test_a_reversible_gate_is_not_an_override(self):
        self.assertEqual(OU.required_verifiers(self.wait(gate="authority_grant")), 1)


class DispositionTests(unittest.TestCase):
    CANDIDATES = ("synapse-leader", "synapse-supervisor", "synapse-runner2")

    def wait(self, gate=None, item="W-1", seq=None):
        w = {"member": "git-pm", "source": OU.WAIT_OPERATOR_GATE, "item": item, "gate": gate,
             "measured": "x", "state_digest": "d"}
        if seq is not None:
            w["evidence"] = {"seq": seq}
        return w

    def answer(self, text, reply_to=7, via="outside", verified=False):
        return {"kind": "answer", "from": "human", "reply_to": reply_to, "text": text,
                "origin": {"via": via, "verified": verified}}

    def rule(self, by, summary):
        return {"op": "rule", "id": "W-1", "by": by, "summary": summary, "evidence": [],
                "origin": {"via": "outside", "verified": False, "pane_id": "w1F:pH"}}

    def test_a_verified_answer_naming_a_verifier_closes_a_recommended_path(self):
        w = self.wait(item="", seq=7)
        self.assertTrue(OU.disposition_closes(w, self.answer("ok, verified by synapse-leader"), candidates=self.CANDIDATES))
        self.assertFalse(OU.disposition_closes(w, self.answer("ok"), candidates=self.CANDIDATES))

    def test_a_disposer_cannot_be_its_own_only_verifier(self):
        w = self.wait()  # a recommended gate? W-1 with no gate -> need 1
        self.assertFalse(OU.disposition_closes(w, self.rule("synapse-runner2", "verified by synapse-runner2"), candidates=self.CANDIDATES))
        self.assertTrue(OU.disposition_closes(w, self.rule("synapse-runner2", "verified by synapse-leader"), candidates=self.CANDIDATES))

    def test_an_override_needs_two_in_total_and_the_initiator_may_be_one(self):
        w = self.wait(gate="push_wall_freeze")
        self.assertTrue(OU.disposition_closes(w, self.rule("synapse-runner2", "lift verified by synapse-runner2, synapse-leader"), candidates=self.CANDIDATES))
        self.assertFalse(OU.disposition_closes(w, self.rule("synapse-runner2", "lift verified by synapse-runner2"), candidates=self.CANDIDATES))

    def test_a_forged_origin_does_not_close(self):
        w = self.wait(item="", seq=7)
        forged = self.answer("verified by synapse-leader", via="cli-unverified", verified=False)
        self.assertFalse(OU.disposition_closes(w, forged, candidates=self.CANDIDATES))

    def test_the_wrong_thread_does_not_close(self):
        w = self.wait(item="", seq=7)
        self.assertFalse(OU.disposition_closes(w, self.answer("verified by synapse-leader", reply_to=8), candidates=self.CANDIDATES))


if __name__ == "__main__":
    unittest.main()
