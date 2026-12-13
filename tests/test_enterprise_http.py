"""Cross-replica authorization through signed JWTs, ASGI, MCP and shared Redis state."""

import asyncio
import json
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from hashlib import sha256
from time import time
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa
from fakeredis import FakeServer
from fakeredis.aioredis import FakeRedis
from mcp import types
from starlette.testclient import TestClient

from gateway.corporate import CorporateAccess
from gateway.enterprise import Enterprise
from gateway.enterprise_policy import EnterpriseSettings
from gateway.http_app import create_app
from gateway.oidc import OIDCVerifier
from gateway.profile import Profile
from gateway.router import Router
from gateway.telemetry import Journal, Telemetry

HOST = "gateway.example.com"
ORIGIN = "https://" + HOST
ISSUER = "https://login.example/realms/trial"
MCP = "/mcp/production/company"
CLUSTER = "/api/admin/cluster"
POLICY = "/api/admin/policy"
SCRAPE = sha256(b"synthetic monitor").hexdigest()
LIST = {"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}}
GRANT = {"group": "operators", "tools": ["orders.read", "reports.*"], "rpm": 40}


@pytest.fixture(scope="module")
def signer():
    """Generate an ephemeral IdP key. Neither the key nor tokens leave the process."""
    return rsa.generate_private_key(public_exponent=65537, key_size=2048)


def headers(key, subject, groups):
    """Sign an access token accepted by the gateway's actual verifier."""
    now = int(time())
    claims = dict(iss=ISSUER, aud="gateway", sub=subject, groups=groups, typ="Bearer",
                  scope="gateway.access", exp=now+120, iat=now-5)
    token = jwt.encode(claims, key, algorithm="RS256", headers={"kid": "default"})
    return {"Authorization": f"Bearer {token}", "Origin": ORIGIN, "Accept": "application/json, text/event-stream"}


@pytest.fixture
def cluster(tmp_path, monkeypatch, signer):
    """Serve two real MCP routers with independent sessions and a single policy store."""
    backend = FakeServer()
    dispatch = AsyncMock(return_value=types.CallToolResult(content=[], structuredContent={"ok": True}))
    settings = EnterpriseSettings.model_validate({
        "namespace": "qa", "admin_groups": ["admins"], "redis_url_env": "QA_REDIS",
        "metrics_token_env": "QA_SCRAPE",
        "users": [{"subject": "restricted", "tools": ["orders.read"], "rpm": 20}],
        "oidc": {"issuer": ISSUER, "audience": "gateway", "provider": "keycloak",
                 "jwks_uri": ISSUER + "/keys", "required_scope": "gateway.access"},
        "login": {"client_id": "panel", "scope": "openid gateway.access",
                  "authorization_endpoint": ISSUER + "/auth", "token_endpoint": ISSUER + "/token"},
    })

    async def certificates(request):
        """Return a synthetic public signing key from the configured URI only."""
        assert str(request.url) == settings.oidc.jwks_uri
        public = jwt.algorithms.RSAAlgorithm.to_jwk(signer.public_key(), as_dict=True)
        return httpx.Response(200, json={"keys": [{**public, "kid": "default"}]})

    async def upstream(name, config, timeout, publish, authorization, *, probe):
        """Register identical names across backends and observe actual dispatch attempts."""
        tools = {}
        names = ["read", "write", "blocked"]
        if name == "orders":
            names.extend(f"item{i:03}" for i in range(100))
        for op in names:
            tools[f"{name}.{op}"] = types.Tool(name=op, inputSchema={"type": "object"})
        publish(name, AsyncMock(call_tool=dispatch), tools, "ready")
        await asyncio.Event().wait()

    monkeypatch.setattr("gateway.connections.run_backend", upstream)

    def replica(name):
        """Create a separate Redis pool, JWT cache and telemetry registry for this pod."""
        profile = Profile.model_validate({
            "name": "company", "environment": "production", "oidc_only": True, "denied": ["reports.blocked"],
            "backends": {k: {"transport": "http", "url": f"https://{k}.example.com/mcp"}
                         for k in ("orders", "reports")},
        })
        router = Router(profile, Telemetry(Journal(tmp_path / name, 65536)))
        service = Enterprise(settings, router, replica=name, metrics_token=SCRAPE,
                             redis_client=FakeRedis(server=backend, decode_responses=True),
                             verifier=OIDCVerifier(settings.oidc, transport=httpx.MockTransport(certificates)))
        app = create_app(router, 8080, None, corporate=CorporateAccess(HOST), enterprise=service)
        return TestClient(app, base_url=ORIGIN, follow_redirects=False)

    with ExitStack() as stack:
        a = stack.enter_context(replica("pod-a"))
        b = stack.enter_context(replica("pod-b"))
        yield SimpleNamespace(a=a, b=b, redis=backend, dispatch=dispatch,
                              admin=headers(signer, "owner", ["admins"]),
                              user=headers(signer, "employee", ["operators"]),
                              other=headers(signer, "another", ["operators"]),
                              restricted=headers(signer, "restricted", ["operators"]))


def policy(client, auth, revision=0, groups=None):
    """Submit a complete policy with its last observed revision."""
    edit = {"revision": revision, "groups": [GRANT] if groups is None else groups}
    return client.put(POLICY, headers=auth, json=edit)


def tool_names(client, auth, path=MCP):
    """Read the actual MCP tools/list response after filtering."""
    response = client.post(path, headers=auth, json=LIST)
    assert response.status_code == 200
    return {entry["name"] for entry in response.json()["result"]["tools"]}


def call(client, auth, tool, path=MCP):
    """Keep the HTTP response visible for quota and upstream error assertions."""
    payload = {"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": tool, "arguments": {}}}
    return client.post(path, headers=auth, json=payload)


def test_oidc_roles_and_monitoring_credentials(cluster):
    """Restrict the scraper to metrics and separate operator identity from tool grants."""
    a = cluster.a
    assert a.get("/api/access").status_code == 401
    assert a.get("/api/access", headers=cluster.admin).json()["role"] == "admin"
    assert a.get("/api/access", headers={**cluster.user, "X-Role": "admin"}).json()["role"] == "user"
    assert a.get(CLUSTER, headers=cluster.user).status_code == 403
    assert policy(a, cluster.user).status_code == 403
    for identity in (cluster.admin, cluster.user):
        assert a.post(MCP, headers=identity, json=LIST).status_code == 403
    scrape = {"Authorization": "Bearer " + SCRAPE}
    assert a.get("/metrics", headers=cluster.user).status_code == 403
    assert a.get("/metrics", headers=cluster.admin).status_code == 200
    metrics = a.get("/metrics", headers=scrape)
    assert metrics.status_code == 200 and "ag_gateway_events_total" in metrics.text
    assert SCRAPE not in metrics.text and "employee" not in metrics.text
    assert a.get(CLUSTER, headers=scrape).status_code == 401
    assert a.post(MCP, headers=scrape, json=LIST).status_code == 401


def test_policy_is_shared_versioned_and_revocable(cluster):
    """Reject stale or invalid changes and apply revocation on the next request."""
    a, b = cluster.a, cluster.b
    info = a.get(CLUSTER, headers=cluster.admin).json()
    assert info["revision"] == 0 and info["groups"] == []
    assert {pod["id"] for pod in info["replicas"]} == {"pod-a", "pod-b"}
    assert "orders.read" in info["catalog"] and "reports.blocked" not in info["catalog"]
    assert policy(a, cluster.admin).status_code == 200
    assert policy(b, cluster.admin, groups=[]).status_code == 409
    invalid = [{**GRANT, "tools": ["unknown.*"]}]
    assert policy(b, cluster.admin, 1, invalid).status_code == 422
    updated = b.get(CLUSTER, headers=cluster.admin).json()
    assert updated["revision"] == 1 and updated["groups"] == [GRANT]
    assert call(b, cluster.user, "orders.read").json()["result"]["structuredContent"]["ok"]
    assert policy(a, cluster.admin, 1, []).status_code == 200
    assert call(b, cluster.user, "orders.read").status_code == 403
    assert cluster.dispatch.await_count == 1


def test_scoped_and_aggregate_authorization(cluster):
    """Prevent direct invocation outside the filtered catalog through either MCP path."""
    a, b = cluster.a, cluster.b
    assert policy(a, cluster.admin).status_code == 200
    assert tool_names(b, cluster.user) == {"orders.read", "reports.read", "reports.write"}
    assert tool_names(a, cluster.user, MCP + "/orders") == {"read"}
    assert tool_names(b, cluster.user, MCP + "/reports") == {"read", "write"}
    assert tool_names(b, cluster.restricted) == {"orders.read"}
    assert b.post(MCP + "/reports", headers=cluster.restricted, json=LIST).status_code == 403
    for backend, tool in (("orders", "write"), ("reports", "blocked")):
        assert call(a, cluster.user, f"{backend}.{tool}").json()["result"]["isError"]
        assert call(b, cluster.user, tool, MCP + "/" + backend).json()["result"]["isError"]
    assert call(b, cluster.restricted, "reports.read").json()["result"]["isError"]
    cluster.dispatch.assert_not_awaited()
    assert call(a, cluster.restricted, "read", MCP + "/orders").json()["result"]["structuredContent"]["ok"]
    assert cluster.dispatch.await_count == 1


def test_shared_personal_budget(cluster):
    """One user cannot gain a fresh request allowance by switching pods or routes."""
    a, b = cluster.a, cluster.b
    assert policy(a, cluster.admin, groups=[{**GRANT, "rpm": 1}]).status_code == 200
    assert call(a, cluster.user, "orders.read").json()["result"]["structuredContent"]["ok"]
    limited = call(b, cluster.user, "read", MCP + "/orders")
    assert limited.status_code == 429 and 0 < int(limited.headers["Retry-After"]) <= 60
    assert call(b, cluster.other, "read", MCP + "/orders").json()["result"]["structuredContent"]["ok"]
    assert cluster.dispatch.await_count == 2


def test_shared_store_outage_blocks_calls(cluster):
    """Never use yesterday's permissions or a replica-local fallback on Redis failure."""
    assert policy(cluster.a, cluster.admin).status_code == 200
    assert tool_names(cluster.b, cluster.user)
    cluster.redis.connected = False
    try:
        assert call(cluster.b, cluster.user, "orders.read").status_code == 503
        cluster.dispatch.assert_not_awaited()
    finally:
        cluster.redis.connected = True


def test_revision_visibility_and_audit(cluster, capsys):
    """Align the discovery version with effective rights and keep audit fields pseudonymous."""
    revision = "/api/catalog-revision/production/company"
    a, b = cluster.a, cluster.b
    assert policy(a, cluster.admin).status_code == 200
    user_version = a.get(revision, headers=cluster.user).json()["version"]
    assert b.get(revision, headers=cluster.user).json()["version"] == user_version
    assert a.get(revision + "?backend=reports", headers=cluster.restricted).status_code == 403
    assert b.get(revision, headers=cluster.restricted).json()["version"] != user_version
    assert call(a, cluster.user, "orders.read").json()["result"]["structuredContent"]["ok"]
    assert call(a, cluster.user, "orders.write").json()["result"]["isError"]
    records = capsys.readouterr().out
    assert "employee" not in records and "operators" not in records and SCRAPE not in records
    assert cluster.user["Authorization"].split()[1] not in records
    events = [json.loads(row) for row in records.splitlines() if row.startswith("{")]
    results = {(event.get("tool"), event.get("outcome")) for event in events if event.get("action") == "tool"}
    assert ("orders.read", "ok") in results
    assert ("orders.write", "denied") in results


def test_public_login_metadata_and_control_plane(cluster):
    """Expose public PKCE parameters only and reject forged authority and invalid policy bodies."""
    a = cluster.a
    login = a.get("/admin/login.json")
    assert login.status_code == 200 and login.json()["issuer"] == ISSUER
    assert login.json()["client_id"] == "panel" and "gateway.access" in login.json()["scope"]
    assert SCRAPE not in login.text and "redis" not in login.text and "admins" not in login.text
    assert "no-store" in login.headers["cache-control"]
    repeated = [("Authorization", source["Authorization"]) for source in (cluster.user, cluster.admin)]
    assert a.get(CLUSTER, headers=repeated).status_code == 401
    assert a.get(CLUSTER, headers={**cluster.admin, "Origin": "https://other.example"}).status_code == 403
    assert a.get(CLUSTER, headers={**cluster.admin, "Host": "other.example"}).status_code == 403
    invalid = {"revision": 0, "groups": [], "admin_groups": []}
    assert a.put(POLICY, headers=cluster.admin, json=invalid).status_code == 422
    assert policy(a, cluster.admin, groups=[GRANT, GRANT]).status_code == 422
    assert policy(a, cluster.admin, groups=[{**GRANT, "tools": ["reports.blocked"]}]).status_code == 422
    assert a.get(CLUSTER, headers=cluster.admin).json()["revision"] == 0


def test_concurrent_operator_edits_have_one_winner(cluster):
    """Simultaneous edits through independent apps cannot clobber the same revision."""
    first = [GRANT]
    second = [{**GRANT, "rpm": 30}]
    with ThreadPoolExecutor(max_workers=2) as pool:
        a = pool.submit(policy, cluster.a, cluster.admin, 0, first)
        b = pool.submit(policy, cluster.b, cluster.admin, 0, second)
        codes = [a.result(timeout=10).status_code, b.result(timeout=10).status_code]
    assert sorted(codes) == [200, 409]
    saved = cluster.b.get(CLUSTER, headers=cluster.admin).json()
    assert saved["revision"] == 1
    assert saved["groups"] == (first if codes[0] == 200 else second)


def test_cursor_respects_effective_grant_on_another_pod(cluster):
    """Reusable cursors carry the visible tool revision, never another person's authority."""
    a, b = cluster.a, cluster.b
    broad = [{**GRANT, "tools": ["orders.*"]}]
    assert policy(a, cluster.admin, groups=broad).status_code == 200
    page = a.post(MCP, headers=cluster.user, json=LIST).json()["result"]
    follow = {**LIST, "params": {"cursor": page["nextCursor"]}}
    tail = b.post(MCP, headers=cluster.user, json=follow).json()["result"]
    names = {tool["name"] for tool in page["tools"] + tail["tools"]}
    assert len(names) == 103 and all(name.startswith("orders.") for name in names)
    assert "error" in b.post(MCP, headers=cluster.restricted, json=follow).json()
    assert policy(a, cluster.admin, revision=1).status_code == 200
    assert "error" in b.post(MCP, headers=cluster.user, json=follow).json()


def test_capacity_refusal_preserves_budget(cluster):
    """Saturating a pod does not consume the user's last shared request."""
    assert policy(cluster.a, cluster.admin, groups=[{**GRANT, "rpm": 1}]).status_code == 200
    boundary = cluster.a.app
    boundary.inflight = boundary.access.max_inflight
    try:
        assert cluster.a.post(MCP, json=LIST, headers=cluster.user).status_code == 503
    finally:
        boundary.inflight = 0
    assert cluster.b.post(MCP, json=LIST, headers=cluster.user).status_code == 200
    assert cluster.a.post(MCP, json=LIST, headers=cluster.user).status_code == 429
    assert boundary.inflight == 0


def test_reconnect_audit_identifies_operator_and_backend(cluster, capsys):
    """A single audit record ties an authenticated operator to a validated backend name."""
    import json
    result = cluster.a.post("/api/admin/reconnect/orders", headers=cluster.admin)
    assert result.status_code == 200
    records = [json.loads(row) for row in capsys.readouterr().out.splitlines() if row.startswith("{")]
    reconnect, = [event for event in records if event["action"] == "reconnect"]
    assert reconnect["backend"] == "orders" and len(reconnect["actor"]) == 64
