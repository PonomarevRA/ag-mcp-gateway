"""Shared policy, fixed-window quotas and expiring pod membership for one trust domain."""

import json
from hashlib import sha256
from time import time
from urllib.parse import urlsplit

from redis.asyncio import Redis
from redis.exceptions import WatchError
from redis.backoff import NoBackoff
from redis.asyncio.retry import Retry

from .enterprise_policy import EnterpriseSettings, Policy
from .profile import secret


class Conflict(Exception):
    """The operator's preview was based on an older policy."""


def open_redis(settings: EnterpriseSettings):
    """Refuse plaintext remote storage or URL parameters overriding TLS checks."""
    url = secret(settings.redis_url_env)
    try:
        parts = urlsplit(url)
        local = parts.hostname in ("localhost", "127.0.0.1", "::1")
        if not parts.hostname or parts.query or parts.fragment or parts.path not in ("", "/", "/0"):
            raise ValueError
        if parts.scheme != "rediss" and not (local and parts.scheme == "redis"):
            raise ValueError
        if not local and not parts.password:
            raise ValueError
        return Redis.from_url(url, decode_responses=True, socket_timeout=2, socket_connect_timeout=2,
                              max_connections=256, retry=Retry(NoBackoff(), 0))
    except ValueError:
        raise ValueError("invalid corporate Redis endpoint") from None


# A single Redis clock owns the lifetime of the window, irrespective of pod clock skew.
_CONSUME = """
local n = redis.call('INCR', KEYS[1])
if n == 1 then redis.call('EXPIRE', KEYS[1], 60) end
if n > tonumber(ARGV[1]) then return math.max(redis.call('TTL', KEYS[1]), 1) end
return 0
"""


class SharedStore:
    """Never use a stale local policy or a fallback budget when Redis is unavailable."""

    def __init__(self, client, settings, profile):
        """Keep all keys in one slot, separated by deployment, profile and issuer."""
        scope = [settings.namespace, profile.endpoint_key, settings.oidc.issuer, settings.oidc.audience]
        digest = sha256(json.dumps(scope).encode()).hexdigest()
        self.prefix = "ag:{" + digest + "}:"
        self.key = self.prefix + "policy"
        self.client = client

    async def current(self) -> Policy:
        """An unconfigured deployment starts with no group permissions."""
        raw = await self.client.get(self.key)
        return Policy.model_validate_json(raw) if raw is not None else Policy(revision=0, groups=[])

    async def replace(self, proposed: Policy) -> Policy:
        """Reject conflicting edits across replicas without retrying an operator write."""
        async with self.client.pipeline(transaction=True) as transaction:
            try:
                await transaction.watch(self.key)
                raw = await transaction.get(self.key)
                revision = Policy.model_validate_json(raw).revision if raw is not None else 0
                if proposed.revision != revision:
                    raise Conflict
                updated = Policy(revision=revision + 1, groups=proposed.groups)
                transaction.multi()
                transaction.set(self.key, updated.model_dump_json())
                await transaction.execute()
                return updated
            except WatchError:
                raise Conflict from None

    async def consume(self, grants) -> int:
        """Return zero or the number of seconds until this subject's budget refreshes."""
        return int(await self.client.eval(_CONSUME, 1, self.prefix + "rpm:" + grants.actor, grants.rpm))

    async def announce(self, replica, ready, backends, revision):
        """A missing heartbeat expires without an explicit shutdown call."""
        now = int(time())
        snapshot = {"id": replica, "ready": ready, "backends": backends, "revision": revision, "seen": now}
        key = self.prefix + "pod:" + replica
        async with self.client.pipeline(transaction=False) as pipe:
            pipe.set(key, json.dumps(snapshot), ex=30)
            pipe.zadd(self.prefix + "pods", {key: now})
            pipe.zremrangebyscore(self.prefix + "pods", "-inf", now - 60)
            await pipe.execute()

    async def replicas(self):
        """Read bounded live reports, ignoring expired keys left by replaced pods."""
        keys = await self.client.zrevrange(self.prefix + "pods", 0, 511)
        if not keys:
            return []
        if not all(key.startswith(self.prefix + "pod:") for key in keys):
            raise ValueError("invalid membership key")
        snapshots = await self.client.mget(keys)
        return [json.loads(snapshot) for snapshot in snapshots if snapshot is not None]
