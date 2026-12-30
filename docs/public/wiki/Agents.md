# Agent workflows

[Русский](Agents-ru.md) · [Wiki home](Home.md)

1. Determine the target profile and environment from the task. Read `ag-mcp-gateway --profile NAME status`. A backend may be starting, ready, missing credentials, rejected or unavailable.
2. Generate an entry with `ag-mcp-gateway --profile NAME config codex`. Supported generator targets are `codex`, `cursor`, `claude`, `opencode`, `deepseek` and `acp`. The output is a fragment for the target client. Register it where that client expects local MCP entries. Keep the running daemon and generated port aligned.
3. Inspect the exposed catalog using `tools/list`. Continue with the supplied cursor. Search with `gateway_tools_search` when agent discovery is enabled. Respect tool descriptions, schema, expected environment and policy.
    - The gateway orders `tools/list` by completed tool requests since profile startup, excluding policy denials. Send `params._meta = {"ag-mcp-gateway/sort": "name"}` on the first request for alphabetical order. Continue with the returned cursor. Start a fresh list if a catalog change or snapshot eviction invalidates the cursor.
    - `gateway_tools_search` defaults to `sort: "usage"` and also supports `"relevance"` and `"name"`. The sort applies to matching tools. Skills retain their relevance order.
4. Use the optional authenticated MCP Bridge entry for administrative tasks. Generate it separately with `config --management codex`. Start with `gateway_inspect` before proposing changes. The same profile token authenticates this connection. Authority to inspect a setting does not imply permission to change it.
5. Use `gateway_read_errors` by backend, tool, trace ID or session tag and `gateway_read_metrics` for diagnostics. A tool's `isError` and the gateway's classified diagnostic code serve different consumers. Treat a transport timeout as an uncertain outcome for a side-effecting operation. Confirm state before retrying.

Use `gateway_skill_search` when skills are enabled. Prefer an approved, usable result and check the current policy before replaying the approach. Drafts require explicit review. Persist only neutral summaries and ordered tool names. Module hooks transform JSON locally. Only explicitly allowed read-only tools may run inside manual chains.

The stdio adapter owns MCP protocol stdout. Run service logs in a separate terminal or read them with `logs`. Never paste an Authorization value, password, session key or raw sensitive result into an incident note.

## Start a local MCP that needs Docker

The gateway launches configured stdio MCP commands. It detects a `docker` command automatically. For a wrapper that uses Docker, set `"requires_docker": true` on its stdio backend. A wrapper uses `docker` from its environment's `PATH` for the readiness check. Pass any required `DOCKER_HOST` or `DOCKER_CONTEXT` through `env_from` so the probe and the MCP use the same engine.

Call `gateway_backend_startup_status` on the profile's main MCP endpoint. If it returns `action: start_docker`, start Docker or restore engine access, then refresh `tools/list`. The gateway waits in the background and starts the configured MCP when the engine responds. `gateway_inspect` on the management endpoint also reports the recovery action. If the client caches tool lists, refresh or reconnect the client after the backend is ready.

## Reuse MCP workflows

For a suggested Code Atlas `list_projects → search_nodes → describe_node` chain, pass `data: {"project": "ag-design", "query": "Card"}` to `gateway_module_run`. The module resolves the project by exact name and describes the first match using the snapshot returned by search. A missing or ambiguous project or an empty search stops the chain before the next call. Drafts for other integrations still accept separate arguments per step.

For the chain suggestion pilot, set `"chain_suggestions": true` and `"modules_enabled": true` on a profile with the authenticated management bridge. Include eligible tools in `module_chain_tools`. Give each manual workflow attempt its own ID and pass `params._meta = {"ag-mcp-gateway/task-id": "routine-attempt-42"}` on each call in that attempt. A shared W3C trace ID also works when the task ID is absent. After at least two matching sequential attempts, call `gateway_chains_suggest` with the first tool in the workflow. Review the returned module draft, save it with the current module revision, and use the proposed `inputs` when present. For drafts that take `args_1`, `args_2`, etc., supply fresh arguments and add any result bindings they need.

When a read-only workflow or JSON transformation is likely to recur, save it as a module in the target profile. Look for a matching module first. Use direct calls for one-off requests. The profile must have MCP Bridge and modules enabled.

1. Call `gateway_modules_list` on `/manage/<profile>` to read existing definitions and the current revision. Reuse a module that fits.
2. If no module fits and the agent has permission to manage modules, save one by passing `module` and `expected_revision` to `gateway_module_save`. Reference parameters through `/input` and keep the definition limited to steps and transformation rules. Pass working values at runtime and resolve credentials through the profile's configured secret source.
3. Try the workflow with test data first. Call `gateway_module_run` with `id`, `data`, and the current `expected_revision`. On a revision conflict, reload the catalog and check that the definition still fits. Each `call` step must be explicitly allowed in the profile's `module_chain_tools` and advertise `readOnlyHint: true`. The gateway runs up to four sequential calls under its usual tool policies.

To change a tool policy, call `gateway_inspect` and then `gateway_set_tool_policy` with the current `expected_revision`. Saves from MCP Bridge and the dashboard apply to subsequent calls in the open session. Read `tools/list` again if your client caches the catalog.

For example, a `trace_search` module takes a `trace_id`, maps it to the search arguments for Kibana and the log server, and returns their results under `kibana` and `logs`. Read the actual tool and argument names from the profile's catalog. One `gateway_module_run` call performs both searches. An error from the first source stops the workflow.

To call a module on the aggregate `/mcp/<profile>` endpoint, open its saved definition on **Modules**, specify the required input fields under **MCP publication**, and select **Publish as a read-only tool**. For `trace_search`, use `{"trace_id":"string"}`. Read `tools/list` in the open session, then call `trace_search` with `{"trace_id":"…"}`. Both replies are returned in `structuredContent.result`. Unpublish the tool before editing its saved definition.

## Connect to one MCP server

Copy the Streamable HTTP address from the MCP card or read `connections[].mcp_url` in the `status` output. For the synthetic `docs` backend in profile `company-test` with environment `test`, use `http://127.0.0.1:18793/mcp/test/company-test/docs`. The profile key is `test/company-test`, and `docs` is the key in the profile's `backends` object. A profile without an environment uses its name alone as the profile key.

Use the gateway profile token as Bearer authentication if the profile is protected. The gateway handles upstream credentials and applies the same policies, hooks and journaling on both addresses. The per-backend catalog and tool calls use the original upstream names, such as `read_page`. Policies and journal entries still identify the tool as `docs.read_page`. At `/mcp/test/company-test`, the aggregate catalog also uses `docs.read_page`.

Use this command to generate a stdio entry for that server.

```sh
ag-mcp-gateway --profile company-test config --backend docs codex
```

The same generator targets listed above are available with `--backend`. Generate an administrative MCP Bridge entry separately with `--management`. The token applies to the whole profile. An address selects a catalog and a destination, while authorization still follows the profile and its tool policies.

Use `gateway_tools_find_keywords` on the management MCP when agent discovery is enabled. For example, send `{"query":"grafana traceId"}` for relevance-ranked matches, or add `"backend":"grafana"` to restrict the search. Results include descriptor keywords, observed technical labels and related searches. Observations come from field names in successful calls and structured results, expire after an hour without observations or on profile restart, and contain no payload values. The **Keywords** disclosure on each Tools card loads these labels on demand.

For trace searches, add `"draft_trace_module":true` to request an unsaved module that maps a `trace_id` input into compatible allowlisted read-only tools. Review the returned argument mapping before saving it with `gateway_module_save`.

## Shared skill packages

Run `ag-mcp-gateway skills-inventory --root codex="$HOME/.codex/skills" --root cursor="$HOME/.cursor/skills"` to compare explicit roots. Check matching, conflicting, missing and invalid entries, plus unavailable clients. Symbolic links are rejected. Supply a plugin's physical source root separately. Review every resource before approving its digest. The SHA-256 covers sorted relative POSIX paths and exact contents, each UTF-8 path and each byte string independently prefixed with its 8-byte big-endian length.

Create a trusted JSON file per audience. Replace the path and digest with a reviewed absolute source and `copies.<client>.digest`. Use the declared version when present. Keep the manifest under operator control.

```json
{"scope":"team-a","packages":[{"name":"example","owner":"team-a","revision":"abc123","version":"1.0","source":"/opt/skills/example","digest":"<64 hex>","approved":true,"requires":[]}]}
```

Add the following entry to the protected profile's `backends` map. All readers of this backend can read every approved resource. Use separate profiles or server access policies for separate audiences. The scope label grants no access. Management and the SQLite approach registry remain independent.

```json
{"library":{"transport":"stdio","command":"/opt/bin/ag-mcp-gateway","args":["skills-serve","/opt/skills/team-a.json"]}}
```

- Call `library.skills_resolve` with `{}` for cards, then `{"names":["example"]}` for file hashes. Pin `set_id`, name and digest for the task. Check declared requirements against client capabilities.
- Call `library.skills_read` with those three fields and `path` relative to the package root. Start at SKILL.md. Verify SHA-256 over the original bytes, decoding base64 where indicated. Resources are data. Reading does not execute or install files.
- Call `library.skills_diff` with `set_id` and a `local` map of names to digests. Optionally supply the previous installation's `baseline` map to identify modified copies.
- A running backend serves the verified snapshot from memory. Editing the approval manifest stops subsequent reads until restart. To revoke, remove approval and restart that backend. Startup rejects conflicting approvals and changed package hashes or versions.

Limits include 16 inventory roots, 256 pins, 32 MiB of approved data, 128 files per package, 2 MiB per package and 512 KiB per file. Use one scope per backend and enforce any smaller response limits imposed by the client.

## Agent optimizations

On a token-protected local profile, enable `management_bridge`, `modules_enabled`, `agent_discovery` and `agent_optimizations` (all off by default). Connect agents to the ordinary aggregate MCP endpoint. Backend-specific endpoints omit these commands. Keep the management endpoint separate for publishing modules and binding hooks. Allow only reviewed read tools in `module_chain_tools` and opt eligible reads into `singleflight` separately.

| MCP tool | Example arguments |
| --- | --- |
| `gateway_optimizations_search` | `{"query":"atlas","limit":10}` |
| `gateway_optimization_run` | `{"name":"atlas_project_search","data":{"project":"my-project","query":"Router"}}` |
| `gateway_optimization_run` | `{"name":"agmemory_capabilities","data":{}}` |
| `gateway_chains_suggest` | `{"tool":"code-atlas.list_projects","limit":3}` |

Search with `{}` to see published modules and their input schemas, hooks, singleflight and eligible chain tools. The limit is 1–20 per group (default 10). Narrow the query if `truncated` is true. The examples require the pilot publications and an exact registered project name. Run accepts published modules and enabled built-in workflows and rechecks read permissions. Drafts and management writes stay private.

In the pilot, the `defaults` before-hook on `code-atlas.search_nodes` and `code-atlas.search_checkout_nodes` adds `compact:true` only when omitted. For full results call the underlying tool through Gateway with `"compact":false`. A direct connection to the backend bypasses Gateway hooks.

Enable `chain_suggestions` separately for suggestions (limit 1–5, default 3). Without an explicit `_meta["ag-mcp-gateway/task-id"]` or trace, `workflow_tags` estimates a workflow within one stdio bridge and session. A 10-second idle gap ends the group. Treat `task_source=bridge` as a heuristic. Suggestions require at least two settled groups with the same 2–4 sequential successful reads in recent journal history. Overlaps, longer groups, joined calls and module steps are excluded. Suggestions are never saved or run automatically.

Verify actual use in the call journal. Check `outcome=ok`, `before_hook_applied` and `before_hook_changed` (or the matching `after_` fields). An explicit `compact:false` can yield applied=true and changed=false. Group `module_step=true` events by `operation_id`. Singleflight shares eligible identical concurrent reads. Look for `joined=true` and compare the process counters `received`, `upstream` and `merged`. `upstream_output_bytes_avoided_estimate` estimates response bytes avoided on successful joins.

### Compact AG Tasks reads

On the protected aggregate profile above, enable `tasks_workflows` and allow `ag-tasks.tasks_get` in `module_chain_tools`. Check the live catalog for compact arguments and an explicit boolean `readOnlyHint: true`. Gateway forwards valid upstream annotations, including false and extension fields. Missing or malformed hints grant no read permission. The workflow is off by default.

Find `tasks_get_many` via `gateway_optimizations_search` and check its schema. An existing publication with that name takes precedence. Send one request to `gateway_optimization_run`.

```json
{"name":"tasks_get_many","data":{"issue_ids":["TASK-12","TASK-15","TASK-12"]}}
```

Use 1–8 exact IDs or current keys. Each item makes an ordered `tasks_get` read with `compact=true` and `max_bytes=3072`. Each read rechecks policy and rejects hooks that change these arguments. The batch shares one profile timeout capped at 60 seconds. The JSON result is limited to 32 KiB before MCP framing.

Check `isError` first, then every entry in `structuredContent.result.items`. Each has `issue_id` and `ok`. By default, success returns the compact handoff in `result`, including `omitted`. Failure returns an `error` code. Order and duplicates are preserved. For an old alias, resolve the current key or ID first. The batch saves client round trips. It does not provide a transactional snapshot.

By default, `content[0].text` also contains the complete JSON result for text-only clients. Set `data.structured_only` to boolean `true` only when the receiving client can read `structuredContent.result.items` directly. A successful response then has `content: []`.

To limit each successful `result`, pass `data.fields` alone or combine it with `structured_only`.

```json
{"name":"tasks_get_many","data":{"issue_ids":["TASK-12","TASK-15","TASK-12"],"fields":["key","status"],"structured_only":true}}
```

Choose one or more distinct names from `key`, `status`, `definitionRevision`, `resultGeneration` and `intendedRole`. Gateway rejects invalid selections, including paths, empty lists and null, before reading any task. It validates the entire handoff and task identity, then returns only the selected fields in each successful `result`. The text copy, when present, contains the same selection. Missing or omitted fields, blank or non-string labels and counters other than nonnegative integers produce `invalid_handoff` for that item. Omit `fields` when you need the compact handoff and its omission list.

### Built-in Atlas workflows and usage

Enable `atlas_workflows` to discover additional schemas through `gateway_optimizations_search`. Allow required code-atlas reads in `module_chain_tools` for checkout search and description, get_checkout_map, get_data_job, get_checkout_code_health_record and compare_checkout_code_health. Each step needs an available, permitted tool. Stored publications take precedence on name collisions. Example for `gateway_optimization_run`:

```json
{"name":"atlas_checkout_batch_search","data":{"sessionId":"…","snapshotId":"…","queries":["Router","Profile"]}}
```

- Batches accept up to four queries. `atlas_checkout_search_describe` describes a unique exact name in a complete result. Check candidates on ambiguity.
- `atlas_checkout_wait_search` bounds map waiting. `atlas_data_job_wait` checks an existing job. Inspect status before retrying.
- `atlas_checkout_describe`, `atlas_checkout_health` and `atlas_checkout_health_compare` support compact results. Check gatewayProjection.omitted and retry with full=true for details. Health reads require a saved recordId. Create assessments separately in Atlas.
- Use `patterns=true` on `gateway_chains_suggest` for windows of 2–5 steps in longer groups. Support counts groups and observations counts disjoint occurrences. Five-step patterns are observational only.
- The empty-by-default `read_cache` accepts agmemory.memory_capabilities and agmemory.knowledge_capabilities. Entries last up to 10 seconds within one bridge. Map data remains uncached.

The /modules panel summarizes up to the last 1 MiB since profile startup. Mark probes with MCP metadata `_meta["ag-mcp-gateway/diagnostic"]=true` to exclude them from usage. This is a client declaration. Catalog versions refer to the server. Size savings measure JSON for the same result. Measure latency and token costs separately.
