"""Run the gateway, inspect its state and generate local client configuration."""

import argparse
import asyncio
import getpass
import json
import logging
import os
import sqlite3
import sys
import warnings
from functools import partial
from hashlib import sha256
from pathlib import Path

from pydantic import TypeAdapter, ValidationError
from filelock import FileLock, Timeout

from . import VERSION
from .autostart import change_running_port, start_locked, startup_lock, stop_running_profile
from .credentials import SecretStoreError
from .keychain import MacKeychain
from .profile import EnvName, HttpBackend, Profile, SecretKey, backend_client_name, load_profile, secret
from .session_context import SessionContext, add_session_options, session_from_cli, task_tag
from .skill_store import SkillStore
from .telemetry import Journal, Telemetry
from .token_secrets import resolve_token, valid_token

_LOG = logging.getLogger("gateway")
_LOG_MAX_LINE_BYTES = 64 * 1024
_LOG_READ_CHUNK = _LOG_MAX_LINE_BYTES


def executable() -> list[str]:
    """Return the command for this frozen executable or the installed Python package."""
    args = [str(Path(sys.executable).absolute())]
    if not getattr(sys, "frozen", False):
        args.extend(["-m", "gateway"])
    return args


def demo_profile(folder: Path):
    """Create a fixture-only profile without replacing an existing company profile."""
    folder.mkdir(parents=True, exist_ok=True)
    command, *args = executable()
    profile = {
        "version": 1,
        "name": "demo",
        "backends": {"demo": {"transport": "stdio", "command": command, "args": [*args, "demo-backend"]}},
        "denied": ["demo.blocked"],
        "singleflight": ["demo.echo"],
    }
    path = folder / "demo.json"
    with path.open("x", encoding="utf-8") as sink:
        json.dump(profile, sink, indent=2)
        sink.write("\n")
    print(path)


def parser() -> argparse.ArgumentParser:
    """Declare operator commands and profile storage overrides."""
    root = argparse.ArgumentParser(prog="ag-mcp-gateway")
    base = Path.home() / ".ag-mcp-gateway"
    root.add_argument("--version", action="version", version=VERSION)
    root.add_argument("--profiles", type=Path, default=base / "profiles")
    root.add_argument("--state", type=Path, default=base / "state")
    root.add_argument("--profile", default="demo")
    root.add_argument("--port", type=int, help="override the profile or environment port")
    commands = root.add_subparsers(dest="command", required=True)
    serve = commands.add_parser("serve", help="run the loopback gateway and dashboard")
    serve.add_argument("--allow-unauthenticated", action="store_true", help="permit local clients without a token")
    corporate = commands.add_parser("serve-corporate", help="run a stateless HTTP replica behind a TLS ingress")
    corporate.add_argument("--enterprise-config", type=Path, help="OIDC and shared policy settings for an oidc_only profile")
    corporate.add_argument("--loopback", action="store_true", help="bind only 127.0.0.1 for a same-pod proxy")
    corporate.add_argument("--public-host", required=True, help="exact external HTTPS authority, e.g. gateway.example.com")
    corporate.add_argument("--admin-token-env", help="optional separate operator token environment variable")
    corporate.add_argument("--max-inflight", type=int, default=128, help="concurrent MCP requests per replica")
    stdio = commands.add_parser("stdio", help="attach an MCP stdio client to the running gateway")
    add_session_options(stdio)
    stdio.add_argument("--backend", help="expose only one configured MCP backend")
    stdio.add_argument("--start-if-stopped", action="store_true",
                       help="start this protected profile on demand on macOS")
    commands.add_parser("mcp-bridge", help="attach the authenticated management MCP over stdio")
    inventory = commands.add_parser("skills-inventory", help="compare explicit skill roots without installing")
    inventory.add_argument("--root", action="append", required=True, metavar="CLIENT=DIRECTORY")
    skills = commands.add_parser("skills-serve", help="run a pinned read-only skills backend over stdio")
    skills.add_argument("manifest", type=Path)
    token_set = commands.add_parser("token-set", help="save one token in macOS Keychain using hidden input")
    token_set.add_argument("key", help="symbolic Keychain reference")
    tag = commands.add_parser("session-tag", help="derive the journal tag for a declared session")
    add_session_options(tag)
    review = commands.add_parser("skill-review", help="list drafts or read one draft before approval")
    review.add_argument("id", nargs="?")
    approve = commands.add_parser("skill-approve", help="approve one immutable MCP skill draft")
    approve.add_argument("id")
    discard = commands.add_parser("skill-discard", help="remove one pending MCP skill draft")
    discard.add_argument("id")
    commands.add_parser("status", help="print status and metrics as JSON")
    logs = commands.add_parser("logs", help="print the most recent metadata journal events")
    logs.add_argument("--backend", help="filter events by the configured MCP backend name")
    logs.add_argument("--session-tag", help="filter events by a session tag")
    logs.add_argument("--task-id", help="filter events by a caller-declared task attempt ID")
    logs.add_argument("--trace-id", help="filter events by a W3C trace ID")
    logs.add_argument("--limit", type=int, default=30, choices=range(1, 10001), metavar="1..10000")
    commands.add_parser("demo-profile", help="write a synthetic demo profile")
    commands.add_parser("demo-backend", help="run the synthetic stdio MCP backend")
    mock_worker = commands.add_parser("mock-test-worker", help="run a local mock fixture over stdio")
    mock_worker.add_argument("fixture", type=Path)
    mock_catalog = commands.add_parser("mock-catalog", help="read or write a Git-friendly mock collection directory")
    mock_catalog.add_argument("action", choices=["export", "check", "import"])
    mock_catalog.add_argument("directory", type=Path)
    desktop = commands.add_parser("desktop", help="local desktop app operations")
    desktop.add_argument("action", choices=["profiles", "save", "port", "token", "stop", "apply"])
    config = commands.add_parser("config", help="print a client configuration fragment")
    add_session_options(config)
    config_scope = config.add_mutually_exclusive_group()
    config_scope.add_argument("--management", action="store_true", help="print a separate management MCP entry")
    config_scope.add_argument("--backend", help="generate an entry for one configured MCP backend")
    config.add_argument("--start-if-stopped", action="store_true", help="enable on-demand macOS startup in the entry")
    config.add_argument("client", choices=["codex", "cursor", "claude", "opencode", "deepseek", "acp"])
    return root


def serve(args, profile: Profile, token: str | None, store: MacKeychain | None):
    """Lock the profile state and run the single local gateway process."""
    import uvicorn
    from .http_app import create_app
    from .policy_settings import ToolPolicySettings
    from .profile_additions import ProfileAdditions
    from .router import Router
    from .technical_events import TechnicalEvents
    from .technical_journal import TechnicalJournal
    from .tool_feedback import ToolFeedback

    if profile.environment == "production" and args.allow_unauthenticated:
        raise ValueError("production profiles cannot use --allow-unauthenticated")
    if not token and not args.allow_unauthenticated:
        raise ValueError("configure a gateway token or opt in with --allow-unauthenticated")
    directory = args.state.expanduser() / profile.state_path
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    with FileLock(str(directory / "gateway.lock"), timeout=0):
        journal = Journal(directory / "logs", profile.log_max_bytes)
        journal.prune_expired(profile.log_retention_days)
        profile_file = args.profiles.expanduser() / f"{profile.name}.json"
        discovery_enabled = profile.agent_discovery and bool(token)
        technical = TechnicalJournal(directory / "logs" / "technical.sqlite3", profile.technical_log_max_bytes,
                                     retention_days=profile.log_retention_days)
        events = TechnicalEvents(technical, profile.endpoint_key)
        try:
            telemetry = Telemetry(journal, with_history=discovery_enabled, technical=events)
            router = Router(profile, telemetry, store=store, profile_file=str(profile_file.resolve()))
            additions = ProfileAdditions(directory, profile_file.parent, profile) if token else None
            settings = ToolPolicySettings(router, directory / "tool-policy.json")
            skill_store = open_skills(args, profile) if profile.skill_router is not None and token else None
            if profile.modules_enabled and token:
                from .module_registry import ModuleRegistry

                router.modules = ModuleRegistry(router, directory / "modules.json")
            feedback = ToolFeedback(directory / "tool-feedback.sqlite3") if discovery_enabled else None
            mock_tests = None
            if profile.mock_tests_enabled and token:
                from .mock_tests import MockTests

                mock_tests = MockTests(router, directory / "mock-tests", executable())
            app = create_app(router, args.port, token, settings=settings, skill_store=skill_store,
                             feedback=feedback, technical=technical, mock_tests=mock_tests, additions=additions)
            _LOG.info("Profile %s · http://127.0.0.1:%s/", profile.name, args.port)
            uvicorn.run(app, host="127.0.0.1", port=args.port, access_log=False, proxy_headers=False,
                        ws="none", log_level="warning", timeout_graceful_shutdown=10)
        finally:
            technical.close()


def serve_corporate(args, profile: Profile) -> None:
    """Start one replica without opening local profile editors, keychains or desktop integrations."""
    import uvicorn
    from .corporate import CorporateAccess
    from .http_app import create_app
    from .router import Router

    if profile.oidc_only != (args.enterprise_config is not None):
        raise ValueError("oidc_only and --enterprise-config must be enabled together")
    admin_env = args.admin_token_env
    if admin_env is not None:
        try:
            admin_env = TypeAdapter(EnvName).validate_python(admin_env)
        except ValidationError:
            raise ValueError("--admin-token-env requires an environment variable name") from None
    token = secret(profile.access_token_env)
    access = CorporateAccess(args.public_host, secret(admin_env), args.max_inflight)
    access.validate(profile, token)
    directory = args.state.expanduser() / profile.state_path
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    with FileLock(str(directory / "gateway.lock"), timeout=0):
        journal = Journal(directory / "logs", profile.log_max_bytes)
        journal.prune_expired(profile.log_retention_days)
        router = Router(profile, Telemetry(journal))
        enterprise = None
        if profile.oidc_only:
            try:
                from .enterprise import Enterprise
                from .enterprise_policy import load_settings
                enterprise = Enterprise(load_settings(args.enterprise_config), router)
            except ImportError:
                raise ValueError("install the enterprise dependency extra for OIDC") from None
        app = create_app(router, args.port, token, corporate=access, enterprise=enterprise)
        _LOG.info("Corporate replica %s on port %d, concurrency %d",
                  profile.endpoint_key, args.port, access.max_inflight)
        bind = "127.0.0.1" if args.loopback else "0.0.0.0"
        uvicorn.run(app, host=bind, port=args.port, access_log=False, proxy_headers=False,
                    ws="none", log_level="warning", timeout_graceful_shutdown=int(profile.timeout_seconds) + 5)


def manage_mock_catalog(args, profile: Profile) -> dict:
    """Transfer a mock catalog while the CLI exclusively owns its local profile state."""
    from .mock_test_git import export_git_catalog, import_git_catalog, read_git_catalog
    from .mock_tests import MockTests
    from .router import Router

    if not profile.mock_tests_enabled:
        raise ValueError("Mock catalog transfer requires an opted-in test profile")
    directory = args.state.expanduser() / profile.state_path
    bundle = args.directory.expanduser()
    catalog = read_git_catalog(bundle) if args.action == "import" else None
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    with FileLock(str(directory / "gateway.lock"), timeout=0):
        router = Router(profile, Telemetry(Journal(directory / "logs", profile.log_max_bytes)))
        if profile.modules_enabled:
            from .module_registry import ModuleRegistry

            router.modules = ModuleRegistry(router, directory / "modules.json")
        service = MockTests(router, directory / "mock-tests", executable())
        if catalog is not None:
            return import_git_catalog(service, catalog)
        return export_git_catalog(service, bundle)


def open_skills(args, profile: Profile) -> SkillStore:
    """Open the selected profile's SQLite store for the daemon or local operator."""
    if profile.skill_router is None:
        raise ValueError("skill_router is disabled for this profile")
    path = args.state.expanduser() / profile.state_path / "skills.sqlite3"
    return SkillStore(path, profile.skill_router)


def manage_skill(args, profile: Profile) -> None:
    """Review, approve or discard a draft using local profile-state permissions."""
    from .skill_tools import SkillReference

    identity = SkillReference.model_validate({"id": args.id}).id if args.id is not None else None
    store = open_skills(args, profile)
    if args.command == "skill-approve":
        result = store.approve(identity)
    elif args.command == "skill-discard":
        result = store.discard(identity)
    elif identity is not None:
        result = store.get(identity, "draft")
    else:
        result = store.drafts()
    print(json.dumps(result, ensure_ascii=False, indent=2))


def mac_keychain(profile: Profile) -> MacKeychain | None:
    """Open the native provider only when the selected profile references the OS store."""
    needs_store = profile.access_token_keychain or any(
        isinstance(item, HttpBackend) and (item.basic_keychain or item.bearer_token_keychain)
        for item in profile.backends.values()
    )
    if not needs_store or sys.platform != "darwin":
        return None
    try:
        return MacKeychain()
    except (SecretStoreError, AttributeError):
        _LOG.warning("macOS Keychain is unavailable")
        return None


def save_token(key: str) -> None:
    """Read a token from a real terminal without echo and store it using Security.framework."""
    try:
        TypeAdapter(SecretKey).validate_python(key)
    except ValidationError:
        raise ValueError("invalid Keychain reference") from None
    if sys.platform != "darwin":
        raise ValueError("OS token storage currently requires macOS Keychain")
    if not sys.stdin.isatty():
        raise ValueError("token-set requires a terminal for hidden input")
    with warnings.catch_warnings():
        warnings.simplefilter("error", getpass.GetPassWarning)
        value = getpass.getpass("Token: ")
    if not valid_token(value):
        raise ValueError("invalid token format")
    MacKeychain().write_token(key, value)
    print("Token saved in macOS Keychain")


def newest_log_lines(source):
    """Read complete NDJSON lines from the end, without scanning older chunks first."""
    offset = source.seek(0, os.SEEK_END)
    suffix = b""
    found_terminator = False
    while offset:
        size = min(offset, _LOG_READ_CHUNK)
        offset -= size
        source.seek(offset)
        first, *following = source.read(size).split(b"\n")
        if not following:
            if found_terminator and suffix is not None:
                # Generated records fit comfortably in one chunk. Ignore oversized corrupt lines.
                suffix = first + suffix if len(first) + len(suffix) <= _LOG_MAX_LINE_BYTES else None
            continue

        tail = following.pop()
        if found_terminator and suffix is not None and len(tail) + len(suffix) <= _LOG_MAX_LINE_BYTES:
            yield tail + suffix
        # The first chunk with a newline ended with a possibly incomplete record.
        found_terminator = True
        yield from reversed(following)
        suffix = first
    if found_terminator and suffix is not None:
        yield suffix


def show_logs(directory: Path, limit: int, backend: str | None, session_tag: str | None,
              trace_id: str | None = None, workflow_tag: str | None = None):
    """Find the requested latest matches and print them in chronological order."""
    if limit <= 0:
        return
    recent = []
    seen = set()
    for index in range(4):
        path = directory / "logs" / f"calls.{index}.jsonl"
        try:
            with path.open("rb") as source:
                stat = os.fstat(source.fileno())
                identity = stat.st_dev, stat.st_ino
                if stat.st_ino and identity in seen:
                    # A segment already read may have moved to this slot during rotation.
                    continue
                seen.add(identity)
                for raw in newest_log_lines(source):
                    try:
                        line = raw.decode("utf-8").removesuffix("\r")
                        event = json.loads(line)
                    except (ValueError, RecursionError):
                        continue
                    if not isinstance(event, dict):
                        continue
                    tool = event.get("tool")
                    if backend is not None and (not isinstance(tool, str) or not tool.startswith(f"{backend}.")):
                        continue
                    if session_tag is not None and event.get("session_tag") != session_tag:
                        continue
                    if trace_id is not None and event.get("trace_id") != trace_id:
                        continue
                    if workflow_tag is not None and event.get("task_tag") != workflow_tag:
                        continue
                    recent.append(line + "\n")
                    if len(recent) == limit:
                        break
        except FileNotFoundError:
            continue
        if len(recent) == limit:
            break
    sys.stdout.writelines(reversed(recent))


def config_fragment(args, profile: Profile, session: SessionContext | None = None) -> str:
    """Generate a client example that references environment secrets by name."""
    command, *leading = executable()
    management = getattr(args, "management", False)
    backend = getattr(args, "backend", None)
    if backend is not None and backend not in profile.backends:
        raise ValueError("unknown backend for this profile")
    if backend is not None and management:
        raise ValueError("management and backend MCP scopes are mutually exclusive")
    if management and not profile.management_bridge:
        raise ValueError("management_bridge is disabled for this profile")
    if management and session is not None:
        raise ValueError("management configuration does not accept caller session identity")
    transport = "mcp-bridge" if management else "stdio"
    autostart = getattr(args, "start_if_stopped", False)
    argv = [*leading, "--profiles", str(args.profiles.expanduser().resolve()), "--profile", args.profile]
    if not autostart or getattr(args, "port_override", None) is not None:
        argv.extend(["--port", str(args.port)])
    argv.append(transport)
    if session is not None:
        argv.extend(session.cli_arguments())
    if autostart:
        if management:
            raise ValueError("--start-if-stopped requires a regular stdio MCP entry")
        argv.append("--start-if-stopped")
    name = profile.client_name
    if backend is not None:
        argv.extend(["--backend", backend])
        name = backend_client_name(profile.endpoint_key, backend)
    if management:
        environment = profile.environment or "legacy"
        name = f"amg-mgmt-{environment}-{profile.name}"
        if len(name) > 32:
            suffix = sha256(profile.endpoint_key.encode("ascii")).hexdigest()[:8]
            name = f"{name[:23]}-{suffix}"
    token_env = profile.access_token_env
    stdio = {"command": command, "args": argv}
    if args.client == "codex":
        lines = [f"[mcp_servers.{name}]", f"command = {json.dumps(command, ensure_ascii=False)}",
                 f"args = {json.dumps(argv, ensure_ascii=False)}"]
        if token_env:
            lines.append(f"env_vars = {json.dumps([token_env])}")
        return "\n".join(lines)
    if args.client == "deepseek":
        lines = [f"- id: {name}", "  name: '@deepseek-ai/dsh-mcp-client'", "  config:",
                 f"    serverName: {name}", "    transport: stdio",
                 f"    command: {json.dumps(command, ensure_ascii=False)}",
                 f"    args: {json.dumps(argv, ensure_ascii=False)}"]
        if token_env:
            lines.extend(["    env:", f"      {token_env}: !!js process.env.{token_env}"])
        return "\n".join(lines)
    if args.client == "opencode":
        entry = {"type": "local", "command": [command, *argv]}
        if token_env:
            entry["environment"] = {token_env: f"{{env:{token_env}}}"}
        value = {"mcp": {"servers": {name: entry}}}
    elif args.client == "acp":
        value = {"mcpServers": [{"name": name, **stdio, "env": []}]}
    else:
        if token_env:
            prefix = "env:" if args.client == "cursor" else ""
            stdio["env"] = {token_env: "${" + prefix + token_env + "}"}
        value = {"mcpServers": {name: stdio}}
    return json.dumps(value, indent=2, ensure_ascii=False)


def serve_command(args, profile: Profile, port: int) -> list[str]:
    """Build a normal serve invocation with the same profile and state directories."""
    base = Path.home() / ".ag-mcp-gateway"
    profiles_dir = args.profiles.expanduser().resolve()
    state_dir = args.state.expanduser().resolve()
    command = executable()
    if profiles_dir != base / "profiles":
        command.extend(["--profiles", str(profiles_dir)])
    if state_dir != base / "state":
        command.extend(["--state", str(state_dir)])
    if port != profile.resolve_port(None):
        command.extend(["--port", str(port)])
    command.extend(["--profile", profile.name, "serve"])
    return command


def start_for_stdio(args, profile: Profile) -> int:
    """Resolve the current port after any in-progress desktop port change."""
    state_dir = args.state.expanduser().resolve() / profile.state_path
    with startup_lock(state_dir):
        current = load_profile(args.profiles.expanduser(), profile.name)
        if current.state_path != profile.state_path:
            raise ValueError("profile environment changed while connecting")
        port = current.resolve_port(args.port_override)
        start_locked(port, state_dir, serve_command(args, current, port))
        return port


def apply_desktop_port(args, current: Profile, updated: Profile, commit, rollback) -> bool:
    """Migrate a running profile to its saved port and preserve the original on failure."""
    state_dir = args.state.expanduser().resolve() / current.state_path

    def command(port: int) -> list[str]:
        # Use the same explicit port for recovery even if the old settings were already stale.
        profile = updated if port == updated.resolve_port(None) else current
        return serve_command(args, profile, port)

    def check_credentials():
        """Check that the new launcher can read the gateway token before stopping the old process."""
        store = mac_keychain(current)
        if not resolve_token(current.access_token_keychain, current.access_token_env, store):
            raise ValueError("a running profile needs a gateway token to restart")

    return change_running_port(state_dir, current.name, updated.resolve_port(None), command,
                               commit, rollback, check_credentials)


def main(argv=None) -> int:
    """Dispatch one command with concise errors on stderr and clean MCP stdout."""
    args = parser().parse_args(argv)
    logging.basicConfig(level=logging.CRITICAL, format="%(asctime)s %(levelname)s %(message)s")
    _LOG.setLevel(logging.INFO)
    for library in ("mcp", "httpx", "httpcore"):
        logging.getLogger(library).setLevel(logging.CRITICAL)
    try:
        if args.port is not None and not 1 <= args.port <= 65535:
            raise ValueError("port must be in 1..65535")
        if args.command == "token-set":
            save_token(args.key)
            return 0
        if args.command == "demo-profile":
            demo_profile(args.profiles.expanduser())
            return 0
        if args.command == "skills-inventory":
            from .skill_backend import inventory_report

            print(json.dumps(inventory_report(args.root), ensure_ascii=False, indent=2))
            return 0
        if args.command == "skills-serve":
            from .skill_backend import serve_skills

            asyncio.run(serve_skills(args.manifest))
            return 0
        if args.command == "demo-backend":
            from .demo import demo_server
            from .mcp_server import serve_stdio

            asyncio.run(serve_stdio(demo_server()))
            return 0
        if args.command == "mock-test-worker":
            from .mock_test_worker import serve_mock_worker

            asyncio.run(serve_mock_worker(args.fixture))
            return 0
        if args.command == "mock-catalog" and args.action == "check":
            from .mock_test_git import read_git_catalog

            print(json.dumps(read_git_catalog(args.directory.expanduser()).counts()))
            return 0
        if args.command == "desktop":
            from .desktop_profiles import desktop_command
            from .profile_additions import request_apply

            if args.action == "stop":
                profile = load_profile(args.profiles.expanduser(), args.profile)
                state_dir = args.state.expanduser().resolve() / profile.state_path
                stop_running_profile(state_dir, profile.name, Path(executable()[0]))
                return 0
            apply_port = partial(apply_desktop_port, args) if sys.platform == "darwin" else None
            desktop_command(args, sys.stdin, sys.stdout, mac_keychain, apply_port=apply_port,
                            apply_saved=request_apply)
            return 0
        session = session_from_cli(args)
        if args.command == "session-tag":
            if session is None:
                raise ValueError("provide at least one session identity")
            print(session.tag)
            return 0
        profile = load_profile(args.profiles.expanduser(), args.profile)
        if profile.oidc_only and args.command != "serve-corporate":
            raise ValueError("OIDC-only profile requires serve-corporate")
        if args.command == "mock-catalog":
            print(json.dumps(manage_mock_catalog(args, profile)))
            return 0
        args.port_override = args.port
        args.port = profile.resolve_port(args.port)
        origin = f"http://127.0.0.1:{args.port}"
        if args.command == "serve-corporate":
            serve_corporate(args, profile)
        elif args.command == "config":
            print(config_fragment(args, profile, session))
        elif args.command in {"skill-review", "skill-approve", "skill-discard"}:
            manage_skill(args, profile)
        elif args.command == "logs":
            if args.backend and args.backend not in profile.backends:
                raise ValueError("unknown backend for this profile")
            show_logs(args.state.expanduser() / profile.state_path, args.limit, args.backend,
                      args.session_tag, args.trace_id, task_tag(args.task_id) if args.task_id is not None else None)
        else:
            if args.command == "mcp-bridge" and not profile.management_bridge:
                raise ValueError("management_bridge is disabled for this profile")
            store = mac_keychain(profile)
            token = resolve_token(profile.access_token_keychain, profile.access_token_env, store)
            if args.command == "serve":
                serve(args, profile, token, store)
            elif args.command == "status":
                from .local_client import read_status

                status = asyncio.run(read_status(origin, profile.endpoint_key, token, profile.timeout_seconds))
                print(json.dumps(status, ensure_ascii=False, indent=2))
            else:
                from .bridge import bridge
                from .hook_lifecycle import HOOK_ENV

                backend = getattr(args, "backend", None)
                if backend is not None and backend not in profile.backends:
                    raise ValueError("unknown backend for this profile")
                if getattr(args, "start_if_stopped", False):
                    if not token:
                        raise ValueError("--start-if-stopped requires a protected profile")
                    port = start_for_stdio(args, profile)
                    origin = f"http://127.0.0.1:{port}"
                management = args.command == "mcp-bridge"
                timeout = profile.timeout_seconds + 5
                if management and profile.mock_tests_enabled:
                    # Mock transport discovery has a separate bounded startup budget.
                    timeout = max(timeout, 20)
                asyncio.run(bridge(origin, profile.endpoint_key, token, timeout, session,
                                   backend=backend, management=management,
                                   hook_session=os.environ.get(HOOK_ENV) if args.command == "stdio" else None))
        return 0
    except Timeout:
        _LOG.error("Profile state is already owned by another gateway process")
    except (ValueError, OSError, SecretStoreError) as error:
        _LOG.error("%s", error)
    except sqlite3.Error:
        _LOG.error("SQLite storage is unavailable")
    except KeyboardInterrupt:
        return 130
    except Exception as error:
        _LOG.error("Command failed (%s)", type(error).__name__)
    return 1
