"""Bind per-request OIDC permissions to shared policy, telemetry and corporate MCP dispatch."""

import asyncio
import os
import socket
from contextlib import asynccontextmanager
from hmac import compare_digest
from time import monotonic

from redis.exceptions import RedisError
from starlette.responses import PlainTextResponse

from .enterprise_policy import EnterpriseSettings, resolve, validate_selectors
from .enterprise_store import SharedStore, open_redis
from .enterprise_telemetry import EnterpriseTelemetry
from .oidc import IdentityUnavailable, InvalidToken, OIDCVerifier
from .profile import secret
from .router import tool_error
from .token_secrets import valid_token

NO_STORE = {"Cache-Control": "no-store"}
STORAGE_ERRORS = (RedisError, OSError, ValueError)


class Enterprise:
    """One instance belongs to a single corporate application and ASGI lifespan."""

    def __init__(self, settings: EnterpriseSettings, router, *, replica=None, redis_client=None,
                 verifier=None, metrics_token=None):
        """Keep all optional enterprise dependencies outside the standard Gateway path."""
        self.settings = settings
        self.router = router
        self.replica = replica or os.environ.get("POD_NAME") or socket.gethostname()
        validate_selectors(settings.users, router.profile)
        self.scraper = metrics_token if metrics_token is not None else secret(settings.metrics_token_env)
        if self.scraper is not None:
            if not valid_token(self.scraper) or len(self.scraper) < 32:
                raise ValueError("invalid metrics credential")
            for backend in router.profile.backends.values():
                if self.scraper == secret(backend.bearer_token_env):
                    raise ValueError("metrics and upstream credentials must differ")
        client = redis_client if redis_client is not None else open_redis(settings)
        self.store = SharedStore(client, settings, router.profile)
        self.verifier = verifier or OIDCVerifier(settings.oidc)
        self.telemetry = EnterpriseTelemetry(router.profile.endpoint_key, self.replica, settings.otlp_endpoint)
        self.healthy = False

    async def heartbeat(self, health):
        """Refresh ephemeral membership without disclosing any tool arguments or identities."""
        policy = await self.store.current()
        backends = []
        for name, status in self.router.statuses.items():
            worker = self.router.connections.active.get(name)
            backends.append({"name": name, "status": status, "tools": len(worker.tools) if worker else 0})
        await self.store.announce(self.replica, health.ready(), backends, policy.revision)
        self.healthy = True

    async def _report(self, health):
        """Degrade readiness on storage failure and recover without a restart."""
        try:
            await self.heartbeat(health)
        except STORAGE_ERRORS:
            self.healthy = False
            self.telemetry.event("storage", "unavailable")

    @asynccontextmanager
    async def running(self, health):
        """Own background heartbeats and flush the OTLP queue on shutdown."""
        self.health = health

        async def monitor():
            """Maintain a 30-second membership lease with room for missed heartbeats."""
            while True:
                await asyncio.sleep(5)
                await self._report(health)

        await self._report(health)
        task = asyncio.create_task(monitor())
        try:
            yield
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
            await self.verifier.close()
            await self.store.client.aclose()
            await asyncio.to_thread(self.telemetry.close)

    def rejected(self, action, code, *, actor="anonymous", retry=None):
        """Record a bounded decision and never return provider or storage details."""
        outcome = {401: "unauthorized", 403: "denied", 429: "limited", 503: "unavailable"}[code]
        self.telemetry.event(action, outcome, actor=actor)
        headers = dict(NO_STORE)
        if code == 401:
            headers["WWW-Authenticate"] = "Bearer"
        if retry:
            headers["Retry-After"] = str(retry)
        return PlainTextResponse(outcome, code, headers=headers)

    async def authorize(self, request, path, boundary):
        """Authenticate every request before reading the current policy on this pod."""
        from .enterprise_admin import PUBLIC
        if request.method == "GET" and path in PUBLIC:
            return None
        values = request.headers.getlist("authorization")
        if len(values) != 1:
            return self.rejected("auth", 401)
        scheme, _, token = values[0].partition(" ")
        if scheme.lower() != "bearer" or not token.isascii() or not 1 <= len(token) <= 32768:
            return self.rejected("auth", 401)
        if path == "/metrics" and self.scraper and compare_digest(token, self.scraper):
            request.scope["gateway_role"] = "metrics"
            return None
        try:
            identity = await self.verifier.verify(token)
        except InvalidToken:
            return self.rejected("auth", 401)
        except IdentityUnavailable:
            return self.rejected("auth", 503)
        try:
            policy = await self.store.current()
            grants = resolve(self.settings, identity, policy)
            request.scope["gateway_role"] = "admin" if grants.admin else "user"
            request.scope["grants"] = grants
            request.scope["policy"] = policy
            if path in boundary.mcp_paths or path == boundary.catalog_path:
                return self._admit(request, path, boundary, grants)
            if path != "/api/access" and not grants.admin:
                return self.rejected("access", 403, actor=grants.actor)
        except STORAGE_ERRORS:
            self.healthy = False
            return self.rejected("storage", 503)
        return None

    def _admit(self, request, path, boundary, grants):
        """Reject unauthorized scopes and incomplete catalogs before reserving a request slot."""
        if path == boundary.catalog_path:
            backend = request.query_params.get("backend")
        else:
            backend = boundary.mcp_paths.get(path)
        if not grants.tools or (backend is not None and not grants.backend(backend)):
            return self.rejected("access", 403, actor=grants.actor)
        if not self.health.ready() or not self.healthy:
            return self.rejected("mcp", 503, actor=grants.actor)
        return None

    async def consume(self, grants):
        """Debit only after reserving a pod slot. Capacity refusals must not cost quota."""
        try:
            retry = await self.store.consume(grants)
        except STORAGE_ERRORS:
            self.healthy = False
            return self.rejected("storage", 503, actor=grants.actor)
        if retry:
            return self.rejected("quota", 429, actor=grants.actor, retry=retry)
        return None

    async def tool(self, request, backend, name, arguments, metadata):
        """Filter direct calls independently of listing, and audit only known route names."""
        grants = request.scope["grants"]
        qualified = f"{backend}.{name}" if backend is not None else name
        known = qualified if qualified in self.router.routes else None
        started = monotonic()
        outcome = "error"
        try:
            if not known or not grants.allows(qualified) or qualified in self.router.profile.denied:
                outcome = "denied"
                return tool_error("Tool unavailable for this identity")
            result = await self.router.call(qualified, arguments, metadata=metadata)
            outcome = "error" if result.isError else "ok"
            return result
        finally:
            self.telemetry.event("tool", outcome, actor=grants.actor, tool=known,
                                 backend=known.partition(".")[0] if known else None,
                                 duration=monotonic() - started, revision=grants.revision,
                                 traceparent=request.headers.get("traceparent"))

    async def dispatch(self, app, scope, receive, send):
        """Expose action outcomes without recording external paths, input values or headers."""
        if "grants" not in scope and scope.get("gateway_role") != "metrics":
            return await app(scope, receive, send)
        path = scope["path"]
        action = {"/api/admin/cluster": "cluster", "/api/admin/policy": "policy",
                  "/api/access": "access", "/metrics": "metrics"}.get(path, "access")
        if path.startswith("/mcp/"):
            action = "mcp"
        elif path.startswith("/api/catalog-revision/"):
            action = "catalog"
        elif path.startswith("/api/admin/reconnect/"):
            action = "reconnect"
        started = monotonic()
        code = 500

        async def observe(message):
            """Capture status without buffering streaming messages or reading payloads."""
            nonlocal code
            if message["type"] == "http.response.start":
                code = message["status"]
            await send(message)

        try:
            await app(scope, receive, observe)
        finally:
            grants = scope.get("grants")
            outcome = {403: "denied", 409: "conflict", 503: "unavailable"}.get(code, "ok" if code < 400 else "error")
            self.telemetry.event(action, outcome, actor=grants.actor if grants else "anonymous",
                                 revision=scope.get("updated_revision", grants.revision if grants else None),
                                 backend=scope.get("reconnect_backend"), duration=monotonic() - started)
