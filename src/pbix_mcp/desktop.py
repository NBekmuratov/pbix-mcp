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
    """Native dialogs exposed to the page as ``window.pywebview.api``.

    pywebview exposes every public attribute of this object to the page and
    walks non-callable ones recursively, reading their properties. Keep the
    window reference private: walking a pywebview Window reaches the native
    WinForms form, whose object graph never ends (pythonnet returns a new
    wrapper on every access), and the walk runs on the UI thread. It froze
    the window and then killed the process with a .NET stack overflow.
    """

    def __init__(self) -> None:
        self._window: Any = None

    def _dialog(self, kind: str, file_types: tuple[str, ...], save_name: str = "", directory: str = ""):
        import webview

        fd = getattr(webview, "FileDialog", None)  # pywebview >= 5.x; the old constants became functions in 6
        dialog = (fd.OPEN if kind == "open" else fd.SAVE) if fd else (
            webview.OPEN_DIALOG if kind == "open" else webview.SAVE_DIALOG)
        result = self._window.create_file_dialog(dialog, directory=directory or os.path.expanduser("~"),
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
    from pbix_mcp.studio import LocalOnlyMiddleware

    return LocalOnlyMiddleware(BearerTokenMiddleware(app, token), [f"127.0.0.1:{port}", f"localhost:{port}"])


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
    """Start the server and run one real edit end to end, then stop.

    The .exe build runs this: it serves the page, then builds a small report,
    opens it, adds a measure and saves it, which exercises the native parts a
    frozen app can lose (XPress9, SQLite, VertiPaq encoding).
    """
    import json
    import tempfile
    import urllib.request

    token, port = secrets.token_urlsafe(24), _free_port()
    serve(build_app(token, port), port)
    base = f"http://127.0.0.1:{port}"
    # never through a proxy: the app is on this machine's loopback, and a corporate
    # HTTP(S)_PROXY setting would otherwise be asked for 127.0.0.1
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), urllib.request.HTTPCookieProcessor())

    def call(path: str, body: dict | None = None) -> dict:
        data = None if body is None else json.dumps(body).encode()
        req = urllib.request.Request(base + path, data=data, headers={"Content-Type": "application/json"})
        return cast("dict", json.loads(opener.open(req).read().decode()))

    checks: list[str] = []
    try:
        page = opener.open(f"{base}/studio?token={token}").read().decode()
        checks.append("page" if "pbix Studio" in page else "PAGE MISSING")
        if not call("/api/files").get("desktop"):
            checks.append("NOT DESKTOP MODE")
        from pbix_mcp.builder import PBIXBuilder

        with tempfile.TemporaryDirectory() as tmp:
            src, out = os.path.join(tmp, "selftest.pbix"), os.path.join(tmp, "selftest - edited.pbix")
            b = PBIXBuilder("Selftest")
            b.add_table("Sales", [{"name": "Product", "data_type": "String"},
                                  {"name": "Amount", "data_type": "Double"}],
                        rows=[{"Product": "A", "Amount": 2.0}, {"Product": "B", "Amount": 3.0}])
            b.save(src)
            alias = call("/api/open", {"file": src})["alias"]
            call("/api/measure", {"alias": alias, "mode": "add", "table": "Sales", "name": "Total",
                                  "expression": "SUM(Sales[Amount])"})
            call("/api/save", {"alias": alias, "file": out, "overwrite": True})
            call("/api/close", {"alias": alias, "force": True})
            checks.append("edit+save" if os.path.getsize(out) > 0 else "SAVE EMPTY")
    except Exception as exc:  # noqa: BLE001 - reported, and the exit code says it failed
        checks.append(f"FAILED: {exc}")
    if sys.platform == "win32" and getattr(sys, "frozen", False):
        # the native window loads .NET through pythonnet: prove that works on this
        # build, after clearing any download mark (as the app does at startup)
        cleared = unblock_bundle(getattr(sys, "_MEIPASS", os.path.dirname(sys.executable)))
        try:
            import clr  # noqa: F401 - loads Python.Runtime.dll into .NET Framework
            from System import Environment  # type: ignore[import-not-found]

            checks.append(f".NET {Environment.Version} (cleared {cleared} marks)")
        except Exception as exc:  # noqa: BLE001
            checks.append(f".NET FAILED: {type(exc).__name__}: {exc}")
    ok = all(c in ("page", "edit+save") or c.startswith(".NET ") and "FAILED" not in c for c in checks)
    print("selftest:", "ok" if ok else "FAILED", "|", ", ".join(checks),
          "| psycopg", _has("psycopg"), "| openpyxl", _has("openpyxl"), "| webview", _has("webview"),
          "| keyring", _has("keyring"), flush=True)
    return 0 if ok else 1


def _install_crash_log() -> None:
    """Send crashes to ``pbix-studio.log`` in the data folder, the only trace a windowed app leaves.

    faulthandler records native crashes (a dead process prints no Python
    error); the hooks record exceptions on the main and worker threads, and
    pywebview's own warnings go to the same file.
    """
    import faulthandler
    import logging
    import traceback

    log = open(os.path.join(data_dir(), "pbix-studio.log"), "a", encoding="utf-8", buffering=1)  # noqa: SIM115
    log.write(f"\n--- {APP_NAME} started {time.strftime('%Y-%m-%d %H:%M:%S')} ---\n")
    faulthandler.enable(file=log, all_threads=True)
    handler = logging.StreamHandler(log)
    handler.setFormatter(logging.Formatter("%(asctime)s %(name)s %(levelname)s %(message)s"))
    for name in ("pywebview", "uvicorn.error"):
        logger = logging.getLogger(name)
        logger.addHandler(handler)
        logger.setLevel(logging.INFO if name == "pywebview" else logging.WARNING)

    def log_exception(kind: str, exc_type, exc, tb) -> None:
        log.write(f"{time.strftime('%H:%M:%S')} unhandled exception ({kind}):\n")
        log.write("".join(traceback.format_exception(exc_type, exc, tb)))

    sys.excepthook = lambda t, e, tb: log_exception("main thread", t, e, tb)
    threading.excepthook = lambda a: log_exception(f"thread {a.thread.name if a.thread else '?'}",
                                                    a.exc_type, a.exc_value, a.exc_traceback)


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
    _install_crash_log()
    token, port = secrets.token_urlsafe(24), _free_port()
    serve(build_app(token, port, open_mcp=args.mcp), port)
    url = f"http://127.0.0.1:{port}/studio?token={token}"
    if args.file:
        from urllib.parse import quote

        url += "#file=" + quote(os.path.realpath(args.file))
    if args.mcp:
        print(f"MCP endpoint: http://127.0.0.1:{port}/mcp (Authorization: Bearer {token})", flush=True)

    if args.browser:
        return _run_in_browser(url, port)
    if getattr(sys, "frozen", False):
        unblocked = unblock_bundle(getattr(sys, "_MEIPASS", os.path.dirname(sys.executable)))
        if unblocked:
            print(f"Cleared the download mark from {unblocked} bundled file(s).", flush=True)
    try:
        import webview

        api = DialogApi()
        api._window = webview.create_window(APP_NAME, url, js_api=api, width=1500, height=950,
                                           min_size=(1100, 700), confirm_close=True)
        webview.start()
        return 0
    except Exception as exc:  # noqa: BLE001 - no native window: the browser still works
        import traceback

        print(f"The app window could not start ({type(exc).__name__}: {exc}); opening the browser instead.\n"
              + traceback.format_exc(), flush=True)
        return _run_in_browser(url, port)


def _run_in_browser(url: str, port: int) -> int:
    import webbrowser

    webbrowser.open(url)
    print(f"{APP_NAME} is running at http://127.0.0.1:{port}/studio. Close this window or press Ctrl+C to quit.",
          flush=True)
    try:
        while True:
            time.sleep(3600)
    except KeyboardInterrupt:
        return 0


def unblock_bundle(root: str) -> int:
    """Remove Windows' "downloaded from the internet" mark from the app's own binaries.

    Explorer copies a downloaded zip's Mark of the Web (the ``Zone.Identifier``
    stream) onto every file it extracts, and .NET Framework then refuses to load
    the marked ``Python.Runtime.dll`` that the native window needs ("Failed to
    resolve Python.Runtime.Loader.Initialize"). Deleting the stream is what
    "Unblock" in the file's Properties does. Returns how many files had it.
    """
    if sys.platform != "win32" or not root or not os.path.isdir(root):
        return 0
    if os.environ.get("PBIX_STUDIO_KEEP_DOWNLOAD_MARK"):  # the build's diagnostic run only
        return 0
    cleared = 0
    for dirpath, _dirs, files in os.walk(root):
        for name in files:
            if name.lower().endswith((".dll", ".exe", ".pyd", ".config")):
                try:
                    os.remove(os.path.join(dirpath, name) + ":Zone.Identifier")
                    cleared += 1
                except OSError:
                    pass  # no mark (the usual case), or not ours to change
    return cleared


if __name__ == "__main__":
    sys.exit(main())
