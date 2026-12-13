"""Estimate short stdio workflows for local telemetry when a caller sends no task ID."""

from collections import OrderedDict
from dataclasses import dataclass, field
from uuid import uuid4

from .session_context import bridge_session_tag

QUIET_SECONDS = 10
_MAX_GROUPS = 2048


@dataclass
class Workflow:
    """One heuristic burst within a validated bridge and caller session."""

    key: tuple[str, str]
    tag: str = field(default_factory=lambda: uuid4().hex)
    active: int = 0
    calls: int = 0
    finished: float = 0
    source: str = "bridge"


class WorkflowTags:
    """Bound per-router correlation state. All transitions run on its event loop."""

    def __init__(self):
        """Keep busy groups independent of completion order and idle expiry."""
        self.active: dict[tuple[str, str], Workflow] = {}
        self.idle: OrderedDict[tuple[str, str], Workflow] = OrderedDict()

    def begin(self, bridge: str, session_tag: str, now: float, *, explicit: bool) -> Workflow | None:
        """Join calls until a quiet interval. Never split a long run into shorter evidence."""
        key = bridge_session_tag(bridge), session_tag
        while self.idle:
            oldest = next(iter(self.idle.values()))
            if now - oldest.finished < QUIET_SECONDS:
                break
            self.idle.popitem(last=False)
        group = self.active.get(key)
        if group is not None:
            group.source = "overlap"
        else:
            group = self.idle.pop(key, None)
        if explicit:
            # Caller correlation supersedes this estimate and breaks an idle burst.
            return None
        if group is None:
            if len(self.active) + len(self.idle) >= _MAX_GROUPS:
                return None
            group = Workflow(key)
        self.active[key] = group
        group.active += 1
        group.calls += 1
        # Parallelism invalidates the entire attempt, including overlap on its fifth call.
        if group.calls > 4 and group.source != "overlap":
            group.source = "overflow"
        return group

    def finish(self, group: Workflow, now: float) -> str:
        """Mark completion even on failure or cancellation and label unusable evidence."""
        group.active -= 1
        if group.active == 0:
            del self.active[group.key]
            group.finished = now
            self.idle[group.key] = group
        return group.source

    def active_tags(self) -> frozenset[str]:
        """Exclude prefixes of long running workflows from background mining."""
        return frozenset(group.tag for group in self.active.values())
