"""The standing policy authorization (W-309).

One seat never authorizes; two party-distinct seats do; a safety action never;
the operator gate then proceeds with an audit row; a revocation restores the
refusal.
"""
import unittest

from support import TempState

from herdr_team import cmd_roster, identity, policy_authorization as P

SEAT_A = {'name': 'alpha-lead', 'terminal_id': 'term_a'}
SEAT_B = {'name': 'beta-manager', 'terminal_id': 'term_b'}


class RecordTests(unittest.TestCase):
    def setUp(self):
        self.ts = TempState()
        self.addCleanup(self.ts.cleanup)

    def authorize(self, action='create', path='the safe path'):
        doc = P.propose(self.ts.team, SEAT_A, action, path)
        return P.verify(self.ts.team, SEAT_B, doc['id'])

    def test_one_seat_alone_authorizes_nothing(self):
        P.propose(self.ts.team, SEAT_A, 'create', 'the safe path')
        self.assertIsNone(P.active(self.ts.team, 'create'))

    def test_two_party_distinct_seats_authorize(self):
        done = self.authorize()
        self.assertTrue(done['verified'])
        record = P.active(self.ts.team, 'create')
        self.assertEqual([s['name'] for s in record['seats']], ['alpha-lead', 'beta-manager'])

    def test_the_proposer_cannot_verify_its_own_record(self):
        doc = P.propose(self.ts.team, SEAT_A, 'create', 'the safe path')
        with self.assertRaises(Exception) as caught:
            P.verify(self.ts.team, dict(SEAT_A, name='alpha-lead-renamed'), doc['id'])
        self.assertEqual(getattr(caught.exception, 'code', ''), 'policy_self_verify')

    def test_a_safety_action_is_refused_at_proposal(self):
        for action in ('operator grant', 'superuser designate', 'freeze release', 'charter set'):
            with self.assertRaises(Exception) as caught:
                P.propose(self.ts.team, SEAT_A, action, 'path')
            self.assertEqual(getattr(caught.exception, 'code', ''), 'policy_safety_action', action)

    def test_active_never_returns_a_safety_record(self):
        # even if a record existed on disk, the reader refuses it
        path = P.records_path(self.ts.team)
        path.write_text('{"id": "x", "action": "freeze release", "verified": true, "revoked": false, "seats": [{"name": "a", "principal": "t1"}, {"name": "b", "principal": "t2"}]}\n', encoding='utf-8')
        self.assertIsNone(P.active(self.ts.team, 'freeze release'))

    def test_a_revocation_restores_the_refusal(self):
        done = self.authorize()
        self.assertIsNotNone(P.active(self.ts.team, 'create'))
        P.revoke(self.ts.team, SEAT_B, done['id'])
        self.assertIsNone(P.active(self.ts.team, 'create'))


class GateTests(unittest.TestCase):
    def setUp(self):
        self.ts = TempState()
        self.addCleanup(self.ts.cleanup)
        self.member = identity.Author('alpha-worker', 'claude', identity.VIA_CLI, True,
                                     terminal_id='term_w1', team='alpha')

    def test_the_gate_refuses_then_proceeds_with_an_audit_row(self):
        with self.assertRaises(Exception):
            cmd_roster._human_only(self.ts.layout, 'alpha', self.member, 'create')
        doc = P.propose(self.ts.team, {'name': 'alpha-lead', 'terminal_id': 'term_a'}, 'create', 'the safe path')
        P.verify(self.ts.team, {'name': 'beta-manager', 'terminal_id': 'term_b'}, doc['id'])
        cmd_roster._human_only(self.ts.layout, 'alpha', self.member, 'create')  # no raise
        rows = [line for line in (self.ts.team.audit_jsonl).read_text(encoding='utf-8').splitlines()
                if '"policy_authorized"' in line]
        self.assertEqual(len(rows), 1)
        self.assertIn('alpha-lead', rows[0])
        self.assertIn('beta-manager', rows[0])

    def test_an_unauthorized_action_is_still_refused(self):
        with self.assertRaises(Exception):
            cmd_roster._human_only(self.ts.layout, 'alpha', self.member, 'dissolve')


if __name__ == '__main__':
    unittest.main()
