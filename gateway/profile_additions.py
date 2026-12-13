"""Apply a saved additive profile change through an OS-local, revision-bound request."""

import asyncio
import os
from contextlib import asynccontextmanager
from pathlib import Path
from secrets import token_hex
import time

from filelock import FileLock, Timeout

from .desktop_profiles import profile_summary
from .policy_settings import write_state
from .profile import HttpBackend, StdioBackend, load_profile


def _trusted_directory(directory: Path) -> bool:
    """Disable local activation on shared writable POSIX state or symlinked directories."""
    try:
        if directory.is_symlink() or not directory.is_dir():
            return False
        if os.name == "posix":
            info = directory.stat()
            return info.st_uid == os.getuid() and not info.st_mode & 0o022
        return True
    except OSError:
        return False


def _read(path):
    """Read only our bounded local coordination records, never backend arguments."""
    try:
        if path.is_file() and not path.is_symlink():
            with path.open("rb") as stream:
                return stream.read(256).decode("ascii").split()
    except (OSError, UnicodeError):
        pass
    return []


def _changed_request(path: Path, previous):
    """Read each atomically replaced request only once, including across idle periods."""
    try:
        info = path.lstat()
    except OSError:
        return None, []
    stamp = (info.st_dev, info.st_ino, info.st_mtime_ns, info.st_size)
    if stamp == previous:
        return previous, []
    request = _read(path)
    # A transient read failure must not permanently hide a pending update.
    return (stamp if request else None), request


def request_apply(directory: Path, revision: str) -> str:
    """Ask the current process to check a saved revision without exposing a remote write API."""
    if not _trusted_directory(directory):
        return "offline"
    ready = _read(directory / "add.ready")
    if len(ready) != 1:
        return "offline"
    try:
        with FileLock(str(directory / "add.lock"), timeout=0):
            request_id = token_hex(16)
            request = f"{ready[0]} {request_id} {revision}"
            write_state(directory / "add.request", request.encode("ascii"))
            deadline = time.monotonic() + 12
            while time.monotonic() < deadline:
                reply = _read(directory / "add.reply")
                if len(reply) == 2 and reply[0] == request_id:
                    return reply[1]
                time.sleep(.1)
            return "pending"
    except (OSError, Timeout):
        return "busy"


class ProfileAdditions:
    """Keep the original file settings separate from runtime policy overrides."""

    def __init__(self, directory, folder, profile):
        """Freeze the file baseline before the router installs saved tool policies."""
        self.directory = directory
        self.folder = folder
        self.baseline = profile.model_copy(deep=True)

    def _load(self, revision):
        """Reopen only the original profile and match the exact revision the local user saved."""
        path = self.folder / (self.baseline.name + ".json")
        if not _trusted_directory(self.directory) or path.is_symlink() or not path.is_file():
            raise ValueError("Invalid local profile")
        updated = load_profile(self.folder, self.baseline.name)
        if profile_summary(updated)["revision"] != revision:
            raise ValueError("Profile changed")
        return updated

    async def apply(self, router, settings, revision):
        """Connect additions privately, then publish the whole batch or none of it."""
        updated = await asyncio.to_thread(self._load, revision)
        previous = self.baseline.backends
        for name, config in previous.items():
            if updated.backends.get(name) != config:
                return "restart_required"
        if updated.model_copy(update={"backends": previous}) != self.baseline:
            return "restart_required"
        additions = {k: v for k, v in updated.backends.items() if k not in previous}
        if not additions:
            return "active"
        for config in additions.values():
            if isinstance(config, StdioBackend):
                if not Path(config.command).is_absolute() or config.docker_cli or config.design_hot_reload:
                    return "restart_required"
            elif isinstance(config, HttpBackend):
                if config.basic_keychain or (config.bearer_token_keychain and router.connections.store is None):
                    return "restart_required"

        async def verify():
            """Do not publish workers if another save raced discovery."""
            await asyncio.to_thread(self._load, revision)

        if not await router.connections.add_backends(additions, verify, settings.enable_backends):
            return "connection_failed"
        self.baseline = updated
        return "active"

    async def _watch(self, router, settings, nonce):
        """Process each request once. A previous gateway generation cannot enqueue work here."""
        last = None
        stamp = None
        path = self.directory / "add.request"
        while True:
            await asyncio.sleep(1)
            stamp, request = await asyncio.to_thread(_changed_request, path, stamp)
            if len(request) != 3 or request[0] != nonce or request[1] == last:
                continue
            _, last, revision = request
            try:
                result = await self.apply(router, settings, revision)
            except TimeoutError:
                result = "connection_failed"
            except (OSError, ValueError):
                result = "profile_changed"
            except Exception:
                result = "connection_failed"
            try:
                await asyncio.to_thread(write_state, self.directory / "add.reply", f"{last} {result}".encode("ascii"))
            except OSError:
                # The CLI times out and can reconcile the same revision without launching it twice.
                continue

    @asynccontextmanager
    async def running(self, router, settings):
        """Start the private control loop only during a protected profile's lifespan."""
        if not _trusted_directory(self.directory):
            yield
            return
        nonce = token_hex(16)
        ready = self.directory / "add.ready"
        write_state(ready, nonce.encode("ascii"))
        task = asyncio.create_task(self._watch(router, settings, nonce))
        try:
            yield
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
            ready.unlink(missing_ok=True)
