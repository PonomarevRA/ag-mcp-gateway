"""Verify the corporate HTTP contract through the actual ASGI and MCP layers."""

import asyncio
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from hashlib import sha256
from threading import Event
from unittest.mock import AsyncMock

import pytest
from mcp import types
from starlette.testclient import TestClient

from gateway.corporate import CorporateAccess
from gateway.http_app import create_app
from gateway.profile import Profile
from gateway.router import Router
from gateway.telemetry import Journal, Telemetry


HOST = "gateway.example.com"
ORIGIN = f"https://{HOST}"
USER_TOKEN = sha256(b"synthetic client").hexdigest()
ADMIN_TOKEN = sha256(b"synthetic operator").hexdigest()
USER = {"Authorization": f"Bearer {USER_TOKEN}"}
ADMIN = {"Authorization": f"Bearer {ADMIN_TOKEN}"}
MCP_HEADERS = {**USER, "Origin": ORIGIN, "Accept": "application/json, text/event-stream"}
MCP = "/mcp/production/company"
STATUS = "/api/status/production/company"
RECONNECT = "/api/admin/reconnect/orders"


@pytest.fixture
def gateway(tmp_path, monkeypatch):
    """Run real reconnect logic against controllable synthetic HTTP sessions."""
    starts = Counter()
    offline = set()
    dispatch = AsyncMock(return_value=types.CallToolResult(content=[], structuredContent={"ok": True}))

    async def run_backend(name, config, timeout, publish, authorization, *, probe):
        """Publish the same route names in both namespaces, or simulate lost connectivity."""
        starts[name] += 1
        if name in offline:
            publish(name, None, {}, "connection-failed")
            return
        tools = {}
        for tool in ("read", "blocked"):
            tools[f"{name}.{tool}"] = types.Tool(name=tool, inputSchema={"type": "object"})
        session = AsyncMock(call_tool=dispatch)
        publish(name, session, tools, "ready")
        await asyncio.Event().wait()

    monkeypatch.setattr("gateway.connections.run_backend", run_backend)
    profile = Profile.model_validate({
        "name": "company", "environment": "production", "access_token_env": "GATEWAY_USER_TOKEN",
        "backends": {
            name: {"transport": "http", "url": f"https://{name}.example.com/mcp"}
            for name in ("orders", "reports")
        },
        "denied": ["orders.blocked"],
    })
    router = Router(profile, Telemetry(Journal(tmp_path / "logs", 65_536)))

    def client(admin_token=ADMIN_TOKEN, *, local=False, max_inflight=128):
        """Build a client with the ingress Host and no inherited authorization."""
        if local:
            return TestClient(create_app(router, 8080, USER_TOKEN), base_url="http://127.0.0.1:8080")
        access = CorporateAccess(HOST, admin_token, max_inflight=max_inflight)
        app = create_app(router, 8080, USER_TOKEN, corporate=access)
        return TestClient(app, base_url=ORIGIN, follow_redirects=False)

    return client, starts, offline, dispatch


def rpc(client, path, method, params=None):
    """Submit one MCP request as an ordinary user and require a successful envelope."""
    payload = {"jsonrpc": "2.0", "id": 1, "method": method}
    if params is not None:
        payload["params"] = params
    response = client.post(path, headers=MCP_HEADERS, json=payload)
    assert response.status_code == 200
    return response.json()["result"]


def test_user_can_call_allowed_tools_on_both_routes(gateway):
    """Enforce the same tool policy on aggregate and backend-scoped MCP requests."""
    connect, _, _, dispatch = gateway
    with connect() as client:
        for path, prefix in [(MCP, "orders."), (MCP + "/orders", "")]:
            tools = {item["name"] for item in rpc(client, path, "tools/list")["tools"]}
            assert prefix + "read" in tools
            assert prefix + "blocked" not in tools
            ok = rpc(client, path, "tools/call", {"name": prefix + "read", "arguments": {}})
            assert ok["structuredContent"] == {"ok": True}
            blocked = rpc(client, path, "tools/call", {"name": prefix + "blocked", "arguments": {}})
            assert blocked["isError"]
        assert dispatch.await_count == 2
        revision = client.get("/api/catalog-revision/production/company", headers=USER)
        assert revision.status_code == 200
        assert revision.json()["version"]


def test_role_belongs_to_request_and_admin_may_be_absent(gateway):
    """An admin request must never upgrade the next request or an unconfigured identity."""
    connect, starts, _, _ = gateway
    with connect() as client:
        for headers, role in [(USER, "user"), (ADMIN, "admin"), (USER, "user")]:
            response = client.get("/api/access", headers=headers)
            assert response.status_code == 200
            assert response.json()["mode"] == "corporate"
            assert response.json()["canEditProfile"] is False
            assert response.json()["role"] == role
            assert response.json()["canManage"] is (role == "admin")
            assert USER_TOKEN not in response.text and ADMIN_TOKEN not in response.text
    with connect(None) as client:
        assert client.get("/api/access", headers=ADMIN).status_code == 401
        assert client.get("/api/access", headers=USER).json()["canManage"] is False
        previous = starts.copy()
        assert client.post(RECONNECT, headers=USER).status_code == 403
        assert starts == previous


def test_require_one_bearer_and_a_matching_origin(gateway):
    """Ingress forwarding hints do not confer trust, and local UI Basic auth stays local."""
    connect, _, _, _ = gateway
    with connect() as client:
        repeated = [("Authorization", USER["Authorization"]), ("Authorization", ADMIN["Authorization"])]
        for path in ("/api/access", STATUS, MCP):
            assert client.get(path).status_code == 401
            assert client.get(path, headers={"Authorization": "Bearer invalid"}).status_code == 401
            assert client.get(path, auth=("gateway", ADMIN_TOKEN)).status_code == 401
            assert client.get(path, headers=repeated).status_code == 401
        for extra in ({"Host": "other.example.com", "X-Forwarded-Host": HOST}, {"Origin": "http://" + HOST},
                      {"Origin": "https://other.example.com"}):
            assert client.get("/api/access", headers={**ADMIN, **extra}).status_code == 403


def test_only_admin_can_inspect_and_reconnect(gateway):
    """Verify that access decisions happen before dispatching a connection change."""
    connect, starts, _, _ = gateway
    with connect() as client:
        assert client.get(STATUS, headers=USER).status_code == 403
        assert client.post(RECONNECT).status_code == 401
        assert client.post(RECONNECT, headers={**ADMIN, "Origin": "https://other.example.com"}).status_code == 403
        assert client.post(RECONNECT, headers={**USER, "X-Role": "admin"}).status_code == 403
        assert starts == {"orders": 1, "reports": 1}
        status = client.get(STATUS, headers=ADMIN)
        assert status.status_code == 200
        assert USER_TOKEN not in status.text and ADMIN_TOKEN not in status.text
        changed = client.post(RECONNECT, headers=ADMIN)
        assert changed.status_code == 200
        assert changed.json() == {"scope": "pod", "backend": "orders", "reconnected": True}
        assert starts == {"orders": 2, "reports": 1}


def test_local_control_surfaces_are_not_corporate_routes(gateway):
    """Keep local forms, profile mutations and management MCP unavailable to both roles."""
    connect, starts, _, _ = gateway
    with connect() as client:
        for method, path in [("GET", "/"), ("GET", "/settings"), ("POST", "/settings"),
                             ("POST", "/credentials/orders"), ("POST", "/reconnect/orders"),
                             ("POST", "/modules"), ("POST", "/manage/production/company")]:
            assert client.request(method, path, headers=USER).status_code == 403
            assert client.request(method, path, headers=ADMIN).status_code in (403, 404)
        assert starts == {"orders": 1, "reports": 1}


def test_readiness_recovers_without_restarting_the_pod(gateway):
    """Probes accept the internal pod host and reveal no private backend status."""
    connect, _, offline, _ = gateway
    offline.add("orders")
    with connect() as client:
        pod = {"Host": "10.0.0.2:8080"}
        assert client.get("/livez", headers=pod).status_code == 200
        assert client.get("/api/access", headers={**pod, **ADMIN}).status_code == 403
        response = client.get("/readyz", headers=pod)
        assert response.status_code == 503
        assert "orders" not in response.text and "reports" not in response.text
        for path in (MCP, MCP + "/reports", "/api/catalog-revision/production/company"):
            rejected = client.get(path, headers=USER)
            assert rejected.status_code == 503
            assert rejected.headers["cache-control"] == "no-store"
        assert client.get("/api/access", headers=USER).is_success
        assert client.get(STATUS, headers=ADMIN).is_success
        offline.clear()
        assert client.post(RECONNECT, headers=ADMIN).is_success
        assert client.get("/readyz", headers=pod).status_code == 200
        assert rpc(client, MCP, "tools/list")["tools"]


def test_local_owner_has_management_by_default(gateway):
    """The same production profile retains the local owner's permissions on loopback."""
    connect, _, _, _ = gateway
    with connect(local=True) as client:
        assert client.get("/api/access").status_code == 401
        response = client.get("/api/access", headers=USER)
        assert response.status_code == 200
        assert response.json() == {"mode": "local", "role": "admin", "canManage": True, "canEditProfile": True}


def test_failed_replacement_preserves_active_worker(gateway):
    """A failed operator reconnect cannot remove a working upstream or change its readiness."""
    connect, starts, offline, dispatch = gateway
    with connect() as client:
        offline.add("orders")
        response = client.post(RECONNECT, headers=ADMIN)
        assert response.status_code == 502
        assert response.json() == {"scope": "pod", "backend": "orders", "reconnected": False}
        assert starts == {"orders": 2, "reports": 1}
        assert client.get("/readyz").status_code == 200
        result = rpc(client, MCP, "tools/call", {"name": "orders.read", "arguments": {}})
        assert result["structuredContent"] == {"ok": True}
        dispatch.assert_awaited_once()


def test_overload_sheds_requests_and_keeps_probes_available(gateway):
    """Hold one call in flight and verify scoped calls compete for the same pod budget."""
    connect, _, _, dispatch = gateway
    entered = Event()
    release = Event()

    async def hold_call(*args, **kwargs):
        """Signal only after dispatch and bound the wait even if the test fails."""
        entered.set()
        assert await asyncio.to_thread(release.wait, 5)
        return types.CallToolResult(content=[], structuredContent={"ok": True})

    dispatch.side_effect = hold_call
    params = {"name": "orders.read", "arguments": {}}
    with connect(max_inflight=1) as client, ThreadPoolExecutor(max_workers=1) as pool:
        first = pool.submit(rpc, client, MCP, "tools/call", params)
        try:
            assert entered.wait(5)
            rejected = client.post(MCP + "/orders", headers=MCP_HEADERS, json={
                "jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "read", "arguments": {}},
            })
            assert rejected.status_code == 503
            dispatch.assert_awaited_once()
            assert client.get("/livez").status_code == 200
            assert client.get("/readyz").status_code == 200
        finally:
            release.set()
        assert first.result(timeout=5)["structuredContent"] == {"ok": True}
        assert rpc(client, MCP, "tools/call", params)["structuredContent"] == {"ok": True}
        assert dispatch.await_count == 2
