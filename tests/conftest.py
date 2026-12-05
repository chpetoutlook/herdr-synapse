"""Report what this machine can do, so a skip is never mistaken for a pass.

The reviewer's W-9 finding: the suite was green only where the privilege
exists. A test that skips because symlink creation needs a privilege must be
distinguishable from a test that really ran - so the answer is in the pytest
header, in front of every run, on every machine.
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from support import symlink_privilege  # noqa: E402


def pytest_report_header(config):
    available, reason = symlink_privilege()
    if available:
        return "herdr-synapse suite: symlink creation is AVAILABLE - the symlink tests really ran"
    return ("herdr-synapse suite: symlink creation is UNAVAILABLE ({}); the symlink tests "
            "SKIP with that reason - a skip here is not a pass".format(reason))
