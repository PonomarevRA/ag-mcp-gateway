"""Protect local startup and idle costs even when all optional dependencies are installed."""

import asyncio
import subprocess
import sys
from pathlib import Path
from unittest.mock import Mock

from gateway import profile_additions
from gateway.policy_settings import write_state
from gateway.tool_keywords import ToolKeywords


def test_local_startup_imports(tmp_path):
    """Check clean imports and construct a normal protected app without binding a port."""
    program = """
import os
from pathlib import Path
import sys
import gateway.cli as cli

def absent(*prefixes):
    loaded = [name for name in sys.modules if name.startswith(prefixes)]
    assert not loaded, loaded

absent('mcp.', 'uvicorn', 'gateway.router', 'gateway.http_app')
import gateway.bridge
absent('gateway.router', 'gateway.http_app', 'gateway.dashboard', 'gateway.management')
import uvicorn
from unittest.mock import Mock
uvicorn.run = Mock()
folder = Path(sys.argv[1])
os.environ['LOCAL_TRIAL'] = 'z' * 40
(folder / 'trial.json').write_text('{"name":"trial","access_token_env":"LOCAL_TRIAL",'
    '"backends":{"one":{"transport":"stdio","command":"unused"}}}')
assert cli.main(['--profiles', str(folder), '--profile', 'trial', '--state', str(folder), 'serve']) == 0
uvicorn.run.assert_called_once()
assert uvicorn.run.call_args.kwargs['host'] == '127.0.0.1'
absent('gateway.corporate', 'gateway.enterprise', 'gateway.oidc', 'gateway.replica_', 'gateway.mock_',
       'redis', 'prometheus_client', 'opentelemetry.sdk', 'opentelemetry.exporter')
"""
    subprocess.run([sys.executable, "-B", "-c", program, str(tmp_path)], check=True,
                   cwd=Path(__file__).resolve().parents[1], timeout=30)


def test_idle_profile_does_not_reread_requests(tmp_path, monkeypatch):
    """A stable file costs one stat per poll. A replaced request is always rechecked."""
    path = tmp_path / "add.request"
    read = Mock(wraps=profile_additions._read)
    monkeypatch.setattr(profile_additions, "_read", read)
    assert profile_additions._changed_request(path, None) == (None, [])
    write_state(path, b"one")
    stamp, request = profile_additions._changed_request(path, None)
    assert request == ["one"]
    for _ in range(10):
        assert profile_additions._changed_request(path, stamp) == (stamp, [])
    read.assert_called_once()
    write_state(path, b"two")
    assert profile_additions._changed_request(path, stamp)[1] == ["two"]


def test_keyword_batch_wakes_only_on_observation_or_expiry(monkeypatch):
    """An idle profile does no periodic keyword work, then wakes and expires the batch."""
    from gateway import tool_keywords

    async def scenario():
        """Exercise real event-loop wakeup, expiration and cleanup on shutdown."""
        keywords = ToolKeywords()
        monkeypatch.setattr(tool_keywords, "_OBSERVATION_TTL", 0.1)
        collect = Mock(wraps=keywords.collect)
        monkeypatch.setattr(keywords, "collect", collect)
        worker = asyncio.create_task(keywords.run())
        try:
            await asyncio.sleep(1.05)
            collect.assert_not_called()
            keywords.observe("one.read", {"traceId": "unused"}, None)
            async with asyncio.timeout(4):
                while not collect.called:
                    await asyncio.sleep(0.01)
                assert keywords.observed("one.read") == ("trace",)
                while keywords._observed:
                    await asyncio.sleep(0.01)
            assert collect.call_count == 2
        finally:
            worker.cancel()
            await asyncio.gather(worker, return_exceptions=True)
        assert keywords._wake is None

    asyncio.run(scenario())
