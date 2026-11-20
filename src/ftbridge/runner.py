"""Serve the API next to an engine."""
from __future__ import annotations

import threading
import time

import uvicorn

from .api import create_app
from .bridge import Bridge


def serve_in_thread(bridge: Bridge, *, username: str, password: str, host: str = "127.0.0.1", port: int = 8080,
                    jwt_secret: str | None = None, ws_token: str | None = None, cors_origins: list | None = None,
                    ui_dir: str | None = None, log_level: str = "warning") -> uvicorn.Server:
    """Start the API (and FreqUI, if `ui_dir` holds a bundle) in a daemon thread. Returns the server;
    set `server.should_exit = True` to stop it.  The API never touches engine objects, only the bridge."""
    app = create_app(bridge, username=username, password=password, jwt_secret=jwt_secret, ws_token=ws_token,
                     cors_origins=cors_origins, ui_dir=ui_dir)
    server = uvicorn.Server(uvicorn.Config(app, host=host, port=port, log_level=log_level))
    threading.Thread(target=server.run, name="ftbridge-api", daemon=True).start()
    return server


def run_with_api(node, bridge: Bridge, **api) -> None:
    """Run a NautilusTrader LiveNode on the calling thread with the API beside it.

    The node is started with `run()`, not `run_async()`: NautilusTrader refuses a database-backed
    cache (Redis / Postgres) on a hosted event loop, and `run()` also handles the stop signals."""
    server = serve_in_thread(bridge, **api)
    try:
        node.run()
    finally:
        server.should_exit = True
        time.sleep(1.0)
