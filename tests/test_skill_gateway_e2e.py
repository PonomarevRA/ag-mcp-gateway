"""Exercise shared skill packages through the ordinary Gateway and a real stdio backend."""

import asyncio
import hashlib
import json
import subprocess
import sys
from contextlib import AsyncExitStack, asynccontextmanager

import httpx
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client

from gateway.http_app import create_app
from gateway.profile import Profile
from gateway.router import Router
from gateway.telemetry import Journal, Telemetry


def make_manifest(folder, scope):
    """Pin actual inventory CLI output and retain a draft to detect name leakage."""
    folder.mkdir()
    for name in ("shared", "private-draft"):
        source = folder / name
        (source / "references").mkdir(parents=True)
        (source / "SKILL.md").write_text(
            f"---\nname: {name}\ndescription: Check package sharing\n---\n\nSee references/example.md\n",
            encoding="utf-8",
        )
        (source / "references/example.md").write_bytes("Проверка\r\n".encode())
    report = subprocess.check_output(
        [sys.executable, "-B", "-m", "gateway", "skills-inventory", "--root", f"client={folder}"],
        timeout=20,
    )
    inventory = json.loads(report)
    assert inventory["errors"] == []
    pins = {row["name"]: row["copies"]["client"]["digest"] for row in inventory["skills"]}
    assert set(pins) == {"shared", "private-draft"}
    entries = []
    for name, digest in pins.items():
        entries.append({
            "name": name, "version": "1.0", "source": str(folder / name), "digest": digest,
            "owner": "team", "revision": "abc123", "approved": name == "shared",
        })
    manifest = folder / "manifest.json"
    manifest.write_text(json.dumps({"scope": scope, "packages": entries}), encoding="utf-8")
    return manifest, pins


@asynccontextmanager
async def gateway_clients(manifest):
    """Open independent aggregate and backend clients without enabling the management bridge."""
    profile = Profile.model_validate({
        "name": "pilot", "environment": "test",
        "backends": {"library": {
            "transport": "stdio", "command": sys.executable,
            "args": ["-B", "-m", "gateway", "skills-serve", str(manifest)],
        }},
    })
    router = Router(profile, Telemetry(Journal(manifest.parent / "logs", 65536)))
    app = create_app(router, 18793, "fixture-token")

    async def request_app(scope, receive, send):
        """Forward the lifespan state required by the real streamable HTTP session managers."""
        await app({**scope, "state": state}, receive, send)

    async with AsyncExitStack() as stack:
        state = await stack.enter_async_context(app.app.router.lifespan_context(app.app))
        clients = []
        for suffix in ("", "/library"):
            http = await stack.enter_async_context(httpx.AsyncClient(
                transport=httpx.ASGITransport(app=request_app),
                headers={"Authorization": "Bearer fixture-token"},
            ))
            url = "http://127.0.0.1:18793/mcp/test/pilot" + suffix
            streams = await stack.enter_async_context(streamable_http_client(url, http_client=http))
            client = await stack.enter_async_context(ClientSession(*streams[:2]))
            await client.initialize()
            clients.append(client)
        yield clients


async def call(client, tool, args, folder, *, rejected=False):
    """Check all public response fields before decoding the skill payload."""
    result = await client.call_tool(tool, args)
    wire = result.model_dump_json()
    # A unique test directory remains visible even when JSON escapes Windows separators.
    assert folder.name not in wire
    assert "private-draft" not in wire
    assert result.isError is rejected, result.content
    if not rejected:
        return result.structuredContent or json.loads(result.content[0].text)


def test_two_clients_read_the_same_approved_package(tmp_path):
    """Both namespaced and scoped clients discover only the read-only package operations."""
    manifest, pins = make_manifest(tmp_path / "a", "team-a")
    digest = pins["shared"]

    async def scenario():
        """Resolve once per client and pass the pinned identities across the client boundary."""
        async with gateway_clients(manifest) as (first, second):
            expected = {"skills_resolve", "skills_read", "skills_diff"}
            for client, prefix in ((first, "library."), (second, "")):
                tools = (await client.list_tools()).tools
                assert {tool.name for tool in tools} == {prefix + name for name in expected}
                assert all(tool.annotations.readOnlyHint is True for tool in tools)

            catalog = await call(first, "library.skills_resolve", {}, tmp_path)
            filtered = await call(second, "skills_resolve", {"names": ["shared"]}, tmp_path)
            assert catalog["scope"] == "team-a"
            assert catalog["set_id"] == filtered["set_id"]
            assert [(p["name"], p["digest"]) for p in catalog["packages"]] == [("shared", digest)]
            pin = {"set_id": catalog["set_id"], "name": "shared", "digest": digest}
            resources = {resource["path"]: resource["sha256"] for resource in filtered["packages"][0]["resources"]}
            for path in ("SKILL.md", "references/example.md"):
                raw = (manifest.parent / "shared" / path).read_bytes()
                result = await call(second, "skills_read", {**pin, "path": path}, tmp_path)
                assert result["path"] == path and result["encoding"] == "utf-8"
                assert result["content"].encode() == raw
                assert result["sha256"] == resources[path] == hashlib.sha256(raw).hexdigest()

            for local, status in (({}, "missing"), ({"shared": digest}, "matching"),
                                  ({"shared": "0" * 64}, "different")):
                args = {"set_id": pin["set_id"], "local": local}
                diff = await call(first, "library.skills_diff", args, tmp_path)
                assert diff[status] == ["shared"]

    asyncio.run(scenario())


def test_read_rejects_another_scope_and_wrong_pins(tmp_path):
    """Equal bytes across two scopes cannot authorize a foreign set or arbitrary filesystem read."""
    first, pins = make_manifest(tmp_path / "a", "team-a")
    second, other_pins = make_manifest(tmp_path / "b", "team-b")
    assert pins == other_pins

    async def scenario():
        """Send valid MCP requests with one invalid selector at a time."""
        async with gateway_clients(first) as (client, _):
            catalog = await call(client, "library.skills_resolve", {}, tmp_path)
        async with gateway_clients(second) as (client, _):
            current = await call(client, "library.skills_resolve", {}, tmp_path)
            assert current["set_id"] != catalog["set_id"]
            pin = {"set_id": current["set_id"], "name": "shared", "digest": pins["shared"], "path": "SKILL.md"}
            for change in ({"set_id": catalog["set_id"]}, {"digest": "0" * 64},
                           {"path": "../manifest.json"}, {"name": "private-draft", "digest": pins["private-draft"]}):
                await call(client, "library.skills_read", {**pin, **change}, tmp_path, rejected=True)

    asyncio.run(scenario())
