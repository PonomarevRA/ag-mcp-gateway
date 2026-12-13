"""Attach stdio MCP clients and the CLI to the running local gateway."""

from datetime import timedelta
from uuid import uuid4

from mcp import types
from mcp.client.streamable_http import streamable_http_client

from .bridge_errors import tool_error
from .catalog_updates import CATALOG_META, CatalogWatch
from .hook_lifecycle import HOOK_META
from .local_client import local_client
from .mcp_client import CatalogSession
from .mcp_server import make_server, serve_stdio
from .profile import mcp_path
from .session_context import BRIDGE_SESSION_META, SESSION_META, SessionContext


async def bridge(origin: str, profile: str, token: str | None, timeout: float,
                 session: SessionContext | None = None, *, management: bool = False, hook_session: str | None = None,
                 backend: str | None = None):
    """Present the selected local daemon surface as a standard MCP stdio client."""
    if management and backend is not None:
        raise ValueError("management and backend MCP scopes are mutually exclusive")
    bridge_id = uuid4().hex
    path = f"/manage/{profile}" if management else mcp_path(profile, backend)
    async with local_client(token, timeout) as http:
        async with streamable_http_client(f"{origin}{path}", http_client=http) as streams:
            async with CatalogSession(*streams[:2], read_timeout_seconds=timedelta(seconds=timeout)) as client:
                await client.initialize()
                watch = CatalogWatch(http, origin, profile, backend)

                async def tools(cursor, meta):
                    """Pass pagination through to the gateway without flattening the catalog."""
                    observe = not management and cursor is None
                    if observe:
                        values = meta.model_dump(by_alias=True, exclude_none=True) if meta else {}
                        meta = types.RequestParams.Meta(**{**values, CATALOG_META: True})
                    page = await client.catalog_page(cursor, meta)
                    if observe:
                        watch.observe(page, server.request_context.session)
                    return page

                async def call(params):
                    """Forward metadata and return the result already validated by the gateway."""
                    try:
                        meta = params.meta.model_dump(by_alias=True, exclude_none=True) if params.meta else {}
                        meta[BRIDGE_SESSION_META] = bridge_id
                        if session is not None:
                            meta[SESSION_META] = session.values
                        if hook_session is not None:
                            meta[HOOK_META] = hook_session
                        result = await client.request_tool(params.name, params.arguments, meta)
                        return watch.annotate(result)
                    except Exception:
                        return tool_error("Gateway transport failed. Check this Gateway MCP connection. "
                                          "The outcome is unknown. Do not retry writes automatically.")

                server = make_server(tools, call, forward_catalog_meta=True)
                try:
                    await serve_stdio(server, notify_tools=not management)
                finally:
                    await watch.close()
