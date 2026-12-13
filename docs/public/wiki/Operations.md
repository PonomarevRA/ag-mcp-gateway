# Operations

## Local service errors

For the `ag-design` and `ag-observer` prefixes the gateway recognizes legacy
`design_unavailable` and `observer_unavailable` error envelopes. It preserves the
payload, sets `isError`, and journals `upstream_tool_error` without logging the body.
Check the application endpoint and readiness before retrying. Catalog discovery alone
does not establish HTTP availability.

[Русский](Operations-ru.md) · [Wiki home](Home.md)

## Adding MCP servers to a running profile

Start the updated daemon and stdio bridges once. Save a new MCP server in a protected desktop profile. After editing trusted JSON manually, run `ag-mcp-gateway --profile NAME desktop apply` with the same profile and state directories as the service. This applies **all** saved additions. Verify executables and addresses first. No remote HTTP or MCP command accepts an executable or profile path for activation.

- `active` means the configuration is applied. Gateway connects and discovers all new servers before publishing routes under current tool policies. Existing connections stay open.
- `connection_failed` and `profile_changed` leave the old routes active. Check the saved profile and connection, then retry `desktop apply`. For `pending` or `busy`, check again later. Reapplying a revision does not duplicate workers.
- `offline` means no activation channel is available. Start the profile or upgrade an older daemon. `restart_required` covers edits or removals, profile settings, relative stdio paths, Docker startup checks, Basic, a newly required Keychain provider and the special AG Design update mode. The next startup reads the saved file even after a failed live activation.

### When an agent cannot see a tool

After the first `tools/list`, each stdio bridge checks its visible tools and schemas every three seconds. It sends `notifications/tools/list_changed` on change. Identical reconnects and changes outside a scoped catalog are silent. Direct stateless HTTP clients must refresh their own lists.

1. Request `tools/list` from the first page. If the client caches tools, reconnect just the affected Gateway entry in the client. A stale stdio session receives a hint in `_meta["ag-mcp-gateway/refresh"]`. Some clients hide metadata.
2. If a backend is disconnected, use `gateway_inspect` and `gateway_reconnect_mcp` on the management bridge, or reconnect that backend in Gateway. Review policy for denied tools.
3. Verify the outcome of an interrupted write before retrying. Gateway never replays it automatically.

## AG Design bridge updates with connected MCP clients

This opt-in pilot expects a trusted local installer and a static tool catalog. Set `"design_hot_reload": true` on the existing `backends.ag-design` stdio entry. Keep the absolute executable path, `--mcp`, data directory arguments and profile settings. Example backend with an illustrative macOS path:

```json
{
  "transport": "stdio",
  "command": "/Applications/Ag Design.app/Contents/MacOS/AgDesign",
  "args": ["--mcp"],
  "design_hot_reload": true
}
```

1. Start a supporting Gateway release with this configuration once. Keep the Design HTTP owner running. Check `design_update` under the connection in `ag-mcp-gateway --profile ag-systems status` or `gateway_inspect`. Expect `active` or `waiting / legacy_bridge` for the older unidentifiable bridge.
2. Have the installer verify the package and atomically replace the executable or switch a link to a complete bundle. Retain the previous bundle for rollback. Use a protected, trusted installation path. The file is executed before the application probe, so the digest comparison cannot establish package authenticity.
3. Gateway checks file metadata every two seconds and hashes changed artifacts. The candidate must preserve all public descriptors and return the expected SHA-256 in `design_status.mcpBridge.buildId` and the same HTTP owner instance and version. A denied or profile-hooked status tool blocks this check. Dynamic in-session catalog changes are outside the pilot.
4. On success, `active_build` matches `observed_build` and the state is `active`. The previous worker drains dispatched calls without replay. On `rejected`, inspect `reason` and `catalog_diff`, then restore the previous package or install a corrected build. Keeping the last route live does not restore files on disk. Check the installed version before restarting.
5. After EOF, recovery compares the candidate against the last verified owner and catalog. For `bootstrap_required` on cold start, check the installed package and explicitly run `gateway_reconnect_mcp` for `ag-design`. Transient failures retry after approximately 15 seconds. The update receipt describes the last verification. Check HTTP availability with a separate call.

This procedure does not restart the HTTP data owner or Gateway itself. Handle those updates, migrations and incompatible changes separately. To exercise two open SDK clients with private loopback profiles on POSIX, install both projects' dependencies and run `python tools/verify_design_handoff.py --design-root /path/to/ag-design --cycles 30` using a trusted source tree.

## Connection and secrets

Choose a profile and check its exact origin. In the overview, inspect connection state and the last actual upstream call. Use **Reconnect** for a replacement connection. The gateway publishes the replacement catalog after verification and lets previously dispatched calls settle. Use **MCP credentials** for an opted-in Basic backend on macOS. It verifies new credentials before committing them to Keychain.

For the local gateway token, use `token-set <symbolic-key>` and configure `access_token_keychain`. Configure an environment fallback only when appropriate. Keep test and production settings and tokens separate.

## Tool policy

For a protected profile with MCP Bridge enabled, open **Settings**, choose the MCP server and apply a policy to one tool. If another change advanced the revision, check the current value before retrying. Enable singleflight only for suitable read operations.

## Logs and metrics

Open **Diagnostics** from an MCP card to filter by that server. Enter a trace ID to locate the warnings and errors for a call. Use **Older events** to continue through the journal. Raw arguments and results are omitted.

```sh
ag-mcp-gateway --profile NAME status
ag-mcp-gateway --profile NAME logs --backend SERVER --limit 20
ag-mcp-gateway --profile NAME logs --trace-id TRACE_ID
```

For an authenticated local collector, send the profile token as Bearer to `GET /api/diagnostics/v1/metrics`, `GET /api/technical-logs/v1/status` and `GET /api/technical-logs/v1/events`. Poll forward with `journalEpoch` and `afterSequence` from the last accepted cursor. Use `beforeSequence` to backfill. An expired cursor returns HTTP 409 with `resetCursor`. Record the gap before resuming.

The journals each default to 50 MB of persistent storage and seven days of age retention. Each persistent log file is capped at 50 MB. Startup and minute-based cleanup apply age limits; SQLite may temporarily use a rollback file. Counters reset on process restart. Token usage is a byte-based estimate. The collector should handle missing gauges and explicit loss counters.

## Triage

| Symptom | Check |
| --- | --- |
| No overview | Start the profile and verify the selected loopback port. |
| Browser login repeats | Use username `gateway` and the token for that profile. |
| Upstream 401 or 403 | Check Keychain or the configured token source and upstream access. |
| Tool missing | Confirm backend readiness, profile, deny policy and catalog refresh. |
| Collector sees 409 | Save the gap and reset or backfill from the retained window. |

Observer must support the gateway application type, profile token and technical/diagnostics streams to register it directly. The generic HTTP contract can also be used by an independent local collector.

## Corporate mode

The default `serve` command retains loopback owner administration, including for production profiles. Run one `serve-corporate` process per replica with a dedicated state directory and an identical immutable production profile. Use `access_token_env`, Streamable HTTP backends and separate upstream credentials. Disable Keychain, stdio, local session forwarding, singleflight and management_bridge.

```sh
ag-mcp-gateway --profiles /config --state /state --profile company --port 8080 \
  serve-corporate --public-host gateway.example.com --admin-token-env GATEWAY_ADMIN_TOKEN
```

This listens on all IPv4 interfaces. Use `--loopback` for a same-pod proxy. Restrict access to a trusted TLS proxy preserving Host, protect internal traffic and enforce request size and rate limits. If present, Origin must match the external HTTPS origin. Supply distinct random bearer tokens of 32–8192 printable non-space ASCII characters through secrets.

- The profile token grants user access to `/mcp/production/company`, scoped paths with a backend suffix, `GET /api/access` and `GET /api/catalog-revision/production/company`.
- The optional admin token additionally permits `GET /api/status/production/company` and `POST /api/admin/reconnect/{backend}` for this replica. Omit the admin option to disable network administration. Neither role receives local editing forms or management MCP.
- Isolate trust groups by deployment. Authenticate individuals and audit them at the proxy. The role tokens and upstream service identity are shared within a group. Review writable tools before admitting traffic.
- Unauthenticated `GET /livez` and `GET /readyz` expose only probe results. Unready replicas reject new MCP requests with 503 until all connections recover. The per-replica concurrency limit defaults to 128 (`--max-inflight`). Never automatically replay writes.
- Tool pages use name order across replicas with the same profile, scope and visible descriptors. Restart listing from page one when the catalog changes. Roll out policy changes by replacing pods. Metrics and logs are pod-local.

## Gateway Enterprise

Install with `python -m pip install '.[enterprise]'`. Create a separate production profile with `"oidc_only": true`, remove `access_token_env` and retain the corporate transport restrictions. Give all replicas the same trust configuration and TLS-protected Redis service. Use a trusted HTTPS proxy preserving Host.

```sh
ag-mcp-gateway --profiles /config --state /state --profile company --port 8080 \
  serve-corporate --public-host gateway.example.com --enterprise-config /config/enterprise.json
```

Follow the settings schema in `gateway/enterprise_policy.py` for the namespace, OIDC (`gateway/oidc.py`) settings, PKCE browser client, administrator groups and Redis environment variable name. Use a single Keycloak realm or Microsoft Entra tenant. Agents send individual API access tokens. MCP backends receive service credentials.

Administrators inspect pods and publish group policies at `/admin`. Tool access starts closed. Grant individual names such as `tools.search` or the whole backend via `tools.*`. The next request reads the current policy. Personal overrides are deployment-owned entries in `users` and require a rollout. Review the current revision after a 409 and honor Retry-After on 429.

Scrape `/metrics` per replica, forward `gateway.audit` events from stdout to protected storage and optionally configure an HTTPS OTLP/HTTP endpoint in `otlp_endpoint`. Local `serve` requires none of these services.
