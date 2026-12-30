"""Synthetic raw MCP backend. Sending JSON directly avoids SDK coercion of malformed hints."""

import json
import sys


def catalog(cursor):
    """Publish annotated, unannotated and denied tools across two upstream pages."""
    schema = {"type": "object", "properties": {
        "issue_id": {"type": "string"}, "compact": {"type": "boolean"}, "max_bytes": {"type": "integer"},
    }}
    if cursor is None:
        return {"tools": [
            {"name": "write", "inputSchema": {}, "annotations": {"readOnlyHint": False, "destructiveHint": True}},
            {"name": "unknown", "inputSchema": {}},
            {"name": "bad", "inputSchema": {}, "annotations": {"readOnlyHint": "true", "openWorldHint": False}},
            {"name": "hidden", "inputSchema": {}, "annotations": {"readOnlyHint": True}},
        ], "nextCursor": "more"}
    assert cursor == "more"
    hints = {"readOnlyHint": True, "idempotentHint": True, "destructiveHint": False,
             "openWorldHint": False, "title": "Read", "extraHint": {"version": 1}}
    return {"tools": [{"name": "tasks_get", "inputSchema": schema, "annotations": hints}]}


def read(params):
    """Accept only exact compact arguments and return FastMCP-style text or a private error."""
    args = params["arguments"]
    key = args["issue_id"]
    assert params["name"] == "tasks_get"
    assert args == {"issue_id": key, "compact": True, "max_bytes": 3072}
    if key == "missing":
        return {"isError": True, "content": [{"type": "text", "text": "private details"}]}
    packet = {"contract": "ag-tasks-handoff/v1", "key": key, "id": "id-" + key, "omitted": ["evidence"]}
    return {"content": [{"type": "text", "text": json.dumps(packet, indent=2)}]}


def main():
    """Handle only initialization, catalog pages and verified reads on the test pipe."""
    for line in sys.stdin:
        request = json.loads(line)
        if "id" not in request:
            continue
        method = request["method"]
        params = request.get("params", {})
        if method == "initialize":
            result = {"protocolVersion": params["protocolVersion"], "capabilities": {"tools": {}},
                      "serverInfo": {"name": "fixture", "version": "1"}}
        elif method == "tools/list":
            result = catalog(params.get("cursor"))
        else:
            assert method == "tools/call"
            result = read(params)
        print(json.dumps({"jsonrpc": "2.0", "id": request["id"], "result": result}), flush=True)


if __name__ == "__main__":
    main()
