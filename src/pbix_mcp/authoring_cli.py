"""``pbix-mcp-authoring``: the curated authoring server for local LLM clients.

Examples::

    # Open WebUI (Settings > External Tools > MCP, Streamable HTTP):
    set PBIX_MCP_TOKEN=<long random string>
    pbix-mcp-authoring --workspace D:\\pbix-work --transport streamable-http --port 8765

    # Any stdio MCP client (Claude Desktop, mcpo, ...):
    pbix-mcp-authoring --workspace D:\\pbix-work

Over HTTP the server binds to 127.0.0.1 by default. Bind to another
interface only behind a token (``PBIX_MCP_TOKEN``), and list the Host
headers clients will send with ``--allowed-host`` (e.g. the Docker host name
Open WebUI uses to reach this machine).
"""

from __future__ import annotations

import argparse
import hmac
import os
import sys
from typing import cast

TOKEN_ENV = "PBIX_MCP_TOKEN"


class BearerTokenMiddleware:
    """Require the token on every HTTP request.

    MCP clients send ``Authorization: Bearer <token>``. A browser opens
    ``/studio?token=<token>`` once; that sets an HttpOnly cookie used from
    then on.
    """

    COOKIE = "pbix_studio_token"

    def __init__(self, app, token: str) -> None:
        self.app = app
        self.token = token.encode()
        self.expected = b"Bearer " + self.token

    def _cookie(self, headers: dict) -> bytes:
        for part in headers.get(b"cookie", b"").split(b";"):
            name, _, value = part.strip().partition(b"=")
            if name == self.COOKIE.encode():
                return cast("bytes", value)
        return b""

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        headers = dict(scope.get("headers") or [])
        if hmac.compare_digest(headers.get(b"authorization", b""), self.expected) or \
                hmac.compare_digest(self._cookie(headers), self.token):
            await self.app(scope, receive, send)
            return
        from urllib.parse import parse_qs

        query = parse_qs(scope.get("query_string", b"").decode())
        supplied = (query.get("token") or [""])[0].encode()
        if scope.get("path") == "/studio" and supplied and hmac.compare_digest(supplied, self.token):
            cookie = f"{self.COOKIE}={self.token.decode()}; HttpOnly; SameSite=Strict; Path=/"
            await send({"type": "http.response.start", "status": 303,
                        "headers": [(b"location", b"/studio"), (b"set-cookie", cookie.encode())]})
            await send({"type": "http.response.body", "body": b""})
            return
        await send({"type": "http.response.start", "status": 401,
                    "headers": [(b"content-type", b"text/plain"), (b"www-authenticate", b"Bearer")]})
        await send({"type": "http.response.body", "body": b"Unauthorized"})


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="pbix-mcp-authoring",
        description="Curated pbix-mcp tools for building reports with a local LLM.")
    parser.add_argument("--workspace", required=True,
                        help="Folder holding the .pbix files; every path is confined to it.")
    parser.add_argument("--transport", choices=["stdio", "streamable-http"], default="stdio")
    parser.add_argument("--host", default="127.0.0.1", help="HTTP bind address (default 127.0.0.1).")
    parser.add_argument("--port", type=int, default=8765, help="HTTP port (default 8765).")
    parser.add_argument("--allowed-host", action="append", default=[],
                        help="Extra Host header to accept, e.g. host.docker.internal:8765 (repeatable).")
    parser.add_argument("--tools", choices=["extended", "curated"], default="extended",
                        help="extended (default): the curated tools plus page, bookmark, filter, theme, "
                             "sort and model-metadata tools; curated: the smaller set for small models.")
    parser.add_argument("--allow-row-data", action="store_true",
                        help="Also expose tools that return table rows (they end up in the client's chat history).")
    parser.add_argument("--no-eval", action="store_true",
                        help="Leave out pbix_evaluate_dax (slow to warm up on large models).")
    parser.add_argument("--no-ui", action="store_true",
                        help="Do not serve the Studio web editor at /studio (HTTP transport only).")
    parser.add_argument("--open-browser", action="store_true", help="Open the Studio in a browser.")
    parser.add_argument("--log-level", choices=["normal", "debug", "trace"], default=None)
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> None:
    args = parse_args(argv)
    workspace = os.path.realpath(args.workspace)
    if not os.path.isdir(workspace):
        sys.exit(f"Workspace folder not found: {workspace}")

    from pbix_mcp.logging_config import set_level
    set_level(args.log_level or os.environ.get("PBIX_MCP_LOG_LEVEL", "normal"))

    from pbix_mcp.authoring import build_authoring_server

    if args.transport == "stdio":
        build_authoring_server(workspace, include_eval=not args.no_eval, tools=args.tools,
                               allow_row_data=args.allow_row_data).run()
        return

    token = os.environ.get(TOKEN_ENV, "")
    local = args.host in ("127.0.0.1", "localhost", "::1")
    if not token and not local:
        sys.exit(f"Refusing to listen on {args.host} without a token: set {TOKEN_ENV}.")

    from mcp.server.transport_security import TransportSecuritySettings

    allowed = [f"127.0.0.1:{args.port}", f"localhost:{args.port}", *args.allowed_host]
    if not local:
        allowed.append(f"{args.host}:{args.port}")
    security = TransportSecuritySettings(enable_dns_rebinding_protection=True, allowed_hosts=allowed,
                                         allowed_origins=[f"http://{h}" for h in allowed])
    server = build_authoring_server(workspace, include_eval=not args.no_eval, tools=args.tools,
                                    allow_row_data=args.allow_row_data, host=args.host,
                                    port=args.port, transport_security=security)
    app = server.streamable_http_app()
    if not args.no_ui:
        from pbix_mcp.studio import Studio, build_studio_routes

        app.router.routes[0:0] = build_studio_routes(Studio(workspace))
    if token:
        app = BearerTokenMiddleware(app, token)
    from pbix_mcp.studio import LocalOnlyMiddleware

    app = LocalOnlyMiddleware(app, allowed)  # Host / Origin / JSON checks, token or not

    import uvicorn

    base = f"http://{'127.0.0.1' if args.host in ('0.0.0.0', '::') else args.host}:{args.port}"
    studio_url = f"{base}/studio" + (f"?token={token}" if token else "")
    print(f"pbix-mcp-authoring  workspace={workspace}  token={'on' if token else 'off'}\n"
          f"  MCP:    {base}/mcp" + ("" if args.no_ui else f"\n  Studio: {studio_url}"),
          file=sys.stderr, flush=True)
    if args.open_browser and not args.no_ui:
        import threading
        import webbrowser

        threading.Timer(1.5, webbrowser.open, [studio_url]).start()
    uvicorn.run(app, host=args.host, port=args.port, log_level="warning")


def studio_main(argv: list[str] | None = None) -> None:
    """``pbix-studio``: the web editor (with MCP alongside) on localhost."""
    argv = list(sys.argv[1:] if argv is None else argv)
    if "--transport" not in argv:
        argv += ["--transport", "streamable-http"]
    if "--open-browser" not in argv:
        argv.append("--open-browser")
    main(argv)


if __name__ == "__main__":
    main()
