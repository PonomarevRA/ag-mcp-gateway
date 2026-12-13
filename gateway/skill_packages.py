"""Read portable skill folders and compare client installations without selecting a winner."""

import hashlib
import os
import re
import stat
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from unicodedata import normalize

import yaml

MAX_FILE_BYTES = 512 * 1024
MAX_PACKAGE_BYTES = 2 * 1024 * 1024
MAX_FILES = 128
MAX_ENTRIES = 256
MAX_DEPTH = 10
MAX_ROOT_ENTRIES = 1024
MAX_HEADER_CHARS = 16 * 1024
MAX_RESOURCE_PATH = 512
_NAME = re.compile(r"[a-z0-9]+(?:-[a-z0-9]+)*")
_UNSAFE = re.compile(r'[<>:"/\\|?*\x00-\x1f\x7f]')
_DEVICE = re.compile(r"(con|prn|aux|nul|com[0-9]|lpt[0-9])(\..*)?", re.IGNORECASE)


class PackageError(ValueError):
    """Report a bounded reason without disclosing paths or package content."""


@dataclass(frozen=True)
class Package:
    """One snapshot. Serve resources from these bytes after verifying the digest."""

    name: str
    description: str
    version: str | None
    digest: str
    files: dict[str, bytes]


def _mapping(node: yaml.Node | None) -> dict[str, yaml.Node]:
    """Accept unambiguous string keys, without constructing tagged YAML objects."""
    if not isinstance(node, yaml.MappingNode) or node.tag != "tag:yaml.org,2002:map":
        raise PackageError("Expected a metadata mapping")
    fields = {}
    for key, value in node.value:
        if not isinstance(key, yaml.ScalarNode) or key.value in fields or key.value == "<<":
            raise PackageError("Ambiguous metadata key")
        fields[key.value] = value
    return fields


def _scalar(node: yaml.Node | None, limit: int) -> str:
    """Require non-empty, bounded and printable scalar metadata."""
    if not isinstance(node, yaml.ScalarNode) or node.tag != "tag:yaml.org,2002:str":
        raise PackageError("Expected scalar metadata")
    value = " ".join(node.value.split())
    if not value or len(value) > limit or not value.isprintable():
        raise PackageError("Invalid metadata value")
    return value


def _metadata(data: bytes, name: str) -> tuple[str, str | None]:
    """Parse bounded frontmatter only. YAML is data, never an executable object."""
    try:
        text = data.decode("utf-8-sig").replace("\r\n", "\n")
        # A closing delimiter is also valid at EOF without a terminal newline.
        header, marker, _ = (text + "\n").partition("\n---\n")
        if not marker or not header.startswith("---\n") or len(header) > MAX_HEADER_CHARS:
            raise PackageError("Missing or oversized SKILL.md frontmatter")
        fields = _mapping(yaml.compose(header[4:], Loader=yaml.BaseLoader))
    except PackageError:
        raise
    except (ValueError, yaml.YAMLError, RecursionError, OverflowError):
        raise PackageError("Invalid SKILL.md frontmatter") from None
    if _scalar(fields.get("name"), 64) != name:
        raise PackageError("SKILL.md name differs from folder")
    version = fields.get("version")
    if "metadata" in fields:
        version = _mapping(fields["metadata"]).get("version", version)
    return _scalar(fields.get("description"), 1024), _scalar(version, 80) if version else None


def _validate_component(name: str) -> str:
    """Return a portable collision key for one package resource component."""
    if (name.startswith(".") or name.endswith((".", " ")) or _UNSAFE.search(name)
            or not name.isprintable() or _DEVICE.fullmatch(name)):
        raise PackageError("Unsafe resource name")
    return normalize("NFC", name).casefold()


@contextmanager
def _directory(path: Path, parent: int | None = None):
    """Anchor child opens to the inspected directory on POSIX. Reject redirects on all hosts."""
    target = path.name if parent is not None else path
    info = os.stat(target, dir_fd=parent, follow_symlinks=False)
    if not stat.S_ISDIR(info.st_mode) or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
        raise PackageError("Expected a directory without links")
    if os.name != "posix":
        yield None
        return
    fd = os.open(target, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent)
    try:
        yield fd
    finally:
        os.close(fd)


def _read_file(path: Path, parent: int | None, info: os.stat_result, remaining: int) -> bytes:
    """Read the inspected regular file once, rejecting replacement and unexpected growth."""
    if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
            or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT):
        raise PackageError("Expected a regular file without links")
    if info.st_size > min(MAX_FILE_BYTES, remaining):
        raise PackageError("Package exceeds byte limits")
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_BINARY", 0)
    fd = os.open(path.name if parent is not None else path, flags, dir_fd=parent)
    with os.fdopen(fd, "rb") as stream:
        if not os.path.samestat(info, os.fstat(fd)):
            raise PackageError("File changed during scan")
        content = stream.read(info.st_size + 1)
        if len(content) != info.st_size:
            raise PackageError("File changed during scan")
        return content


def _read_tree(directory: Path, parent: int | None) -> dict[str, bytes]:
    """Snapshot all files, limiting directories and files together to bound traversal."""
    files = {}
    remaining = MAX_PACKAGE_BYTES
    count = 0

    def visit(path: Path, owner: int | None, depth: int) -> None:
        """Check each directory for names that would collide on another client."""
        nonlocal count, remaining
        if depth > MAX_DEPTH:
            raise PackageError("Package exceeds depth limit")
        seen = set()
        with _directory(path, owner) as fd, os.scandir(path if fd is None else fd) as entries:
            for entry in entries:
                count += 1
                if count > MAX_ENTRIES:
                    raise PackageError("Package exceeds entry limit")
                key = _validate_component(entry.name)
                if key in seen:
                    raise PackageError("Ambiguous resource names")
                seen.add(key)
                child = path / entry.name
                relative = child.relative_to(directory).as_posix()
                if len(relative) > MAX_RESOURCE_PATH:
                    raise PackageError("Package path exceeds read limit")
                info = entry.stat(follow_symlinks=False)
                if stat.S_ISDIR(info.st_mode):
                    visit(child, fd, depth + 1)
                else:
                    if len(files) >= MAX_FILES:
                        raise PackageError("Package exceeds file limit")
                    content = _read_file(child, fd, info, remaining)
                    files[relative] = content
                    remaining -= len(content)

    visit(directory, parent, 0)
    return files


def _package(directory: Path, parent: int | None) -> Package:
    """Hash sorted UTF-8 paths and contents with independent 64-bit length prefixes."""
    name = directory.name
    if len(name) > 64 or not _NAME.fullmatch(name) or _DEVICE.fullmatch(name):
        raise PackageError("Invalid skill folder name")
    files = _read_tree(directory, parent)
    if "SKILL.md" not in files:
        raise PackageError("Missing SKILL.md")
    description, version = _metadata(files["SKILL.md"], name)
    digest = hashlib.sha256()
    for path in sorted(files):
        for part in (path.encode("utf-8"), files[path]):
            digest.update(len(part).to_bytes(8, "big"))
            digest.update(part)
    return Package(name, description, version, digest.hexdigest(), files)


def scan_package(directory: Path) -> Package:
    """Read one operator-selected package. Invalid packages raise a sanitized PackageError."""
    try:
        return _package(directory, None)
    except OSError:
        raise PackageError("Cannot read skill package") from None


def _client_packages(root: Path) -> dict[str, dict | str]:
    """Return only summaries or sanitized errors. Ignore client housekeeping at root."""
    summaries = {}
    with _directory(root) as fd, os.scandir(root if fd is None else fd) as entries:
        for index, entry in enumerate(entries):
            if index >= MAX_ROOT_ENTRIES:
                raise PackageError("Too many client entries")
            if entry.name.startswith(".") or entry.is_file(follow_symlinks=False):
                continue
            try:
                package = _package(root / entry.name, fd)
                summaries[entry.name] = {"digest": package.digest, "version": package.version,
                                         "file_count": len(package.files)}
            except PackageError as error:
                summaries[entry.name] = str(error)
            except OSError:
                summaries[entry.name] = "Cannot read skill package"
    return summaries


def inventory(roots: dict[str, Path]) -> dict:
    """Compare installations, separating unavailable roots from absent and invalid packages."""
    if not 1 <= len(roots) <= 16:
        raise PackageError("Expected 1 to 16 client roots")
    clients = sorted(roots)
    sources, errors, unavailable = {}, [], []
    for label in clients:
        try:
            sources[label] = _client_packages(roots[label])
        except (OSError, PackageError):
            unavailable.append(label)
            errors.append({"client": label, "name": None, "error": "Client root unavailable or over limit"})

    skills = []
    names = set().union(*sources.values())
    for name in sorted(names):
        copies, missing, invalid = {}, [], []
        for label, source in sources.items():
            value = source.get(name)
            if value is None:
                missing.append(label)
            elif isinstance(value, str):
                invalid.append(label)
                errors.append({"client": label, "name": name, "error": value})
            else:
                copies[label] = value
        status = "matching"
        if len({item["digest"] for item in copies.values()}) > 1:
            status = "conflict"
        elif invalid or unavailable:
            status = "invalid"
        elif missing:
            status = "missing"
        skills.append({"name": name, "status": status, "copies": copies, "missing": missing, "invalid": invalid})
    return {"clients": clients, "skills": skills, "errors": errors, "unavailable": unavailable}
