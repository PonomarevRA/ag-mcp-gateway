"""Fixed, policy-gated Code Atlas read workflows for the aggregate agent surface."""

import asyncio
from dataclasses import dataclass
from functools import cache
from time import monotonic
from typing import Annotated, Literal

from mcp import types
from pydantic import Field, StringConstraints, ValidationError

from .atlas_projection import project_atlas
from .bridge_errors import tool_error
from .module_data import ModuleError, bounded_json, object_required
from .module_registry import Contract
from .module_runtime import result_data

_SEARCH = "code-atlas.search_checkout_nodes"
_DESCRIBE = "code-atlas.describe_checkout_node"
_MAP = "code-atlas.get_checkout_map"
_HEALTH = "code-atlas.get_checkout_code_health_record"
_COMPARE = "code-atlas.compare_checkout_code_health"
_JOB = "code-atlas.get_data_job"

RecordId = Annotated[str, StringConstraints(pattern="^[a-f0-9]{32}$")]
Snapshot = Annotated[str, StringConstraints(min_length=1, max_length=128)]
Query = Annotated[str, StringConstraints(min_length=1, max_length=500, pattern=r"\S")]
WaitMs = Annotated[int, Field(ge=0, le=10_000, strict=True)]
Limit = Annotated[int, Field(ge=1, le=20, strict=True)]
Offset = Annotated[int, Field(ge=0, le=100_000, strict=True)]


class Checkout(Contract):
    """Use only the caller's existing private checkout."""

    sessionId: RecordId


class SearchDescribe(Checkout):
    """Search one pinned snapshot. Describe exactly one unambiguous exact label, otherwise return candidates."""

    snapshotId: Snapshot
    query: Query
    full: bool = Field(False, strict=True)


class Batch(Checkout):
    """Search up to four terms in one pinned checkout snapshot, in request order."""

    snapshotId: Snapshot
    queries: list[Query] = Field(min_length=1, max_length=4)
    limit: Limit = 8


class WaitSearch(Checkout):
    """Permit one server-side wait and pin the published snapshot before searching."""

    query: Query
    snapshotId: Snapshot | None = None
    waitMs: WaitMs = 5_000
    limit: Limit = 8


class Job(Contract):
    """Poll an existing data job up to four times without starting or refreshing an import."""

    jobId: str = Field(min_length=1, max_length=128, pattern=r"^[a-zA-Z0-9_-][a-zA-Z0-9_.:-]*$")
    waitMs: WaitMs = 3_000


class Describe(Checkout):
    """Describe a checkout node with provenance and cursor. Request full=true for omitted details."""

    snapshotId: Snapshot
    nodeId: str = Field(min_length=1, max_length=4096)
    cursor: str | None = Field(None, pattern=r"^[a-f0-9]{64}\.[1-9][0-9]{0,8}$")
    limit: int = Field(12, ge=1, le=40, strict=True)
    full: bool = Field(False, strict=True)


class Health(Checkout):
    """Page an existing health assessment or plan without remeasuring. Use full=true for details."""

    recordId: RecordId
    kind: Literal["assessment", "plan"] = "assessment"
    offset: Offset = 0
    limit: Limit = 10
    full: bool = Field(False, strict=True)


class Compare(Checkout):
    """Compare two saved assessments in one checkout. Use full=true for detailed organization records."""

    beforeAssessmentId: RecordId
    afterAssessmentId: RecordId
    planId: RecordId | None = None
    identityMap: dict[str, str] | None = Field(None, max_length=120)
    detailSection: Literal["changes", "findings", "planComparison", "ambiguousIdentities"] | None = None
    offset: Offset = 0
    full: bool = Field(False, strict=True)


def _allowed(router, tool: str) -> bool:
    """Check current read policy, deny list, upstream annotations and connection liveness."""
    route = router.routes.get(tool)
    return (route is not None and router.allows_module_read(tool)
            and (route.worker is None or route.worker.live))


def _verify_identity(tool: str, arguments: dict, result: dict) -> None:
    """Reject mixed snapshots and records before returning or chaining a response."""
    if tool == _JOB:
        # Atlas returns id. An adapter may also supply jobId, but it must agree.
        identities = [result[key] for key in ("id", "jobId") if key in result]
        if not identities or any(identity != arguments["jobId"] for identity in identities):
            raise ModuleError("Unexpected Atlas job identity")
        return
    session_key = "sessionId" if tool == _MAP else "checkoutSessionId"
    if result.get(session_key) != arguments["sessionId"]:
        raise ModuleError("Unexpected Atlas checkout identity")
    for key in ("snapshotId", "nodeId", "recordId", "beforeAssessmentId", "afterAssessmentId", "planId"):
        if key in arguments and result.get(key) != arguments[key]:
            raise ModuleError("Unexpected Atlas snapshot, node or assessment identity")
    if tool == _HEALTH and result.get("recordKind") != arguments["kind"]:
        raise ModuleError("Unexpected Atlas record kind")
    if "detailSection" in arguments and result.get("itemSection") != arguments["detailSection"]:
        raise ModuleError("Unexpected Atlas comparison section")
    if "offset" in arguments and result.get("offset", 0) != arguments["offset"]:
        raise ModuleError("Unexpected Atlas page offset")


@dataclass(frozen=True)
class _Reader:
    """Carry one immutable invocation context through the same Gateway router for every step."""

    router: object
    metadata: dict | None
    operation_id: str

    async def read(self, tool: str, **arguments) -> dict:
        """Recheck policy at the last possible point, including after any wait or prior read."""
        if not _allowed(self.router, tool):
            raise ModuleError("Atlas read unavailable")
        result = await self.router.call(tool, arguments, metadata=self.metadata, require_read_only=True,
                                        operation_id=self.operation_id)
        if result.isError:
            raise ModuleError(f"Atlas read failed at {tool}")
        data = object_required(result_data(result))
        if "gatewayProjection" in data:
            raise ModuleError("Unexpected gateway projection in Atlas response")
        bounded_json(data)
        _verify_identity(tool, arguments, data)
        return data

    async def search(self, session: str, snapshot: str, query: str, limit: int) -> dict:
        """Use an explicit compact search at a caller-selected snapshot."""
        return await self.read(_SEARCH, sessionId=session, snapshotId=snapshot, query=query,
                               limit=limit, compact=True)

    async def search_describe(self, request: SearchDescribe) -> dict:
        """Never pick the first ranked match when there is uncertainty about uniqueness."""
        search = await self.search(request.sessionId, request.snapshotId, request.query, 40)
        node_id = _exact_node(search, request.query)
        if node_id is None:
            return {"search": search, "description": None}
        detail = await self.read(_DESCRIBE, sessionId=request.sessionId, snapshotId=request.snapshotId,
                                 nodeId=node_id)
        return {"search": search, "description": project_atlas(detail, "describe", full=request.full)}

    async def batch(self, request: Batch) -> dict:
        """Keep input order, including duplicates, and never retry failed calls."""
        searches = []
        for query in request.queries:
            searches.append(await self.search(request.sessionId, request.snapshotId, query, request.limit))
        return {"searches": searches}

    async def wait_search(self, request: WaitSearch) -> dict:
        """Return the status and retry hints as-is when the requested map remains unavailable."""
        state = await self.read(_MAP, sessionId=request.sessionId, waitMs=request.waitMs)
        if state.get("mapState") != "ready" or state.get("state") != "active":
            return {"map": state, "search": None}
        snapshot = object_required(state.get("project")).get("snapshotId")
        if not isinstance(snapshot, str) or not 1 <= len(snapshot) <= 128:
            raise ModuleError("Atlas ready map has no valid snapshot")
        if request.snapshotId is not None and request.snapshotId != snapshot:
            raise ModuleError("Atlas snapshot changed. Verify the map before searching.")
        result = await self.search(request.sessionId, snapshot, request.query, request.limit)
        return {"map": state, "search": result}

    async def wait_job(self, request: Job) -> dict:
        """Check status up to four times with backoff, respecting the caller's polling budget."""
        deadline = monotonic() + request.waitMs / 1000
        result = await self.read(_JOB, jobId=request.jobId)
        for delay in (.5, 1, 2):
            if result.get("status") not in ("queued", "pending", "running", "building"):
                break
            if monotonic() + delay >= deadline:
                break
            await asyncio.sleep(delay)
            if monotonic() >= deadline:
                break
            result = await self.read(_JOB, jobId=request.jobId)
        return result

    async def projected(self, request: Describe | Health | Compare) -> dict:
        """Pass validated Atlas inputs only. The full flag is local to the Gateway."""
        tool, kind = _PROJECTIONS[type(request)]
        data = await self.read(tool, **request.model_dump(exclude={"full"}, exclude_none=True))
        return project_atlas(data, kind, full=request.full)


def _exact_node(search: dict, query: str) -> str | None:
    """Require a complete set and exactly one case-sensitive label before loading evidence."""
    nodes = search.get("nodes")
    coverage = search.get("coverage")
    if (not isinstance(nodes, list) or type(search.get("total")) is not int or search["total"] != len(nodes)
            or search.get("analysisStatus") != "complete" or search.get("truncated") is not False
            or search.get("errorCount", 0) or search.get("failedFileCount", 0)
            or search.get("partial") or search.get("responseTruncated") or search.get("error")
            or search.get("errors") or search.get("state") == "building"
            or not isinstance(coverage, dict) or coverage.get("truncated") is not False
            or coverage.get("failedFileCount", 0)
            or coverage.get("programExtractionStatus", "complete") != "complete"):
        return None
    match = None
    for node in nodes:
        if not isinstance(node, dict) or not isinstance(node.get("label"), str):
            return None
        if node["label"] == query:
            node_id = node.get("id")
            if match is not None or not isinstance(node_id, str) or not 1 <= len(node_id) <= 4096:
                return None
            match = node_id
    return match


_PROJECTIONS = {Describe: (_DESCRIBE, "describe"), Health: (_HEALTH, "health"), Compare: (_COMPARE, "compare")}
_ACTIONS = {
    "atlas_checkout_search_describe": (SearchDescribe, _Reader.search_describe, (_SEARCH, _DESCRIBE)),
    "atlas_checkout_batch_search": (Batch, _Reader.batch, (_SEARCH,)),
    "atlas_checkout_wait_search": (WaitSearch, _Reader.wait_search, (_MAP, _SEARCH)),
    "atlas_data_job_wait": (Job, _Reader.wait_job, (_JOB,)),
    "atlas_checkout_describe": (Describe, _Reader.projected, (_DESCRIBE,)),
    "atlas_checkout_health": (Health, _Reader.projected, (_HEALTH,)),
    "atlas_checkout_health_compare": (Compare, _Reader.projected, (_COMPARE,)),
}
ATLAS_ACTIONS = {name: targets for name, (_, _, targets) in _ACTIONS.items()}


@cache
def _descriptor(name: str) -> types.Tool:
    """Generate each fixed schema once. Live policy is evaluated separately on every listing."""
    model = _ACTIONS[name][0]
    return types.Tool(name=name, description=model.__doc__, inputSchema=model.model_json_schema(),
                      annotations=types.ToolAnnotations(readOnlyHint=True, openWorldHint=True))


def atlas_tools(router) -> tuple[types.Tool, ...]:
    """Only advertise actions with all their currently eligible targets."""
    tools = []
    for name, targets in ATLAS_ACTIONS.items():
        if all(_allowed(router, tool) for tool in targets):
            tools.append(_descriptor(name).model_copy(deep=True))
    return tuple(tools)


async def run_atlas(router, name: str, data: dict, metadata: dict | None, operation_id: str) -> types.CallToolResult:
    """Run a bounded validated action, preserving cancellation and redacting upstream failures."""
    action = _ACTIONS.get(name)
    if action is None or not all(_allowed(router, tool) for tool in action[2]):
        return tool_error("Atlas optimization unavailable")
    model, handler, _ = action
    try:
        bounded_json(data)
        request = model.model_validate(data)
        reader = _Reader(router, metadata, operation_id)
        async with asyncio.timeout(min(60, router.profile.timeout_seconds)):
            result = await handler(reader, request)
        output = bounded_json(result)
        return types.CallToolResult(content=[types.TextContent(type="text", text=output.decode())],
                                    structuredContent={"result": result})
    except ValidationError:
        return tool_error("Invalid Atlas optimization arguments")
    except ModuleError as error:
        return tool_error(str(error))
    except TimeoutError:
        return tool_error("Atlas optimization timed out")
