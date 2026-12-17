"""MCD hardening (W-306): the demo runs green and the graph scales.

The benchmark is deliberately generous (a 1,000-node graph through the
scheduler, the views and the writer's simulation must take well under 30 s) -
it catches a quadratic blow-up, not a micro-regression.
"""
import time
import unittest

from herdr_team.mcd import demo as DEMO, graph as G, scheduler as S, views as VW, writer as WR
from support import TempState


class DemoTest(unittest.TestCase):
    def test_every_demo_step_passes(self):
        steps = DEMO.run()
        failed = [s for s in steps if s["result"] != "PASS"]
        self.assertEqual(failed, [], "the demo must be green: {}".format(failed))
        self.assertGreaterEqual(len(steps), 10)


class ScaleTest(unittest.TestCase):
    def test_a_thousand_node_graph_stays_fast(self):
        ts = TempState()
        self.addCleanup(ts.cleanup)
        writer = WR.Writer(ts.team)
        ops = []
        for i in range(1000):
            ops.append({"op": "add_node", "id": "n{}".format(i), "type": "task"})
            if i:
                ops.append({"op": "add_edge", "from": "n{}".format(i), "to": "n{}".format(i - 1)})
        started = time.time()
        writer.apply_batch(ops)
        elapsed_write = time.time() - started
        state = G.GraphStore(ts.team).state()
        started = time.time()
        S.dispatch_batch(state, wip=8)
        VW.metrics(state)
        VW.program_view(state)
        elapsed_read = time.time() - started
        self.assertLess(elapsed_write, 30, "a 1000-node batch took {:.1f}s".format(elapsed_write))
        self.assertLess(elapsed_read, 30, "the read views took {:.1f}s".format(elapsed_read))


if __name__ == "__main__":
    unittest.main()
