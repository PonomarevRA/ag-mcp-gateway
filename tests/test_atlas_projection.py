"""Verify byte accounting, compact evidence, size guards and full-page escape hatches."""

from copy import deepcopy

import pytest

from gateway.atlas_projection import project_atlas
from gateway.module_data import MAX_DATA, ModuleError, bounded_json


@pytest.mark.parametrize("kind, details", [
    ("describe", {"nodeId": "id", "sourceHash": "hash", "events": ["найдено " * 500],
                  "projection": {"nextCursor": "next"}, "sourceProvenance": {"status": "match"}}),
    ("health", {"items": [{"healthIdentity": "node", "health": {"status": "partial", "score": None,
                 "componentCoverage": {"status": "unknown"}, "dependencies": {"status": "unknown",
                 "callTargets": ["entry"] * 500}, "findings": [{"rule": "missing"}]}}]}),
    ("compare", {"findings": [{"severity": "warning"}], "changes": [{"delta": -2, "componentCoverage": {}}],
                 "beforeSummary": {"organization": {"files": ["name"] * 500, "status": "partial"}}}),
])
def test_projection_matches_source_and_counts_net_utf8_bytes(kind, details):
    """Retain provenance, unknowns, failures, next pages and unchanged original data."""
    shared = {"status": "partial", "warning": "incomplete", "nextOffset": 2, "responseTruncated": True,
              "snapshotId": "pinned", "sourceEvidence": {"before": "fact"}, "errors": ["analysis incomplete"]}
    source = {**shared, **details}
    original = deepcopy(source)
    compact = project_atlas(source, kind, full=False)
    assert project_atlas(source, kind, full=True) == source == original
    assert shared.items() <= compact.items()
    info = compact["gatewayProjection"]
    assert info["mode"] == "compact" and info["fullAvailable"] and info["omitted"]
    assert info["savedBytes"] == len(bounded_json(source)) - len(bounded_json(compact)) > 0
    if kind == "describe":
        assert "events" not in compact
        assert compact["projection"] == source["projection"]
        assert compact["sourceProvenance"] == source["sourceProvenance"]
    elif kind == "health":
        value = compact["items"][0]["health"]
        assert value["score"] is None and value["dependencies"] == {"status": "unknown"}
        assert value["componentCoverage"] == {"status": "unknown"} and value["findings"]
    else:
        assert compact["changes"] == source["changes"] and compact["findings"] == source["findings"]
        assert compact["beforeSummary"]["organization"] == {"status": "partial"}


@pytest.mark.parametrize("full", [True, False])
def test_untrusted_upstream_cannot_supply_a_savings_counter(full):
    """Only Gateway can produce the projection metadata read by the telemetry layer."""
    with pytest.raises(ModuleError):
        project_atlas({"gatewayProjection": {"savedBytes": 10**12}}, "describe", full=full)


def test_projection_near_size_limit_preserves_an_already_smaller_answer():
    """A valid full response must not fail because the optional metadata would overflow."""
    source = {"events": [], "payload": ""}
    source["payload"] = "x" * (MAX_DATA - len(bounded_json(source)))
    assert len(bounded_json(source)) == MAX_DATA
    assert project_atlas(source, "describe", full=False) == source
    source["events"] = ["x" * 1000]
    source["payload"] = source["payload"][:-1002]
    assert len(bounded_json(source)) == MAX_DATA
    compact = project_atlas(source, "describe", full=False)
    assert compact["gatewayProjection"]["savedBytes"] == MAX_DATA - len(bounded_json(compact)) > 0


def test_flow_status_survives_nested_detail_reduction():
    """Retain failure and partial-analysis evidence alongside explicit detail omissions."""
    flow = {"status": "partial", "truncated": True, "unsupported": ["reflection"],
            "warning": "static only", "error": "parse error", "limits": {"steps": 180}}
    control = {"truncated": True, "unsupported": ["dynamic code"]}
    source = {"methodFlow": {**flow, "steps": ["step"] * 400}, "controlFlow": {**control, "branches": [1]},
              "astExploration": {"status": "unavailable", "warning": "missing provider"}}
    compact = project_atlas(source, "describe", full=False)
    assert compact["methodFlow"] == flow and compact["controlFlow"] == control
    assert compact["astExploration"] == source["astExploration"]
    assert compact["gatewayProjection"]["omitted"] == ["controlFlow.branches", "methodFlow.steps"]


def test_small_results_do_not_grow_or_claim_savings():
    """Skip a projection if its header is larger than the detail section being omitted."""
    source = {"kind": "symbol", "events": ["hi"]}
    assert project_atlas(source, "describe", full=False) is source
