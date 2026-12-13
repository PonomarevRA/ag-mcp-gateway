"""Validate deployment-owned identity settings and the operator-managed allowlist."""

from dataclasses import dataclass
from hashlib import sha256
from pathlib import Path
from typing import Annotated
from urllib.parse import urlsplit
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, model_validator

from .oidc import Identity, OIDCSettings
from .profile import EnvName, Profile


class StrictModel(BaseModel):
    """Treat unknown fields and implicit conversions as configuration errors."""

    model_config = ConfigDict(extra="forbid", strict=True, hide_input_in_errors=True, frozen=True)


Selector = Annotated[str, Field(max_length=128, pattern=r"^[a-zA-Z0-9_-]{1,32}\.(?:[A-Za-z0-9_.-]+|\*)$")]
Rate = Annotated[int, Field(ge=1, le=100000)]


def label(value: str) -> bool:
    """Compare exact claim values, without normalization or wildcard interpretation."""
    return bool(value) and value.isprintable() and value.strip() == value and len(value) <= 160


class Group(StrictModel):
    """A positive grant for one exact group, with an explicit request budget."""

    group: str
    tools: list[Selector] = Field(min_length=1, max_length=512)
    rpm: Rate

    @model_validator(mode="after")
    def unique(self):
        """Avoid ambiguous or duplicate grants in the panel."""
        if not label(self.group) or len(self.tools) != len(set(self.tools)):
            raise ValueError("invalid group or duplicate tool")
        return self


class Person(StrictModel):
    """An operator-pinned override replaces all group tools, including with an empty list."""

    subject: str = Field(min_length=1, max_length=512)
    tools: list[Selector] = Field(max_length=512)
    rpm: Rate


class Policy(StrictModel):
    """The revision is both the optimistic write fence and a visible rollout marker."""

    revision: int = Field(ge=0, le=2**53 - 1)
    groups: list[Group] = Field(max_length=128)

    @model_validator(mode="after")
    def distinct(self):
        """Enforce one unambiguous grant per group."""
        if len({item.group for item in self.groups}) != len(self.groups):
            raise ValueError("duplicate groups")
        return self


class Login(StrictModel):
    """Public PKCE client settings supplied to the same-origin administration page."""

    client_id: str = Field(pattern=r"^[!-~]{1,256}$")
    authorization_endpoint: str
    token_endpoint: str
    scope: str = Field(min_length=1, max_length=1024)


class EnterpriseSettings(StrictModel):
    """Static trust anchors never pass through the mutable policy endpoint."""

    namespace: str = Field(pattern=r"^[a-zA-Z0-9_-]{1,48}$")
    oidc: OIDCSettings
    login: Login
    admin_groups: list[str] = Field(min_length=1, max_length=32)
    users: list[Person] = Field(default_factory=list, max_length=1024)
    redis_url_env: EnvName
    metrics_token_env: EnvName | None = None
    otlp_endpoint: str | None = None

    @model_validator(mode="after")
    def trust(self):
        """Prevent cross-origin token exchange and ambiguous membership values."""
        if not all(label(group) for group in self.admin_groups):
            raise ValueError("invalid admin group")
        for person in self.users:
            subject = person.subject
            if subject != subject.strip() or not subject.isprintable():
                raise ValueError("invalid subject")
            # Entra returns an object ID normalized to canonical lowercase by the verifier.
            # Reject mismatched keys at startup so personal restrictions cannot be skipped.
            if self.oidc.provider == "entra" and str(UUID(subject)) != subject:
                raise ValueError("Entra subjects must be canonical lowercase object IDs")
        if len({user.subject for user in self.users}) != len(self.users):
            raise ValueError("duplicate personal overrides")
        if "openid" not in self.login.scope.split() or not self.login.scope.isprintable():
            raise ValueError("invalid browser scopes")
        issuer = urlsplit(self.oidc.issuer)
        for url in (self.login.authorization_endpoint, self.login.token_endpoint):
            parts = urlsplit(url)
            if (parts.scheme != "https" or parts.netloc != issuer.netloc or parts.query or parts.fragment
                    or not url.isascii() or not url.isprintable() or " " in url or "\\" in url):
                raise ValueError("browser endpoints must share the HTTPS issuer origin")
        return self


def load_settings(path: Path) -> EnterpriseSettings:
    """Bound operator configuration before parsing, without echoing input on errors."""
    with path.open("rb") as source:
        raw = source.read(1_048_577)
    if len(raw) > 1_048_576:
        raise ValueError("enterprise configuration exceeds 1 MiB")
    try:
        return EnterpriseSettings.model_validate_json(raw)
    except ValueError:
        raise ValueError("invalid enterprise configuration") from None


def validate_selectors(rules: list[Group] | list[Person], profile: Profile):
    """A missing backend must not silently become authorized after a later rollout."""
    for rule in rules:
        for tool in rule.tools:
            if tool.partition(".")[0] not in profile.backends or tool in profile.denied:
                raise ValueError("unknown backend or disabled tool")


@dataclass(frozen=True)
class Grants:
    """Immutable permissions for one request. Administrator status grants no tools."""

    actor: str
    admin: bool
    tools: frozenset[str]
    rpm: int
    revision: int

    def allows(self, name: str) -> bool:
        """Match a qualified name or an explicit grant on that whole backend."""
        return name in self.tools or name.partition(".")[0] + ".*" in self.tools

    def backend(self, name: str) -> bool:
        """Hide scoped endpoints that are outside the caller's grants."""
        return any(tool.startswith(name + ".") for tool in self.tools)


def resolve(settings: EnterpriseSettings, identity: Identity, policy: Policy) -> Grants:
    """Combine exact group grants with the largest budget, then apply personal overrides."""
    actor = sha256((settings.oidc.issuer + "\0" + identity.subject).encode()).hexdigest()
    admin = not identity.groups.isdisjoint(settings.admin_groups)
    for person in settings.users:
        if person.subject == identity.subject:
            return Grants(actor, admin, frozenset(person.tools), person.rpm, policy.revision)
    names = set()
    budget = 0
    for grant in policy.groups:
        if grant.group in identity.groups:
            names.update(grant.tools)
            budget = max(budget, grant.rpm)
    return Grants(actor, admin, frozenset(names), budget, policy.revision)
