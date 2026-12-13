"""Exercise an AG Design hot update through two live Gateway stdio bridges.

Run on POSIX with both projects' Python dependencies installed. Supply a trusted
Design checkout via --design-root. All state, listeners and executables are private
to this run; no previously installed application or configured profile is used.
"""

import argparse
import asyncio
from contextlib import AsyncExitStack, contextmanager
from datetime import timedelta
from functools import partial
import hashlib
import json
import os
from pathlib import Path
import secrets
import socket
import subprocess
import sys
import tempfile
from time import monotonic

import httpx
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client


GATEWAY_ROOT = Path(__file__).resolve().parents[1]
PROFILE = "design-handoff"
TOKEN_ENV = "HANDOFF_GATEWAY_TOKEN"
EXTRA_TOOL = '''
@service.tool()
def incompatible_example() -> str:
    """Expose a synthetic change to the catalog in one rejected build."""
    return "test"
'''


@contextmanager
def process(root, env, *args):
    """Own only a child started here, including when a verification fails."""
    child = subprocess.Popen([sys.executable, "-B", "-m", *args], cwd=root, env=env,
                             stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL)
    try:
        yield child
    finally:
        if child.poll() is None:
            child.terminate()
            try:
                child.wait(timeout=15)
            except subprocess.TimeoutExpired:
                child.kill()
                child.wait()
                raise


def install(design, command, generation, *, incompatible=False):
    """Turn Design's real entry module into the atomically replaced test executable."""
    source = (design / "ag_design/mcp_server.py").read_text(encoding="utf-8")
    # Keep __file__ on the artifact that Gateway watches, like a frozen executable.
    script = f"""#!{sys.executable}
# test generation {generation}
import sys
sys.dont_write_bytecode = True
sys.path.insert(0, {str(design)!r})
__package__ = 'ag_design'
{source}
service = build_mcp(directory=Path({str(command.parent / 'owner')!r}))
{EXTRA_TOOL if incompatible else ''}
service.run()
"""
    payload = script.encode("utf-8")
    candidate = command.with_suffix(".next")
    candidate.write_bytes(payload)
    candidate.chmod(0o700)
    candidate.replace(command)
    return hashlib.sha256(payload).hexdigest()


def configure(home, command):
    """Create one loopback profile with a single configured Design bridge."""
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    backend = {"transport": "stdio", "command": str(command), "design_hot_reload": True}
    profile = {"name": PROFILE, "listen_port": port, "access_token_env": TOKEN_ENV,
               "backends": {"ag-design": backend}}
    (home / f"{PROFILE}.json").write_text(json.dumps(profile), encoding="utf-8")
    args = ["gateway", "--profiles", str(home), "--state", str(home / "state"), "--profile", PROFILE]
    return args, f"http://127.0.0.1:{port}/api/status/{PROFILE}"


async def wait_owner(owner, endpoint):
    """Capture the HTTP owner's original identity from its private discovery file."""
    async with asyncio.timeout(30):
        while not endpoint.exists():
            if owner.poll() is not None:
                raise RuntimeError("The AG Design owner failed during startup")
            await asyncio.sleep(.1)
    return json.loads(endpoint.read_bytes())["instanceId"]


async def wait_update(http, status_url, daemon, state, active, observed, during=None):
    """Wait for a published update outcome, tolerating the initial listener startup."""
    async with asyncio.timeout(35):
        while True:
            if during is not None:
                await during()
            if daemon.poll() is not None:
                raise RuntimeError("Gateway exited before the expected update")
            try:
                response = await http.get(status_url)
            except httpx.ConnectError:
                if during is not None:
                    raise
                await asyncio.sleep(.2)
                continue
            response.raise_for_status()
            update = response.json()["connections"][0]["design_update"]
            same_artifact = update.get("observed_build") == observed
            if update["state"] == state and same_artifact:
                if update["active_build"] != active:
                    raise RuntimeError("Unexpected active Design build in Gateway status")
                return update
            if same_artifact and state == "active" and update["state"] == "rejected":
                raise RuntimeError(f"Compatible build rejected: {update.get('reason')}")
            await asyncio.sleep(.2)


async def open_client(stack, env, args, *, scoped):
    """Initialize a dedicated SDK session exactly once and keep it through all replacements."""
    command = ["-B", "-m", *args, "stdio"]
    if scoped:
        command.extend(["--backend", "ag-design"])
    params = StdioServerParameters(command=sys.executable, args=command, env=env, cwd=GATEWAY_ROOT)
    streams = await stack.enter_async_context(stdio_client(params))
    client = await stack.enter_async_context(ClientSession(*streams, read_timeout_seconds=timedelta(seconds=15)))
    await client.initialize()
    return client, "design_status" if scoped else "ag-design.design_status"


async def catalog(client):
    """Compare every descriptor on every page, independent of presentation order."""
    page = await client.list_tools()
    descriptors = {}
    while True:
        for tool in page.tools:
            descriptors[tool.name] = tool.model_dump(mode="json", by_alias=True)
        if not page.nextCursor:
            return descriptors
        page = await client.list_tools(cursor=page.nextCursor)


async def read_build(client, name, instance_id):
    """Check that the call reached the original owner through a fingerprinted Design bridge."""
    result = await client.call_tool(name, {})
    status = result.structuredContent
    if status is None and len(result.content) == 1 and result.content[0].type == "text":
        status = json.loads(result.content[0].text)
    if result.isError or not status or status["application"] != "ag-design":
        raise RuntimeError(f"{name} did not return a usable Design status")
    if status["instanceId"] != instance_id:
        raise RuntimeError("Unexpected Design HTTP owner")
    bridge = status["mcpBridge"]
    if bridge["version"] != status["version"]:
        raise RuntimeError("This fixture must use a single Design checkout and version")
    return bridge["buildId"]


async def check_builds(clients, instance_id, allowed):
    """Probe both open clients and reject any unapproved bridge identity."""
    calls = [read_build(client, name, instance_id) for client, name in clients]
    for build in await asyncio.gather(*calls):
        if build not in allowed:
            raise RuntimeError("A client observed an unexpected Design build")


async def verify(design, home, cycles):
    """Exercise compatible replacements and one rejected catalog without reconnecting either client."""
    env = {"HOME": str(home), "TMPDIR": str(home), "PATH": os.defpath,
           "AG_DESIGN_SEARCH_MODEL_DIR": str(home / "models")}
    command = home / "design-bridge"
    current = install(design, command, 0)
    args, status_url = configure(home, command)
    async with AsyncExitStack() as stack:
        owner = stack.enter_context(process(design, env, "ag_design", "--port", "0", "--data-dir",
                                            home / "owner", "--library-dir", home / "library"))
        instance = await wait_owner(owner, home / "owner/endpoint.json")
        token = secrets.token_urlsafe(32)
        env[TOKEN_ENV] = token
        daemon = stack.enter_context(process(GATEWAY_ROOT, env, *args, "serve"))
        headers = {"Authorization": f"Bearer {token}"}
        http = await stack.enter_async_context(httpx.AsyncClient(headers=headers, trust_env=False))
        await wait_update(http, status_url, daemon, "active", current, current)
        clients = [await open_client(stack, env, args, scoped=scoped) for scoped in (True, False)]
        baseline = [await catalog(client) for client, _ in clients]
        await check_builds(clients, instance, {current})
        print(f"Two open clients, {len(baseline[0])} tools, initial build {current[:12]}", flush=True)

        for generation in range(1, cycles + 2):
            reject = generation == 2
            start = monotonic()
            digest = install(design, command, generation, incompatible=reject)
            expected = current if reject else digest
            outcome = "rejected" if reject else "active"
            during = partial(check_builds, clients, instance, {current, expected})
            update = await wait_update(http, status_url, daemon, outcome, expected, digest, during)
            if reject:
                diff = {"added": 1, "removed": 0, "changed": 0}
                if update.get("reason") != "catalog_changed" or update.get("catalog_diff") != diff:
                    raise RuntimeError("The added tool was not identified in the rejection report")
            await check_builds(clients, instance, {expected})
            if [await catalog(client) for client, _ in clients] != baseline:
                raise RuntimeError("A public catalog changed during the handoff")
            current = expected
            print(f"{digest[:12]} {outcome}, serving {current[:12]}, {monotonic() - start:.2f} s", flush=True)


def main():
    """Require a local source root and use disposable storage for the entire test."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--design-root", type=Path, required=True)
    parser.add_argument("--cycles", type=int, default=2, help="Compatible replacements, plus one rejection")
    args = parser.parse_args()
    if args.cycles < 2:
        parser.error("Choose at least two cycles to verify recovery after rejection")
    if os.name != "posix" or any(c.isspace() for c in sys.executable):
        parser.error("Use a POSIX Python interpreter whose executable path contains no spaces")
    with tempfile.TemporaryDirectory(prefix="design-handoff-") as directory:
        asyncio.run(verify(args.design_root.resolve(), Path(directory).resolve(), args.cycles))


if __name__ == "__main__":
    main()
