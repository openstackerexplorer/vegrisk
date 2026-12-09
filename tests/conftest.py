import os
import sys
import tempfile
from pathlib import Path

import pytest

# Isolate test data from the real data directory before vegrisk is imported.
_TMP = tempfile.mkdtemp(prefix="vegrisk-test-")
os.environ["VEGRISK_DATA_DIR"] = _TMP
os.environ["VEGRISK_DB"] = str(Path(_TMP) / "test.db")
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))


@pytest.fixture(scope="session")
def demo_con():
    """A database with the full synthetic demo built once for the session (~30 s)."""
    from vegrisk.cli import bootstrap_demo
    from vegrisk.db import get_con

    con = get_con()
    bootstrap_demo(con, verbose=False)
    return con
