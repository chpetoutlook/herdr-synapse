"""The governed freeze lift (W-308): two seats, one audit row, the queue proceeds.

The fixture register is a temp file (never the real one), and the queue check is
the REAL reader script run with the fixture through FREEZE_REGISTER_FILE.
Every freeze call takes the fixture env - reading the real register by accident
must never happen (and did, once, in this file's first draft: read-only).
"""
import json
import os
import pathlib
import subprocess
import unittest

from support import TempState

from herdr_team import freeze as F

READER = pathlib.Path(r'C:\Users\LOU\Documents\GitHub\private\Tooling\git\code\safety\freeze_register.sh')
BASH = r'C:\Program Files\Git\bin\bash.exe'


class FreezeTests(unittest.TestCase):
    def setUp(self):
        self.ts = TempState()
        self.addCleanup(self.ts.cleanup)
        self.root = self.ts.team.root
        self.register = self.root / 'FREEZE-REGISTER.paths'
        self.mirror = self.root / 'FREEZE-REGISTER.paths.mirror'
        self.protected = self.root / 'archive-of-important-things'
        self.protected.mkdir()
        text = ('# a fixture register\n'
                'FILE|{}\n'
                'DIR|{}\n'
                'REF|refs/recovery/*\n'
                'STORE|{}/.git\n').format(self.register.as_posix(), self.protected.as_posix(), self.root.as_posix())
        self.register.write_text(text, encoding='utf-8')
        self.mirror.write_text(text, encoding='utf-8')
        self.env = {'FREEZE_REGISTER_FILE': str(self.register), 'FREEZE_REGISTER_MIRROR': str(self.mirror)}
        self.seat_a = {'name': 'alpha-lead', 'terminal_id': 'term_a'}
        self.seat_b = {'name': 'beta-manager', 'terminal_id': 'term_b'}

    def queue_check(self, path):
        """The REAL reader: rc 1 = protected, rc 0 = the queue proceeds."""
        env = dict(os.environ, **self.env)
        proc = subprocess.run([BASH, str(READER), 'check-path', str(path)],
                              capture_output=True, text=True, env=env, timeout=120)
        return proc.returncode

    def test_status_names_the_freeze_and_the_mirror(self):
        doc = F.status(self.env)
        self.assertEqual(doc['entries'], 4)
        self.assertEqual(doc['mirror'], 'in sync')
        self.assertEqual(sorted(e['kind'] for e in doc['safety_entries']), ['REF', 'STORE'])

    def test_one_seat_alone_cannot_lift(self):
        before = self.register.read_bytes()
        doc = F.request_lift(self.ts.team, self.seat_a, self.protected.as_posix(), 'archived and verified', self.env)
        self.assertIsNone(doc['verified_by'])
        self.assertEqual(self.register.read_bytes(), before, "a request changes nothing")
        self.assertEqual(self.queue_check(self.protected), 1, "still protected, the queue still refuses")

    def test_two_party_distinct_seats_lift_and_the_queue_proceeds(self):
        doc = F.request_lift(self.ts.team, self.seat_a, self.protected.as_posix(), 'archived and verified', self.env)
        done = F.verify_lift(self.ts.team, self.seat_b, doc['id'], self.env)
        self.assertEqual((done['requested_by'], done['verified_by']), ('alpha-lead', 'beta-manager'))
        self.assertNotIn(self.protected.as_posix(), self.register.read_text(encoding='utf-8'))
        self.assertNotIn(self.protected.as_posix(), self.mirror.read_text(encoding='utf-8'),
                         "the mirror is updated too, or every sweep refuses")
        self.assertEqual(self.queue_check(self.protected), 0, "the queue proceeds after the lift")

    def test_the_requester_cannot_verify_its_own_lift(self):
        doc = F.request_lift(self.ts.team, self.seat_a, self.protected.as_posix(), 'reason', self.env)
        with self.assertRaises(Exception) as caught:
            F.verify_lift(self.ts.team, dict(self.seat_a, name='alpha-lead-renamed'), doc['id'], self.env)
        self.assertEqual(getattr(caught.exception, 'code', ''), 'freeze_self_verify')

    def test_a_safety_hold_is_refused_to_two_seats(self):
        store_entry = self.root.as_posix() + '/.git'
        with self.assertRaises(Exception) as caught:
            F.request_lift(self.ts.team, self.seat_a, store_entry, 'reason', self.env)
        self.assertEqual(getattr(caught.exception, 'code', ''), 'freeze_safety_hold')

    def test_a_pattern_is_refused(self):
        with self.assertRaises(Exception) as caught:
            F.request_lift(self.ts.team, self.seat_a, 'refs/recovery/*', 'reason', self.env)
        self.assertEqual(getattr(caught.exception, 'code', ''), 'freeze_safety_hold')

    def test_the_operator_in_person_releases_a_safety_hold(self):
        doc = F.operator_release(self.ts.team, {'name': 'human', 'trusted_human': True}, 'refs/recovery/*',
                                 'incident closed', self.env)
        self.assertTrue(doc['operator'])
        self.assertNotIn('refs/recovery/*', self.register.read_text(encoding='utf-8'))
        with self.assertRaises(Exception) as caught:
            F.operator_release(self.ts.team, {'name': 'delegate', 'trusted_human': False}, 'FILE|x', 'reason', self.env)
        self.assertEqual(getattr(caught.exception, 'code', ''), 'freeze_operator_only')

    def test_an_unreadable_register_fails_closed(self):
        with self.assertRaises(Exception) as caught:
            F.read_register(self.root / 'absent.paths')
        self.assertEqual(getattr(caught.exception, 'code', ''), 'freeze_unreadable')


if __name__ == '__main__':
    unittest.main()
