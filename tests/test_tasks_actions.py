"""Check AG Tasks policy and packet limits against the ordinary audited Gateway router."""

import asyncio
import json
from types import SimpleNamespace

import pytest
from mcp import types

from gateway.agent_optimizations import AgentOptimizations, Search
from gateway.mcp_client import CatalogPage
from gateway.module_registry import Bind, ModuleRegistry, Publish, Save
from gateway.module_runtime import ModuleService
from gateway.profile import Profile
from gateway.router import Route, Router
from gateway.session_context import TASK_META, task_tag
from gateway.telemetry import Journal, Telemetry

GET = "ag-tasks.tasks_get"
BATCH = "tasks_get_many"
RUN = "gateway_optimization_run"
META = {TASK_META: "test-batch", "extra": "context"}


def packet(key, **extra):
    """Model the compact response, including its omission markers."""
    return {"contract": "ag-tasks-handoff/v1", "key": key, "id": "id-" + key,
            "omitted": ["comments"], **extra}


class Backend:
    """Record the arguments after Gateway policy checks and run a per-test response function."""

    def __init__(self):
        """Keep separate request histories and responses for each profile."""
        self.calls = []
        self.respond = packet

    async def call_tool(self, name, args, meta=None):
        """Support synchronous payloads and suspended reads in cancellation tests."""
        self.calls.append((name, args, meta))
        value = self.respond(args["issue_id"])
        if asyncio.iscoroutine(value):
            value = await value
        return types.CallToolResult(content=[], structuredContent=value)


def setup_gateway(tmp_path, **options):
    """Create an isolated optimization service with the actual profile, router and hook registry."""
    profile = Profile.model_validate({
        "name": "pilot", "access_token_env": "PILOT_TOKEN", "management_bridge": True,
        "modules_enabled": True, "agent_discovery": True, "agent_optimizations": True,
        "tasks_workflows": True, "module_chain_tools": [GET],
        "backends": {"ag-tasks": {"transport": "stdio", "command": "fixture"}}, **options,
    })
    router = Router(profile, Telemetry(Journal(tmp_path / "logs", 65536)))
    router.modules = ModuleRegistry(router, tmp_path / "modules.json")
    schema = {"type": "object", "properties": {"issue_id": {}, "compact": {}, "max_bytes": {}}}
    tool = types.Tool(name="tasks_get", inputSchema=schema, annotations=types.ToolAnnotations(readOnlyHint=True))
    backend = Backend()
    router.routes[GET] = Route(tool, backend)
    service = ModuleService(router.modules, router)
    management = SimpleNamespace(router=router, modules=service, chains=None, discovery=None,
                                 skills=None, diagnostics=None, mock_tests=None)
    return AgentOptimizations(management), backend


def invoke(optimizations, ids, **extra):
    """Use the same aggregate command and metadata for successful and rejected requests."""
    args = {"name": BATCH, "data": {"issue_ids": ids, **extra}}
    return asyncio.run(optimizations.call(RUN, args, META))


@pytest.mark.parametrize("bad", ["true", "1", 1, 0, None, [], {}])
def test_non_boolean_hints_never_authorize_reads(bad):
    """Preserve extensions and valid flags while discarding malformed read declarations."""
    page = CatalogPage.model_validate({"tools": [{"name": "read", "inputSchema": {}, "annotations": {
        "readOnlyHint": bad, "openWorldHint": False, "custom": 1,
    }}]})
    assert page.tools[0].annotations.model_dump(exclude_none=True) == {"openWorldHint": False, "custom": 1}


def test_profile_opt_in_and_isolation(tmp_path):
    """Two profiles with the same tool cannot share permission to run or discover the workflow."""
    assert Profile.model_fields["tasks_workflows"].default is False
    for change in ({"tasks_workflows": 1}, {"agent_optimizations": False}):
        with pytest.raises(ValueError, match="tasks_workflows"):
            setup_gateway(tmp_path, **change)
    enabled, source = setup_gateway(tmp_path / "yes", atlas_workflows=True)
    disabled, untouched = setup_gateway(tmp_path / "no", tasks_workflows=False)
    assert enabled.search(Search(query=GET))["modules"][0]["name"] == BATCH
    assert invoke(enabled, ["A"]).structuredContent["result"]["items"][0]["ok"]
    assert not disabled.search(Search(query=BATCH))["modules"]
    assert invoke(disabled, ["A"]).isError
    assert len(source.calls) == 1 and not untouched.calls


def test_explicit_publication_takes_precedence(tmp_path):
    """Honor an existing operator publication without falling back to the built-in read."""
    optimizations, backend = setup_gateway(tmp_path)
    registry = optimizations.router.modules
    registry.save(Save(expected_revision=0, module={"id": BATCH, "title": "Local", "steps": [
        {"op": "object", "fields": {"value": "/input/value"}},
    ]}))
    registry.publish(Publish(expected_revision=registry.state.revision, id=BATCH,
                             publication={"fields": {"value": "string"}}))
    choices = optimizations.search(Search(query=BATCH))["modules"]
    assert len(choices) == 1 and "value" in choices[0]["inputSchema"]["properties"]
    assert invoke(optimizations, ["A"]).isError
    assert not backend.calls


@pytest.mark.parametrize("change", ["denied", "unlisted", "false", "unknown", "offline", "removed", "old_schema"])
def test_policy_rechecked_between_items(tmp_path, change):
    """A catalog or policy change immediately prevents further dispatch and stale client runs."""
    optimizations, backend = setup_gateway(tmp_path)
    router = optimizations.router

    def revoke(key):
        """Withdraw one prerequisite during the first successful read."""
        route = router.routes[GET]
        if change == "denied":
            router.profile.denied.add(GET)
        elif change == "unlisted":
            router.profile.module_chain_tools.clear()
        elif change == "false":
            route.tool.annotations.readOnlyHint = False
        elif change == "unknown":
            route.tool.annotations = None
        elif change == "offline":
            router.routes[GET] = Route(route.tool, backend, SimpleNamespace(live=False))
        elif change == "old_schema":
            del route.tool.inputSchema["properties"]["compact"]
        else:
            router.routes.clear()
        return packet(key)

    backend.respond = revoke
    items = invoke(optimizations, ["A", "B"]).structuredContent["result"]["items"]
    assert items[0]["ok"] and items[1]["error"] == "unavailable"
    assert not optimizations.search(Search(query=BATCH))["modules"]
    assert invoke(optimizations, ["C"]).isError
    assert len(backend.calls) == 1


@pytest.mark.parametrize("ids", [[], "A", ["A"] * 9, [1], [False], [""], ["A", " "], ["x" * 129], ["A\n"]])
def test_validate_whole_batch_before_reading(tmp_path, ids):
    """Reject invalid items and all caller overrides without dispatching a valid prefix."""
    optimizations, backend = setup_gateway(tmp_path)
    assert invoke(optimizations, ids).isError
    assert invoke(optimizations, ["A"], max_bytes=4096).isError
    assert invoke(optimizations, ["A"], tool="other.read").isError
    assert not backend.calls


def test_order_limits_and_journal(tmp_path):
    """Preserve valid handoffs, redact invalid data and correlate ordinary calls without logging IDs."""
    optimizations, backend = setup_gateway(tmp_path)
    failures = {"large": packet("large", title="я" * 1600), "wrong": packet("other"),
                "invalid": {"key": "invalid", "error": "private-data"}}
    backend.respond = lambda key: failures.get(key, packet(key))
    ids = ["A-1", "large", "wrong", "invalid", "A-1", "B-2", "C-3", "D-4"]
    reply = invoke(optimizations, ids)
    items = reply.structuredContent["result"]["items"]
    assert [item["issue_id"] for item in items] == ids
    assert [item.get("error") for item in items[1:4]] == ["invalid_handoff", "identity_mismatch", "invalid_handoff"]
    assert "private-data" not in reply.model_dump_json() and "яя" not in reply.model_dump_json()
    assert items[0] == items[4] == {"issue_id": "A-1", "ok": True, "result": packet("A-1")}
    assert backend.calls == [
        ("tasks_get", {"issue_id": key, "compact": True, "max_bytes": 3072}, {"extra": "context"}) for key in ids
    ]
    events = list(optimizations.router.telemetry.journal.newest_events(65536))
    assert len(events) == 9 and events[0]["tool"] == BATCH
    assert {row["operation_id"] for row in events} == {events[0]["operation_id"]}
    assert {row["task_tag"] for row in events} == {task_tag("test-batch")}
    assert "A-1" not in json.dumps(events)


@pytest.mark.parametrize("structured_only", [False, True])
def test_invalid_handoffs_are_redacted_individually(tmp_path, structured_only):
    """A matching key cannot turn an error, broken identity or missing omission list into a valid row."""
    optimizations, backend = setup_gateway(tmp_path)
    responses = {
        "A": packet("A", omitted=[]),
        "B": packet("B", error={"message": "private details"}),
        "C": packet("C"),
        "D": packet("D", omitted=None),
        "E": packet("E", omitted=["comments", 1]),
        "F": packet("F", id=42),
        "id-G": {**packet("G"), "key": None},
        "H": packet("H"),
    }
    del responses["C"]["omitted"]
    backend.respond = responses.__getitem__
    reply = invoke(optimizations, list(responses), structured_only=structured_only)
    assert not reply.isError and "private details" not in reply.model_dump_json()
    items = reply.structuredContent["result"]["items"]
    expected = []
    for key, value in responses.items():
        if key in ("A", "H"):
            expected.append({"issue_id": key, "ok": True, "result": value})
        else:
            expected.append({"issue_id": key, "ok": False, "error": "invalid_handoff"})
    assert items == expected
    assert len(backend.calls) == len(responses)


def test_text_copy_requires_explicit_opt_out(tmp_path):
    """Text-only clients keep a complete JSON fallback unless structured_only is boolean true."""
    optimizations, backend = setup_gateway(tmp_path)
    assert invoke(optimizations, ["A"], structured_only="true").isError
    assert not backend.calls
    default = invoke(optimizations, ["A"])
    fallback = invoke(optimizations, ["A"], structured_only=False)
    assert json.loads(default.content[0].text) == default.structuredContent["result"]
    assert fallback.content == default.content


@pytest.mark.parametrize("fields", [
    None, [], "key", {"key": True}, ["key", "key"], ["status", 1], ["key", False],
    ["key", None], ["key", ["status"]], ["status", {}], ["KEY"], ["key "], ["id"],
    ["omitted"], ["*"], ["criteria.dor"], ["/key"],
    ["key", "status", "definitionRevision", "resultGeneration", "intendedRole", "id"],
])
def test_validate_field_selection_before_reading(tmp_path, fields):
    """
    Reject malformed or ambiguous selections before any read, without echoing inputs.
    """
    optimizations, backend = setup_gateway(tmp_path)
    reply = invoke(optimizations, ["A", "B"], fields=fields, structured_only=True)
    assert reply.isError and reply.structuredContent is None
    assert reply.content[0].text == "Invalid Tasks optimization arguments"
    assert not backend.calls


def test_conflicting_arguments_do_not_fall_back_to_full_reads(tmp_path):
    """
    Reject misplaced or conflicting options instead of silently returning the entire handoff.
    """
    optimizations, backend = setup_gateway(tmp_path)
    data = {"issue_ids": ["A"], "fields": ["status"]}
    args = {"name": BATCH, "data": data, "fields": ["key"]}
    assert asyncio.run(optimizations.call(RUN, args, META)).isError
    assert invoke(optimizations, ["A"], fields=["key"], structured_only=1).isError
    assert invoke(optimizations, ["A"], fields=["key"], compact=False).isError
    assert invoke(optimizations, ["A"], fields=["key"], full=True).isError
    assert not backend.calls


@pytest.mark.parametrize("structured_only", [False, True])
@pytest.mark.parametrize("fields", [
    ["status"], ["key", "resultGeneration"],
    ["intendedRole", "definitionRevision", "status", "resultGeneration", "key"],
])
def test_projection_preserves_envelope_and_fixed_reads(tmp_path, fields, structured_only):
    """
    Copy only the selected scalars for each occurrence, including reads by permanent ID.
    """
    optimizations, backend = setup_gateway(tmp_path)
    row = packet("A", status="ready", definitionRevision=0, resultGeneration=3,
                 intendedRole="developer", title="private details")
    backend.respond = lambda _: row
    ids = ["id-A", "A", "id-A"]
    reply = invoke(optimizations, ids, fields=fields, structured_only=structured_only)
    assert not reply.isError and "private details" not in reply.model_dump_json()
    selected = {name: row[name] for name in fields}
    expected = {"items": [{"issue_id": key, "ok": True, "result": selected} for key in ids]}
    assert reply.structuredContent == {"result": expected}
    assert list(reply.structuredContent["result"]["items"][0]["result"]) == fields
    if structured_only:
        assert reply.content == []
    else:
        assert json.loads(reply.content[0].text) == expected
    assert backend.calls == [
        ("tasks_get", {"issue_id": key, "compact": True, "max_bytes": 3072}, {"extra": "context"}) for key in ids
    ]
    full = invoke(optimizations, ["A"])
    assert full.structuredContent["result"]["items"][0]["result"] == row
    assert row["title"] == "private details"


@pytest.mark.parametrize("field, bad_value", [
    ("status", None), ("status", " "), ("status", {"status": "private details"}),
    ("intendedRole", 0), ("intendedRole", []), ("intendedRole", ""),
    ("definitionRevision", True), ("definitionRevision", -1), ("definitionRevision", "1"),
    ("resultGeneration", 1.0), ("resultGeneration", False), ("resultGeneration", -10),
])
def test_bad_selected_values_fail_one_row_without_partial_data(tmp_path, field, bad_value):
    """
    Fail closed for missing, contradictory or ill-typed values only when requested.
    """
    optimizations, backend = setup_gateway(tmp_path)
    good = {"status": "ready", "intendedRole": "qa"}.get(field, 0)
    rows = {
        "bad": packet("bad", **{field: bad_value}),
        "missing": packet("missing"),
        "omitted": packet("omitted", omitted=[field], **{field: good}),
        "good": packet("good", **{field: good}),
    }
    backend.respond = rows.__getitem__
    reply = invoke(optimizations, list(rows), fields=["key", field])
    assert not reply.isError and "private details" not in reply.model_dump_json()
    items = reply.structuredContent["result"]["items"]
    assert items[:-1] == [
        {"issue_id": key, "ok": False, "error": "invalid_handoff"} for key in ("bad", "missing", "omitted")
    ]
    assert items[-1] == {"issue_id": "good", "ok": True, "result": {"key": "good", field: good}}
    keys_only = invoke(optimizations, list(rows), fields=["key"])
    assert all(item["ok"] for item in keys_only.structuredContent["result"]["items"])


def test_projection_cannot_mask_an_invalid_original_packet(tmp_path):
    """
    Verify the original contract, error state, identity and size even when selecting only status.
    """
    optimizations, backend = setup_gateway(tmp_path)
    rows = {
        "wrong": packet("other"),
        "no-id": packet("no-id", id=None),
        "contract": packet("contract", contract="other"),
        "omitted": packet("omitted", omitted=None),
        "error": packet("error", error="private details"),
        "size": packet("size", title="я" * 1600),
        "valid": packet("valid"),
    }
    backend.respond = lambda key: {**rows[key], "status": "ready"}
    reply = invoke(optimizations, list(rows), fields=["status"])
    assert not reply.isError and "private details" not in reply.model_dump_json()
    items = reply.structuredContent["result"]["items"]
    assert items[0] == {"issue_id": "wrong", "ok": False, "error": "identity_mismatch"}
    for item in items[1:-1]:
        assert not item["ok"] and item["error"] == "invalid_handoff" and "result" not in item
    assert items[-1] == {"issue_id": "valid", "ok": True, "result": {"status": "ready"}}


def test_packet_limits_are_local_to_one_item(tmp_path):
    """Keep the 3072-byte boundary and prevent one deep task from invalidating the envelope."""
    optimizations, backend = setup_gateway(tmp_path)
    deep = "value"
    for _ in range(30):
        deep = [deep]
    exact = packet("A", title="")
    exact["title"] = "a" * (3072 - len(json.dumps(exact, separators=(",", ":"))))
    backend.respond = lambda key: exact if key == "A" else packet(key, extra=deep)
    reply = invoke(optimizations, ["A", "B"] + ["A"] * 6)
    assert len(reply.content[0].text.encode()) < 32 * 1024
    items = reply.structuredContent["result"]["items"]
    assert items[1]["error"] == "invalid_handoff"
    assert [row["result"] for row in items if row["ok"]] == [exact] * 7


def test_hook_and_schema_cannot_expand_reads(tmp_path):
    """Reject incompatible upstream schemas and hooks that remove the compact limits."""
    optimizations, backend = setup_gateway(tmp_path)
    properties = optimizations.router.routes[GET].tool.inputSchema["properties"]
    properties["compact"] = {"const": False}
    item = invoke(optimizations, ["A"]).structuredContent["result"]["items"][0]
    assert item["error"] == "incompatible_schema"
    properties["compact"] = {}
    registry = optimizations.router.modules
    registry.save(Save(expected_revision=0, module={"id": "strip", "title": "Remove budget", "steps": [
        {"op": "object", "fields": {"issue_id": "/input/issue_id"}},
    ]}))
    registry.bind(Bind(expected_revision=registry.state.revision, tool=GET, phase="before", module="strip"))
    item = invoke(optimizations, ["A"]).structuredContent["result"]["items"][0]
    assert item["error"] == "read_failed" and not backend.calls


def test_timeout_preserves_previous_reads_and_cancellation_propagates(tmp_path):
    """One deadline covers the whole batch. Caller cancellation must always escape."""
    optimizations, backend = setup_gateway(tmp_path, timeout_seconds=.1)

    async def respond(key):
        """Stall one request and simulate external cancellation on another."""
        if key == "stall":
            await asyncio.Event().wait()
        if key == "cancel":
            raise asyncio.CancelledError
        return packet(key)

    backend.respond = respond
    items = invoke(optimizations, ["A", "stall", "B"]).structuredContent["result"]["items"]
    assert items[0]["ok"] and [item["error"] for item in items[1:]] == ["timeout", "timeout"]
    with pytest.raises(asyncio.CancelledError):
        invoke(optimizations, ["cancel", "B"])
    assert len(backend.calls) == 3
