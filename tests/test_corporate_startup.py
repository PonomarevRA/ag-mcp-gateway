"""Check corporate startup and the boundary with the existing loopback owner."""

import json
from unittest.mock import Mock

import pytest

from gateway.cli import main
from gateway.corporate import CorporateAccess
from gateway.profile import Profile

USER = "u" * 40
ADMIN = "a" * 40
HOST = "gateway.example.com"


def company(**overrides):
    """Provide a fresh production profile without OS integrations."""
    body = {"name": "company", "environment": "production", "access_token_env": "TRIAL_USER",
            "backends": {"docs": {"transport": "http", "url": "https://docs.example.com/mcp"}}}
    body.update(overrides)
    return Profile.model_validate(body)


@pytest.mark.parametrize("host", ["", "foo..bar", "https://example.com", "example.com/path", "*",
                                  "example.com:0", "example.com:65536", "user@example.com", "example.com."])
def test_require_exact_authority(host):
    """Reject URL components, wildcards and invalid ports."""
    with pytest.raises(ValueError):
        CorporateAccess(host)


@pytest.mark.parametrize("overrides", [
    {"environment": None}, {"environment": "test"}, {"access_token_keychain": "key"},
    {"singleflight": ["docs.search"]}, {"management_bridge": True},
    {"backends": {"docs": {"transport": "stdio", "command": "unused"}}},
    {"backends": {"docs": {"transport": "http", "url": "https://docs.example.com", "basic_keychain": True}}},
    {"backends": {"docs": {"transport": "http", "url": "http://127.0.0.1", "forward_session_context": True}}},
])
def test_reject_incompatible_local_features(overrides):
    """The corporate command must never partially enable local integrations."""
    with pytest.raises(ValueError):
        CorporateAccess(HOST, ADMIN).validate(company(**overrides), USER)


@pytest.mark.parametrize("user, admin", [(None, ADMIN), ("short", ADMIN), (USER, USER), (USER, "x"), (USER, " ")])
def test_no_weak_or_ambiguous_role(user, admin):
    """An omitted operator credential is allowed, but a broken one is fatal."""
    with pytest.raises(ValueError):
        CorporateAccess(HOST, admin).validate(company(), user)


def test_separate_upstream_credentials(monkeypatch):
    """Keep incoming role tokens out of backend authorizations."""
    profile = company(backends={"docs": {"transport": "http", "url": "https://docs.example.com",
                                         "bearer_token_env": "TRIAL_UPSTREAM"}})
    for value in (USER, ADMIN):
        monkeypatch.setenv("TRIAL_UPSTREAM", value)
        with pytest.raises(ValueError):
            CorporateAccess(HOST, ADMIN).validate(profile, USER)


def test_operator_entrypoint(tmp_path, monkeypatch, caplog):
    """Only explicit corporate startup can bind beyond loopback, and only after validation."""
    profile = company()
    (tmp_path / "company.json").write_text(profile.model_dump_json())
    args = ["--profiles", str(tmp_path), "--state", str(tmp_path / "state"), "--profile", "company"]
    corp = [*args, "serve-corporate", "--public-host", HOST]
    operator = [*corp, "--admin-token-env", "TRIAL_ADMIN"]
    run = Mock()
    monkeypatch.setattr("uvicorn.run", run)
    monkeypatch.setenv("TRIAL_USER", USER)
    monkeypatch.delenv("TRIAL_ADMIN", raising=False)
    assert main(operator) == 1
    assert main([*corp, "--max-inflight", "0"]) == 1
    assert main([*corp, "--admin-token-env", "..." + ADMIN]) == 1
    assert main([*args, "serve", "--allow-unauthenticated"]) == 1
    run.assert_not_called()
    monkeypatch.setenv("TRIAL_ADMIN", ADMIN)
    assert main(operator) == 0
    assert run.call_args.kwargs["host"] == "0.0.0.0"
    assert run.call_args.kwargs["proxy_headers"] is False
    assert main([*corp, "--loopback"]) == 0
    assert run.call_args.kwargs["host"] == "127.0.0.1"
    assert main([*args, "serve"]) == 0
    assert run.call_args.kwargs["host"] == "127.0.0.1"
    assert USER not in caplog.text and ADMIN not in caplog.text
