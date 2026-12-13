"""Exercise real Design stdio replacement behind already initialized SDK clients."""

import asyncio
import hashlib
import os
import sys
import textwrap
from contextlib import AsyncExitStack, asynccontextmanager

import httpx
import pytest
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client

from gateway.http_app import create_app
from gateway.profile import Profile
from gateway.router import Router
from gateway.telemetry import Journal, Telemetry


pytestmark = pytest.mark.skipif(os.name != "posix", reason="The fixture executes a POSIX shebang script.")
ORIGIN = "http://127.0.0.1:18793"
TOKEN = "fixture-local-key"
PROFILE = "/mcp/test/pilot"


STDIO_BRIDGE = textwrap.dedent('''
    import asyncio
    import hashlib
    import os
    import threading
    import time
    from pathlib import Path
    from mcp.server.fastmcp import FastMCP

    root = Path(__file__).parent
    build = hashlib.sha256(Path(__file__).read_bytes()).hexdigest()
    server = FastMCP("ag-design", log_level="WARNING")

    def stop_on_signal():
        """Simulate process EOF for this PID only without talking to the Gateway."""
        signal = root / f"stop-{os.getpid()}"
        while not signal.exists():
            time.sleep(0.05)
        os._exit(0)

    threading.Thread(target=stop_on_signal, daemon=True).start()

    @server.tool()
    def design_status() -> Status:
        """Return the identity captured at startup, even after the executable is replaced."""
        status = {"application": "ag-design", "instanceId": "stable-instance", "version": "0.47.9"}
        if not legacy:
            status["mcpBridge"] = {"version": "0.47.9", "buildId": build}
        return status

    @server.tool()
    async def design_read(hold: bool = False) -> dict[str, object]:
        """Hold an accepted request until the test has confirmed the new generation."""
        if hold:
            with (root / "started").open("a") as log:
                print(build, file=log)
            while not (root / "release").exists():
                await asyncio.sleep(0.02)
        return {"build": build, "pid": os.getpid()}

''')


def install(command, label, *, structured=False, incompatible=False, legacy=False):
    """Replace the registered path atomically, leaving existing processes untouched."""
    # The Design bridge uses FastMCP's bare dict (text JSON). Some SDKs return structured data.
    reply_type = "dict[str, object]" if structured else "dict"
    script = f"#!{sys.executable}\n# {label}\nStatus = {reply_type}\nlegacy = {legacy}\n" + STDIO_BRIDGE
    if incompatible:
        script += textwrap.dedent('''
            @server.tool()
            def design_new():
                """Advertise an unapproved addition to the catalog."""
                return "new"
        ''')
    payload = (script + "\nserver.run()\n").encode()
    staging = command.with_suffix(".new")
    staging.write_bytes(payload)
    staging.chmod(0o700)
    staging.replace(command)
    return hashlib.sha256(payload).hexdigest()


@asynccontextmanager
async def clients(tmp_path, command):
    """Open one scoped and one aggregate client for the whole ASGI lifespan."""
    other = tmp_path / "neighbor"
    install(other, "unrelated")
    profile = Profile.model_validate({
        "name": "pilot", "environment": "test", "timeout_seconds": 30,
        "backends": {
            "ag-design": {"transport": "stdio", "command": str(command), "design_hot_reload": True},
            "neighbor": {"transport": "stdio", "command": str(other)},
        },
    })
    router = Router(profile, Telemetry(Journal(tmp_path / "logs", 65536)))
    app = create_app(router, 18793, TOKEN)

    async def request_app(scope, receive, send):
        """Pass the ASGI lifespan's MCP managers to every request."""
        await app({**scope, "state": state}, receive, send)

    async with AsyncExitStack() as stack:
        state = await stack.enter_async_context(app.app.router.lifespan_context(app.app))
        http = await stack.enter_async_context(httpx.AsyncClient(
            transport=httpx.ASGITransport(app=request_app),
            headers={"Authorization": f"Bearer {TOKEN}"},
        ))
        sessions = []
        for path in (PROFILE + "/ag-design", PROFILE):
            streams = await stack.enter_async_context(streamable_http_client(ORIGIN + path, http_client=http))
            client = await stack.enter_async_context(ClientSession(*streams[:2]))
            await client.initialize()
            await client.list_tools()
            sessions.append(client)
        yield sessions[0], sessions[1], http


async def read(client, tool="design_read", *, hold=False):
    """Reject even a transient tool error during a compatible replacement."""
    result = await client.call_tool(tool, {"hold": hold})
    assert not result.isError, result.content
    assert result.structuredContent is not None
    return result.structuredContent


async def wait_update(http, expected_state, build):
    """Check the authenticated status surface until this exact build has been processed."""
    deadline = asyncio.get_running_loop().time() + 15
    while True:
        response = await http.get(ORIGIN + "/api/status/test/pilot")
        rows = response.raise_for_status().json()["connections"]
        update = next(row["design_update"] for row in rows if row["name"] == "ag-design")
        if update["state"] == expected_state and update["observed_build"] == build:
            return update
        if asyncio.get_running_loop().time() >= deadline:
            pytest.fail(f"Expected {expected_state} for {build}, last observed {update}")
        await asyncio.sleep(0.1)


def test_two_clients_continue_during_a_slow_read(tmp_path):
    """A stable address serves new calls while the old process completes exactly once."""
    async def scenario():
        """Do not reconnect, re-list, or use the management API to trigger replacement."""
        command = tmp_path / "AgDesign"
        first = install(command, "one")
        async with clients(tmp_path, command) as (scoped, aggregate, http):
            assert (await wait_update(http, "active", first))["active_build"] == first
            initial = await read(scoped)
            assert initial["build"] == first
            assert await read(aggregate, "ag-design.design_read") == initial
            neighbor = await read(aggregate, "neighbor.design_read")
            async with asyncio.TaskGroup() as tasks:
                pending = tasks.create_task(read(scoped, hold=True))
                try:
                    async with asyncio.timeout(20):
                        while not (tmp_path / "started").exists():
                            await asyncio.sleep(0.02)
                        second = install(command, "two")
                        while True:
                            current = await read(aggregate, "ag-design.design_read")
                            if current["build"] == second:
                                break
                            assert current == initial
                            await asyncio.sleep(0.1)
                        assert current["pid"] != initial["pid"]
                        assert await read(scoped) == current
                        assert await read(aggregate, "neighbor.design_read") == neighbor
                        assert not pending.done()
                finally:
                    (tmp_path / "release").touch()
            assert pending.result() == initial
            assert (tmp_path / "started").read_text().splitlines() == [first]
            assert await read(scoped) == current
            assert await read(aggregate, "ag-design.design_read") == current
            assert (await wait_update(http, "active", second))["active_build"] == second

    asyncio.run(scenario())


def test_catalog_change_is_rejected_without_losing_the_good_generation(tmp_path):
    """Retain the working bridge and recover with a later compatible installer event."""
    async def scenario():
        """Check status, visible tools and backend process identity after rejection."""
        command = tmp_path / "AgDesign"
        first = install(command, "one", structured=True)
        async with clients(tmp_path, command) as (scoped, aggregate, http):
            assert (await wait_update(http, "active", first))["active_build"] == first
            original = await read(scoped)
            neighbor = await read(aggregate, "neighbor.design_read")
            rejected = install(command, "incompatible", structured=True, incompatible=True)
            update = await wait_update(http, "rejected", rejected)
            assert update["reason"] == "catalog_changed"
            assert update["active_build"] == first
            assert await read(scoped) == original
            assert await read(aggregate, "ag-design.design_read") == original
            assert {tool.name for tool in (await scoped.list_tools()).tools} == {"design_read", "design_status"}

            fixed = install(command, "fixed", structured=True)
            assert (await wait_update(http, "active", fixed))["active_build"] == fixed
            assert (await read(scoped))["build"] == fixed
            assert (await read(aggregate, "ag-design.design_read"))["build"] == fixed
            assert await read(aggregate, "neighbor.design_read") == neighbor

    asyncio.run(scenario())


def test_eof_recovers_the_same_build_and_preserves_catalog_checks(tmp_path, monkeypatch):
    """Restart a lost backend without changing the executable or weakening validation."""
    monkeypatch.setattr("gateway.design_reload.POLL_SECONDS", 0.1)

    async def scenario():
        """Wait for a distinct PID on the same connection before testing a bad upgrade."""
        command = tmp_path / "AgDesign"
        first = install(command, "one")
        async with clients(tmp_path, command) as (scoped, aggregate, http):
            assert (await wait_update(http, "active", first))["active_build"] == first
            original = await read(scoped)
            neighbor = await read(aggregate, "neighbor.design_read")
            (tmp_path / f"stop-{original['pid']}").touch()
            async with asyncio.timeout(12):
                while True:
                    # An interrupted upstream can be unavailable until the replacement is ready.
                    result = await scoped.call_tool("design_read", {})
                    if not result.isError and result.structuredContent["pid"] != original["pid"]:
                        restored = result.structuredContent
                        break
                    await asyncio.sleep(0.1)
            assert restored["build"] == first
            assert (await wait_update(http, "active", first))["active_build"] == first
            assert await read(aggregate, "ag-design.design_read") == restored

            second = install(command, "incompatible", incompatible=True)
            update = await wait_update(http, "rejected", second)
            assert update["reason"] == "catalog_changed"
            assert update["active_build"] == first
            assert await read(scoped) == restored
            assert await read(aggregate, "neighbor.design_read") == neighbor

    asyncio.run(scenario())


def test_legacy_bridge_can_upgrade_without_claiming_unverified_build(tmp_path, monkeypatch):
    """Allow migration to the first hash-reporting release on both open clients."""
    monkeypatch.setattr("gateway.design_reload.POLL_SECONDS", 0.1)

    async def scenario():
        """Observe the old owner before installing the first verifiable bridge."""
        command = tmp_path / "AgDesign"
        legacy = install(command, "legacy", legacy=True)
        async with clients(tmp_path, command) as (scoped, aggregate, http):
            update = await wait_update(http, "waiting", legacy)
            assert update["reason"] == "legacy_bridge"
            assert update["active_build"] is None
            initial = await read(scoped)
            assert initial["build"] == legacy
            current = install(command, "verified")
            assert (await wait_update(http, "active", current))["active_build"] == current
            active = await read(scoped)
            assert active["build"] == current
            assert active["pid"] != initial["pid"]
            assert await read(aggregate, "ag-design.design_read") == active

    asyncio.run(scenario())
