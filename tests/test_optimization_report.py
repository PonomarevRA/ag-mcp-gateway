"""Exercise ordinary discovery and the local usage report without sharing real client data."""

from datetime import datetime, timedelta, timezone

from gateway.module_registry import Save
from gateway.optimization_events import projection_savings
from gateway.optimization_report import summarize
from gateway.telemetry import Journal
from test_agent_optimizations import AGGREGATE, HEADERS, RUN, SCOPED, SEARCH, SUGGEST, pilot, publish, rpc


def test_publication_hints_and_usage(tmp_path, monkeypatch):
    """Offer live alternatives only to the aggregate and count catalog requests separately."""
    with pilot(tmp_path, monkeypatch) as (client, router, calls):
        registry = router.modules
        publish(registry, "demo_view", {"op": "call", "tool": "demo.read"})
        registry.save(Save(expected_revision=registry.state.revision, module={
            "id": "defaults_test", "title": "Defaults",
            "steps": [{"op": "defaults", "values": {"compact": True}}],
        }))
        for _ in range(2):
            descriptors = {tool["name"]: tool for tool in rpc(client)["tools"]}
            assert descriptors["demo.read"]["description"].count("demo_view") == 1
        assert "demo_view" not in str(rpc(client, target=SCOPED))
        assert not rpc(client, SEARCH)["isError"]
        assert not rpc(client, SUGGEST, {"tool": "demo.read", "patterns": True})["isError"]
        assert not rpc(client, RUN, {"name": "demo_view", "data": {"value": "hidden-input"}})["isError"]
        assert rpc(client, RUN, {"name": "private_id", "data": {}})["isError"]
        assert len(calls) == 1
        entries = list(router.telemetry.journal.newest_events(65536))
        assert [e.get("optimization") for e in entries] == ["run", "run", None, "suggest", "search"]
        assert len({e["catalog_version"] for e in entries if e.get("optimization")}) == 1
        assert "hidden-input" not in str(entries) and "private_id" not in str(entries)
        html = client.get("/modules", auth=("gateway", "pilot-token"))
        assert html.status_code == 200 and 'id="usage-title"' in html.text
        assert "hidden-input" not in html.text and "defaults_test" in html.text
        router.profile.denied.add("demo.read")
        router.catalog_revision += 1
        assert "demo_view" not in str(rpc(client)["tools"])


def test_diagnostic_and_failed_usage(tmp_path, monkeypatch):
    """Keep marked queries observable in logs but out of adoption totals."""
    with pilot(tmp_path, monkeypatch) as (client, router, _):
        params = {"name": SEARCH, "arguments": {}, "_meta": {"ag-mcp-gateway/diagnostic": True}}
        result = client.post(AGGREGATE, headers=HEADERS, json={
            "jsonrpc": "2.0", "id": 44, "method": "tools/call", "params": params})
        assert result.status_code == 200 and "result" in result.json()
        assert rpc(client, SEARCH, {"limit": 0})["isError"]
        counts = summarize(router.telemetry.journal, datetime.now(timezone.utc) - timedelta(minutes=1))
        assert counts["requests"] == counts["diagnostic"] == counts["search"] == 1


def test_effects_are_not_counted_twice(tmp_path):
    """Only credit successful multi-step operations whose children are in the same journal tail."""
    journal = Journal(tmp_path, 65536)
    now = datetime.now(timezone.utc)
    for fields in [
        {"module_step": True, "before_hook_applied": True, "before_hook_changed": False, "cache_hit": True},
        {"module_step": True, "singleflight_candidate": True, "joined": True},
        {"module_step": True, "optimization": "workflow", "projection_saved_bytes": 100},
        {"optimization": "run", "outcome": "error", "operation_id": "failed", "projection_saved_bytes": 123},
        {"diagnostic": True, "cache_hit": True},
        {"at": (now - timedelta(hours=1)).isoformat()},
    ]:
        journal.write({"at": now.isoformat(), "outcome": "ok", "operation_id": "test", "session_tag": "one", **fields})
    c = summarize(journal, now)
    assert c["attempts"] == c["requests"] == 2
    assert c["runs"] == c["adopted"] == c["combined"] == c["hooks"] == 1
    assert c["joined"] == c["eligible"] == c["cache_hits"] == c["diagnostic"] == 1
    assert not c["changed"] and c["bytes"] == 100


def test_only_measured_actions_can_report_savings():
    """Unrelated nested payloads and an explicit full read cannot invent savings."""
    fake = {"result": {"description": {"gatewayProjection": {"savedBytes": 999}}}}
    assert projection_savings("atlas_data_job_wait", {}, fake) is None
    assert projection_savings("atlas_checkout_describe", {}, fake) is None
    assert projection_savings("atlas_checkout_search_describe", {"full": True}, fake) is None
    assert projection_savings("atlas_checkout_search_describe", {}, fake) == 999


def test_revoked_publication_rejections_are_counted_without_names(tmp_path, monkeypatch):
    """Both entry points reject a now restricted publication without leaking it to logs."""
    with pilot(tmp_path, monkeypatch) as (client, router, calls):
        publish(router.modules, "stale_view", {"op": "call", "tool": "demo.read"})
        router.profile.denied.add("demo.read")
        router.catalog_revision += 1
        data = {"value": "hidden-input"}
        assert rpc(client, "stale_view", data)["isError"]
        assert rpc(client, RUN, {"name": "stale_view", "data": data})["isError"]
        rows = list(router.telemetry.journal.newest_events(65536))
        assert not calls and len(rows) == 2
        assert "hidden-input" not in str(rows) and "stale_view" not in str(rows)
        assert all(r["tool"] == RUN and r["optimization"] == "run" and r["outcome"] == "error" for r in rows)


def test_one_upstream_timeout_for_joined_callers(tmp_path):
    """Count all callers, but attribute a shared failure only to the initial request."""
    journal = Journal(tmp_path, 65536)
    now = datetime.now(timezone.utc)
    for joined in (False, True, True):
        journal.write({"at": now.isoformat(), "outcome": "error", "error_code": "upstream_timeout",
                       "singleflight_candidate": True, "joined": joined})
    counts = summarize(journal, now)
    assert counts["requests"] == 3 and counts["joined"] == 2 and counts["timeouts"] == 1
