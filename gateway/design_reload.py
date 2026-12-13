"""Opt-in replacement of a trusted, atomically installed AG Design stdio bridge."""

import asyncio
import hashlib
import logging
import re
import stat
from dataclasses import dataclass
from pathlib import Path

from .bridge_errors import bridge_payload
from .module_data import json_signature

BACKEND = "ag-design"
PROBE = "ag-design.design_status"
POLL_SECONDS = 2.0
_LOG = logging.getLogger(__name__)


class UpdateRejected(Exception):
    """Report only a fixed local reason, never an upstream diagnostic or a path."""


@dataclass(frozen=True)
class Identity:
    """Distinguish the running MCP image from the HTTP owner it reads."""

    instance: str
    version: str
    build: str | None


def _stamp(path: Path):
    """Identify a file replacement without hashing a large executable on each poll."""
    info = path.stat()
    if not stat.S_ISREG(info.st_mode):
        raise OSError("Not a regular executable")
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns


def _fingerprint(path: Path, previous):
    """Hash only changed files and discard observations spanning a replacement."""
    stamp = _stamp(path)
    if previous and stamp == previous[0]:
        return previous
    with path.open("rb") as stream:
        digest = hashlib.file_digest(stream, "sha256").hexdigest()
    if _stamp(path) != stamp:
        raise UpdateRejected("file_changed")
    return stamp, digest


def _catalog(tools):
    """Match exact public JSON descriptors, including distinctions such as true versus 1."""
    return {name: json_signature(tool.model_dump(mode="json", by_alias=True, exclude_none=True))
            for name, tool in tools.items()}


def _identity(result, *, allow_legacy=False) -> Identity:
    """Accept the two FastMCP result formats only for a valid AG Design owner."""
    payload = bridge_payload(result, text_limit=65_536)
    if result.isError or not isinstance(payload, dict) or "error" in payload:
        raise UpdateRejected("status_unavailable")
    owner, version = payload.get("instanceId"), payload.get("version")
    if payload.get("application") != BACKEND or not all(isinstance(v, str) and v.strip() for v in (owner, version)):
        raise UpdateRejected("owner_invalid")
    # Only the existing owner-backed bridge may predate build identifiers.
    if allow_legacy and "mcpBridge" not in payload:
        return Identity(owner, version, None)
    bridge = payload.get("mcpBridge")
    if not isinstance(bridge, dict) or not isinstance(bridge.get("version"), str) or not bridge["version"].strip():
        raise UpdateRejected("build_unverified")
    build = bridge.get("buildId")
    if not isinstance(build, str) or not re.fullmatch("[0-9a-f]{64}", build):
        raise UpdateRejected("build_unverified")
    return Identity(owner, version, build)


async def _probe(worker, timeout: float, *, allow_legacy=False) -> Identity:
    """Read the fixed diagnostic on this exact worker, with no replay of user requests."""
    if not worker.live or PROBE not in worker.tools:
        raise UpdateRejected("status_unavailable")
    worker.acquire()
    try:
        async with asyncio.timeout(timeout):
            result = await worker.session.request_tool("design_status", {}, None)
        return _identity(result, allow_legacy=allow_legacy)
    except UpdateRejected:
        raise
    except Exception:
        raise UpdateRejected("status_unavailable") from None
    finally:
        worker.release()


class DesignReload:
    """Monitor one configured command and gate its replacement before route publication."""

    def __init__(self, path, timeout, policy):
        """Keep observations profile-local. Only the installer controls the configured file."""
        self.path = Path(path)
        self.timeout = timeout
        self.policy = policy
        self.file = None
        self.initial_file = None
        self.identity = None
        self.catalog = None
        self.state = "waiting"
        self.reason = "startup"
        self.diff = None
        self.retry_after = 0.0

    def snapshot(self):
        """Expose a bounded receipt without arguments, paths or source data."""
        return {"state": self.state, "reason": self.reason,
                "active_build": self.identity.build if self.identity else None,
                "observed_build": self.file[1] if self.file else None, "catalog_diff": self.diff}

    def _permit(self):
        """Refuse an internal readiness call when the route is denied or requires hooks."""
        revision = self.policy()
        if revision is None:
            raise UpdateRejected("probe_blocked")
        return revision

    async def _observe(self):
        """Read a stable installation fingerprint outside the gateway event loop."""
        try:
            self.file = await asyncio.to_thread(_fingerprint, self.path, self.file)
        except OSError:
            self.file = None
            raise UpdateRejected("file_unavailable") from None
        return self.file[1]

    def failed(self, reason):
        """Suppress repeated launches for deterministic failures until the file changes."""
        self.reason = reason
        self.state = "rejected" if reason in {"catalog_changed", "build_mismatch", "owner_changed",
                                             "owner_invalid", "build_unverified"} else "waiting"
        self.retry_after = asyncio.get_running_loop().time() + 15

    async def remember_startup_file(self):
        """Detect replacement even if a legacy worker first sees the HTTP owner much later."""
        try:
            self.initial_file = await self._observe()
        except UpdateRejected as error:
            self.failed(str(error))

    async def begin(self):
        """Pin the installer digest and current policy before creating a candidate."""
        self.state, self.reason, self.diff = "checking", None, None
        revision = self._permit()
        digest = await self._observe()
        return digest, revision

    def _compare(self, previous, incoming):
        """Report a bounded schema and membership diff for the operator."""
        if previous is None or previous == incoming:
            return
        self.diff = {"added": len(incoming.keys() - previous.keys()),
                     "removed": len(previous.keys() - incoming.keys()),
                     "changed": sum(previous[k] != incoming[k] for k in previous.keys() & incoming.keys())}
        raise UpdateRejected("catalog_changed")

    async def check(self, current, candidate, plan):
        """Check both generations before publication, retaining the last good baseline on EOF."""
        expected, revision = plan
        if self._permit() != revision:
            raise UpdateRejected("policy_changed")
        previous, incoming = current.tools, candidate.tools
        signature = _catalog(incoming)
        self._compare(_catalog(previous) if current.live else self.catalog, signature)
        old = self.identity
        if current.live:
            old = await _probe(current, self.timeout, allow_legacy=True)
        if self._permit() != revision:
            raise UpdateRejected("policy_changed")
        new = await _probe(candidate, self.timeout)
        if old and (new.instance, new.version) != (old.instance, old.version):
            raise UpdateRejected("owner_changed")
        if new.build != expected:
            raise UpdateRejected("build_mismatch")
        if await self._observe() != expected:
            raise UpdateRejected("file_changed")
        if self._permit() != revision or current.tools is not previous or candidate.tools is not incoming:
            raise UpdateRejected("policy_changed")
        if not candidate.live:
            raise UpdateRejected("status_unavailable")
        return new, signature

    def activated(self, identity, signature):
        """Keep verified metadata independent of the worker's transient connection state."""
        self.identity, self.catalog = identity, signature
        self.state, self.reason, self.diff = "active", None, None
        self.retry_after = 0
        if identity.build is None:
            self.state, self.reason = "waiting", "legacy_bridge"

    async def tick(self, connections):
        """Reconcile a new build or a disconnected worker with a known baseline."""
        if BACKEND in connections.rotations:
            return
        current = connections.active[BACKEND]
        before = self.file
        digest = await self._observe()
        if BACKEND in connections.rotations or connections.active[BACKEND] is not current:
            return
        if before == self.file:
            if self.state == "rejected" or asyncio.get_running_loop().time() < self.retry_after:
                return
            if current.live and (self.state == "active" or self.reason == "legacy_bridge"):
                return
        self.diff = None
        revision = self._permit()
        if not current.live and self.catalog is None:
            # There is no approved catalog to compare. Require an explicit operator reconnect.
            raise UpdateRejected("bootstrap_required")
        if current.live and (not self.identity or digest == self.identity.build):
            observed = await _probe(current, self.timeout, allow_legacy=True)
            if connections.active[BACKEND] is not current or BACKEND in connections.rotations:
                return
            if self._permit() != revision or not current.live:
                raise UpdateRejected("policy_changed")
            self.activated(observed, _catalog(current.tools))
            if digest == observed.build or (observed.build is None and digest == self.initial_file):
                return
        await connections.reconnect(BACKEND)

    async def watch(self, connections):
        """Monitor after discovery and keep transient failures isolated to this backend."""
        await connections.active[BACKEND].ready.wait()
        while not connections.closing:
            try:
                await self.tick(connections)
            except UpdateRejected as error:
                self.failed(str(error))
            except Exception:
                # The replacement path has already recorded a sanitized rejection.
                if self.state not in ("waiting", "rejected"):
                    self.failed("monitor_failed")
                    _LOG.warning("AG Design update check failed")
            await asyncio.sleep(POLL_SECONDS)
