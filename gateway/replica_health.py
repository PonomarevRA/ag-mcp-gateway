"""Recover failed corporate HTTP sessions without retrying any client operation."""

import asyncio
import logging
import random

from .connections import ReauthorizationError

_LOG = logging.getLogger("gateway")


class ReplicaHealth:
    """Track failed probes separately from the active connection generation."""

    def __init__(self, router):
        """Start a new health record on each ASGI lifespan."""
        self.router = router
        self.unhealthy = {}

    def ready(self):
        """Require every configured service for a complete, pageable MCP catalog."""
        for name in self.router.profile.backends:
            worker = self.router.connections.active.get(name)
            if worker is None or not worker.live or self.unhealthy.get(name) is worker:
                return False
            if self.router.statuses[name] != "ready":
                return False
        return True

    async def watch(self, name):
        """Detect dead idle HTTP sessions and spread reconnects across replicas."""
        delay = 2
        connections = self.router.connections
        while True:
            current = connections.active[name]
            if current.live and self.unhealthy.get(name) is not current:
                self.unhealthy.pop(name, None)
                await asyncio.sleep(random.uniform(12, 18))
                if current is not connections.active[name]:
                    continue
                try:
                    # An idle HTTP transport may not receive EOF when an upstream pod exits.
                    async with asyncio.timeout(min(5, self.router.profile.timeout_seconds)):
                        await current.session.send_ping()
                except Exception:
                    if current is not connections.active[name]:
                        continue
                    self.unhealthy[name] = current
                else:
                    delay = 2
                    continue
            if not current.ready.is_set():
                await current.ready.wait()
                continue
            await asyncio.sleep(random.uniform(delay * .75, delay))
            if current is not connections.active[name]:
                continue
            try:
                await connections.reconnect(name)
            except ReauthorizationError:
                _LOG.warning("Corporate connection check failed for %s", name)
                delay = min(delay * 2, 60)
            else:
                self.unhealthy.pop(name, None)
                delay = 2
