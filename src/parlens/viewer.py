"""Starts the live viewer: in the background of a bridge, or as `parlens viewer`.

The log it shows is in chat_store.py, its web server in viewer_http.py, its page in web/.
"""

from __future__ import annotations

import logging
import sys
import threading
import time
from typing import Any

from .chat_store import ViewerStore
from .config import ConfigError
from .viewer_http import _BridgeHTTPServer, _ViewerHandler

log = logging.getLogger("parlens.viewer")

# After handing the port to the service, a bridge waits this long before trying to take it back.
YIELD_HOLD_S = 15.0


def start_viewer_in_background(
    store: ViewerStore,
    host: str = "127.0.0.1",
    port: int = 8765,
    runner: Any = None,
    npm_mgr: Any = None,
    room_mgr: Any = None,
    retry_s: float = 0,
    token: str | None = None,
) -> _BridgeHTTPServer | None:
    """Start the live viewer in a daemon thread.

    With `retry_s`, a bridge keeps watching the port: it takes the viewer over whenever the
    port is free (the previous owner exited), and gives it up when the Parlens service asks
    for it (POST /api/yield), then keeps watching so it can come back if the service stops.
    """
    current: dict[str, Any] = {"server": None, "hold_until": 0.0}

    def _yield(server: _BridgeHTTPServer) -> None:
        def _stop() -> None:
            server.shutdown()
            server.server_close()
            log.info("live viewer handed over to the Parlens service")
        if current["server"] is server:
            current["server"] = None
        # Leave the freed port to the service that asked for it; come back only if it's gone.
        current["hold_until"] = time.monotonic() + YIELD_HOLD_S
        server.begin_close()
        threading.Thread(target=_stop, name="parlens-viewer-yield", daemon=True).start()

    def _try_start() -> _BridgeHTTPServer | None:
        try:
            server = _BridgeHTTPServer(
                (host, port),
                _ViewerHandler,
                store=store,
                runner=runner,
                npm_mgr=npm_mgr,
                room_mgr=room_mgr,
                token=token,
            )
        except OSError:
            return None
        server.on_yield = lambda: _yield(server)
        current["server"] = server
        threading.Thread(target=server.serve_forever, name="parlens-viewer", daemon=True).start()
        log.info("live viewer started: http://%s:%s", host, port)
        return server

    server = _try_start()
    if retry_s > 0:
        if server is None:
            log.info("viewer port %s:%s is in use; will take over when it frees up", host, port)

        def _watch() -> None:
            while True:
                time.sleep(retry_s)
                if current["server"] is None and time.monotonic() >= current["hold_until"]:
                    _try_start()

        threading.Thread(target=_watch, name="parlens-viewer-watch", daemon=True).start()
    return server


def run_standalone_viewer(
    open_browser: bool = False,
    host: str | None = None,
    port: int | None = None,
) -> None:
    """`parlens viewer` / parlens-viewer: the Parlens service, in this console."""
    from .service import run_service

    run_service(open_browser=open_browser, host=host, port=port, console=True)


def main() -> None:
    try:
        run_standalone_viewer(open_browser="--open" in sys.argv)
    except ConfigError as e:
        raise SystemExit(str(e)) from None


if __name__ == "__main__":
    main()
