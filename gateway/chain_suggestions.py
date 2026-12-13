"""Propose reusable read-only modules from repeated, correlated MCP calls."""

import asyncio
from collections import Counter
from datetime import datetime, timezone
from hashlib import sha256

from pydantic import BaseModel, ConfigDict, Field

from .chain_patterns import Evidence, Signature, mine_patterns
from .module_registry import Module
from .profile import ToolName
from .telemetry import Journal
from .tool_feedback import FeedbackError
from .workflow_tags import QUIET_SECONDS as _QUIET_SECONDS

_MIN_SUPPORT = 2
_ATLAS_LIST = "code-atlas.list_projects"
_ATLAS_SEARCH = "code-atlas.search_nodes"
_ATLAS_DESCRIBE = "code-atlas.describe_node"


class SuggestChains(BaseModel):
    """Select the known first tool and limit proposals for this discovery request."""

    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)
    tool: ToolName
    limit: int = Field(default=3, ge=1, le=5, strict=True)
    patterns: bool = Field(default=False, strict=True, description=(
        "Rank contiguous windows of 2–5 reads, including partial workflows. "
        "Return observed time and bytes, not estimates of savings. Five-step patterns are advisory only."
    ))


def observed_chains(
    journal: Journal, eligible: set[str], anchor: str, retention_days: int, now: float,
    active_tags: frozenset[str] = frozenset(),
) -> tuple[Counter[tuple[str, ...]], int]:
    """Keep the original whole-task counter for consumers comparing historical 2–4 call baselines."""
    patterns, samples = mine_patterns(journal, eligible, anchor, now - retention_days * 86400,
                                      now - _QUIET_SECONDS, active_tags, "exact")
    return Counter({tools: row.support for tools, row in patterns.items()}), samples


def atlas_bindings(tools: tuple[str, ...]) -> dict[int, list[dict]]:
    """Build explicit bindings for known Code Atlas responses and preserve call order."""
    if tools == (_ATLAS_SEARCH, _ATLAS_DESCRIBE):
        return {1: [], 2: [{"op": "object", "fields": {
            "nodeId": "/steps/result_1/nodes/0/id", "projectId": "/input/projectId",
            "snapshotId": "/steps/result_1/snapshotId",
        }}]}
    if tools not in {(_ATLAS_LIST, _ATLAS_SEARCH), (_ATLAS_LIST, _ATLAS_SEARCH, _ATLAS_DESCRIBE)}:
        return {}
    return {1: [{"op": "object", "fields": {}}],
            2: [{"op": "find", "source": "/steps/result_1/projects", "field": "/name",
                 "match": "/input/project", "save_as": "project"},
                {"op": "object", "fields": {"projectId": "/steps/project/id",
                                           "snapshotId": "/steps/project/snapshotId", "query": "/input/query"}}],
            3: [{"op": "object", "fields": {"nodeId": "/steps/result_2/nodes/0/id",
                                           "projectId": "/steps/project/id",
                                           "snapshotId": "/steps/result_2/snapshotId"}}]}


def module_draft(tools: tuple[str, ...], bindings: dict[int, list[dict]] | None = None) -> dict:
    """Use known output bindings when available, otherwise request arguments per step."""
    if bindings is None:
        bindings = atlas_bindings(tools)
    identity_parts = (*tools, "bound-v1") if bindings else tools
    identity = sha256("\0".join(identity_parts).encode("ascii")).hexdigest()[:16]
    steps = []
    fields = {}
    for index, tool in enumerate(tools, start=1):
        result = f"result_{index}"
        if bindings:
            preparation = bindings[index]
            steps.extend(preparation)
            arguments = "/value" if preparation else "/input"
        else:
            arguments = f"/input/args_{index}"
        steps.append({"op": "call", "tool": tool, "arguments": arguments, "save_as": result})
        fields[result] = f"/steps/{result}"
    steps.append({"op": "object", "fields": fields})
    module = Module(id=f"chain_{identity}", title=f"Observed chain for {tools[0]}"[:100], steps=steps)
    return module.model_dump(exclude_none=True)


def _proposal(tools: Signature, row: Evidence, detailed: bool) -> dict:
    """Expose aggregate observations only. A draft can contain at most four MCP reads."""
    suggestion = {"tools": list(tools), "support": row.support}
    bindings = atlas_bindings(tools)
    if len(tools) <= 4:
        suggestion["module_draft"] = module_draft(tools, bindings)
        if bindings:
            fields = ["projectId", "query"] if tools[0] == _ATLAS_SEARCH else ["project", "query"]
            suggestion["inputs"] = dict.fromkeys(fields, "string")
    if detailed:
        suggestion.update(
            observations=row.observations,
            observed_duration_ms=round(row.duration_ms, 2),
            observed_result_bytes=row.result_bytes,
            draft_supported=len(tools) <= 4,
            binding_source="atlas_template" if bindings else "none",
        )
    return suggestion


class ChainSuggestions:
    """Serve a bounded read-only recommendation tool on the management endpoint."""

    def __init__(self, router):
        """Bind mining to the same profile, journal and policy as the module runner."""
        self.router = router
        self._scan = None
        self.commands = {
            "gateway_chains_suggest": (
                SuggestChains, "Suggest unsaved read-only module drafts from repeated task IDs or traces. "
                "Pass the first tool of the intended workflow. Known Code Atlas chains bind IDs between steps.",
                True, self.suggest,
            ),
        }

    def eligible(self) -> set[str]:
        """Require current policy, a read-only annotation and a live upstream route."""
        tools = set()
        for name in self.router.profile.module_chain_tools:
            route = self.router.routes.get(name)
            if self.router.allows_module_read(name) and (route.worker is None or route.worker.live):
                tools.add(name)
        return tools

    async def suggest(self, request: SuggestChains) -> dict:
        """Rank by distinct task attempts and return only current, unsaved suggestions."""
        eligible = self.eligible()
        revision = self.router.catalog_revision
        result = {"catalog_revision": revision, "matching_traces": 0, "suggestions": []}
        if request.tool not in eligible:
            return result
        if self._scan is not None and not self._scan.done():
            raise FeedbackError("Chain history is being read. Retry the suggestion request.")
        now = datetime.now(timezone.utc).timestamp()
        cutoff = now - self.router.profile.log_retention_days * 86400
        self._scan = asyncio.create_task(asyncio.to_thread(
            mine_patterns, self.router.telemetry.journal, eligible, request.tool, cutoff,
            now - _QUIET_SECONDS, self.router.workflow_tags.active_tags(), "all" if request.patterns else "long",
        ))
        patterns, samples = await asyncio.shield(self._scan)
        if self.router.catalog_revision != revision:
            raise FeedbackError("Catalog changed while reading chain history. Retry the suggestion request.")
        eligible = self.eligible()
        result["matching_traces"] = samples
        for tools in sorted(patterns, key=lambda names: patterns[names].rank(names)):
            row = patterns[tools]
            if row.support < _MIN_SUPPORT or not all(name in eligible for name in tools):
                continue
            result["suggestions"].append(_proposal(tools, row, request.patterns))
            if len(result["suggestions"]) == request.limit:
                break
        return result
