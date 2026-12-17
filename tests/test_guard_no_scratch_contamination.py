"""Guard against scratch file contamination at repo root.

This test runs early in the pytest session (via conftest import order) and asserts
IDENTITY of critical module functions, not behaviour. Behavioural assertions pass
whenever fabricated state happens to look plausible - that is exactly how the
contamination hid.

The failure mode: pytest imports any `test_*.py` file at repo root during collection,
even if it defines no tests. Module-level side effects in such files poison the
session. A bare `pytest` from repo root is contaminated; `pytest tests\` is not.
"""

import inspect
import os
import sys

import pytest

# Ensure we import from the actual source tree, not any contaminated namespace
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from herdr_team import work as W
from herdr_team import work_store as WS


def _is_test_file(path: str) -> bool:
    """Return True if path appears to be a test file (test_*.py at repo root or in tests/)."""
    if not path:
        return False
    fname = os.path.basename(path)
    return fname.startswith("test_") and fname.endswith(".py")


class TestGuardNoScratchContamination:
    """Identity-based guards that must pass before any other test runs."""

    def test_w_load_is_original_function(self):
        """W.load must be the original function from herdr_team.work, not a lambda from a test file."""
        src_file = inspect.getsourcefile(W.load)
        assert src_file is not None, "W.load has no source file (built-in?)"
        assert not _is_test_file(src_file), (
            f"W.load has been replaced: inspect.getsourcefile(W.load) = {src_file!r}. "
            f"This indicates a test_*.py file at repo root patched W.load at module level. "
            f"Move or remove the offending file."
        )

    def test_beads_store_available_is_original_method(self):
        """BeadsWorkStore.available must be the original method, not a lambda."""
        # Check the class method directly
        qualname = WS.BeadsWorkStore.available.__qualname__
        assert "lambda" not in qualname.lower(), (
            f"BeadsWorkStore.available has been replaced by a lambda: __qualname__ = {qualname!r}. "
            f"This indicates a test_*.py file at repo root patched it at module level. "
            f"Move or remove the offending file."
        )
        # Also verify it's the real method from the class definition
        assert qualname == "BeadsWorkStore.available", (
            f"BeadsWorkStore.available.__qualname__ = {qualname!r}, expected 'BeadsWorkStore.available'. "
            f"The method has been monkey-patched."
        )

if __name__ == "__main__":
    # Allow running standalone for quick verification
    pytest.main([__file__, "-v"])