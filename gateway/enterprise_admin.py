"""Serve the public PKCE shell and authenticated, versioned cluster controls."""

from pathlib import Path
from urllib.parse import urlsplit

from starlette.responses import FileResponse, JSONResponse, PlainTextResponse
from starlette.routing import Route

from .enterprise import NO_STORE, STORAGE_ERRORS
from .enterprise_policy import Policy, validate_selectors
from .enterprise_store import Conflict

_ASSETS = {
    "/admin": "enterprise-admin.html",
    "/admin/app.js": "enterprise-admin.js",
    "/admin/style.css": "enterprise-admin.css",
    "/admin/primitives.css": "ag-controls/primitives.css",
}


PUBLIC = frozenset(_ASSETS) | {"/admin/login.json"}


async def read_policy(request):
    """Bound operator writes even when transfer encoding omits a content length."""
    if request.headers.get("content-type", "").split(";")[0].strip() != "application/json":
        raise ValueError("JSON required")
    data = bytearray()
    async for chunk in request.stream():
        if len(data) + len(chunk) > 262144:
            raise ValueError("policy too large")
        data.extend(chunk)
    return Policy.model_validate_json(data)


def admin_routes(service):
    """Expose static resources and handlers only on the corporate OIDC application."""
    settings = service.settings
    provider = urlsplit(settings.login.token_endpoint).netloc
    headers = {
        **NO_STORE, "Referrer-Policy": "no-referrer", "X-Content-Type-Options": "nosniff",
        "Content-Security-Policy": "default-src 'none'; script-src 'self'; style-src 'self'; "
                                   "base-uri 'none'; frame-ancestors 'none'; form-action 'none'; "
                                   f"connect-src 'self' https://{provider}",
    }

    async def asset(request):
        """Use only the packaged file for a known route."""
        return FileResponse(Path(__file__).parent / "assets" / _ASSETS[request.scope["path"]], headers=headers)

    async def login(request):
        """Serialize public client parameters without any internal service endpoints."""
        return JSONResponse({**settings.login.model_dump(), "issuer": settings.oidc.issuer}, headers=headers)

    async def metrics(request):
        """Permit only the scraper credential or a verified operator."""
        if request.scope.get("gateway_role") not in {"metrics", "admin"}:
            return PlainTextResponse("Forbidden", 403)
        return service.telemetry.metrics()

    async def cluster(request):
        """Read a fresh policy plus the latest live reports from the shared namespace."""
        if request.scope.get("gateway_role") != "admin":
            return PlainTextResponse("Forbidden", 403)
        try:
            policy = request.scope["policy"]
            replicas = await service.store.replicas()
        except STORAGE_ERRORS:
            return PlainTextResponse("Cluster unavailable", 503, headers=NO_STORE)
        catalog = sorted(service.router.routes.keys() - service.router.profile.denied)
        return JSONResponse({**policy.model_dump(), "replicas": replicas, "catalog": catalog}, headers=NO_STORE)

    async def policy_update(request):
        """An operator may replace tool grants but cannot change issuer or admin groups."""
        if request.scope.get("gateway_role") != "admin":
            return PlainTextResponse("Forbidden", 403)
        try:
            proposed = await read_policy(request)
            validate_selectors(proposed.groups, service.router.profile)
        except ValueError:
            return PlainTextResponse("Invalid policy", 422, headers=NO_STORE)
        try:
            saved = await service.store.replace(proposed)
        except Conflict:
            return PlainTextResponse("Policy has changed", 409, headers=NO_STORE)
        except STORAGE_ERRORS:
            return PlainTextResponse("Cluster unavailable", 503, headers=NO_STORE)
        request.scope["updated_revision"] = saved.revision
        return JSONResponse(saved.model_dump(), headers=NO_STORE)

    return [*(Route(path, asset) for path in _ASSETS), Route("/admin/login.json", login),
            Route("/metrics", metrics), Route("/api/admin/cluster", cluster),
            Route("/api/admin/policy", policy_update, methods=["PUT"])]
