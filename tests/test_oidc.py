"""Use synthetic RSA signers and an HTTP fixture to exercise issuer and rotation boundaries."""

import asyncio
import time
from types import SimpleNamespace

import httpx
import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa
from pydantic import ValidationError

from gateway.oidc import Identity, IdentityUnavailable, InvalidToken, OIDCSettings, OIDCVerifier

TENANT = "11111111-2222-3333-4444-555555555555"
APPLICATION = "22222222-3333-4444-5555-666666666666"
USER = "33333333-4444-5555-6666-777777777777"
ISSUER = "https://login.microsoftonline.com/" + TENANT + "/v2.0"


@pytest.fixture(scope="module")
def signers():
    """Generate distinct RSA identities for a rollover and an unrelated issuer."""
    return [rsa.generate_private_key(public_exponent=65537, key_size=2048) for _ in range(2)]


def public(private, kid="first"):
    """Build the public portion of a synthetic IdP signing key."""
    raw = jwt.algorithms.RSAAlgorithm.to_jwk(private.public_key(), as_dict=True)
    return {**raw, "use": "sig", "kid": kid}


def settings(**overrides):
    """Provide one Keycloak realm by default and permit isolated contract changes."""
    config = dict(provider="keycloak", issuer="https://login.example/realms/demo",
                  audience="gateway", jwks_uri="https://login.example/certs", required_scope="gateway.access")
    return OIDCSettings(**{**config, **overrides})


def token(key, *, kid="first", overrides=None, remove=(), headers=None):
    """Sign temporary claims without transmitting the token or retaining the key."""
    now = int(time.time())
    claims = dict(iss=settings().issuer, aud=["gateway", "account"], sub="demo", exp=now+120, iat=now-20,
                  typ="Bearer", scope="openid gateway.access", groups=["ops", "readers", "readers"])
    claims.update(overrides or {})
    for name in remove:
        claims.pop(name)
    return jwt.encode(claims, key, algorithm="RS256", headers={"kid": kid, **(headers or {})})


def fixture(signers):
    """Capture outgoing requests and support hot key replacement and endpoint errors."""
    state = SimpleNamespace(requests=[], response=httpx.Response(200, json={"keys": [public(signers[0])]}))

    async def serve(request):
        """Respond only to the configured certificate endpoint without a bearer header."""
        state.requests.append(request)
        assert request.method == "GET" and str(request.url) == settings().jwks_uri
        assert "authorization" not in request.headers
        await asyncio.sleep(.001)
        return state.response

    state.transport = httpx.MockTransport(serve)
    return state


def check(verifier, run):
    """Keep all coroutines, including client disposal, on the same event loop."""
    async def exercise():
        """Close the HTTP pool even when a test fails."""
        try:
            await run(verifier)
        finally:
            await verifier.close()

    asyncio.run(exercise())


def test_keycloak_subject_and_configurable_group_mapping(signers):
    """Use only the configured group claim and preserve the case of exact role names."""
    state = fixture(signers)

    async def claims(verifier):
        """Exercise member and non-member tokens with a shared cached signing key."""
        signed = token(signers[0], overrides={"departments": ["Ops", "/Tools", "Ops"]})
        assert await verifier.verify(signed) == Identity("demo", frozenset(["Ops", "/Tools"]))
        assert await verifier.verify(token(signers[0])) == Identity("demo", frozenset())
        assert len(state.requests) == 1

    check(OIDCVerifier(settings(groups_claim="departments"), transport=state.transport), claims)


def test_single_tenant_entra(signers):
    """Authenticate an Entra v2 delegated access token and reject other tenants or ID tokens."""
    state = fixture(signers)
    issuer_template = ISSUER.replace(TENANT, "{tenantid}")
    state.response = httpx.Response(200, json={"keys": [{**public(signers[0]), "issuer": issuer_template}]})
    config = settings(provider="entra", issuer=ISSUER, audience=APPLICATION)
    valid = dict(iss=ISSUER, aud=APPLICATION, oid=USER, ver="2.0", tid=TENANT, scp="other gateway.access")

    async def verify_entra(verifier):
        """Check stable identity with delegated access and exact issuer binding."""
        signed = token(signers[0], overrides=valid, remove=["typ", "scope"])
        assert await verifier.verify(signed) == Identity(USER, frozenset(["ops", "readers"]))
        for overrides in ({"tid": USER}, {"ver": "1.0"}, {"oid": "demo"}, {"iss": ISSUER.replace(TENANT, USER)},
                          {"idtyp": "app"}, {"scp": None}, {"scp": "gateway.access.more"}, {"aud": "gateway"},
                          {"hasgroups": True}, {"_claim_names": {"groups": "src1"}}):
            with pytest.raises(InvalidToken):
                await verifier.verify(token(signers[0], overrides={**valid, **overrides}, remove=["typ", "scope"]))

    check(OIDCVerifier(config, transport=state.transport), verify_entra)


@pytest.mark.parametrize("override", [
    {"issuer": "http://login.example"}, {"jwks_uri": "https://key@id.example/s"},
    {"issuer": "https://gateway.example/?users"}, {"jwks_uri": "https://id.example/s#end"},
    {"audience": ""}, {"required_scope": "other gateway.access"}, {"role": "admin"},
    {"issuer": "https://login.microsoftonline.com/common/v2.0", "provider": "entra", "audience": APPLICATION},
    {"issuer": ISSUER, "provider": "entra", "audience": "not-a-guid"},
])
def test_bad_configuration(override):
    """Reject ambiguous trust settings before making a network request."""
    with pytest.raises(ValidationError):
        settings(**override)


def test_signature_claims_and_token_kind(signers):
    """Never infer roles from incomplete membership, unrelated issuers or an ID token."""
    state = fixture(signers)

    async def reject(verifier):
        """Require a signed, in-date access token for this exact API."""
        for overrides in ({"exp": 1}, {"iat": int(time.time())+600}, {"exp": "12345678900"},
                          {"nbf": int(time.time())+1000}, {"iss": "https://other.example"},
                          {"aud": "other"}, {"typ": "ID"}, {"scope": "not-gateway.access"},
                          {"groups": "ops"}, {"groups": ["ops", None]}, {"groups": ["ops"]*513}, {"sub": "\n"}):
            with pytest.raises(InvalidToken):
                await verifier.verify(token(signers[0], overrides=overrides))
        for claim in ("iat", "exp", "sub", "scope", "aud", "iss", "typ"):
            with pytest.raises(InvalidToken):
                await verifier.verify(token(signers[0], remove=[claim]))
        for signed in (token(signers[1]), "invalid", "x"*32769, "é", "abc.def.ghi",
                       jwt.encode({"sub": "demo"}, "a"*40, algorithm="HS256", headers={"kid": "first"}),
                       token(signers[0], headers={"jku": "https://other.example"}),
                       token(signers[0], headers={"typ": "id+jwt"})):
            with pytest.raises(InvalidToken) as error:
                await verifier.verify(signed)
            assert signed not in str(error.value)
        assert len(state.requests) == 1

    check(OIDCVerifier(settings(), transport=state.transport), reject)


def test_rollover_coalesces_fetches_and_expires_keys(signers, monkeypatch):
    """Concurrent requests on a new key use one refresh and drop removed keys immediately."""
    clock = SimpleNamespace(monotonic=lambda: 1200)
    monkeypatch.setattr("gateway.oidc.time", clock)
    state = fixture(signers)
    first, second = token(signers[0]), token(signers[1], kid="second")

    async def rollover(verifier):
        """Rotate and then expire a cached key during an outage without stale-token acceptance."""
        await asyncio.gather(*(verifier.verify(first) for _ in range(10)))
        state.response = httpx.Response(200, json={"keys": [public(signers[1], "second")]})
        await asyncio.gather(*(verifier.verify(second) for _ in range(10)))
        with pytest.raises(InvalidToken):
            await verifier.verify(first)
        assert len(state.requests) == 2
        clock.monotonic = lambda: 1600
        state.response = httpx.Response(503, text="synthetic-private-upstream")
        for _ in range(3):
            with pytest.raises(IdentityUnavailable) as error:
                await verifier.verify(second)
            assert "synthetic-private-upstream" not in str(error.value)
        assert len(state.requests) == 3

    check(OIDCVerifier(settings(), transport=state.transport), rollover)


def test_unknown_signing_ids_are_rate_limited(signers):
    """Bound key misses independently of the untrusted key name."""
    state = fixture(signers)

    async def unknown(verifier):
        """Never forward token-directed keys or metadata to the issuer."""
        for index in range(5):
            with pytest.raises(InvalidToken):
                await verifier.verify(token(signers[1], kid=f"unknown-{index}"))
        assert len(state.requests) == 1
        assert (await verifier.verify(token(signers[0]))).subject == "demo"

    check(OIDCVerifier(settings(), transport=state.transport), unknown)


def test_bad_jwks_is_not_an_authorization(signers):
    """Reject duplicates, untrusted key scope, unsupported algorithms, redirects and large replies."""
    key = public(signers[0])
    config = settings(provider="entra", issuer=ISSUER, audience=APPLICATION)
    for response in (httpx.Response(200, json={"keys": [key, key]}),
                     httpx.Response(200, json={"keys": [{**key, "issuer": ISSUER.replace(TENANT, USER)}]}),
                     httpx.Response(200, json={"keys": [{**key, "alg": "HS256"}]}),
                     httpx.Response(200, json={"keys": [{**key, "e": 1}]}),
                     httpx.Response(200, json={"keys": [{**key, "n": "!"}]}),
                     httpx.Response(200, content=b"[" * 300000),
                     httpx.Response(302, headers={"location": "https://other.example"})):
        state = fixture(signers)
        state.response = response

        async def reject(verifier):
            """Reject access without requesting another location."""
            with pytest.raises(IdentityUnavailable):
                await verifier.verify(token(signers[0]))
            assert len(state.requests) == 1

        check(OIDCVerifier(config, transport=state.transport), reject)


def test_miss_does_not_block_known_key(signers):
    """Keep serving known keys during an asynchronous rotation lookup."""
    started, release = asyncio.Event(), asyncio.Event()
    calls = []

    async def serve(request):
        """Hold the second certificate request until a known key has been served."""
        calls.append(request)
        if len(calls) == 2:
            started.set()
            await release.wait()
            raise httpx.ReadTimeout("synthetic transport failure")
        return httpx.Response(200, json={"keys": [public(signers[0])]})

    async def verify(verifier):
        """Exercise a regular request concurrently with a failed refresh."""
        signed = token(signers[0])
        await verifier.verify(signed)
        miss = asyncio.create_task(verifier.verify(token(signers[1], kid="second")))
        try:
            async with asyncio.timeout(2):
                await started.wait()
                assert (await verifier.verify(signed)).subject == "demo"
        finally:
            release.set()
            with pytest.raises(IdentityUnavailable):
                await miss

    check(OIDCVerifier(settings(), transport=httpx.MockTransport(serve)), verify)
