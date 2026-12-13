"""Verify live profile additions through isolated Gateway processes and two SDK clients."""

import asyncio
from contextlib import AsyncExitStack
import json
import os
from pathlib import Path
import secrets
import socket
import subprocess
import sys
import tempfile

import httpx
from mcp import ClientSession, StdioServerParameters, types
from mcp.client.stdio import stdio_client

ROOT = Path(__file__).resolve().parents[1]


async def connect(stack, args, env, notices):
    """Start an actual stdio bridge and capture its list-changed notifications."""
    async def receive(item):
        """Collect only MCP tool notifications."""
        if isinstance(item, types.ServerNotification) and isinstance(item.root, types.ToolListChangedNotification):
            notices.put_nowait(item)

    config = StdioServerParameters(command=sys.executable, args=args, env=env, cwd=ROOT)
    streams = await stack.enter_async_context(stdio_client(config))
    client = await stack.enter_async_context(ClientSession(*streams, message_handler=receive))
    initialized = await client.initialize()
    assert initialized.capabilities.tools.listChanged
    return client


async def exercise(folder):
    """Keep both clients and one daemon alive while a desktop save extends the profile."""
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    token = secrets.token_hex(24)
    env = {"HOME": str(folder), "PATH": os.defpath, "TRIAL_TOKEN": token, "PYTHONDONTWRITEBYTECODE": "1"}
    args = ["-B", "-m", "gateway", "--profiles", str(folder), "--state", str(folder / "state"), "--profile", "trial"]
    backend = {"transport": "stdio", "command": sys.executable, "args": ["-B", "-m", "gateway", "demo-backend"]}
    path = folder / "trial.json"
    path.write_text(json.dumps({"name": "trial", "access_token_env": "TRIAL_TOKEN", "listen_port": port,
                                "backends": {"first": backend}}))

    def desktop(action, payload=None):
        """Use the same revision and save commands as the native app."""
        output = subprocess.check_output([sys.executable, *args, "desktop", action], cwd=ROOT, env=env,
                                         input=json.dumps(payload).encode(), timeout=20)
        return json.loads(output)

    process = subprocess.Popen([sys.executable, *args, "serve"], cwd=ROOT, env=env)
    try:
        async with AsyncExitStack() as stack:
            http = await stack.enter_async_context(httpx.AsyncClient(
                base_url=f"http://127.0.0.1:{port}", headers={"Authorization": f"Bearer {token}"}, trust_env=False))
            async with asyncio.timeout(20):
                while True:
                    assert process.poll() is None
                    try:
                        status = await http.get("/api/status/trial")
                        if status.is_success and status.json()["connections"][0]["status"] == "ready":
                            break
                    except httpx.ConnectError:
                        pass
                    await asyncio.sleep(.2)
            events, unrelated = asyncio.Queue(), asyncio.Queue()
            all_tools = await connect(stack, [*args, "stdio"], env, events)
            scoped = await connect(stack, [*args, "stdio", "--backend", "first"], env, unrelated)
            assert {t.name for t in (await all_tools.list_tools()).tools} == {"first.blocked", "first.echo"}
            assert {t.name for t in (await scoped.list_tools()).tools} == {"blocked", "echo"}
            profile = (await asyncio.to_thread(desktop, "profiles"))["profiles"][0]
            saved = await asyncio.to_thread(desktop, "save", {"name": "trial", "revision": profile["revision"],
                                                             "backend_name": "second", "backend": backend})
            assert saved["application"] == "active", saved
            await asyncio.wait_for(events.get(), 10)
            stale = await all_tools.call_tool("first.echo", {"text": "old"})
            assert stale.structuredContent["echo"] == "old" and "ag-mcp-gateway/refresh" in stale.meta
            assert "second.echo" in {t.name for t in (await all_tools.list_tools()).tools}
            fresh = await all_tools.call_tool("second.echo", {"text": "new"})
            assert fresh.structuredContent["echo"] == "new" and not fresh.meta
            assert (await scoped.call_tool("echo", {"text": "ok"})).structuredContent["echo"] == "ok"
            assert (await asyncio.to_thread(desktop, "apply"))["application"] == "active"
            await asyncio.sleep(3.2)
            assert process.poll() is None and events.empty() and unrelated.empty()
            print("PASS: live desktop save, one aggregate notification, stale hint, fresh call, unchanged scoped client")
    finally:
        if process.poll() is None:
            process.terminate()
        process.wait(timeout=20)


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as directory:
        asyncio.run(exercise(Path(directory)))
