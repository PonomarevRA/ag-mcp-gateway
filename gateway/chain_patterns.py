"""Measure contiguous read patterns without retaining arguments, results or raw task IDs."""

import re
from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime
from typing import Literal

from .telemetry import Journal

_TRACE = re.compile(r"[a-f0-9]{32}")
_READ_BYTES = 1024 * 1024
Signature = tuple[str, ...]
Mode = Literal["exact", "long", "all"]


@dataclass(frozen=True, slots=True)
class Sample:
    """A missing tool marks a barrier that no candidate window may cross."""

    tool: str | None
    duration_ms: float
    result_bytes: int | None


@dataclass(slots=True)
class Evidence:
    """Count tasks separately from disjoint occurrences of this signature in each task."""

    support: int = 0
    observations: int = 0
    duration_ms: float = 0
    result_bytes: int | None = 0

    def add(self, duration: float, size: int | None, *, first: bool) -> None:
        """Charge each observed occurrence once. Missing byte counts remain unknown."""
        if first:
            self.support += 1
        self.observations += 1
        self.duration_ms += duration
        if self.result_bytes is None or size is None:
            self.result_bytes = None
        else:
            self.result_bytes += size

    def rank(self, tools: Signature) -> tuple:
        """Prefer wider support, then greater measured time and volume, with stable ties."""
        size = -1 if self.result_bytes is None else self.result_bytes
        return -self.support, -round(self.duration_ms, 2), -size, -len(tools), tools


def _attempts(journal: Journal, active_tags: frozenset[str]):
    """Group a bounded tail by explicit task, inferred workflow or trace, newest event first."""
    attempts = defaultdict(list)
    for event in journal.newest_events(_READ_BYTES):
        task = event.get("task_tag")
        identity = task if task is not None else event.get("trace_id")
        if not isinstance(identity, str) or not _TRACE.fullmatch(identity) or identity == "0" * 32:
            continue
        if task in active_tags:
            continue
        kind = "task" if task is not None else "trace"
        attempts[kind, identity].append(event)
    return attempts.values()


def _samples(events: list[dict], eligible: set[str], cutoff: float, settled: float) -> list[Sample]:
    """Reject unsettled, diagnostic or overlapping attempts and mark unusable steps as barriers."""
    samples = []
    previous = cutoff
    for event in reversed(events):
        if event.get("diagnostic") or event.get("task_source") == "overlap":
            return []
        duration = event.get("duration_ms")
        if type(duration) not in (int, float) or not 0 <= duration < 300_000:
            return []
        try:
            at = datetime.fromisoformat(event["at"])
            if at.tzinfo is None:
                return []
            finished = at.timestamp()
        except (KeyError, TypeError, ValueError, OverflowError, OSError):
            return []
        if finished > settled or finished - duration / 1000 < previous - 0.002:
            return []
        previous = finished
        tool = event.get("tool")
        if (not isinstance(tool, str) or tool not in eligible or event.get("outcome") != "ok"
                or event.get("joined") is not False or event.get("module_step") or event.get("cache_hit")):
            tool = None
        size = event.get("result_bytes")
        samples.append(Sample(tool, duration, size if type(size) is int and size >= 0 else None))
    return samples


def _record(samples: list[Sample], anchor: str, mode: Mode, evidence: dict[Signature, Evidence]) -> bool:
    """Collect windows starting at the requested tool, counting one vote per task and signature."""
    exact = mode == "exact" or (mode == "long" and len(samples) <= 4)
    maximum = 5 if mode == "all" else 4
    next_start = {}
    for start, sample in enumerate(samples):
        if sample.tool != anchor:
            continue
        names = []
        duration = 0
        size = 0
        for index in range(start, min(start + maximum, len(samples))):
            step = samples[index]
            if step.tool is None:
                break
            names.append(step.tool)
            duration += step.duration_ms
            size = None if size is None or step.result_bytes is None else size + step.result_bytes
            if len(names) < 2 or (exact and len(names) != len(samples)):
                continue
            signature = tuple(names)
            # A→A→A has two overlapping pairs but only one disjoint observation.
            if start < next_start.get(signature, 0):
                continue
            if signature not in evidence:
                evidence[signature] = Evidence()
            evidence[signature].add(duration, size, first=signature not in next_start)
            next_start[signature] = index + 1
    return bool(next_start)


def mine_patterns(
    journal: Journal, eligible: set[str], anchor: str, cutoff: float, settled: float,
    active_tags: frozenset[str], mode: Mode,
) -> tuple[dict[Signature, Evidence], int]:
    """Scan once off the event loop. Short tasks keep exact matching unless all windows are requested."""
    evidence = {}
    matching = 0
    for events in _attempts(journal, active_tags):
        if len(events) < 2 or (mode == "exact" and len(events) > 4):
            continue
        # The first lines of a long inferred group may have rotated out of the byte budget.
        # Never reinterpret such a suffix as a complete short workflow.
        if len(events) <= 4 and any(e.get("task_source") == "overflow" for e in events):
            continue
        samples = _samples(events, eligible, cutoff, settled)
        if _record(samples, anchor, mode, evidence):
            matching += 1
    return evidence, matching
