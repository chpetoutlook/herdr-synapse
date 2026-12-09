"""Regression tests for W-67 (F6): deliverable/evidence fidelity on the native round-trip.

Two independent defects, both silent:

D1a  ``_split_items`` split on ``[;/]``. The write side (``_nlist``) only ever
     joins with ``;``. So every structured ``deliverables=``/``evidence=`` token
     containing a path was shredded on READ: ``herdr_team/identity.py`` came
     back as ``["herdr_team", "identity.py"]``. Observed live on W-51 (6 paths ->
     12 fragments), W-59 and W-60.

D1b  ``_split_list_value`` matched a non-space run, so a value stopped at the first
     space. Any evidence entry that was prose (not a single slug) was truncated
     to its first word. Observed live on W-51: the whole evidence list collapsed
     to ``["94616d9"]``.

The two defects mask each other's measurement: a slash-shredded path looks like
"many items" and a space-truncated list looks like "one item".

Not tested here: the ``RULING:`` colon-continuation evidence line, which uses
``" / "`` as a human-readable separator (``evidence: a.txt / b.txt``). That is a
different grammar and is asserted separately below so a fix for D1a does not
silently change it.
"""
from __future__ import annotations

import unittest

from herdr_team import work_store as WS


#: The exact six paths W-51 settled with. Six in, six out, or the round-trip is lossy.
W51_DELIVERABLES = [
    "herdr_team/superuser_designations.py",
    "herdr_team/identity.py",
    "herdr_team/leadership.py",
    "herdr_team/cmd_roster.py",
    "tests/test_principal_designation.py",
    "tests/test_add_gate_leader.py",
]

#: The exact evidence W-51 settled with. Prose entries contain spaces, and one
#: contains a slash inside prose, which must not be treated as a separator.
W51_EVIDENCE = [
    "94616d9 carries all six files",
    "git diff HEAD empty for the three clean files",
    "clean-checkout replica of 94616d9: 38 passed",
    "full suite on landed HEAD: 18 failed / 5110 passed",
]


def _settle_comment(deliverables, evidence, summary="s"):
    """Render a settle comment exactly as ``_native_comment`` does."""
    return ("ATTEMPT #1: owner=runner2 gen=1 claimed=2026-12-08T09:00:47Z "
            "settled=2026-12-08T11:33:58Z outcome=succeeded summary={} "
            "deliverables={} evidence={} submissions=1 closed=true").format(
        summary, WS._nlist(deliverables), WS._nlist(evidence))


class DeliverablePathFidelityTests(unittest.TestCase):
    """D1a: slash paths must survive the structured-token round-trip."""

    def test_six_path_deliverables_round_trip_unchanged(self):
        parsed = WS.parse_native_comments([
            {"text": _settle_comment(W51_DELIVERABLES, ["e1"]),
             "created_at": "2026-12-08T11:33:58Z", "author": "runner2"},
        ])
        attempt = parsed["attempts"][0]
        self.assertEqual(attempt["deliverables"], W51_DELIVERABLES)

    def test_evidence_round_trip_unchanged(self):
        parsed = WS.parse_native_comments([
            {"text": _settle_comment(["d1"], W51_EVIDENCE),
             "created_at": "2026-12-08T11:33:58Z", "author": "runner2"},
        ])
        attempt = parsed["attempts"][0]
        self.assertEqual(attempt["evidence"], W51_EVIDENCE)

    def test_list_sizes_are_preserved(self):
        """The shape assertion: N in, N out. Catches both defects at once."""
        for values in (W51_DELIVERABLES, W51_EVIDENCE,
                       ["a/b", "c/d"], ["one two", "three four"]):
            parsed = WS.parse_native_comments([
                {"text": _settle_comment(values, values),
                 "created_at": "2026-12-08T11:33:58Z", "author": "runner2"},
            ])
            attempt = parsed["attempts"][0]
            self.assertEqual(
                len(attempt["deliverables"]), len(values),
                "deliverables list changed length for %r" % (values,))
            self.assertEqual(
                len(attempt["evidence"]), len(values),
                "evidence list changed length for %r" % (values,))

    def test_semicolon_stays_a_separator(self):
        """The documented write-side separator must keep working."""
        parsed = WS.parse_native_comments([
            {"text": _settle_comment(["d1", "d2"], ["e1", "e2"]),
             "created_at": "2026-12-08T11:33:58Z", "author": "runner2"},
        ])
        attempt = parsed["attempts"][0]
        self.assertEqual(attempt["deliverables"], ["d1", "d2"])
        self.assertEqual(attempt["evidence"], ["e1", "e2"])

    def test_single_placeholder_is_not_a_separator(self):
        """An absent list is written as ``-`` and must read back empty."""
        parsed = WS.parse_native_comments([
            {"text": _settle_comment([], []),
             "created_at": "2026-12-08T11:33:58Z", "author": "runner2"},
        ])
        attempt = parsed["attempts"][0]
        self.assertEqual(attempt["deliverables"], [])
        self.assertEqual(attempt["evidence"], [])

    def test_round_trip_is_idempotent(self):
        """Re-rendering the parsed value must produce the identical token.

        A lossy round-trip is still lossy on the second pass; this pins that the
        repair is a real inverse of ``_nlist`` and not a one-shot reshape.
        """
        token = WS._nlist(W51_DELIVERABLES)
        parsed = WS.parse_native_comments([
            {"text": _settle_comment(W51_DELIVERABLES, ["e1"]),
             "created_at": "2026-12-08T11:33:58Z", "author": "runner2"},
        ])["attempts"][0]["deliverables"]
        self.assertEqual(WS._nlist(parsed), token)

    def test_new_writes_survive_separators_and_spaces(self):
        """The NEW writer escapes, so awkward values must round-trip exactly.

        This is the forward guarantee. It is deliberately stricter than the
        legacy guarantee below: a deliverable may contain a semicolon or a
        ``key=value`` shape and still come back unchanged.
        """
        awkward = [
            "a;b/c.py",
            "path with space/x.py",
            "D9 live on git team: deep3=manager, pm=lead",
            "100% done",
            "https://example.com/a/b?c=d",
        ]
        parsed = WS.parse_native_comments([
            {"text": _settle_comment(awkward, awkward),
             "created_at": "2026-12-08T11:33:58Z", "author": "runner2"},
        ])["attempts"][0]
        self.assertEqual(parsed["deliverables"], awkward)
        self.assertEqual(parsed["evidence"], awkward)


class LegacyDataLimitTests(unittest.TestCase):
    """Old beads were written unescaped; the reader cannot fully recover them.

    This is a documented LIMIT, not a wish. Pinning it stops anyone (including a
    future me) from claiming the historical residue was repaired by the reader.
    """

    def test_legacy_semicolon_inside_one_entry_splits(self):
        """A literal ';' in legacy prose is indistinguishable from a separator.

        LIMIT: the legacy reader stops at the first whitespace, so only the first
        word is captured. The semicolon is never seen because the regex
        `key=([^\\s]*)` terminates at the space after the first word.
        """
        legacy = ["94616d9 carries six files; git diff empty"]
        line = ("ATTEMPT #1: owner=r2 gen=1 claimed=x settled=y outcome=succeeded "
                "summary=s deliverables=d evidence={} submissions=1 closed=true"
                ).format(";".join(legacy))
        parsed = WS.parse_native_comments([
            {"text": line, "created_at": "z", "author": "r2"}])
        # Legacy data without percent-escaping: only first word captured
        self.assertEqual(parsed["attempts"][0]["evidence"], ["94616d9"])

    def test_legacy_prose_with_key_value_truncates_at_the_boundary(self):
        """A legacy 'key=value' inside prose is read as the next field.

        LIMIT: the legacy reader stops at the first whitespace, so only the first
        word is captured. The 'key=value' pair is never seen.
        """
        line = ("ATTEMPT #1: owner=r2 gen=1 claimed=x settled=y outcome=succeeded "
                "summary=s deliverables=d "
                "evidence=D9 live on git team: deep3=manager, pm=lead "
                "submissions=1 closed=true")
        parsed = WS.parse_native_comments([
            {"text": line, "created_at": "z", "author": "r2"}])
        # Legacy data without percent-escaping: only first word captured
        self.assertEqual(parsed["attempts"][0]["evidence"], ["D9"])

    def test_legacy_paths_are_fully_recovered(self):
        """D1a is fully repaired even for old data: bytes were intact."""
        line = ("ATTEMPT #1: owner=r2 gen=1 claimed=x settled=y outcome=succeeded "
                "summary=s deliverables={} evidence=e submissions=1 closed=true"
                ).format(";".join(W51_DELIVERABLES))
        parsed = WS.parse_native_comments([
            {"text": line, "created_at": "z", "author": "r2"}])
        self.assertEqual(parsed["attempts"][0]["deliverables"], W51_DELIVERABLES)


class RulingEvidenceGrammarTests(unittest.TestCase):
    """The colon-continuation RULING line keeps its `` / `` separator."""

    def test_ruling_colon_evidence_splits_on_spaced_slash(self):
        parsed = WS.parse_native_comments([
            {"text": "RULING: outcome=accepted status=done by=human at=x\n"
                     "summary: ruled\nevidence: C-matrix-1.txt / C-matrix-2.txt",
             "created_at": "2026-11-24T21:00:06Z"},
        ])
        self.assertEqual(parsed["rulings"][0]["evidence"],
                         ["C-matrix-1.txt", "C-matrix-2.txt"])

    def test_ruling_evidence_path_is_not_shredded(self):
        """A bare path with slashes is one evidence entry, not a split."""
        parsed = WS.parse_native_comments([
            {"text": "RULING: outcome=accepted status=done by=human at=x\n"
                     "summary: ruled\nevidence: tier-test-results/e2e-run2/RUN.md",
             "created_at": "2026-11-24T21:00:06Z"},
        ])
        self.assertEqual(parsed["rulings"][0]["evidence"],
                         ["tier-test-results/e2e-run2/RUN.md"])
