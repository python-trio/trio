from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest

import trio

_src_dir = Path(trio.__file__).resolve().parent.parent


@pytest.mark.skipif(
    sys.platform != "win32", reason="only Windows imports asyncio.windows_utils"
)
def test_importing_trio_does_not_import_asyncio() -> None:
    # trio needs asyncio.windows_utils.pipe() to build subprocess pipes, but
    # importing that submodule executes asyncio/__init__.py, so the whole
    # asyncio package used to be pulled in by a plain ``import trio``. It is
    # imported lazily now, so check in a fresh interpreter that importing trio
    # leaves asyncio alone.
    code = (
        "import sys\n"
        f"sys.path.insert(0, {str(_src_dir)!r})\n"
        "import trio\n"
        "print('asyncio' in sys.modules)\n"
    )
    result = subprocess.run(
        [sys.executable, "-c", code],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "False", result.stderr
