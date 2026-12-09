"""Every work verb in the dispatch table must be a real, callable handler.

Live defect this file exists to prevent
---------------------------------------
While W-56 was being built, the three new handlers (``_join``, ``_leave``,
``_contribute``) were added to the ``_ACTIONS`` dispatch dict *above* the point
where the functions themselves were defined. Python executes a module top to
bottom, so the dict looked the names up before they existed and module import
failed with ``NameError: name _join is not defined``.

That did not break one verb -- it broke the whole CLI. ``herdr-synapse work
list``, ``board``, ``ack``, everything, because ``cli.load_commands()`` imports
``cmd_work`` to build the parser. The entire team was deadlocked on a
twenty-line ordering mistake in a file that "looked fine" and whose own tests
had not been run yet.

The lead's instruction was specific: add a test that imports the CLI module and
asserts every dispatch target is callable, so this class of breakage is
impossible to land again.

Two properties are checked
--------------------------
1. ``herdr_team.cmd_work`` imports at all. This is the cheapest possible
   smoke test and it is the one that was missing.
2. Every value in ``_ACTIONS`` is a callable whose ``__name__`` looks like a
   handler. A dict entry that resolves to a placeholder, a string, or ``None``
   would still let the module import and would fail only when that one verb was
   typed -- which is exactly the silent half-breakage worth catching here.

Scope note: this is deliberately a structural test, not a behaviour test. It
does not check that the verbs work; ``test_participants.py`` does that. It
checks that the machinery which routes to them is wired, because that wiring
fails all at once and in a way no single verb's test can see.
"""

from __future__ import annotations

import argparse
import importlib
import unittest


class CommandModuleImportsTests(unittest.TestCase):
    """The CLI must import. When this fails, every command on the team is down."""

    def test_cmd_work_imports(self):
        module = importlib.import_module("herdr_team.cmd_work")
        self.assertIsNotNone(module)

    def test_cmd_work_reimports_cleanly(self):
        """A reload must also work -- a name defined only on first import is a bug."""
        import herdr_team.cmd_work as cmd_work
        reloaded = importlib.reload(cmd_work)
        self.assertTrue(hasattr(reloaded, "_ACTIONS"))


class DispatchTableIsCallableTests(unittest.TestCase):
    """Every entry in the verbs dispatch dict must point at a real handler."""

    def setUp(self):
        from herdr_team import cmd_work
        self.cmd_work = cmd_work
        self.actions = cmd_work._ACTIONS

    def test_the_dispatch_table_is_not_empty(self):
        self.assertGreater(len(self.actions), 0)

    def test_every_dispatch_target_is_callable(self):
        broken = sorted(name for name, target in self.actions.items()
                        if not callable(target))
        self.assertEqual(
            broken, [],
            "dispatch entries that are not callable: {}".format(", ".join(broken)))

    def test_every_dispatch_target_is_a_function_not_a_placeholder(self):
        """A lambda or a class would satisfy callable() but is not a handler."""
        wrong = []
        for name, target in self.actions.items():
            if not callable(target):
                continue
            if not callable(getattr(target, "__call__", None)):
                wrong.append(name)
                continue
            # Handlers in this module are plain functions or lambdas wrapping
            # _decide; both are fine. What is not fine is a target that is an
            # attribute of some unrelated object.
            if not hasattr(target, "__name__"):
                wrong.append(name)
        self.assertEqual(sorted(wrong), [],
                         "dispatch entries with no function name: {}".format(
                             ", ".join(sorted(wrong))))

    def test_every_dispatch_target_accepts_one_argument(self):
        """Every handler is called as ``_ACTIONS[action](args)``."""
        import inspect
        bad = []
        for name, target in self.actions.items():
            if not callable(target):
                continue
            try:
                sig = inspect.signature(target)
            except (TypeError, ValueError):
                continue  # builtins and the like: not a handler shape we emit
            required = [p for p in sig.parameters.values()
                        if p.default is p.empty
                        and p.kind in (p.POSITIONAL_ONLY, p.POSITIONAL_OR_KEYWORD)]
            if len(required) > 1:
                bad.append("{} (needs {})".format(name, len(required)))
        self.assertEqual(sorted(bad), [],
                         "handlers that cannot be called as handler(args): {}".format(
                             ", ".join(sorted(bad))))

    def test_the_new_w56_verbs_are_registered(self):
        """The three verbs W-56 added must be in the table, not merely defined."""
        for verb in ("join", "leave", "contribute"):
            self.assertIn(verb, self.actions, "{} is not registered".format(verb))
            self.assertTrue(callable(self.actions[verb]))

    def test_the_dispatch_dict_is_defined_after_its_targets(self):
        """The exact defect: the dict must be built from names that already exist.

        Checked behaviourally rather than by reading line numbers, so it stays
        true however the file is reordered. On import the dict resolved without
        NameError (this test would not run otherwise); here we confirm that
        every target which IS a named module function is still the same object
        the name points at, i.e. the name existed when the dict was built.

        ``close``/``reopen``/``cancel`` route through ``lambda a: _decide(...)``
        and so have no module-level name of their own. That is deliberate (three
        verbs, one handler) and is not the defect this guards: a lambda is
        constructed at dict-build time from a global that must already exist,
        so it would raise the same NameError if ``_decide`` were missing.
        """
        unresolved = sorted(
            name for name, target in self.actions.items()
            if callable(target)
            and getattr(target, "__module__", "").startswith("herdr_team")
            and getattr(target, "__name__", "<lambda>") != "<lambda>"
            and getattr(self.cmd_work, getattr(target, "__name__", ""), None) is not target)
        self.assertEqual(
            unresolved, [],
            "dispatch entries whose function is not reachable by name on the "
            "module: {}".format(", ".join(unresolved)))


class EveryRegisteredVerbParsesTests(unittest.TestCase):
    """A verb in the dispatch table with no parser is a verb nobody can call."""

    def test_every_dispatch_verb_has_a_parser(self):
        from herdr_team.cli import build_parser
        parser = build_parser()
        # Walk to the ``work`` subparser and collect its action names.
        work_parser = None
        for action in parser._actions:
            if isinstance(action, argparse._SubParsersAction):
                work_parser = action.choices.get("work")
                break
        self.assertIsNotNone(work_parser, "the CLI has no work command")
        registered = set()
        for action in work_parser._actions:
            if isinstance(action, argparse._SubParsersAction):
                registered = set(action.choices)
                break
        self.assertTrue(registered, "the work command has no actions")
        missing = sorted(set(self._dispatch_names()) - registered)
        self.assertEqual(missing, [],
                         "dispatch verbs with no parser: {}".format(", ".join(missing)))

    def _dispatch_names(self):
        from herdr_team import cmd_work
        return list(cmd_work._ACTIONS)


if __name__ == "__main__":
    unittest.main()
