"""Backwards-compatible entrypoint for `python server.py`."""

import sys
from pathlib import Path

_SRC = Path(__file__).resolve().parent / "src"
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))

from agy_lens.server import run_mcp_server  # noqa: E402

if __name__ == "__main__":
    run_mcp_server()
