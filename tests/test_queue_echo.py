"""Queue echo boundary (A-3a / A-4): pin ``sanitize.echo_rejected`` for the prompt queue.

The prompt queue must refuse text that would echo a nudge, a briefing or a probe
back into a pane. That predicate already exists in ``herdr_team.sanitize``
(``is_marker_text``, aliased ``echo_rejected`` after the exit-4 error code) and is
what ``cmd_board`` itself uses at its post and task call sites. This file pins its
behaviour so a future change to the marker grammar cannot silently widen or narrow
what the queue accepts, and records the queue-side contract: the check runs on
*sanitized* text and its error code is ``echo_rejected``.

Nothing here re-implements the predicate. A duplicate marker grammar would be the
defect this test exists to prevent.
"""
from __future__ import annotations

import unittest

from herdr_team import sanitize


class MarkerPrefix(unittest.TestCase):
    def test_leading_marker_is_echo(self):
        self.assertTrue(sanitize.echo_rejected("[herdr-team] status?"))
        self.assertTrue(sanitize.is_marker_text("[herdr-team nudge] wake up"))

    def test_marker_after_horizontal_space_is_echo(self):
        # The predicate lstrips before comparing, so a leading tab is not an escape.
        self.assertTrue(sanitize.echo_rejected("\t  [herdr-team] sneaky"))

    def test_marker_with_leading_newline_is_not_stripped(self):
        # lstrips() removes whitespace including newlines; record the real behaviour
        # rather than an assumption: a newline-led marker IS caught.
        self.assertTrue(sanitize.echo_rejected("\n[herdr-team] sneaky"))


class Nonce(unittest.TestCase):
    def test_bracketed_nonce_anywhere_is_echo(self):
        for text in ("please continue [n1]", "a [n17] b", "answer [n0042] now"):
            with self.subTest(text=text):
                self.assertTrue(sanitize.echo_rejected(text))

    def test_non_numeric_or_unbracketed_nonce_is_clean(self):
        for text in ("[n] no digits", "[n-1] signed", "n12 bare", "[N12] uppercase list"):
            with self.subTest(text=text):
                self.assertFalse(sanitize.echo_rejected(text),
                                 "{} must not be read as a nonce".format(text))


class OrdinaryPrompt(unittest.TestCase):
    def test_plain_prompt_is_clean(self):
        text = "Run the acceptance suite and report the failing rows."
        self.assertFalse(sanitize.echo_rejected(text))

    def test_marker_word_without_bracket_prefix_is_clean(self):
        # "herdr-team" embedded mid-sentence (no leading bracket) is not the marker.
        self.assertFalse(sanitize.echo_rejected("the herdr-team board is fixed"))

    def test_non_str_is_clean(self):
        for value in (None, 42, b"[herdr-team]"):
            with self.subTest(value=value):
                self.assertFalse(sanitize.echo_rejected(value))


class QueueBoundaryContract(unittest.TestCase):
    def test_alias_is_same_predicate(self):
        # The queue calls echo_rejected(); it must never diverge from is_marker_text().
        for text in ("[herdr-team x]", "hi [n3]", "clean prompt", "[n] x", ""):
            with self.subTest(text=text):
                self.assertEqual(sanitize.echo_rejected(text), sanitize.is_marker_text(text))

    def test_error_code_name_is_echo_rejected(self):
        # The board's EXIT_ECHO_REJECTED error code is the queue's too; the caller
        # raises HerdrTeamError("echo_rejected", ...). Pin the code literal.
        from herdr_team.errors import EXIT_ECHO_REJECTED
        self.assertEqual(EXIT_ECHO_REJECTED, 4)


if __name__ == "__main__":
    unittest.main()
