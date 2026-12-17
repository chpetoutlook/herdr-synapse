"""MCD L2: verification with typed evidence (W-296)."""
import unittest

from herdr_team.mcd import events as E, verification as V


def ev(kind="command", detail="pytest rc=0", by="a"):
    return V.Evidence(kind=kind, detail=detail, by=by)


class VerdictTests(unittest.TestCase):
    def test_error_is_not_a_pass(self):
        error = V.Verdict(node="n1", verdict=V.ERROR, by="a", reason="timeout")
        self.assertFalse(error.closes)
        passed = V.Verdict(node="n1", verdict=V.PASS, by="a", evidence=[ev()])
        self.assertTrue(passed.closes)

    def test_a_pass_needs_evidence(self):
        with self.assertRaises(E.MCDError) as caught:
            V.Verdict(node="n1", verdict=V.PASS, by="a")
        self.assertEqual(caught.exception.code, "mcd_no_evidence")

    def test_a_fail_says_why(self):
        with self.assertRaises(E.MCDError):
            V.Verdict(node="n1", verdict=V.FAIL, by="a")
        self.assertEqual(V.Verdict(node="n1", verdict=V.FAIL, by="a", reason="x").verdict, V.FAIL)

    def test_evidence_is_typed_and_attributed(self):
        with self.assertRaises(E.MCDError):
            ev(kind="vibes")
        with self.assertRaises(E.MCDError):
            ev(detail="  ")


class IndependenceTests(unittest.TestCase):
    def test_the_author_cannot_review_itself(self):
        v = V.Verdict(node="n1", verdict=V.PASS, by="seat-a", evidence=[ev(kind="review", by="seat-a")])
        with self.assertRaises(E.MCDError) as caught:
            V.require_independent_review(v, author="seat-a")
        self.assertEqual(caught.exception.code, "mcd_self_review")

    def test_another_seat_may_review(self):
        v = V.Verdict(node="n1", verdict=V.PASS, by="seat-b", evidence=[ev(kind="review", by="seat-b")])
        self.assertIs(V.require_independent_review(v, author="seat-a"), v)

    def test_counts_keep_error_separate(self):
        verdicts = [V.Verdict(node="n1", verdict=V.PASS, by="a", evidence=[ev()]),
                    V.Verdict(node="n2", verdict=V.ERROR, by="a", reason="x"),
                    V.Verdict(node="n3", verdict=V.FAIL, by="a", reason="y")]
        s = V.summarize(verdicts)
        self.assertEqual((s[V.PASS], s[V.FAIL], s[V.ERROR], s["closing"]), (1, 1, 1, 1))


if __name__ == "__main__":
    unittest.main()
