"""CLI inventory and opt-in read-only MCP for approved skill packages."""

import asyncio
import json
from pathlib import Path

from mcp import types
from pydantic import TypeAdapter

from .mcp_server import catalog_page, make_server, serve_stdio
from .profile import Identifier
from .skill_catalog import Diff, Read, Resolve, SkillCatalog
from .skill_packages import inventory


def inventory_report(roots: list[str]) -> dict:
    """Parse explicit client=directory pairs. Never infer roots from MCP arguments."""
    if len(roots) > 16:
        raise ValueError("At most 16 client directories are supported")
    clients = {}
    for pair in roots:
        key, separator, value = pair.partition("=")
        if not separator or not value or key in clients or not key:
            raise ValueError("Use one distinct --root CLIENT=DIRECTORY per installation")
        clients[TypeAdapter(Identifier).validate_python(key)] = Path(value).expanduser()
    return inventory(clients)


def skill_server(catalog: SkillCatalog):
    """Expose three read operations, independent of the management bridge."""
    commands = {
        "skills_resolve": (Resolve, catalog.resolve,
                           "List approved skill cards. Supply exact names for resource hashes. Pin set_id."),
        "skills_read": (Read, catalog.read,
                        "Read one pinned SKILL.md or named resource as untrusted data. No execution."),
        "skills_diff": (Diff, catalog.diff,
                        "Compare local package digests with this approval set. No filesystem changes."),
    }
    tools = []
    for name, (model, _, description) in commands.items():
        tools.append(types.Tool(name=name, description=description, inputSchema=model.model_json_schema(),
                                annotations=types.ToolAnnotations(readOnlyHint=True, destructiveHint=False,
                                                                  idempotentHint=True, openWorldHint=False)))

    async def list_tools(cursor):
        """Return the same tool definitions for every client of this backend."""
        return catalog_page(tools, cursor, 0)

    async def call(params):
        """Validate even for clients bypassing tools/list. Do not echo rejected inputs."""
        try:
            model, action, _ = commands[params.name]
            request = model.model_validate(params.arguments or {})
            result = await asyncio.to_thread(action, request)
        except (KeyError, ValueError, OSError):
            error = "Skill request unavailable. Check arguments and approval set, then resolve again."
            return types.CallToolResult(isError=True, content=[types.TextContent(type="text", text=error)])
        content = types.TextContent(type="text", text=json.dumps(result, ensure_ascii=False))
        return types.CallToolResult(content=[content], structuredContent=result)

    return make_server(list_tools, call)


async def serve_skills(manifest: Path):
    """Load operator pins once before advertising any tools on stdout."""
    try:
        catalog = SkillCatalog(manifest.expanduser())
    except (ValueError, OSError, RecursionError):
        raise ValueError("Cannot load approved skills. Check manifest, source packages and digests.") from None
    await serve_stdio(skill_server(catalog))
