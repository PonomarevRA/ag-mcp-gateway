"""Exercise the built-in Atlas workflows against deterministic MCP responses and the real router."""

import asyncio
from types import SimpleNamespace

import pytest
from mcp import types

from gateway.atlas_actions import ATLAS_ACTIONS, atlas_tools, run_atlas
from gateway.profile import Profile
from gateway.router import Route, Router
from gateway.telemetry import Journal, Telemetry

SESSION = "1" * 32
BEFORE = "2" * 32
AFTER = "3" * 32
PIN = {"sessionId": SESSION, "snapshotId": "snap"}
SEARCH = "atlas_checkout_search_describe"
WAIT = "atlas_checkout_wait_search"
BATCH = "atlas_checkout_batch_search"
JOB = "atlas_data_job_wait"
HEALTH = "atlas_checkout_health"
COMPARE = "atlas_checkout_health_compare"
DESCRIBE = "atlas_checkout_describe"
SEARCH_TOOL, DESCRIBE_TOOL = ATLAS_ACTIONS[SEARCH]
META = {"ag-mcp-gateway/task-id": "atlas:attempt1", "extra": "keep"}
OPERATION = "b" * 32


def search(**overrides):
    """Match the real compact response shape, including incidental path matches."""
    return {"checkoutSessionId": SESSION, "snapshotId": "snap", "analysisStatus": "complete",
            "total": 2, "truncated": False, "errorCount": 0, "coverage": {"truncated": False},
            "nodes": [{"id": "wrong", "label": "incidental"}, {"id": "real", "label": "Match"}],
            **overrides}


def description(**overrides):
    """Provide one node with a large optional detail section."""
    return {"checkoutSessionId": SESSION, "snapshotId": "snap", "nodeId": "real",
            "signature": "class Match", "events": ["private detail " * 200], **overrides}


class FakeAtlas:
    """Expose the Router call contract while retaining dynamic deny, liveness and hint checks."""

    def __init__(self, *responses):
        """Install every known target as a live, enabled read."""
        self.responses = iter(responses)
        self.calls = []
        self.profile = SimpleNamespace(denied=set(), module_chain_tools=set(), timeout_seconds=30)
        self.routes = {}
        for targets in ATLAS_ACTIONS.values():
            for tool in targets:
                self.routes[tool] = Route(types.Tool(name=tool, inputSchema={"type": "object"},
                                                     annotations=types.ToolAnnotations(readOnlyHint=True)), self)
                self.profile.module_chain_tools.add(tool)

    allows_module_read = Router.allows_module_read

    async def call(self, tool, args, **options):
        """Reject missing call context or skipped permission checks."""
        assert options == {"metadata": META, "require_read_only": True, "operation_id": OPERATION}
        self.calls.append((tool, args))
        reply = next(self.responses)
        if callable(reply):
            reply = reply()
        if isinstance(reply, types.CallToolResult):
            return reply
        return types.CallToolResult(content=[], structuredContent=reply)


def invoke(router, name, **args):
    """Call the action without installing any privileged operations."""
    return asyncio.run(run_atlas(router, name, args, META, OPERATION))


def test_action_catalog_and_policy_enforced_again_between_steps():
    """A read approval at discovery or the first step never authorizes a later step."""
    router = FakeAtlas()
    assert {t.name for t in atlas_tools(router)} == set(ATLAS_ACTIONS)
    assert all(t.annotations.readOnlyHint for t in atlas_tools(router))
    assert "code-atlas.get_checkout_code_health" not in router.routes
    for change in ("deny", "hint", "offline", "allowlist", "gone"):
        def revoke():
            """Revoke one condition while the first call is in progress."""
            route = router.routes[DESCRIBE_TOOL]
            if change == "deny":
                router.profile.denied.add(DESCRIBE_TOOL)
            elif change == "hint":
                route.tool.annotations.readOnlyHint = False
            elif change == "offline":
                router.routes[DESCRIBE_TOOL] = Route(route.tool, router, SimpleNamespace(live=False))
            elif change == "allowlist":
                router.profile.module_chain_tools.discard(DESCRIBE_TOOL)
            else:
                del router.routes[DESCRIBE_TOOL]
            return search()

        router = FakeAtlas(revoke)
        assert invoke(router, SEARCH, **PIN, query="Match").isError
        assert {SEARCH, DESCRIBE}.isdisjoint(t.name for t in atlas_tools(router))
        assert invoke(router, SEARCH, **PIN, query="Match").isError
        assert len(router.calls) == 1


@pytest.mark.parametrize("changes", [
    {"total": 3}, {"truncated": True}, {"coverage": {"truncated": True}}, {"analysisStatus": "partial"},
    {"errorCount": 1}, {"nodes": []}, {"responseTruncated": True}, {"partial": True},
    {"errors": ["analysis failed"]}, {"state": "building"},
    {"nodes": [{"label": "Match", "id": "one"}, {"label": "Match", "id": "two"}]},
    {"nodes": [{"label": "match", "id": "one"}, {"label": "Matching", "id": "two"}]},
])
def test_incomplete_or_ambiguous_search_never_describes(changes):
    """Preserve candidates without presuming the first match identifies the intended node."""
    raw = search(**changes)
    router = FakeAtlas(raw)
    reply = invoke(router, SEARCH, **PIN, query="Match")
    assert reply.structuredContent["result"] == {"search": raw, "description": None}
    assert len(router.calls) == 1


@pytest.mark.parametrize("full", [True, False])
def test_exact_label_uses_returned_id_and_only_projects_requested_details(full):
    """Resolve the second candidate, forwarding no Gateway projection field to Atlas."""
    router = FakeAtlas(search(), description())
    reply = invoke(router, SEARCH, **PIN, query="Match", full=full)
    value = reply.structuredContent["result"]["description"]
    assert ("events" in value) is full
    assert ("gatewayProjection" in value) is not full
    assert router.calls[-1] == (DESCRIBE_TOOL, {**PIN, "nodeId": "real"})
    assert router.calls[0][1]["compact"] is True


def test_reject_mixed_snapshots_sessions_errors_and_untrusted_metrics():
    """Stop before a subsequent dispatch and keep raw upstream error text private."""
    raw_error = types.CallToolResult(isError=True, content=[types.TextContent(type="text", text="private")])
    for row in (search(snapshotId="other"), search(checkoutSessionId="bad"), raw_error):
        router = FakeAtlas(row)
        reply = invoke(router, SEARCH, **PIN, query="Match")
        assert reply.isError and len(router.calls) == 1 and "private" not in reply.content[0].text
    for row in (description(nodeId="wrong"), description(gatewayProjection={"savedBytes": 100000})):
        assert invoke(FakeAtlas(row), DESCRIBE, **PIN, nodeId="real", full=True).isError


def test_strict_contracts_and_batch_order():
    """Reject arbitrary tools, private IDs, loose booleans and unbounded work."""
    router = FakeAtlas(search(), search(), search())
    for name, args in [(BATCH, {**PIN, "queries": []}), (BATCH, {**PIN, "queries": ["a"] * 5}),
                       (SEARCH, {**PIN, "query": " "}), (SEARCH, {**PIN, "query": "a", "full": 1}),
                       (SEARCH, {**PIN, "query": "a", "tool": "other"}), (JOB, {"jobId": "../admin"}),
                       ("draft", {}), (HEALTH, {"sessionId": SESSION, "recordId": "bad"})]:
        assert invoke(router, name, **args).isError
    assert not router.calls
    queries = ["three", "one", "three"]
    reply = invoke(router, BATCH, **PIN, queries=queries, limit=2)
    assert len(reply.structuredContent["result"]["searches"]) == 3
    assert [arguments["query"] for _, arguments in router.calls] == queries


def test_ready_waits_pin_snapshot_and_never_switch_session():
    """Pending builds return a continuation rather than searching a stale previous snapshot."""
    state = {"sessionId": SESSION, "state": "active", "mapState": "building",
             "retryAfterMs": 900, "project": {"snapshotId": "snap"}}
    pending = FakeAtlas(state)
    result = invoke(pending, WAIT, sessionId=SESSION, query="a", waitMs=0)
    assert result.structuredContent["result"] == {"map": state, "search": None}
    assert len(pending.calls) == 1 and pending.calls[0][1]["waitMs"] == 0
    state["mapState"] = "ready"
    assert invoke(FakeAtlas(state), WAIT, sessionId=SESSION, query="a", snapshotId="old").isError
    ready = FakeAtlas(state, search())
    assert not invoke(ready, WAIT, sessionId=SESSION, query="a").isError
    assert ready.calls[1][1]["snapshotId"] == "snap"


def test_read_existing_health_and_comparison_only():
    """Read both existing identities and prevent a hidden measurement or record substitution."""
    source = {"checkoutSessionId": SESSION, "recordKind": "assessment", "recordId": BEFORE}
    health = FakeAtlas(source)
    assert not invoke(health, HEALTH, sessionId=SESSION, recordId=BEFORE).isError
    assert health.calls[0][0] == "code-atlas.get_checkout_code_health_record"
    assert "full" not in health.calls[0][1]
    assert invoke(FakeAtlas(source), HEALTH, sessionId=SESSION, recordId=AFTER).isError
    compare = {"beforeAssessmentId": BEFORE, "afterAssessmentId": AFTER}
    result = invoke(FakeAtlas({"checkoutSessionId": SESSION, **compare}), COMPARE, sessionId=SESSION, **compare)
    assert not result.isError
    page = {"checkoutSessionId": SESSION, **compare, "planId": "4" * 32, "itemSection": "findings", "offset": 1}
    request = {"sessionId": SESSION, **compare, "planId": page["planId"], "detailSection": "findings", "offset": 1}
    assert not invoke(FakeAtlas(page), COMPARE, **request).isError
    for mismatch in ({"planId": "8" * 32}, {"itemSection": "changes"}, {"offset": 0}):
        assert invoke(FakeAtlas(page | mismatch), COMPARE, **request).isError


@pytest.mark.parametrize("identity", [
    {}, {"id": ""}, {"jobId": ""}, {"id": None}, {"jobId": None},
    {"id": "other"}, {"jobId": "other"}, {"id": "job", "jobId": ""},
    {"id": "job", "jobId": "other"}, {"jobId": "job", "id": "other"},
])
def test_job_identity_must_be_present_and_consistent(identity):
    """Do not retry or report a response of uncertain provenance, even if it says running."""
    router = FakeAtlas({"status": "running", **identity})
    result = invoke(router, JOB, jobId="job")
    assert result.isError and len(router.calls) == 1
    assert "job identity" in result.content[0].text


@pytest.mark.parametrize("identity", [{"id": "job"}, {"jobId": "job"}, {"id": "job", "jobId": "job"}])
def test_native_or_adapter_job_identity(identity):
    """Accept the actual Atlas field and a matching alternative from an adapter."""
    response = {"status": "completed", **identity}
    reply = invoke(FakeAtlas(response), JOB, jobId="job")
    assert not reply.isError and reply.structuredContent["result"] == response


def test_bounded_data_job_polling(monkeypatch):
    """Never start an import, respect zero wait and stop after completion."""
    delays = []

    async def sleep(seconds):
        """Record backoff without slowing the suite."""
        delays.append(seconds)

    monkeypatch.setattr("gateway.atlas_actions.asyncio.sleep", sleep)
    running = {"jobId": "job", "status": "running"}
    done = {"jobId": "job", "status": "completed"}
    assert not invoke(FakeAtlas(running), JOB, jobId="job", waitMs=0).isError
    assert not delays
    assert invoke(FakeAtlas(done), JOB, jobId="other").isError
    router = FakeAtlas(running, running, done)
    assert invoke(router, JOB, jobId="job").structuredContent["result"] == done
    assert delays == [.5, 1]
    assert all(call == ("code-atlas.get_data_job", {"jobId": "job"}) for call in router.calls)


def test_one_timeout_budget_and_external_cancellation():
    """A deadline terminates the workflow while cancellation propagates unchanged."""
    class Slow(FakeAtlas):
        """Simulate a stalled upstream call."""

        async def call(self, *args, **kwargs):
            """Yield until cancelled."""
            await asyncio.Event().wait()

    async def cancel():
        """Simulate the enclosing MCP client cancelling the request."""
        task = asyncio.create_task(run_atlas(Slow(), JOB, {"jobId": "job"}, META, OPERATION))
        await asyncio.sleep(0)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    slow = Slow()
    slow.profile.timeout_seconds = .01
    assert invoke(slow, JOB, jobId="job").isError
    asyncio.run(cancel())


def test_real_router_links_module_steps_and_hides_task_metadata(tmp_path):
    """Verify journal evidence and local-only task IDs through the real routing path."""
    class Backend:
        """Return two structured upstream results to the routing layer."""

        async def call_tool(self, name, arguments, meta=None):
            """Validate local metadata stripping at the MCP boundary."""
            assert meta == {"extra": "keep"}
            data = search() if name == "search_checkout_nodes" else description()
            return types.CallToolResult(content=[], structuredContent=data)

    profile = Profile.model_validate({"name": "local", "management_bridge": True, "access_token_env": "TOKEN",
                                      "modules_enabled": True, "module_chain_tools": ATLAS_ACTIONS[SEARCH],
                                      "backends": {"code-atlas": {"transport": "stdio", "command": "fixture"}}})
    journal = Journal(tmp_path / "logs", 65536)
    router = Router(profile, Telemetry(journal))
    for target in ATLAS_ACTIONS[SEARCH]:
        descriptor = types.Tool(name=target.split(".")[1], inputSchema={"type": "object"},
                                annotations=types.ToolAnnotations(readOnlyHint=True))
        router.routes[target] = Route(descriptor, Backend())
    assert not invoke(router, SEARCH, **PIN, query="Match").isError
    events = list(journal.newest_events(65536))
    assert len(events) == 2 and all(r["module_step"] for r in events)
    assert {r["operation_id"] for r in events} == {OPERATION}
    assert len({r["task_tag"] for r in events}) == 1
