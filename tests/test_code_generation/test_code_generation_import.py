import os.path
import unittest.mock
from importlib import reload

from labthings_fastapi import code_generation


def fail():
    """Raise an ImportError."""
    raise ImportError("Deliberately failed.")


def test_ruff_import():
    """Make sure our dependency on Ruff is only soft."""
    # ruff is a devdependency, so it should be found.
    assert os.path.isfile(code_generation.RUFF_BINARY)
    # mock find_ruff_bin so it's not found
    # NB we use unittest.mock so we can manually check
    # everything is reset after the patch is undone.
    # Note also that we mock `ruff.find_ruff_bin` to raise
    # the ImportError. However, the `import ruff` line is in
    # the same `try` block, so raising an ImportError there will
    # have the same effect, and be much easier to achieve!
    with unittest.mock.patch("ruff.find_ruff_bin") as mock:
        mock.side_effect = fail
        reload(code_generation)
        # If it's missing, it shouldn't fail, but the constant
        # should be None
        assert code_generation.RUFF_BINARY is None
    # after the patch is undone, check it's back to normal
    reload(code_generation)
    assert os.path.isfile(code_generation.RUFF_BINARY)
