"""Keep the suite independent of the developer's shell and cache.

``LINUXDO_SITE`` is a supported runtime setting (README, "Choosing the site"), so
a shell that exports it would otherwise run the suite against a different tool
surface and fail ``test_server.py``. The cache directory is redirected as well, so
a real clearance is never read while testing.
"""

from __future__ import annotations

import os
import shutil
import tempfile
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    import pytest

os.environ.pop("LINUXDO_SITE", None)
_TEST_CACHE = tempfile.mkdtemp(prefix="linuxdo-mcp-tests-")
os.environ["LINUXDO_CACHE_DIR"] = _TEST_CACHE


def pytest_sessionfinish(session: pytest.Session, exitstatus: int) -> None:
    shutil.rmtree(_TEST_CACHE, ignore_errors=True)
