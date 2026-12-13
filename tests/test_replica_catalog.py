"""Verify tools/list continuation across independent routers behind a service."""

import pytest
from mcp import McpError, types

from gateway.catalog_updates import CatalogVersions
from gateway.profile import Profile
from gateway.replica_catalog import ReplicaCatalog
from gateway.router import Route, Router
from gateway.telemetry import Journal, Telemetry


def replica(folder, *, reverse=False, name="company"):
    """Build two overlapping backend catalogs with independently ordered discovery."""
    upstream = {"transport": "http", "url": "https://upstream.example.com/mcp"}
    profile = Profile(name=name, environment="production", access_token_env="GATEWAY_USER_TOKEN",
                      backends={"alpha": upstream, "beta": upstream},
                      denied={"alpha.tool005", "beta.tool005"})
    router = Router(profile, Telemetry(Journal(folder, 65536)))
    schema = {"type": "object", "properties": {}}
    if reverse:
        schema = dict(reversed(schema.items()))
    for backend in sorted(profile.backends, reverse=reverse):
        for index in sorted(range(103), reverse=reverse):
            tool = types.Tool(name=f"tool{index:03}", inputSchema=schema)
            router.routes[f"{backend}.{tool.name}"] = Route(tool, object())
    router.catalog_revision = 37 if reverse else 2
    popular = "alpha.tool101" if reverse else "alpha.tool102"
    router.telemetry.completed(popular, "ok", 1, False, 2, 4)
    return ReplicaCatalog(router, CatalogVersions(router, tuple))


@pytest.mark.parametrize("backend", [None, "alpha"])
def test_continue_on_different_replica(tmp_path, backend):
    """Alternate pods between every page and compare their versions, order and cursors."""
    first = replica(tmp_path / "first")
    second = replica(tmp_path / "second", reverse=True)
    assert first.versions.version(backend) == second.versions.version(backend)
    names = []
    cursor = None
    while True:
        page = first.page(backend, cursor)
        assert page == second.page(backend, cursor)
        names.extend(tool.name for tool in page.tools)
        cursor = page.nextCursor
        if cursor is None:
            break
        first, second = second, first
    assert len(names) == (102 if backend else 204)
    assert names == sorted(set(names))
    assert names[0] == ("tool000" if backend else "alpha.tool000")
    assert all(not name.endswith("tool005") for name in names)


def test_scopes_bind_identical_descriptors(tmp_path):
    """Equal backend fingerprints must still reject another path's cursor."""
    catalog = replica(tmp_path / "first")
    other = replica(tmp_path / "other", name="other")
    assert catalog.versions.version("alpha") == catalog.versions.version("beta")
    cursor = catalog.page("alpha", None).nextCursor
    for target, backend in [(catalog, "beta"), (catalog, None), (other, "alpha")]:
        with pytest.raises(McpError, match="Restart tools/list") as error:
            target.page(backend, cursor)
        assert error.value.error.code == types.INVALID_PARAMS
    with pytest.raises(McpError, match="Unknown MCP backend"):
        catalog.page("unknown", None)


def test_schema_and_policy_changes_only_invalidate_affected_scopes(tmp_path):
    """Reject stale continuations even if a schema change leaves names untouched."""
    catalog = replica(tmp_path / "first")
    alpha = catalog.page("alpha", None).nextCursor
    beta = catalog.page("beta", None).nextCursor
    aggregate = catalog.page(None, None).nextCursor
    router = catalog.router
    router.routes["alpha.tool101"] = Route(types.Tool(name="tool101", inputSchema={"type": "string"}), object())
    router.catalog_revision += 1
    for backend, cursor in [("alpha", alpha), (None, aggregate)]:
        with pytest.raises(McpError, match="Restart tools/list"):
            catalog.page(backend, cursor)
    assert len(catalog.page("beta", beta).tools) == 2

    updated = catalog.page("alpha", None).nextCursor
    assert catalog.page("alpha", updated).tools[0].inputSchema == {"type": "string"}
    router.profile.denied.add("alpha.tool101")
    router.catalog_revision += 1
    with pytest.raises(McpError, match="Restart tools/list"):
        catalog.page("alpha", updated)
    fresh = catalog.page("alpha", None).nextCursor
    assert [tool.name for tool in catalog.page("alpha", fresh).tools] == ["tool102"]


def test_cold_replica_and_local_cursor(tmp_path):
    """Continue without a warm snapshot, and reject a desktop usage cursor."""
    first = replica(tmp_path / "first")
    fresh = replica(tmp_path / "fresh", reverse=True)
    cursor = first.page(None, None).nextCursor
    assert cursor is not None
    assert fresh.page(None, cursor) == first.page(None, cursor)
    local_cursor = first.router.visible_page(None).nextCursor
    with pytest.raises(McpError, match="Restart tools/list"):
        fresh.page(None, local_cursor)
