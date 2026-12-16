"""pbix Studio desktop app: the Studio editor in a native window.

Starts the Studio server on a free localhost port with a random one-time
token, then opens it in a native window (pywebview; Edge WebView2 on Windows).
The page gets native Open / Save / pick-Excel dialogs through
``window.pywebview.api``. Without pywebview the editor opens in the default
browser instead.

Nothing listens beyond 127.0.0.1, and only this process knows the token.
"""

from __future__ import annotations

import argparse
import os
import secrets
import socket
import sys
import threading
import time
from typing import Any, cast

APP_NAME = "pbix Studio"


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return cast("int", s.getsockname()[1])


def data_dir() -> str:
    base = os.environ.get("LOCALAPPDATA") if sys.platform == "win32" else os.environ.get(
        "XDG_DATA_HOME", os.path.expanduser("~/.local/share"))
    path = os.path.join(base or os.path.expanduser("~"), "pbix-studio")
    os.makedirs(path, exist_ok=True)
    return path


class DialogApi:
    """Native dialogs exposed to the page as ``window.pywebview.api``."""

    def __init__(self) -> None:
        self.window: Any = None

    def _dialog(self, kind: str, file_types: tuple[str, ...], save_name: str = "", directory: str = ""):
        import webview

        fd = getattr(webview, "FileDialog", None)  # pywebview >= 5.x; the old constants became functions in 6
        dialog = (fd.OPEN if kind == "open" else fd.SAVE) if fd else (
            webview.OPEN_DIALOG if kind == "open" else webview.SAVE_DIALOG)
        result = self.window.create_file_dialog(dialog, directory=directory or os.path.expanduser("~"),
                                                save_filename=save_name, file_types=file_types)
        if not result:
            return ""
        return result if isinstance(result, str) else result[0]

    def open_pbix(self) -> str:
        return cast("str", self._dialog("open", ("Power BI reports (*.pbix)",)))

    def save_pbix(self, suggested: str = "") -> str:
        directory = os.path.dirname(suggested) if suggested else ""
        path = self._dialog("save", ("Power BI reports (*.pbix)",), os.path.basename(suggested), directory)
        if path and not path.lower().endswith(".pbix"):
            path += ".pbix"
        return cast("str", path)

    def open_excel(self) -> str:
        return cast("str", self._dialog("open", ("Excel workbooks (*.xlsx;*.xlsm)",)))


def build_app(token: str, port: int, open_mcp: bool = False):
    """The Starlette app: Studio (desktop mode), optionally the MCP endpoint too."""
    from starlette.applications import Starlette

    from pbix_mcp.authoring_cli import BearerTokenMiddleware
    from pbix_mcp.studio import Studio, build_studio_routes

    studio = Studio(data_dir(), desktop=True)
    if open_mcp:
        from mcp.server.transport_security import TransportSecuritySettings

        from pbix_mcp.authoring import build_authoring_server

        hosts = [f"127.0.0.1:{port}", f"localhost:{port}"]
        server = build_authoring_server(data_dir(), port=port, transport_security=TransportSecuritySettings(
            enable_dns_rebinding_protection=True, allowed_hosts=hosts,
            allowed_origins=[f"http://{h}" for h in hosts]))
        app = server.streamable_http_app()
        app.router.routes[0:0] = build_studio_routes(studio)
    else:
        app = Starlette(routes=build_studio_routes(studio))
    return BearerTokenMiddleware(app, token)


def serve(app, port: int) -> threading.Thread:
    import uvicorn

    config = uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning")
    server = uvicorn.Server(config)
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    deadline = time.monotonic() + 30
    while not server.started and time.monotonic() < deadline:
        time.sleep(0.05)
    if not server.started:
        raise RuntimeError("The editor did not start.")
    return thread


def selftest() -> int:
    """Start the server, fetch the page and an API call, stop. Used by the build to check the .exe."""
    import urllib.request

    token, port = secrets.token_urlsafe(24), _free_port()
    serve(build_app(token, port), port)
    base = f"http://127.0.0.1:{port}"
    opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor())
    page = opener.open(f"{base}/studio?token={token}").read().decode()
    files = opener.open(f"{base}/api/files").read().decode()
    ok = "pbix Studio" in page and '"desktop":true' in files.replace(" ", "")
    from pbix_mcp import datasources

    print("selftest:", "ok" if ok else "FAILED", "| page", len(page), "bytes | files", files[:80],
          "| psycopg", _has("psycopg"), "| openpyxl", _has("openpyxl"), "| webview", _has("webview"),
          "| keyring", _has("keyring"), "|", datasources.__name__)
    return 0 if ok else 1


def _has(module: str) -> bool:
    import importlib.util

    return importlib.util.find_spec(module) is not None


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="pbix-studio-desktop", description=f"{APP_NAME} desktop app")
    parser.add_argument("--browser", action="store_true", help="Open in the default browser, not a window.")
    parser.add_argument("--mcp", action="store_true", help="Also serve the MCP endpoint on the same local port.")
    parser.add_argument("--selftest", action="store_true", help="Start, check the editor answers, exit.")
    parser.add_argument("file", nargs="?", help="A .pbix to open at start.")
    args = parser.parse_args(argv)
    if args.selftest:
        return selftest()

    from pbix_mcp.logging_config import set_level

    set_level("normal")
    token, port = secrets.token_urlsafe(24), _free_port()
    serve(build_app(token, port, open_mcp=args.mcp), port)
    url = f"http://127.0.0.1:{port}/studio?token={token}"
    if args.file:
        from urllib.parse import quote

        url += "#file=" + quote(os.path.realpath(args.file))
    if args.mcp:
        print(f"MCP endpoint: http://127.0.0.1:{port}/mcp (Authorization: Bearer {token})", flush=True)

    try:
        if args.browser:
            raise ImportError
        import webview
    except ImportError:
        import webbrowser

        webbrowser.open(url)
        print(f"{APP_NAME} is running at http://127.0.0.1:{port}/studio. Press Ctrl+C to quit.", flush=True)
        try:
            while True:
                time.sleep(3600)
        except KeyboardInterrupt:
            return 0

    api = DialogApi()
    api.window = webview.create_window(APP_NAME, url, js_api=api, width=1500, height=950, min_size=(1100, 700),
                                       confirm_close=True)
    webview.start()
    return 0


if __name__ == "__main__":
    sys.exit(main())
