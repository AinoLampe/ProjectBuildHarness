"""Serves the settings page on this computer only, until Ctrl+C (PBH-23)."""

import secrets
import socket
import sys
import webbrowser
from collections.abc import Callable
from pathlib import Path

import uvicorn

from harness.core.errors import HarnessError
from harness.ui.app import create_app

HOST = "127.0.0.1"


def listen(port: int) -> socket.socket:
    """A listening socket on 127.0.0.1; port 0 picks a free one."""
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        if sys.platform != "win32":  # there it would let two servers share a port
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        sock.bind((HOST, port))
        sock.listen()
    except (OSError, OverflowError) as exc:
        sock.close()
        raise HarnessError(f"port {port} cannot be used: {exc}") from exc
    return sock


def serve(
    project: Path,
    *,
    port: int = 0,
    open_browser: bool = True,
    echo: Callable[[str], None] = print,
) -> None:
    if not project.is_dir():
        raise HarnessError(f"there is no project folder {project}")
    sock = listen(port)
    with sock:
        port = sock.getsockname()[1]
        token = secrets.token_urlsafe(32)
        # after `#`, so the browser never sends the token as part of an address
        address = f"http://{HOST}:{port}/#token={token}"
        app = create_app(project, token=token, port=port)
        config = uvicorn.Config(app, log_level="warning", access_log=False)
        echo(f"Harness page: {address}")
        echo("Press Ctrl+C to stop.")
        if open_browser and not webbrowser.open(address):
            echo("No browser could be opened; open the address yourself.")
        try:
            uvicorn.Server(config).run(sockets=[sock])
        finally:
            # a run does not go on without this server
            if app.state.runs.shutdown():
                echo("The run was stopped. Finished stages and tickets are kept.")
