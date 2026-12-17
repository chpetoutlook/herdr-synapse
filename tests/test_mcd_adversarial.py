"""MCD adversarial suite (W-306): every layer's attack class is blocked or detected.

Each case is an attack, not a happy path. A layer that merely returns an error
object fails here: the assertion is on the refusal or the detection.
"""
import unittest

from support import TempState

from herdr_team.mcd import (adapters as A, canonical as C, events as E, federation as F,
                            graph as G, library as LB, lifecycle as L, links as K,
                            microloop as ML, policy as P, propagation as PG, scheduler as S,
                            surgery as SG, types as T, validation as V, verification as VF,
                            writer as WR)


def team_case(test):
    """Give a test a TempState and its GraphStore/Writer."""
    ts = TempState()
    test.addCleanup(ts.cleanup)
    return ts, G.GraphStore(ts.team), WR.Writer(ts.team)


class EventLogAttacks(unittest.TestCase):
    def test_a_forged_event_is_detected(self):
        ts, g, _w = team_case(self)
        g.apply("add_node", id="a")
        path = E.log_path(ts.team)
        path.write_text(path.read_text(encoding="utf-8").replace('"a"', '"evil"'), encoding="utf-8")
        with self.assertRaises(E.MCDError):
            E.EventLog(ts.team).verify_chain()

    def test_a_dropped_event_is_detected(self):
        ts, g, _w = team_case(self)
        g.apply("add_node", id="a"); g.apply("add_node", id="b"); g.apply("add_node", id="c")
        path = E.log_path(ts.team)
        lines = path.read_text(encoding="utf-8").splitlines(keepends=True)
        path.write_text(lines[0] + lines[2], encoding="utf-8")
        with self.assertRaises(E.MCDError):
            E.EventLog(ts.team).verify_chain()

    def test_a_reordered_event_is_detected(self):
        ts, g, _w = team_case(self)
        g.apply("add_node", id="a"); g.apply("add_node", id="b")
        path = E.log_path(ts.team)
        lines = path.read_text(encoding="utf-8").splitlines(keepends=True)
        path.write_text(lines[1] + lines[0], encoding="utf-8")
        with self.assertRaises(E.MCDError):
            E.EventLog(ts.team).verify_chain()

    def test_a_replayed_epoch_is_fenced(self):
        ts, g, _w = team_case(self)
        g.apply("add_node", id="a")
        with self.assertRaises(E.MCDError) as caught:
            g.apply("add_node", id="b", expected_epoch=0)
        self.assertEqual(caught.exception.code, "epoch_fenced")
        self.assertEqual(sorted(g.state()["nodes"]), ["a"])


class WriterAttacks(unittest.TestCase):
    def test_a_cycle_batch_writes_nothing(self):
        ts, g, w = team_case(self)
        w.apply_batch([{"op": "add_node", "id": "a"}, {"op": "add_node", "id": "b"},
                       {"op": "add_edge", "from": "a", "to": "b"}])
        before = len(E.EventLog(ts.team).read())
        with self.assertRaises(E.MCDError):
            w.apply_batch([{"op": "add_edge", "from": "b", "to": "a"}])
        self.assertEqual(len(E.EventLog(ts.team).read()), before)

    def test_a_mixed_batch_is_all_or_nothing(self):
        ts, g, w = team_case(self)
        with self.assertRaises(E.MCDError):
            w.apply_batch([{"op": "add_node", "id": "a"}, {"op": "add_node", "id": "b", "type": "teleporter"}])
        self.assertEqual(len(E.EventLog(ts.team).read()), 0)

    def test_an_unknown_op_is_refused(self):
        _ts, _g, w = team_case(self)
        with self.assertRaises(E.MCDError):
            w.apply_batch([{"op": "rm_rf", "id": "a"}])


class TypeAttacks(unittest.TestCase):
    def test_an_unknown_mcd_type_is_rejected(self):
        with self.assertRaises(E.MCDError):
            T.validate_node_type("teleporter")
        with self.assertRaises(E.MCDError):
            T.validate_edge_type("vibes_with")

    def test_an_open_bd_vocabulary_never_blocks_a_bead(self):
        self.assertEqual(T.node_type_for("bd-future-system-type"), "task")


class LifecycleAttacks(unittest.TestCase):
    def test_a_skipped_transition_is_refused(self):
        e = L.Envelope(id="n", verify={"method": "command"})
        with self.assertRaises(E.MCDError):
            e.advance("verified")

    def test_a_work_node_without_verification_is_refused(self):
        with self.assertRaises(E.MCDError):
            L.Envelope(id="n", verify={}).require_verification()

    def test_an_undeclared_action_input_is_refused(self):
        e = L.Envelope(id="n", declared_inputs=["src"])
        with self.assertRaises(E.MCDError):
            L.action_key(e, "build", {"src": "1", "sneaky": "2"})

    def test_the_budget_stops_the_loop(self):
        e = L.Envelope(id="n", verify={"method": "command"}, budget=L.Budget(iterations=1))
        e.advance("ready")
        result = ML.run(e, lambda n, p: {"outcome": "failed", "fingerprint": str(n)})
        self.assertEqual(result.outcome, "budget")

    def test_the_doom_breaker_stops_a_repeat(self):
        e = L.Envelope(id="n", verify={"method": "command"})
        e.advance("ready")
        self.assertEqual(ML.run(e, lambda n, p: {"outcome": "failed", "fingerprint": "same"}).outcome, "doom")

    def test_a_raised_error_never_settles_as_success(self):
        e = L.Envelope(id="n", verify={"method": "command"})
        e.advance("ready")
        result = ML.run(e, lambda n, p: (_ for _ in ()).throw(RuntimeError("x")))
        self.assertFalse(result.succeeded)


class VerificationAttacks(unittest.TestCase):
    def test_a_pass_without_evidence_is_refused(self):
        with self.assertRaises(E.MCDError):
            VF.Verdict(node="n", verdict=VF.PASS, by="a")

    def test_an_error_cannot_close(self):
        self.assertFalse(VF.Verdict(node="n", verdict=VF.ERROR, by="a", reason="x").closes)

    def test_self_review_is_refused(self):
        v = VF.Verdict(node="n", verdict=VF.PASS, by="a", evidence=[VF.Evidence(kind="review", detail="ok", by="a")])
        with self.assertRaises(E.MCDError):
            VF.require_independent_review(v, author="a")


class LibraryAttacks(unittest.TestCase):
    def _comp(self):
        return LB.Component(id="c", version="1.0.0", params={"x": {"kind": "string"}},
                            body={"nodes": [{"id": "n", "v": "{{x}}"}], "edges": []})

    def test_a_released_component_cannot_be_edited(self):
        c = LB.release(LB.sign(LB.check(self._comp()), by="lead"))
        with self.assertRaises(E.MCDError):
            LB.check(c)

    def test_a_draft_cannot_be_instantiated(self):
        with self.assertRaises(E.MCDError):
            LB.instantiate(self._comp(), "i", {"x": "v"})

    def test_a_mistyped_parameter_is_refused(self):
        c = LB.sign(LB.check(self._comp()), by="lead")
        with self.assertRaises(E.MCDError):
            LB.instantiate(c, "i", {"x": 42})


class LinkAttacks(unittest.TestCase):
    def test_a_forged_address_is_refused(self):
        with self.assertRaises(E.MCDError):
            K.parse_address("bead://git")

    def test_a_ref_may_not_own_work(self):
        with self.assertRaises(E.MCDError):
            K.refuse_owning_action(K.ref_node("bead://g/a", "r1"), "claimed")

    def test_a_stub_is_always_blocked(self):
        self.assertTrue(K.stub_spec("bead://g/a")["blocked"])


class FederationAttacks(unittest.TestCase):
    def snap(self, items):
        return {"system": "beads", "instance": "g", "items": items}

    def test_a_double_registration_never_duplicates_a_unit(self):
        st = {"nodes": {}, "edges": [], "status": {}}
        F.register(st, self.snap([{"id": "a"}]))
        F.register(st, self.snap([{"id": "a"}]))
        self.assertEqual(len(st["nodes"]), 1)

    def test_an_unknown_external_is_never_invented(self):
        st = {"nodes": {}, "edges": [{"from": "x", "to": "external:z:cap"}], "status": {}}
        _st, unresolved = F.link_externals(st)
        self.assertEqual(unresolved, ["external:z:cap"])
        # an unresolved external is NOT a node: the edge is removed (no dangling),
        # and the address is reported so a provider can appear later
        self.assertEqual(st["edges"], [])

    def test_a_projection_stub_is_never_dispatchable(self):
        plan = F.projection_plan({"nodes": {}, "status": {}, "edges": [
            {"from": "a", "to": "macro://universal/n", "type": "needs", "props": {"origins": ["overlay"]}}]})
        self.assertFalse(plan["create"][0]["dispatchable"])


class SurgeryPolicyAttacks(unittest.TestCase):
    def test_a_non_convex_contraction_is_refused(self):
        st = {"nodes": {"a": {"id": "a"}, "x": {"id": "x"}, "c": {"id": "c"}},
              "edges": [{"from": "a", "to": "x"}, {"from": "x", "to": "c"}], "status": {}}
        with self.assertRaises(E.MCDError):
            SG.contract(st, ["a", "c"], "ac")

    def test_a_frozen_rewrite_is_refused(self):
        old = {"nodes": {"a": {"id": "a"}}, "edges": [], "status": {}}
        new = {"nodes": {"a": {"id": "a", "props": {"x": 1}}}, "edges": [], "status": {}}
        self.assertIn("R_FROZEN_CHANGED", [v["code"] for v in SG.check_rewrite(old, new, frozen=["a"])])

    def test_an_unsigned_class_C_is_refused(self):
        old = {"nodes": {"a": {"id": "a"}}, "edges": [], "status": {}}
        new = {"nodes": {"a": {"id": "a", "props": {"x": 1}}}, "edges": [], "status": {}}
        change = P.classify(old, new, frozen=["a"])
        with self.assertRaises(E.MCDError):
            P.require_approval(change, None)

    def test_a_signature_for_another_change_is_refused(self):
        old = {"nodes": {"a": {"id": "a"}}, "edges": [], "status": {}}
        new = {"nodes": {"a": {"id": "a", "props": {"x": 1}}}, "edges": [], "status": {}}
        change = P.classify(old, new, frozen=["a"])
        with self.assertRaises(E.MCDError):
            P.require_approval(change, {"by": "lead", "digest": "sha256:other"})

    def test_a_tampered_log_fails_the_integrity_audit(self):
        ts, g, _w = team_case(self)
        g.apply("add_node", id="a")
        path = E.log_path(ts.team)
        path.write_text(path.read_text(encoding="utf-8").replace('"a"', '"evil"'), encoding="utf-8")
        with self.assertRaises(E.MCDError):
            P.audit_replay(ts.team)


class SchedulerAttacks(unittest.TestCase):
    def test_overlapping_scopes_are_not_batched_together(self):
        st = {"nodes": {"a": {"id": "a", "props": {"scope": ["/x"]}},
                        "b": {"id": "b", "props": {"scope": ["/x/y"]}}}, "edges": [], "status": {}}
        out = S.dispatch_batch(st, wip=5)
        self.assertEqual(len(out["batch"]), 1)
        self.assertIn("scope overlaps", out["held"][0]["why"])

    def test_the_wip_limit_holds_the_rest(self):
        st = {"nodes": {n: {"id": n, "props": {"scope": ["/" + n]}} for n in "abcd"}, "edges": [], "status": {}}
        self.assertEqual(len(S.dispatch_batch(st, wip=2)["batch"]), 2)


class PropagationAttacks(unittest.TestCase):
    def test_a_wait_cycle_is_detected_not_waited_on(self):
        st = {"nodes": {}, "edges": [{"from": "x", "to": "y", "type": "waits_for"},
                                     {"from": "y", "to": "x", "type": "waits_for"}], "status": {}}
        self.assertEqual(len(PG.deadlocked(st)), 1)

    def test_an_unchanged_rebuild_stops_the_propagation(self):
        st = {"nodes": {"a": {"id": "a", "props": {"digest": "d"}}, "b": {"id": "b", "props": {}}},
              "edges": [{"from": "a", "to": "art", "type": "consumes"},
                        {"from": "b", "to": "a", "type": "needs"}], "status": {}}
        stale = PG.propagate_stale(st, changed_artifacts=["art"], rebuild=lambda n: "d" if n == "a" else None)
        self.assertIn("a", stale)
        self.assertNotIn("b", stale)


class ViewAttacks(unittest.TestCase):
    def test_an_unobserved_field_is_not_a_drift(self):
        from herdr_team.mcd import views as VW
        self.assertEqual(VW.drift({"mystery": "x"}, {"status": "open"}), [])

    def test_an_empty_snapshot_is_not_a_claim(self):
        self.assertEqual(A.beads_items([]), [])


if __name__ == "__main__":
    unittest.main()
