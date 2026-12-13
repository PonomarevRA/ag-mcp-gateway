"""Check bounded chain evidence using metadata only and preserve the ordinary short-task API."""

import asyncio
import json
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
from pydantic import ValidationError

from gateway.chain_patterns import mine_patterns
from gateway.chain_suggestions import ChainSuggestions, SuggestChains
from gateway.module_registry import Module
from gateway.telemetry import Journal
from gateway.workflow_tags import WorkflowTags


def attempt(journal, number, names, overrides=None, *, source="task_tag", ago=300):
    """Populate a unique attempt with sequential completions one second apart."""
    start = datetime.now(timezone.utc) - timedelta(seconds=ago)
    for index, name in enumerate(names):
        data = {"at": (start + timedelta(seconds=index)).isoformat(), "tool": "test." + name,
                source: f"{number:032x}", "duration_ms": 10, "result_bytes": 100,
                "outcome": "ok", "joined": False, "ignored": "not-a-public-value"}
        if source == "task_tag":
            data["task_source"] = "bridge" if index < 4 else "overflow"
        data.update((overrides or {}).get(index, {}))
        journal.write(data)


def suggest(journal, *, patterns=False, names="abcde", active=()):
    """Exercise ranking on live read-only targets using the management suggestion contract."""
    allowed = {"test." + name for name in names}
    router = SimpleNamespace(
        profile=SimpleNamespace(module_chain_tools=allowed, log_retention_days=1),
        routes={tool: SimpleNamespace(worker=None) for tool in allowed},
        allows_module_read=allowed.__contains__, catalog_revision=1,
        telemetry=SimpleNamespace(journal=journal),
        workflow_tags=SimpleNamespace(active_tags=lambda: frozenset(f"{n:032x}" for n in active)),
    )
    request = SuggestChains(tool="test.a", patterns=patterns, limit=5)
    return asyncio.run(ChainSuggestions(router).suggest(request))


def test_long_runs_and_five_step_advice(tmp_path):
    """Use overflow suffixes without exposing internal identities or producing invalid modules."""
    journal = Journal(tmp_path, 65536)
    for number in (1, 2):
        attempt(journal, number, "xxxxabcde")
    short = suggest(journal)
    assert short["matching_traces"] == 2
    assert [len(row["tools"]) for row in short["suggestions"]] == [4, 3, 2]
    for row in short["suggestions"]:
        assert set(row) == {"tools", "support", "module_draft"}
        assert row["support"] == 2
        Module.model_validate(row["module_draft"])
    result = suggest(journal, patterns=True)
    assert result["matching_traces"] == 2
    assert result["suggestions"][0] == {
        "tools": ["test.a", "test.b", "test.c", "test.d", "test.e"], "support": 2,
        "observations": 2, "observed_duration_ms": 100, "observed_result_bytes": 1000,
        "draft_supported": False, "binding_source": "none",
    }
    assert "not-a-public-value" not in json.dumps(result)
    assert f"{1:032x}" not in json.dumps(result)
    assert "test.x" not in json.dumps(result)
    with pytest.raises(ValidationError):
        SuggestChains(tool="test.a", patterns="true")


def test_nested_short_traces_require_explicit_windows(tmp_path):
    """Avoid inflating a short exact workflow with occurrences inside other short tasks."""
    journal = Journal(tmp_path, 65536)
    for i in (1, 2):
        attempt(journal, i, "ab")
        attempt(journal, i + 2, "cabc", source="trace_id")
    ordinary = suggest(journal)
    assert ordinary["matching_traces"] == 2
    assert ordinary["suggestions"][0]["support"] == 2
    detailed = suggest(journal, patterns=True)
    assert detailed["matching_traces"] == 4
    assert detailed["suggestions"][0]["support"] == 4


def test_support_disjoint_observations_and_ranking(tmp_path):
    """A burst can add measured cost but cannot outvote distinct tasks or reuse a step twice."""
    journal = Journal(tmp_path, 65536)
    attempt(journal, 1, "aaaaa")
    assert suggest(journal, patterns=True)["suggestions"] == []
    attempt(journal, 2, "aa")
    for number in (3, 4):
        attempt(journal, number, "ab", {0: {"duration_ms": 30}})
        attempt(journal, number + 2, "ac", {0: {"duration_ms": 30, "result_bytes": 120}})
    for number in (7, 8, 9):
        attempt(journal, number, "ad")
    result = suggest(journal, patterns=True)
    assert result["matching_traces"] == 9
    assert [row["tools"][1] for row in result["suggestions"]] == ["test.d", "test.c", "test.b", "test.a"]
    aa = result["suggestions"][-1]
    assert (aa["support"], aa["observations"]) == (2, 3)
    assert (aa["observed_duration_ms"], aa["observed_result_bytes"]) == (60, 600)


@pytest.mark.parametrize("barrier", [
    {"module_step": True}, {"outcome": "error"}, {"joined": True}, {"cache_hit": True},
    {"tool": "test.denied"}, {"tool": []}, {"outcome": "cancelled"}, {"joined": None},
])
def test_windows_never_bridge_barriers(tmp_path, barrier):
    """A broken step blocks both its own windows and concatenation of the surrounding reads."""
    journal = Journal(tmp_path, 65536)
    for number in (1, 2):
        attempt(journal, number, "abcde", {1: barrier})
    for detailed in (False, True):
        assert suggest(journal, patterns=detailed)["matching_traces"] == 0


@pytest.mark.parametrize("bad", [
    {"diagnostic": True}, {"task_source": "overlap"}, {"duration_ms": 1020},
    {"duration_ms": -1}, {"at": "2026-03-04"}, {"at": []}, {"duration_ms": True},
])
def test_uncertain_attempt_cannot_contribute_prefix(tmp_path, bad):
    """Even an otherwise valuable prefix is excluded for an unsafe or malformed attempt."""
    journal = Journal(tmp_path, 65536)
    for number in (1, 2):
        attempt(journal, number, "abcde", {4: bad})
    assert suggest(journal, patterns=True)["matching_traces"] == 0


def test_only_settled_attempts_and_missing_size(tmp_path):
    """Respect the whole-task settling period, retention cutoff, rotation and active tags."""
    journal = Journal(tmp_path, 65536)
    attempt(journal, 1, "abcde", ago=12)
    attempt(journal, 2, "abcde", ago=86460)
    attempt(journal, 3, "abcde")
    attempt(journal, 4, "ab", {0: {"task_source": "overflow"}})
    attempt(journal, 5, "ab", {1: {"result_bytes": -1}})
    attempt(journal, 6, "ab")
    result = suggest(journal, patterns=True, active=[3])
    assert result["matching_traces"] == 2
    assert result["suggestions"][0]["observed_result_bytes"] is None


def test_overlap_survives_overflow_boundaries():
    """A parallel fifth call cannot replace an overlap marker with a sequential overflow."""
    groups = WorkflowTags()
    for i in range(3):
        group = groups.begin("1" * 32, "s", i, explicit=False)
        groups.finish(group, i)
    left = groups.begin("1" * 32, "s", 4, explicit=False)
    right = groups.begin("1" * 32, "s", 5, explicit=False)
    assert groups.finish(right, 6) == groups.finish(left, 7) == "overlap"
    follow = groups.begin("1" * 32, "s", 8, explicit=False)
    assert groups.finish(follow, 8) == "overlap"


def test_journal_bound_is_explicit():
    """Do not grow the read budget to search longer tasks."""
    class Empty:
        def newest_events(self, size):
            """Expose no events and verify that the budget stays at one MiB."""
            assert size == 1024 * 1024
            return iter(())

    assert mine_patterns(Empty(), set(), "test.a", 0, 100, frozenset(), "all") == ({}, 0)


def test_rank_breaks_displayed_time_ties_by_observed_bytes(tmp_path):
    """The same reported duration must not let binary rounding outrank a larger payload."""
    journal = Journal(tmp_path, 65536)
    for number in (1, 2):
        attempt(journal, number, "ab", {
            0: {"duration_ms": 0.1, "result_bytes": 1},
            1: {"duration_ms": 0.2, "result_bytes": 1},
        })
        attempt(journal, number + 2, "ac", {
            0: {"duration_ms": 0.15, "result_bytes": 500},
            1: {"duration_ms": 0.15, "result_bytes": 500},
        })
    rows = suggest(journal, patterns=True)["suggestions"]
    assert [(row["support"], row["observed_duration_ms"]) for row in rows] == [(2, 0.6), (2, 0.6)]
    assert [row["observed_result_bytes"] for row in rows] == [2000, 4]
    assert [row["tools"][1] for row in rows] == ["test.c", "test.b"]
