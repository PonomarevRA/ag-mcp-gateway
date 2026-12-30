"""Read MCP catalogs and dispatch requests without the SDK's mutable tool cache."""

from jsonschema.exceptions import SchemaError, ValidationError
from mcp import ClientSession, types
from pydantic import field_validator
from referencing.exceptions import Unresolvable

from .schema_checks import SchemaChecks


_BOOLEAN_HINTS = {"readOnlyHint", "destructiveHint", "idempotentHint", "openWorldHint"}


class CatalogPage(types.ListToolsResult):
    """Preserve valid annotations without converting non-boolean hints into permissions."""

    @field_validator("tools", mode="before")
    @classmethod
    def check_hints(cls, tools):
        """Drop malformed hints before SDK coercion, retaining false, unknown and extension fields."""
        if not isinstance(tools, list):
            return tools
        validated = []
        for tool in tools:
            hints = tool.get("annotations") if isinstance(tool, dict) else None
            if isinstance(hints, dict):
                # The SDK would otherwise treat e.g. "true" and 1 as a read-only declaration.
                clean = {key: value for key, value in hints.items()
                         if key not in _BOOLEAN_HINTS or isinstance(value, bool)}
                if len(clean) != len(hints):
                    tool = {**tool, "annotations": clean}
            validated.append(tool)
        return validated


class PublishedOutputError(ValueError):
    """The upstream replied, but its structured output did not meet its advertised schema."""


class CatalogSession(ClientSession):
    """Keep discovery and call validation tied to immutable published tool descriptors."""

    async def catalog_page(self, cursor: str | None, meta: types.RequestParams.Meta | None = None) -> types.ListToolsResult:
        """Read a page without changing the SDK's per-tool output schema cache."""
        params = None
        if cursor is not None or meta is not None:
            params = types.PaginatedRequestParams(cursor=cursor, _meta=meta)
        request = types.ClientRequest(types.ListToolsRequest(params=params))
        return await self.send_request(request, CatalogPage)

    async def request_tool(self, name: str, arguments: dict | None, meta: dict | None) -> types.CallToolResult:
        """Send a tool request without consulting a mutable catalog cache."""
        metadata = types.RequestParams.Meta(**meta) if meta is not None else None
        params = types.CallToolRequestParams(name=name, arguments=arguments, _meta=metadata)
        request = types.ClientRequest(types.CallToolRequest(params=params))
        return await self.send_request(request, types.CallToolResult)

    async def call_published_tool(self, tool: types.Tool, arguments: dict, meta: dict | None,
                                  checks: SchemaChecks) -> types.CallToolResult:
        """Validate a successful response against the schema captured before dispatch."""
        result = await self.request_tool(tool.name, arguments, meta)
        if not result.isError and tool.outputSchema is not None:
            if result.structuredContent is None:
                raise PublishedOutputError("tool output schema requires structured content")
            try:
                checks.validate(result.structuredContent, tool.outputSchema)
            except (SchemaError, ValidationError, Unresolvable, ValueError, RecursionError) as error:
                raise PublishedOutputError("tool output failed schema validation") from error
        return result
