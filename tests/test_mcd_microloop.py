"""MCD L3: the micro-loop harness (W-298)."""
import unittest

from herdr_team.mcd import lifecycle as L, microloop as ML


def env(budget=None):
    e = L.Envelope(id="n1", type="task", verify={"method": "command"},
                   budget=budget or L.Budget(iterations=10))
    e.advance("ready")
    return e


class MicroLoopTests(unittest.TestCase):
    def test_it_retries_until_success_and_records_every_attempt(self):
        answers = iter([{"outcome": "failed", "fingerprint": "f1"},
                        {"outcome": "failed", "fingerprint": "f2"},
                        {"outcome": "ok", "digest": "d1"}])
        result = ML.run(env(), lambda n, prev: next(answers))
        self.assertTrue(result.succeeded)
        self.assertEqual([a.outcome for a in result.attempts], ["failed", "failed", "ok"])

    def test_the_doom_breaker_stops_a_repeated_failure(self):
        result = ML.run(env(), lambda n, prev: {"outcome": "failed", "fingerprint": "same"})
        self.assertEqual(result.outcome, "doom")
        self.assertEqual(len(result.attempts), ML.DOOM_REPEAT)

    def test_an_exhausted_budget_stops_the_loop(self):
        result = ML.run(env(L.Budget(iterations=2)),
                        lambda n, prev: {"outcome": "failed", "fingerprint": "f{}".format(n)})
        self.assertEqual(result.outcome, "budget")

    def test_a_raised_error_is_not_a_pass(self):
        def boom(n, prev):
            raise RuntimeError("kaboom")
        result = ML.run(env(), boom)
        self.assertFalse(result.succeeded)
        self.assertEqual(result.attempts[0].outcome, "error")

    def test_the_retry_ceiling_is_reported(self):
        result = ML.run(env(), lambda n, prev: {"outcome": "failed", "fingerprint": "f{}".format(n)},
                        max_retries=2)
        self.assertEqual(result.outcome, "retries")


if __name__ == "__main__":
    unittest.main()
