"""The launchers refuse an UNSAFE double quote, and pass a safe one through (W-13).

A double-quote character in an argument can be stripped by the Windows
command line before the CLI sees it, so the text would arrive altered - the
reviewer measured it: a post whose body carried a quote lost it, and the
options after it were lost too, silently. The launcher is the only place
that can still see the raw argument, so it refuses the unsafe shapes there,
loudly, naming the character and the argument index.

THE RULE, the same rule in both twins: an argument is SAFE when it carries
no double-quote character at all, or when it is exactly ONE well-formed bare
outer pair over the whole value - the first character is a quote, the last
character is a quote, and the text between them carries no quote. Anything
else is refused.

Why the pair is safe, measured: a two-word body in one bare outer pair
arrives at the CLI INTACT - the C runtime strips the pair as a unit - so
refusing it would break every multi-word text a shell passes, which is how
every program passes one. The lead was blocked for half an hour by a guard
that refused it (2026-10-21). The hazard is a quote that is NOT a
whole-value pair: the runtime drops it and the text arrives changed.

Each test drives a launcher THE WAY ITS HOST DELIVERS IT, because the hosts
parse differently and a list-splat escapes quotes exactly the way the guard
does not expect:

* the .cmd is driven through a temporary .cmd that carries the raw command
  line, so the launcher sees what a caller's shell wrote;
* the .ps1 is driven through a temporary .ps1 that passes each value as a
  PowerShell literal, and the values are the ones cmd's own tokenizer
  produced for the same line - so the two twins are compared on the SAME
  arguments.

Two shapes are NOT guard cases and are asserted as such: a lone quote and a
quote in the middle of a word make cmd.exe refuse the LINE itself, with
"The syntax of the command is incorrect", before the launcher is entered.

A NEWLINE is not refused here: cmd.exe consumes it before the launcher is
entered, so the launcher cannot see it - that guard belongs at the caller. A
single quote and an unquoted parenthesis were measured harmless, and the
launchers must not refuse them.
"""
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

PLUGIN_ROOT = Path(__file__).resolve().parent.parent
CMD_LAUNCHER = PLUGIN_ROOT / "bin" / "herdr-synapse.cmd"
PS1_LAUNCHER = PLUGIN_ROOT / "bin" / "herdr-synapse.ps1"

#: Each shape is the raw line a cmd caller types, the values cmd's own
#: tokenizer produced for it (the .ps1 is handed the same ones), and the
#: verdict both twins must give.
SHAPES = [
    {
        "name": "a plain body",
        "line": "teams plain body",
        "args": ["teams", "plain", "body"],
        "verdict": "allow",
        "index": None,
    },
    {
        "name": "a body in one bare outer pair",
        "line": 'teams "hello world"',
        "args": ["teams", '"hello world"'],
        "verdict": "allow",
        "index": None,
    },
    {
        "name": "a body with an embedded quote",
        "line": 'teams "he said "hi" to me"',
        "args": ["teams", '"he said "hi" to me"'],
        "verdict": "refuse",
        "index": 2,
    },
    {
        "name": "an escaped quote",
        "line": 'teams he said \\"hi\\" to me',
        "args": ["teams", "he", "said", '\\"hi\\"', "to", "me"],
        "verdict": "refuse",
        "index": 4,
    },
    {
        "name": "a single quote",
        "line": "teams it's here",
        "args": ["teams", "it's", "here"],
        "verdict": "allow",
        "index": None,
    },
    {
        "name": "an unquoted parenthesis",
        "line": "teams a (b) c",
        "args": ["teams", "a", "(b)", "c"],
        "verdict": "allow",
        "index": None,
    },
]

#: lines cmd.exe refuses ITSELF, before the launcher is entered
CMD_LINE_ERRORS = [
    ("a lone quote", 'teams "'),
    ("a quote in the middle of a word", 'teams he said"hi to me'),
]


def _launchers():
    if os.name != "nt":
        return []
    return [p for p in (CMD_LAUNCHER, PS1_LAUNCHER) if p.is_file()]


def _ps1_literal(value):
    """A PowerShell literal for a value (a single quote is doubled)."""
    return "'" + value.replace("'", "''") + "'"


def _run_cmd(line):
    """The .cmd the way a caller's shell runs it: through cmd /c, raw line."""
    with tempfile.TemporaryDirectory() as tmp:
        script = Path(tmp) / "call.cmd"
        script.write_text('@echo off\r\n"{0}" {1}\r\n'.format(CMD_LAUNCHER, line),
                          encoding="ascii", newline="")
        return subprocess.run(["cmd", "/c", str(script)], capture_output=True, text=True, timeout=180)


def _run_ps1(args):
    """The .ps1 the way a PowerShell caller runs it: each value a literal."""
    with tempfile.TemporaryDirectory() as tmp:
        script = Path(tmp) / "call.ps1"
        call = " ".join(_ps1_literal(a) for a in args)
        script.write_text('& "{0}" {1}\r\n'.format(PS1_LAUNCHER, call),
                          encoding="utf-8", newline="")
        return subprocess.run(["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(script)],
                              capture_output=True, text=True, timeout=180)


def _unsafe_body(marker):
    """A raw argument value carrying a quote and an ampersand.

    It is not a well-formed bare pair, so the guard must refuse it, and the
    text behind the ampersand would run as a command if the guard expanded
    the value into an executable context.
    """
    return '"{0}"'.format('x & echo PWNED > {0}""'.format(marker))


def _verdict(out):
    """(verdict, argument_index) from a launcher's output."""
    err = (out.stderr or "").strip()
    if "unsafe_argument" not in err:
        return "allow", None
    for line in err.splitlines():
        line = line.strip()
        if line.startswith("{"):
            try:
                payload = json.loads(line)
            except ValueError:
                return "refuse", None
            return "refuse", payload.get("argument_index")
    return "refuse", None


class DoubleQuoteGuardTests(unittest.TestCase):
    def test_each_shape_gets_its_verdict_from_the_cmd(self):
        launchers = _launchers()
        if not launchers:
            self.skipTest("the Windows launchers do not exist on this platform")
        for shape in SHAPES:
            with self.subTest(shape=shape["name"]):
                verdict, index = _verdict(_run_cmd(shape["line"]))
                self.assertEqual(verdict, shape["verdict"], "the .cmd must {} {}".format(
                    shape["verdict"], shape["name"]))
                if shape["index"] is not None:
                    self.assertEqual(index, shape["index"], "the .cmd must name the argument index")

    def test_each_shape_gets_its_verdict_from_the_ps1(self):
        launchers = _launchers()
        if not launchers:
            self.skipTest("the Windows launchers do not exist on this platform")
        for shape in SHAPES:
            with self.subTest(shape=shape["name"]):
                verdict, index = _verdict(_run_ps1(shape["args"]))
                self.assertEqual(verdict, shape["verdict"], "the .ps1 must {} {}".format(
                    shape["verdict"], shape["name"]))
                if shape["index"] is not None:
                    self.assertEqual(index, shape["index"], "the .ps1 must name the argument index")

    def test_both_launchers_give_the_same_verdict_and_index(self):
        launchers = _launchers()
        if not launchers:
            self.skipTest("the Windows launchers do not exist on this platform")
        for shape in SHAPES:
            with self.subTest(shape=shape["name"]):
                cmd_verdict, cmd_index = _verdict(_run_cmd(shape["line"]))
                ps1_verdict, ps1_index = _verdict(_run_ps1(shape["args"]))
                self.assertEqual(cmd_verdict, ps1_verdict, "the launchers must agree on {}".format(shape["name"]))
                self.assertEqual(cmd_index, ps1_index, "the launchers must name the same index for {}".format(shape["name"]))

    def test_a_two_word_body_in_one_pair_arrives_intact(self):
        # the lead's measurement: a body of two words in one bare outer pair
        # must reach the CLI as ONE argument, with the text unchanged. The
        # body carries a double space, because the CLI joins the arguments it
        # did not recognise with one space - so two spaces in the echo can
        # only come from one argument that carried them.
        launchers = _launchers()
        if not launchers:
            self.skipTest("the Windows launchers do not exist on this platform")
        for label, runner in (("cmd", lambda: _run_cmd('teams "hello  world"')),
                              ("ps1", lambda: _run_ps1(["teams", "hello  world"]))):
            with self.subTest(launcher=label):
                out = runner()
                self.assertNotIn("unsafe_argument", out.stderr)
                self.assertIn("hello  world", (out.stderr or "") + (out.stdout or ""),
                              "the two-word body must arrive intact, as one argument")

    def test_the_index_counts_arguments_and_not_whitespace_tokens(self):
        # PowerShell hands the launcher a real argument array, so an argument
        # that contains a space shifts a whitespace-token count but not the
        # argument count: "a b" is argument 2, so the quoted argument is
        # argument 3, where a token count would answer 4.
        launchers = _launchers()
        if not launchers:
            self.skipTest("the Windows launchers do not exist on this platform")
        out = _run_ps1(["teams", "a b", 'c"d'])
        verdict, index = _verdict(out)
        self.assertEqual(verdict, "refuse")
        self.assertEqual(index, 3, "the index must be the argument index, not a token count")

    def test_an_exclamation_pair_is_not_rewritten_with_the_launchers_own_environment(self):
        # With delayed expansion on, cmd's delayed phase scans the whole
        # delegated line, so an exclamation pair in the body was replaced with
        # the LAUNCHER's own environment: !PATH! arrived as the launcher's
        # PATH - a substitution, not a truncation (W-13). The delegation runs
        # with the expansion off, so the body arrives as it was typed.
        launchers = _launchers()
        if not launchers:
            self.skipTest("the Windows launchers do not exist on this platform")
        body = "hello !PATH! world"
        for label, runner in (("cmd", lambda: _run_cmd('teams "%s"' % body)),
                              ("ps1", lambda: _run_ps1(["teams", body]))):
            with self.subTest(launcher=label):
                out = runner()
                self.assertNotIn("unsafe_argument", out.stderr)
                self.assertIn(body, (out.stderr or "") + (out.stdout or ""),
                              "the body must arrive intact, with its exclamation pair")

    def test_the_guard_does_not_expand_an_argument_into_an_executable_context(self):
        # The guard inspects an argument by expanding it into its own lines.
        # With the usual wrapper quotes the argument's own first quote closes
        # the wrapper, so a metacharacter behind it becomes a command
        # separator and the text after it runs as a command in the
        # launcher's context (W-13). The evidence is a controlled marker
        # that must NOT run: the body would create a file if the tail of it
        # were executed as a command. A test that only asserted the refusal
        # would pass on that behaviour, because the refusal happens too, so
        # this asserts the ABSENCE of the side effect.
        launchers = _launchers()
        if not launchers:
            self.skipTest("the Windows launchers do not exist on this platform")
        with tempfile.TemporaryDirectory() as tmp:
            for label, runner in (("cmd", lambda p: _run_cmd('teams "x & echo PWNED > {0}"'.format(p))),
                                  ("ps1", lambda p: _run_ps1(["teams", "x & echo PWNED > {0}".format(p)]))):
                with self.subTest(launcher=label):
                    marker = Path(tmp) / (label + ".txt")
                    out = runner(marker)
                    self.assertFalse(
                        marker.exists(),
                        "the argument text ran as a command in the launcher's context")
                    self.assertIn(
                        "echo PWNED",
                        (out.stderr or "") + (out.stdout or ""),
                        "the argument must reach the CLI intact, not be refused")

    def test_an_unsafe_argument_is_refused_without_executing_its_text(self):
        # W-26: the guard inspects an argument by expanding it into its own
        # lines, and that expansion was an execution path - a quote in the
        # argument closed the wrapper the capture was written in, so the text
        # behind an ampersand ran as a command, and only then did the guard
        # refuse. The refusal keeps its error and its index; the side effect
        # must be gone, and the refused argument must not appear in the
        # output at all.
        launchers = _launchers()
        if not launchers:
            self.skipTest("the Windows launchers do not exist on this platform")
        with tempfile.TemporaryDirectory() as tmp:
            for label, runner in (
                    ("cmd", lambda p: _run_cmd("teams " + _unsafe_body(p))),
                    ("ps1", lambda p: _run_ps1(["teams", _unsafe_body(p)]))):
                with self.subTest(launcher=label):
                    marker = Path(tmp) / (label + "-unsafe.txt")
                    out = runner(marker)
                    verdict, index = _verdict(out)
                    self.assertEqual(verdict, "refuse")
                    self.assertEqual(index, 2)
                    self.assertFalse(
                        marker.exists(),
                        "the argument text ran as a command in the launcher's context")
                    self.assertNotIn(
                        "echo PWNED",
                        (out.stderr or "") + (out.stdout or ""),
                        "a refused argument must not appear in the output")

    def test_the_capture_is_written_without_wrapper_quotes(self):
        # The invariant the port doc records beside the rule: the guard's
        # capture must not wrap the argument in quotes of its own. With them,
        # the argument's first quote closes the wrapper, a metacharacter
        # behind it becomes a command separator, and the text after it runs
        # as a command in the launcher's context - before the guard refuses
        # it, so the refusal never made it safe (W-26). This is the one line
        # whose removal would let the class back in.
        if not CMD_LAUNCHER.is_file():
            self.skipTest("the Windows launchers do not exist on this platform")
        text = CMD_LAUNCHER.read_text(encoding="utf-8", errors="replace")
        self.assertIn("\nset HERDR_CUR=%1\n", text.replace("\r\n", "\n"),
                      "the capture must stay unwrapped")
        self.assertNotIn('set "HERDR_CUR=%1"', text,
                         "the capture must not wrap the argument in quotes")

    def test_a_line_cmd_itself_refuses_never_reaches_the_cli(self):
        # cmd.exe refuses these lines itself, before the launcher is entered:
        # the guard is not what stops them, and the CLI must not run.
        launchers = _launchers()
        if not launchers:
            self.skipTest("the Windows launchers do not exist on this platform")
        for name, line in CMD_LINE_ERRORS:
            with self.subTest(shape=name):
                out = _run_cmd(line)
                self.assertNotEqual(out.returncode, 0, "the command must fail")
                self.assertNotIn("unsafe_argument", out.stderr)
                self.assertNotIn("unrecognized arguments", out.stderr,
                                 "the CLI must not have run")

    def test_a_long_body_without_a_quote_reaches_the_cli_intact(self):
        launchers = _launchers()
        if not launchers:
            self.skipTest("the Windows launchers do not exist on this platform")
        body = "x" * 1800
        for label, argv in (("cmd", [str(CMD_LAUNCHER), "teams", body]),
                            ("ps1", ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass",
                                     "-File", str(PS1_LAUNCHER), "teams", body])):
            with self.subTest(launcher=label):
                out = subprocess.run(argv, capture_output=True, text=True, timeout=180)
                self.assertNotIn("unsafe_argument", out.stderr)
                self.assertIn(body, out.stderr, "the long body must arrive intact")

    def test_a_long_argument_list_still_names_the_unsafe_argument(self):
        """A long argument list must not break the guard (W-28).

        More than sixteen arguments used to be more than cmd.exe's setlocal
        limit, so the launcher died on the way to the argument it meant to
        name - and it named the index as the literal text !HERDR_ARG_INDEX!.
        The refusal has to name WHICH argument is unsafe, however many
        arguments came before it, and it has to be the launcher's own JSON.
        """
        launchers = _launchers()
        if not launchers:
            self.skipTest("the Windows launchers do not exist on this platform")
        safe = ["teams"] + ["arg%d" % i for i in range(20)]
        unsafe = '\\"hi\\"'
        expected = len(safe) + 1
        for label, out in (("cmd", _run_cmd("teams " + " ".join(safe[1:]) + " " + unsafe)),
                           ("ps1", _run_ps1(safe + [unsafe]))):
            with self.subTest(launcher=label):
                self.assertNotIn("Maximum setlocal recursion level reached", out.stderr,
                                  "cmd.exe's setlocal limit was reached: the guard leaked scopes")
                self.assertNotIn("!HERDR_ARG_INDEX!", out.stderr,
                                 "the index must be named, not left as literal text")
                verdict, index = _verdict(out)
                self.assertEqual(verdict, "refuse", "the unsafe argument must be refused")
                self.assertEqual(index, expected,
                                 "the refusal must name argument %d" % expected)

    def test_a_long_argument_list_of_safe_arguments_reaches_the_cli(self):
        """The guard must let a long list of SAFE arguments through (W-28).

        The refusal is the guard's job; everything else is the CLI's. A long
        list of safe arguments has to arrive at the CLI, which answers with
        its own usage error - not with the guard's refusal.
        """
        launchers = _launchers()
        if not launchers:
            self.skipTest("the Windows launchers do not exist on this platform")
        safe = ["teams"] + ["arg%d" % i for i in range(20)]
        for label, out in (("cmd", _run_cmd("teams " + " ".join(safe[1:]))),
                           ("ps1", _run_ps1(safe))):
            with self.subTest(launcher=label):
                self.assertNotIn("Maximum setlocal recursion level reached", out.stderr)
                self.assertNotIn("unsafe_argument", out.stderr,
                                 "a safe argument list must not be refused")
                self.assertIn("unrecognized arguments", out.stderr,
                              "the CLI must have run and answered for itself")


if __name__ == "__main__":  # pragma: no cover - manual probe
    sys.exit(unittest.main())
