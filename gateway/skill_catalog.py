"""Bind a read-only skill snapshot to one operator-selected manifest."""

import base64
import json
from hashlib import sha256
from pathlib import Path
from typing import Annotated

from pydantic import BaseModel, ConfigDict, Field, StringConstraints

from .skill_packages import Package, scan_package

Digest = Annotated[str, StringConstraints(pattern=r"^[a-f0-9]{64}$")]
Name = Annotated[str, StringConstraints(pattern=r"^[a-z0-9][-a-z0-9]{0,63}$")]
Label = Annotated[str, StringConstraints(pattern=r"^[A-Za-z0-9][-a-zA-Z0-9._+@]{0,127}$")]
_MAX_MANIFEST = 256 * 1024
_MAX_SNAPSHOT = 32 * 1024 * 1024


class StrictModel(BaseModel):
    """Reject extra request fields, including any attempt to override the scope."""

    model_config = ConfigDict(extra="forbid", strict=True, hide_input_in_errors=True)


class Approval(StrictModel):
    """An operator's explicit pin. Source paths never appear on the MCP surface."""

    name: Name
    owner: Label
    revision: Label
    version: Label
    digest: Digest
    source: str = Field(min_length=1, max_length=4096)
    approved: bool = False
    requires: list[Label] = Field(default_factory=list, max_length=32)


class Manifest(StrictModel):
    """Exactly one trust domain per server instance, independent of caller input."""

    scope: Label
    packages: list[Approval] = Field(max_length=256)


class Resolve(StrictModel):
    """List compact cards, or request exact names with their resource manifests."""

    names: list[Name] = Field(default_factory=list, max_length=16)


class Read(StrictModel):
    """Address one file in a pinned package. The path is never opened on disk."""

    set_id: Digest
    name: Name
    digest: Digest
    path: str = Field(default="SKILL.md", min_length=1, max_length=512)


class Diff(StrictModel):
    """Compare local digests. An optional installed baseline distinguishes edits."""

    set_id: Digest
    local: dict[Name, Digest] = Field(max_length=512)
    baseline: dict[Name, Digest] = Field(default_factory=dict, max_length=512)


def _unique_fields(pairs):
    """Reject ambiguous operator JSON instead of silently accepting the last pin."""
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("Duplicate manifest field")
        result[key] = value
    return result


def _manifest_bytes(path: Path) -> bytes:
    """Bound manifest reads, including the revocation check on each request."""
    if path.is_symlink() or not path.is_file():
        raise ValueError("Expected a regular skills manifest")
    with path.open("rb") as stream:
        raw = stream.read(_MAX_MANIFEST + 1)
    if len(raw) > _MAX_MANIFEST:
        raise ValueError("Skills manifest is too large")
    return raw


class SkillCatalog:
    """Serve only prevalidated bytes. Restart to adopt a different approval set."""

    def __init__(self, path: Path):
        """Refuse the entire snapshot on ambiguous, mismatched or oversized pins."""
        self.path = path
        raw = _manifest_bytes(path)
        self._manifest_hash = sha256(raw).digest()
        data = json.loads(raw, object_pairs_hook=_unique_fields)
        manifest = Manifest.model_validate(data)
        self.scope = manifest.scope
        self.packages: dict[str, Package] = {}
        self.cards: dict[str, dict] = {}
        size = 0
        for pin in sorted(manifest.packages, key=lambda p: p.name):
            if not pin.approved:
                continue
            if pin.name in self.packages or not Path(pin.source).is_absolute():
                raise ValueError("Expected one absolute source per approved skill")
            package = scan_package(Path(pin.source))
            if package.digest != pin.digest or package.name != pin.name:
                raise ValueError("Approved skill identity mismatch")
            if package.version is not None and package.version != pin.version:
                raise ValueError("Approved skill version mismatch")
            size += sum(len(content) for content in package.files.values())
            if size > _MAX_SNAPSHOT:
                raise ValueError("Skills snapshot exceeds 32 MiB")
            self.packages[pin.name] = package
            card = pin.model_dump(exclude={"source", "approved"})
            card.update(description=package.description, file_count=len(package.files))
            self.cards[pin.name] = card
        # The same public pins must yield the same ID across hosts and clients.
        identity = json.dumps([self.scope, self.cards], sort_keys=True, separators=(",", ":"))
        self.set_id = sha256(identity.encode()).hexdigest()

    def check_current(self, set_id: str | None = None):
        """Stop serving on manifest replacement or a stale task pin."""
        if set_id is not None and set_id != self.set_id:
            raise ValueError("Unknown skills set")
        if sha256(_manifest_bytes(self.path)).digest() != self._manifest_hash:
            raise ValueError("Skills manifest changed. Restart the backend")

    def resolve(self, request: Resolve) -> dict:
        """Return descriptions only by default, file hashes on exact selection."""
        self.check_current()
        cards = []
        for name, card in self.cards.items():
            if request.names and name not in request.names:
                continue
            if request.names:
                files = self.packages[name].files
                resources = []
                for path, data in sorted(files.items()):
                    resources.append({"path": path, "sha256": sha256(data).hexdigest(), "size": len(data)})
                card = {**card, "resources": resources}
            cards.append(card)
        return {"scope": self.scope, "set_id": self.set_id, "packages": cards}

    def read(self, request: Read) -> dict:
        """Return one resource as text or lossless base64 without executing it."""
        self.check_current(request.set_id)
        package = self.packages.get(request.name)
        if package is None or package.digest != request.digest or request.path not in package.files:
            raise ValueError("Unknown approved resource")
        data = package.files[request.path]
        try:
            content = data.decode("utf-8")
            encoding = "utf-8"
        except UnicodeDecodeError:
            content = base64.b64encode(data).decode("ascii")
            encoding = "base64"
        return {**request.model_dump(), "sha256": sha256(data).hexdigest(),
                "encoding": encoding, "content": content}

    def diff(self, request: Diff) -> dict:
        """Classify approved names only. Local changes may overlap matching pins."""
        self.check_current(request.set_id)
        result = {"set_id": self.set_id, "matching": [], "different": [], "missing": [], "modified": []}
        for name, package in self.packages.items():
            if name not in request.local:
                result["missing"].append(name)
                continue
            current = request.local[name]
            key = "matching" if current == package.digest else "different"
            result[key].append(name)
            if name in request.baseline and request.baseline[name] != current:
                result["modified"].append(name)
        return result
