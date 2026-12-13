"""Bounded in-process reuse of explicitly allowed, successful capability responses."""

from collections import OrderedDict
from dataclasses import dataclass
from time import monotonic

from mcp import types

from .bridge_errors import bridge_payload
from .module_data import json_signature

_TTL_SECONDS = 10
_MAX_ENTRIES = 64
_MAX_BYTES = 16 * 1024


@dataclass(frozen=True)
class CacheKey:
    """Bind the zero-argument read to one bridge and one published policy and schema."""

    name: str
    bridge: str
    revision: int
    route_id: int
    schema: bytes
    diagnostic: bool


def is_capability(name: str, result: types.CallToolResult) -> bool:
    """Reject opaque responses and application errors even if MCP isError is false."""
    if result.isError or result.meta is not None or result.model_extra or len(result.content) > 1:
        return False
    if result.content:
        item = result.content[0]
        if not isinstance(item, types.TextContent) or item.meta is not None or item.model_extra:
            return False
    payload = bridge_payload(result, text_limit=_MAX_BYTES)
    if not isinstance(payload, dict) or payload.keys() != {"SchemaVersion", "Data", "Error"}:
        return False
    if payload["SchemaVersion"] != "agmemory-agent-v2" or payload["Error"] is not None:
        return False
    data = payload["Data"]
    if not isinstance(data, dict):
        return False
    if name == "agmemory.knowledge_capabilities" and data.get("SchemaVersion") != "agmemory-knowledge-v1":
        return False
    operations = data.get("Operations")
    if not isinstance(operations, list) or not operations:
        return False
    if any(not isinstance(op, str) or not op.strip() for op in operations):
        return False
    if result.structuredContent is not None and result.content:
        text_only = result.model_copy(update={"structuredContent": None})
        decoded = bridge_payload(text_only, text_limit=_MAX_BYTES)
        # Python equality conflates booleans and numbers in nested dictionaries.
        return json_signature(decoded) == json_signature(payload)
    return True


class ReadCache:
    """Keep immutable responses per router. A hit never extends an entry's expiry."""

    def __init__(self):
        """Keep insertion order for bounded eviction and monotonic TTL cleanup."""
        self.entries: OrderedDict[CacheKey, tuple[float, bytes]] = OrderedDict()

    def get(self, key: CacheKey) -> types.CallToolResult | None:
        """Drop expired responses and give the caller a private, mutable copy."""
        now = monotonic()
        while self.entries:
            deadline, _ = next(iter(self.entries.values()))
            if deadline > now:
                break
            self.entries.popitem(last=False)
        entry = self.entries.get(key)
        if entry is None:
            return None
        return types.CallToolResult.model_validate_json(entry[1])

    def put(self, key: CacheKey, result: types.CallToolResult) -> None:
        """Limit JSON bytes independently of the entry count. Never retain failed calls."""
        if not is_capability(key.name, result):
            return
        body = result.model_dump_json(by_alias=True, exclude_none=True).encode()
        if len(body) > _MAX_BYTES:
            return
        self.entries[key] = monotonic() + _TTL_SECONDS, body
        self.entries.move_to_end(key)
        if len(self.entries) > _MAX_ENTRIES:
            self.entries.popitem(last=False)
