"""Verify JWT access tokens against one explicitly configured enterprise issuer."""

import asyncio
import json
import re
import ssl
import time
from dataclasses import dataclass
from typing import Literal
from urllib.parse import urlsplit

import httpx
from pydantic import BaseModel, ConfigDict, Field, model_validator

_GUID = re.compile(r"[0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12}", re.ASCII | re.IGNORECASE)
_MAX_JWKS_BYTES = 256 * 1024
_CACHE_SECONDS = 300
_MISS_SECONDS = 15


class InvalidToken(Exception):
    """The bearer token cannot establish a user identity."""


class IdentityUnavailable(Exception):
    """No usable verification keys are available from the configured issuer."""


@dataclass(frozen=True, repr=False)
class Identity:
    """Immutable principal local to one issuer. Never use display names for authorization."""

    subject: str
    groups: frozenset[str]


class OIDCSettings(BaseModel):
    """Pin endpoints out of band so token headers cannot select a key source."""

    model_config = ConfigDict(extra="forbid", strict=True, frozen=True, hide_input_in_errors=True)
    provider: Literal["keycloak", "entra"]
    issuer: str = Field(max_length=1024)
    jwks_uri: str = Field(max_length=1024)
    audience: str = Field(pattern=r"^[!-~]{1,256}$")
    ca_file: str | None = Field(default=None, min_length=1, max_length=1024)
    required_scope: str = Field(pattern=r"^[!-~]{1,256}$")
    groups_claim: str = Field(default="groups", pattern=r"^[!-~]{1,256}$")

    @model_validator(mode="after")
    def check_endpoints(self):
        """Reject ambiguous authorities and tenant-independent Microsoft metadata."""
        for url in (self.issuer, self.jwks_uri):
            parts = urlsplit(url)
            if (not url.startswith("https://") or not parts.hostname or parts.username is not None
                    or parts.port == 0 or parts.netloc.endswith(":") or "?" in url or "#" in url or "\\" in url
                    or not url.isascii() or not url.isprintable() or " " in url):
                raise ValueError("OIDC requires explicit HTTPS endpoints without credentials or query")
        if self.provider == "entra":
            path = urlsplit(self.issuer).path.split("/")
            if len(path) != 3 or not _GUID.fullmatch(path[1]) or path[2] != "v2.0":
                raise ValueError("Entra requires a tenant GUID and v2.0 issuer")
            if not _GUID.fullmatch(self.audience):
                raise ValueError("Entra v2.0 requires the API application GUID")
        return self


def _identifier(value) -> bool:
    """Keep opaque IDs and group labels exact, rejecting blanks and control characters."""
    return isinstance(value, str) and 0 < len(value) <= 512 and value.isprintable() and value.strip() == value


def _identity(claims: dict, settings: OIDCSettings) -> Identity:
    """Distinguish delegated access tokens from ID tokens and reject incomplete membership."""
    if claims.get("iss") != settings.issuer or not _identifier(claims["sub"]):
        raise InvalidToken
    for field in ("exp", "iat", "nbf"):
        if field in claims and type(claims[field]) is not int:
            raise InvalidToken
    if settings.provider == "entra":
        tenant = urlsplit(settings.issuer).path.split("/")[1]
        subject = claims.get("oid")
        scope = claims.get("scp")
        if (claims.get("ver") != "2.0" or claims.get("tid") != tenant or claims.get("idtyp") == "app"
                or not isinstance(subject, str) or not _GUID.fullmatch(subject)):
            raise InvalidToken
        subject = subject.lower()
    else:
        if claims.get("typ") != "Bearer":
            raise InvalidToken
        subject = claims["sub"]
        scope = claims.get("scope")
    if not isinstance(scope, str) or settings.required_scope not in scope.split(" "):
        raise InvalidToken

    # Never fetch a URL carried by an overage claim or infer rights from partial lists.
    distributed = claims.get("_claim_names", {})
    if ("hasgroups" in claims or not isinstance(distributed, dict)
            or "groups" in distributed or settings.groups_claim in distributed):
        raise InvalidToken
    groups = claims.get(settings.groups_claim, [])
    if not isinstance(groups, list) or len(groups) > 512 or not all(_identifier(g) for g in groups):
        raise InvalidToken
    return Identity(subject, frozenset(groups))


class OIDCVerifier:
    """Share a bounded JWKS cache across requests on one event loop."""

    def __init__(self, settings: OIDCSettings, *, transport: httpx.AsyncBaseTransport | None = None):
        """Keep crypto dependencies and outbound clients out of the default desktop mode."""
        import jwt
        from jwt.algorithms import RSAAlgorithm

        self.settings = settings
        self._jwt = jwt
        self._rsa = RSAAlgorithm
        # An internal issuer may use a private CA. Verification remains mandatory.
        trust = ssl.create_default_context(cafile=settings.ca_file) if settings.ca_file else True
        self._http = httpx.AsyncClient(transport=transport, follow_redirects=False,
                                       trust_env=False, verify=trust, timeout=4)
        self._lock = asyncio.Lock()
        self._keys = {}
        self._expires = 0.0
        self._next_refresh = 0.0

    async def close(self):
        """Release the verification client's connection pool at ASGI shutdown."""
        await self._http.aclose()

    def _parse_keys(self, document: dict) -> dict:
        """Select public RS256 signing keys and reject ambiguous signing IDs."""
        entries = document.get("keys") if isinstance(document, dict) else None
        if not isinstance(entries, list) or len(entries) > 128:
            raise IdentityUnavailable
        keys = {}
        for entry in entries:
            if not isinstance(entry, dict):
                raise IdentityUnavailable
            if (entry.get("kty") != "RSA" or entry.get("use", "sig") != "sig"
                    or entry.get("alg", "RS256") != "RS256" or entry.get("key_ops", ["verify"]) != ["verify"]):
                continue
            if self.settings.provider == "entra" and "issuer" in entry:
                tenant = urlsplit(self.settings.issuer).path.split("/")[1]
                if str(entry["issuer"]).replace("{tenantid}", tenant) != self.settings.issuer:
                    continue
            kid = entry.get("kid")
            if not _identifier(kid) or kid in keys or "d" in entry:
                raise IdentityUnavailable
            if not all(isinstance(entry.get(k), str) and len(entry[k]) <= 1400 for k in ("n", "e")):
                raise IdentityUnavailable
            key = self._rsa.from_jwk(entry)
            if not 2048 <= key.key_size <= 8192:
                raise IdentityUnavailable
            keys[kid] = key
        if not keys:
            raise IdentityUnavailable
        return keys

    async def _fetch(self):
        """Limit total time and bytes and expose no request, token or upstream body in errors."""
        try:
            async with asyncio.timeout(6):
                headers = {"Accept-Encoding": "identity"}
                async with self._http.stream("GET", self.settings.jwks_uri, headers=headers) as response:
                    response.raise_for_status()
                    if response.headers.get("content-encoding", "identity") != "identity":
                        raise IdentityUnavailable
                    data = bytearray()
                    async for piece in response.aiter_bytes():
                        if len(data) + len(piece) > _MAX_JWKS_BYTES:
                            raise IdentityUnavailable
                        data.extend(piece)
            return self._parse_keys(json.loads(data))
        except (httpx.HTTPError, TimeoutError, ValueError, TypeError, RecursionError, OverflowError, self._jwt.PyJWTError):
            raise IdentityUnavailable from None

    async def _key(self, kid: str):
        """Coalesce cold starts and throttle unknown key IDs. Never trust an expired cache."""
        # A miss waiting on the provider should not stall work signed with a known key.
        if time.monotonic() < self._expires and kid in self._keys:
            return self._keys[kid]
        async with self._lock:
            now = time.monotonic()
            fresh = now < self._expires
            if fresh and kid in self._keys:
                return self._keys[kid]
            if now < self._next_refresh:
                if fresh:
                    raise InvalidToken
                raise IdentityUnavailable
            self._next_refresh = now + _MISS_SECONDS
            self._keys = await self._fetch()
            self._expires = now + _CACHE_SECONDS
            if kid not in self._keys:
                raise InvalidToken
            # A normal cold start should not delay the first genuine key rotation.
            if not fresh:
                self._next_refresh = 0.0
            return self._keys[kid]

    async def verify(self, token: str) -> Identity:
        """Authenticate one compact JWT and return only issuer-bound identity and group IDs."""
        if not isinstance(token, str) or not 1 <= len(token) <= 32768 or not token.isascii():
            raise InvalidToken
        try:
            header = self._jwt.get_unverified_header(token)
            kid = header.get("kid")
            if (header.get("alg") != "RS256" or not _identifier(kid)
                    or str(header.get("typ")).lower() not in ("jwt", "at+jwt", "application/at+jwt")
                    or any(name in header for name in ("crit", "jwk", "jku", "x5u", "b64"))):
                raise InvalidToken
            key = await self._key(kid)
            claims = self._jwt.decode(
                token, key, algorithms=["RS256"], issuer=self.settings.issuer, audience=self.settings.audience,
                options={"require": ["iss", "aud", "sub", "exp", "iat"]},
            )
            return _identity(claims, self.settings)
        except (self._jwt.PyJWTError, ValueError, TypeError, OverflowError, RecursionError):
            raise InvalidToken from None
