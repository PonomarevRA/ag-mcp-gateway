"""Read-only optimizations for agents on the authenticated aggregate MCP surface."""

import json

from mcp import types
from pydantic import Field, ValidationError

from .bridge_errors import tool_error
from .chain_suggestions import SuggestChains
from .module_registry import Call, Contract
from .optimization_events import audited
from .profile import Identifier
from .tool_feedback import FeedbackError

_SEARCH = "gateway_optimizations_search"
_RUN = "gateway_optimization_run"
_SUGGEST = "gateway_chains_suggest"
_RESERVED = frozenset({_SEARCH, _RUN, _SUGGEST, "gateway_inspect", "gateway_set_tool_policy",
                       "gateway_reconnect_basic", "gateway_reconnect_mcp", "gateway_backend_startup_status"})


class Search(Contract):
    """Match public names, titles or read targets, limiting each category separately."""

    query: str = Field(default="", max_length=128)
    limit: int = Field(default=10, ge=1, le=20, strict=True)


class RunPublished(Contract):
    """A public tool name and its declared inputs. Private module IDs are not resolved."""

    name: Identifier
    data: dict


def _descriptor(name, description, model):
    """Describe the fixed read surface without advertising administrative operations."""
    return types.Tool(name=name, description=description, inputSchema=model.model_json_schema(),
                      annotations=types.ToolAnnotations(readOnlyHint=True, openWorldHint=name == _RUN))


class AgentOptimizations:
    """Discover live optimizations and reuse the audited published module runner."""

    def __init__(self, management):
        """Install only explicitly exposed features. Never delegate unknown names to management."""
        self.modules = management.modules
        self.router = management.router
        self.chains = management.chains
        self.catalog_version = lambda: None
        self.workflows = {}
        self.workflow_catalogs = []
        if self.router.profile.atlas_workflows:
            from .atlas_actions import ATLAS_ACTIONS, atlas_tools, run_atlas
            self.workflow_catalogs.append((atlas_tools, ATLAS_ACTIONS))
            self.workflows.update(dict.fromkeys(ATLAS_ACTIONS, run_atlas))
        if self.router.profile.tasks_workflows:
            from .tasks_actions import TASKS_ACTIONS, run_tasks, tasks_tools
            self.workflow_catalogs.append((tasks_tools, TASKS_ACTIONS))
            self.workflows.update(dict.fromkeys(TASKS_ACTIONS, run_tasks))
        self.reserved = set(_RESERVED)
        for service in (management.modules, management.discovery, management.skills,
                        management.diagnostics, management.mock_tests):
            if service is not None:
                self.reserved.update(service.commands)
        tools = [
            _descriptor(_SEARCH, "Find published read modules, automatic profile hooks, singleflight "
                        "and eligible chain tools. Filter by name, module title or tool.", Search),
            _descriptor(_RUN, "Run a published read-only module or enabled workflow with its declared data fields. "
                        "Use gateway_optimizations_search to find the schema.", RunPublished),
        ]
        if self.chains is not None:
            tools.append(_descriptor(_SUGGEST, "Suggest repeated reads starting at tool. Use patterns=true for ranked windows and costs. "
                                     "Suggestions are neither saved nor executed.", SuggestChains))
        self.tools = tuple(tools)

    def _live(self, name):
        """Keep denied or disconnected routes out of discovery and module execution."""
        route = self.router.routes.get(name)
        return (route is not None and name not in self.router.profile.denied
                and (route.worker is None or route.worker.live))

    def _targets(self, name):
        """Return verified targets, or None for unpublished, shadowed or unavailable modules."""
        state = self.modules.registry.state
        if name in self.reserved or name not in state.publications:
            return None
        targets = []
        for step in state.modules[name].steps:
            if isinstance(step, Call):
                if not self._live(step.tool) or not self.router.allows_module_read(step.tool):
                    return None
                targets.append(step.tool)
        return targets

    def published_tools(self):
        """Reserve Gateway command names even if a stored publication predates the opt-in."""
        public = tuple(tool for tool in self.modules.published_tools() if self._targets(tool.name) is not None)
        return self.tools + public

    def _catalog(self):
        """Yield executable choices and their read targets. Saved publications take precedence."""
        for tool in self.modules.published_tools():
            targets = self._targets(tool.name)
            if targets is not None:
                yield tool, targets
        for catalog, targets_by_name in self.workflow_catalogs:
            for tool in catalog(self.router):
                if tool.name not in self.modules.registry.state.publications:
                    yield tool, targets_by_name[tool.name]

    def decorate(self, tools):
        """Add short contextual hints to the aggregate page only, leaving upstream schemas intact."""
        choices = {}
        for option, targets in self._catalog():
            for name in set(targets):
                choices.setdefault(name, []).append(option.name)
        for tool in tools:
            alternatives = choices.get(tool.name)
            if alternatives:
                names = ", ".join(alternatives[:3])
                hint = f"Gateway: gateway_optimizations_search(query='{tool.name}') for {names}. Use gateway_optimization_run."
                tool.description = ((tool.description or "") + "\n" + hint).strip()

    def search(self, request: Search) -> dict:
        """Summarize only public schemas and effective profile behavior, never hook definitions."""
        query = request.query.strip().casefold()
        state = self.modules.registry.state
        profile = self.router.profile
        result = {"modules": [], "hooks": [], "singleflight": [], "chain_tools": [], "read_cache": []}
        for tool, targets in self._catalog():
            if query in " ".join((tool.name, tool.description, *targets)).casefold():
                result["modules"].append({"name": tool.name, "description": tool.description,
                                          "inputSchema": tool.inputSchema})
        candidates = set(state.bindings) | profile.singleflight | profile.module_chain_tools | profile.read_cache
        for name in sorted(candidates):
            if query not in name.casefold() or not self._live(name):
                continue
            hooks = state.bindings.get(name)
            if hooks and (hooks.before or hooks.after):
                result["hooks"].append({"tool": name, "before": bool(hooks.before), "after": bool(hooks.after)})
            if self.router.singleflight_active(name, self.router.routes[name]):
                result["singleflight"].append(name)
            if self.router.allows_module_read(name):
                result["chain_tools"].append(name)
            if self.router.read_cache_active(name, self.router.routes[name]):
                result["read_cache"].append(name)
        truncated = any(len(rows) > request.limit for rows in result.values())
        return {key: rows[:request.limit] for key, rows in result.items()} | {"truncated": truncated}

    async def run(self, name, data, metadata):
        """Share publication, policy, schema checks and telemetry with direct tool calls."""
        if self._targets(name) is None:
            # A stale client can still invoke a revoked publication directly.
            # Log a generic rejection so the private name and payload stay out of the journal.
            async def reject(_):
                """Return the same failure for both public entry points."""
                return tool_error("Published optimization unavailable")

            return await audited(self.router, _RUN, "run", {}, metadata, self.catalog_version(), reject)
        return await self.modules.run_published(name, data, metadata, catalog_version=self.catalog_version())

    async def call(self, name, arguments, metadata):
        """Choose the audited route without logging client-supplied names for unknown operations."""
        if name == _RUN:
            try:
                request = RunPublished.model_validate(arguments)
            except ValidationError:
                request = None
            if request and request.name in self.modules.registry.state.publications:
                return await self.run(request.name, request.data, metadata)
            elif request and request.name in self.workflows:
                run_workflow = self.workflows[request.name]

                async def execute(operation):
                    """Tie all read steps to this invocation's journal record."""
                    return await run_workflow(self.router, request.name, request.data, metadata, operation)

                return await audited(self.router, request.name, "workflow", request.data, metadata,
                                     self.catalog_version(), execute)
        if name not in (_SEARCH, _SUGGEST, _RUN):
            return tool_error("Gateway optimization unavailable")
        kind = {_SEARCH: "search", _SUGGEST: "suggest", _RUN: "run"}[name]
        return await audited(self.router, name, kind, arguments, metadata, self.catalog_version(),
                             lambda _: self._discovery(name, arguments))

    async def _discovery(self, name, arguments):
        """Validate read queries and keep administrative drafts private."""
        try:
            if name == _SEARCH:
                result = self.search(Search.model_validate(arguments))
            elif name == _SUGGEST and self.chains is not None:
                result = await self.chains.suggest(SuggestChains.model_validate(arguments))
                for suggestion in result["suggestions"]:
                    suggestion.pop("module_draft", None)
            else:
                return tool_error("Gateway optimization unavailable")
        except ValidationError:
            return tool_error("Invalid optimization arguments")
        except (FeedbackError, OSError):
            return tool_error("Chain suggestions unavailable. Retry the search later.")
        text = types.TextContent(type="text", text=json.dumps(result, ensure_ascii=False))
        return types.CallToolResult(content=[text], structuredContent=result)
