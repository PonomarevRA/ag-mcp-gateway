"""Compare public MCP descriptors and notify one long-lived stdio client."""

import asyncio
from contextvars import Context

import httpx

from .module_data import json_signature

CATALOG_META = "ag-mcp-gateway/catalog"
REFRESH_META = "ag-mcp-gateway/refresh"
REFRESH = ("Refresh tools/list from the first page. If the client caches tools, reconnect only "
           "this Gateway MCP entry. Do not retry writes automatically.")


class CatalogVersions:
    """Cache fingerprints by scope until routes, policy or module publications change."""

    def __init__(self, router, published):
        """Use the same public descriptors as tools/list, without volatile usage signals."""
        self.router = router
        self.published = published
        self.revision = None
        self.versions = {}

    def version(self, backend):
        """Ignore reconnects with identical tools and changes outside this client's scope."""
        if self.revision != self.router.catalog_revision:
            self.versions.clear()
            self.revision = self.router.catalog_revision
        if backend not in self.versions:
            tools = self.router.catalog_descriptors(backend)
            if backend is None:
                tools.extend(self.published())
            descriptors = {tool.name: tool.model_dump(mode="json", by_alias=True, exclude_none=True)
                           for tool in tools}
            self.versions[backend] = json_signature(descriptors).hex()
        return self.versions[backend]


class CatalogWatch:
    """Bridge stateless HTTP discovery into a single MCP stdio notification stream."""

    def __init__(self, http, origin, profile, backend):
        """Poll only the selected backend or aggregate, using the existing authenticated client."""
        self.http = http
        self.url = f"{origin}/api/catalog-revision/{profile}"
        self.params = {"backend": backend} if backend else {}
        self.listed = self.announced = None
        self.task = None

    def observe(self, page, session):
        """A fresh first page acknowledges the visible revision. Older daemons omit it."""
        version = (page.meta or {}).get(CATALOG_META)
        if isinstance(version, str):
            self.listed = self.announced = version
            if self.task is None:
                # Avoid retaining the first request context for the entire bridge lifetime.
                self.task = asyncio.create_task(self._run(session), context=Context())

    async def check(self, session):
        """Coalesce identical versions and discard polls raced by a new tools/list request."""
        previous = self.announced
        response = await self.http.get(self.url, params=self.params, timeout=3)
        response.raise_for_status()
        version = response.json()["version"]
        if isinstance(version, str) and previous == self.announced and version != previous:
            self.announced = version
            await session.send_tool_list_changed()

    async def _run(self, session):
        """A transient daemon outage must not close the client or replay a tool call."""
        while True:
            await asyncio.sleep(3)
            try:
                await self.check(session)
            except (httpx.HTTPError, ValueError, KeyError, TypeError):
                continue

    def annotate(self, result):
        """Preserve upstream content and schemas while a client still has a stale list."""
        if self.listed != self.announced:
            result.meta = {**(result.meta or {}), REFRESH_META: REFRESH}
        return result

    async def close(self):
        """Stop the poll before releasing its HTTP transport."""
        if self.task is not None:
            self.task.cancel()
            await asyncio.gather(self.task, return_exceptions=True)
