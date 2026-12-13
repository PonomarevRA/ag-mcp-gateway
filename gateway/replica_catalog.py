"""Page HTTP-only corporate catalogs without session affinity or shared usage counters."""

from collections import OrderedDict

from mcp import McpError, types

from .catalog_updates import CatalogVersions
from .mcp_server import catalog_window
from .module_data import json_signature
from .router import Router


class ReplicaCatalog:
    """Bind each cursor to the visible descriptors, profile and optional backend."""

    def __init__(self, router: Router, versions: CatalogVersions):
        """Share the exact fingerprint used by the catalog revision endpoint."""
        self.router = router
        self.versions = versions
        self._revision = None
        self._tools: dict[str | None, list[types.Tool]] = {}
        self._views = OrderedDict()

    def _view(self, backend, grants):
        """Cache bounded permission views, never actor identifiers or unfiltered revisions."""
        if backend is not None and backend not in self.router.profile.backends:
            raise McpError(types.ErrorData(code=types.INVALID_PARAMS, message="Unknown MCP backend"))

        # Local revisions only invalidate memory. Each pod can discover the same tools
        # in a different order and reconnect a different number of times.
        if self._revision != self.router.catalog_revision:
            self._tools.clear()
            self._views.clear()
            self._revision = self.router.catalog_revision
        if backend not in self._tools:
            # Router supplies name-sorted descriptors after applying the deny policy.
            self._tools[backend] = self.router.catalog_descriptors(backend)
        tools = self._tools[backend]
        if grants is None:
            return tools, self.versions.version(backend)
        key = backend, grants.tools
        if key in self._views:
            self._views.move_to_end(key)
            return self._views[key]
        filtered = []
        descriptors = {}
        for tool in tools:
            name = tool.name if backend is None else f"{backend}.{tool.name}"
            if grants.allows(name):
                filtered.append(tool)
                descriptors[tool.name] = tool.model_dump(mode="json", by_alias=True, exclude_none=True)
        view = filtered, json_signature(descriptors).hex()
        if len(self._views) >= 32:
            self._views.popitem(last=False)
        self._views[key] = view
        return view

    def version(self, backend, grants):
        """Expose a revision derived only from tools visible to this caller."""
        return self._view(backend, grants)[1]

    def page(self, backend: str | None, cursor: str | None, grants=None) -> types.ListToolsResult:
        """Filter before slicing so neither page count nor cursors reveal other groups."""
        tools, version = self._view(backend, grants)
        path = self.router.profile.endpoint_key
        if backend is not None:
            path += f"/{backend}"
        scope = f"replica:{path}:{version}"
        window, next_cursor = catalog_window(len(tools), cursor, revision=1, scope=scope)
        return types.ListToolsResult(tools=tools[window], nextCursor=next_cursor)
