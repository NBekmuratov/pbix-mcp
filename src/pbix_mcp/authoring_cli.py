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

TOKEN_ENV = "PBIX_MCP_TOKEN"


class BearerTokenMiddleware:
    """Reject HTTP requests whose ``Authorization`` is not ``Bearer <token>``."""

    def __init__(self, app, token: str) -> None:
        self.app = app
        self.expected = f"Bearer {token}".encode()

    async def __call__(self, scope, receive, send):
        if scope["type"] == "http":
            supplied = dict(scope.get("headers") or []).get(b"authorization", b"")
            if not hmac.compare_digest(supplied, self.expected):
                await send({"type": "http.response.start", "status": 401,
                            "headers": [(b"content-type", b"text/plain"),
                                        (b"www-authenticate", b"Bearer")]})
                await send({"type": "http.response.body", "body": b"Unauthorized"})
                return
        await self.app(scope, receive, send)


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
    parser.add_argument("--no-eval", action="store_true",
                        help="Leave out pbix_evaluate_dax (slow to warm up on large models).")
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
        build_authoring_server(workspace, include_eval=not args.no_eval).run()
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
    server = build_authoring_server(workspace, include_eval=not args.no_eval, host=args.host,
                                    port=args.port, transport_security=security)
    app = server.streamable_http_app()
    if token:
        app = BearerTokenMiddleware(app, token)
    elif not local:
        return  # unreachable: refused above

    import uvicorn

    print(f"pbix-mcp-authoring: http://{args.host}:{args.port}/mcp  workspace={workspace}  "
          f"token={'on' if token else 'off'}", file=sys.stderr, flush=True)
    uvicorn.run(app, host=args.host, port=args.port, log_level="warning")


if __name__ == "__main__":
    main()
