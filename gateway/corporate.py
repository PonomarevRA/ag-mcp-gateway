"""Expose a small stateless data plane and separate pod-local operator actions."""

import logging
import re
from dataclasses import dataclass, field
from hmac import compare_digest

from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse, PlainTextResponse
from starlette.routing import Route

from .connections import ReauthorizationError
from .http_access import access_info
from .profile import HttpBackend, Profile, mcp_path, secret
from .token_secrets import valid_token

_LOG = logging.getLogger("gateway")
_NO_STORE = {"Cache-Control": "no-store"}
_LABEL = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?")


@dataclass(frozen=True)
class CorporateAccess:
    """Trusted ingress authority and optional operator credential, supplied at startup."""

    host: str
    admin_token: str | None = field(default=None, repr=False)
    max_inflight: int = 128

    def __post_init__(self):
        """Accept only a lowercase DNS authority with an optional explicit port."""
        domain, sep, port = self.host.partition(":")
        if len(domain) > 253 or not all(_LABEL.fullmatch(label) for label in domain.split(".")):
            raise ValueError("invalid corporate public host")
        if sep and not (re.fullmatch("[1-9][0-9]{0,4}", port) and int(port) <= 65535):
            raise ValueError("invalid corporate public port")
        if not 1 <= self.max_inflight <= 4096:
            raise ValueError("max-inflight must be in 1..4096")

    def validate(self, profile: Profile, token: str | None):
        """Fail closed before opening a listener or starting any upstream workers."""
        if profile.environment != "production" or not (profile.access_token_env or profile.oidc_only) or profile.access_token_keychain:
            raise ValueError("corporate mode requires production with access_token_env only")
        if profile.management_bridge or profile.singleflight:
            raise ValueError("corporate mode forbids local management and shared singleflight")
        if profile.oidc_only:
            if token is not None or self.admin_token is not None:
                raise ValueError("shared tokens are disabled for OIDC profiles")
        elif not token or len(token) < 32 or not valid_token(token):
            raise ValueError("corporate user token requires 32..8192 printable ASCII bytes")
        admin = self.admin_token
        if admin is not None and (len(admin) < 32 or not valid_token(admin) or compare_digest(token, admin)):
            raise ValueError("corporate admin token must be strong and distinct")
        for backend in profile.backends.values():
            if not isinstance(backend, HttpBackend) or backend.basic_keychain or backend.bearer_token_keychain:
                raise ValueError("corporate mode requires HTTP backends without Keychain")
            if backend.forward_session_context or backend.session_args:
                raise ValueError("corporate mode does not forward local session context")
            upstream = secret(backend.bearer_token_env)
            if upstream is not None and upstream in (token, admin):
                raise ValueError("upstream and gateway credentials must differ")


class CorporateBoundary:
    """Authenticate each request independently and keep overload away from probes."""

    def __init__(self, app, access, token, router, health, enterprise=None):
        """Capture a fixed user route set for the lifetime of this immutable profile."""
        self.app = app
        self.access = access
        self.user_token = token
        self.health = health
        self.enterprise = enterprise
        key = router.profile.endpoint_key
        self.mcp_paths = {mcp_path(key): None}
        self.mcp_paths.update({mcp_path(key, name): name for name in router.profile.backends})
        self.catalog_path = f"/api/catalog-revision/{key}"
        self.inflight = 0

    def _role(self, headers):
        """Reject ambiguous credentials and ignore any asserted forwarded role."""
        values = headers.getlist("authorization")
        if len(values) != 1:
            return None
        kind, _, value = values[0].partition(" ")
        if kind.lower() != "bearer" or not valid_token(value):
            return None
        if compare_digest(value, self.user_token):
            return "user"
        if self.access.admin_token and compare_digest(value, self.access.admin_token):
            return "admin"
        return None

    async def _check(self, request, path):
        """Answer probes directly so they can never reach a privileged handler."""
        if request.method == "GET" and path in ("/livez", "/readyz"):
            if path == "/readyz" and (not self.health.ready() or (self.enterprise and not self.enterprise.healthy)):
                return PlainTextResponse("not ready", 503, headers=_NO_STORE)
            return PlainTextResponse("ok", headers=_NO_STORE)
        headers = request.headers
        if (headers.getlist("host") != [self.access.host]
                or headers.getlist("origin") not in ([], ["https://" + self.access.host])):
            return PlainTextResponse("Invalid origin", 403)
        if self.enterprise is not None:
            return await self.enterprise.authorize(request, path, self)
        role = self._role(headers)
        if role is None:
            return PlainTextResponse("Authorization required", 401, headers={"WWW-Authenticate": "Bearer"})
        if path not in self.mcp_paths and path not in ("/api/access", self.catalog_path) and role != "admin":
            return PlainTextResponse("Forbidden", 403)
        # A load balancer may still send requests on a connection to an unready pod.
        if (path in self.mcp_paths or path == self.catalog_path) and not self.health.ready():
            return PlainTextResponse("Gateway not ready", 503, headers=_NO_STORE)
        request.scope["gateway_role"] = role
        return None

    async def __call__(self, scope, receive, send):
        """Limit concurrent MCP requests on this event loop without queuing writes."""
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        path = scope["path"]
        response = await self._check(Request(scope), path)
        if response is not None:
            await response(scope, receive, send)
            return
        limited = path in self.mcp_paths
        if limited and self.inflight >= self.access.max_inflight:
            if self.enterprise:
                self.enterprise.telemetry.event("mcp", "limited", actor=scope["grants"].actor)
            await PlainTextResponse("Gateway busy", 503, headers=_NO_STORE)(scope, receive, send)
            return
        if limited:
            self.inflight += 1
        try:
            if self.enterprise is not None:
                if limited:
                    refusal = await self.enterprise.consume(scope["grants"])
                    if refusal is not None:
                        await refusal(scope, receive, send)
                        return
                await self.enterprise.dispatch(self.app, scope, receive, send)
            else:
                await self.app(scope, receive, send)
        finally:
            if limited:
                self.inflight -= 1


def corporate_app(router, access, token, lifespan, data_routes, status, health, enterprise=None):
    """Mount only MCP, access discovery and narrow operator routes in a replica."""
    async def permissions(request):
        """Report this request's effective role without returning credentials."""
        return access_info(request.scope["gateway_role"], "corporate")

    async def reconnect(request):
        """Replace one upstream on this pod without modifying shared configuration."""
        if request.scope["gateway_role"] != "admin":
            return PlainTextResponse("Forbidden", 403)
        name = request.path_params["backend"]
        if name not in router.profile.backends:
            return PlainTextResponse("Unknown backend", 404)
        request.scope["reconnect_backend"] = name
        try:
            ok = await router.connections.reconnect(name)
            code = 200 if ok else 502
        except ReauthorizationError as error:
            code = 409 if str(error) == "busy" else 502
        _LOG.info("corporate.reconnect backend=%s status=%d", name, code)
        return JSONResponse({"scope": "pod", "backend": name, "reconnected": code == 200},
                            status_code=code, headers=_NO_STORE)

    routes = [*data_routes, Route("/api/access", permissions),
              Route(f"/api/status/{router.profile.endpoint_key}", status),
              Route("/api/admin/reconnect/{backend}", reconnect, methods=["POST"])]
    if enterprise is not None:
        from .enterprise_admin import admin_routes
        routes.extend(admin_routes(enterprise))
    app = Starlette(routes=routes, lifespan=lifespan)
    app.router.redirect_slashes = False
    return CorporateBoundary(app, access, token, router, health, enterprise)
