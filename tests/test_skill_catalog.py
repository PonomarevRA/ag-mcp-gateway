"""Verify the boundary between local inventory and pinned, shared MCP resources."""

import json
from hashlib import sha256

import pytest

from gateway.cli import main
from gateway.skill_catalog import Diff, Read, Resolve, SkillCatalog
from gateway.skill_packages import scan_package


@pytest.fixture
def entry(tmp_path):
    """Provide one explicitly approved source with documentation and a binary asset."""
    folder = tmp_path / "example"
    folder.mkdir()
    (folder / "SKILL.md").write_text("---\nname: example\ndescription: Example\nmetadata:\n"
                                    "  version: '2'\n---\n# Instructions\n", encoding="utf-8")
    (folder / "notes.md").write_text("Пример", encoding="utf-8")
    (folder / "asset.bin").write_bytes(b"\xff")
    return dict(name="example", source=str(folder), owner="team", revision="1234",
                version="2", approved=True, digest=scan_package(folder).digest)


def manifest(tmp_path, *entries):
    """Write a private operator manifest in the test directory."""
    path = tmp_path / "catalog.json"
    path.write_text(json.dumps({"scope": "test", "packages": entries}), encoding="utf-8")
    return path


def test_inventory_then_resolve(tmp_path, entry, capsys):
    """Inventory hashes can pin a complete package without exposing its contents."""
    assert main(["skills-inventory", "--root", f"agent={tmp_path}"]) == 0
    report = json.loads(capsys.readouterr().out)
    assert report["skills"][0]["copies"]["agent"]["digest"] == entry["digest"]
    assert main(["skills-inventory", "--root", "duplicate=a", "--root", "duplicate=b"]) == 1
    catalog = SkillCatalog(manifest(tmp_path, entry))
    card = catalog.resolve(Resolve())["packages"][0]
    assert "resources" not in card and "source" not in card and card["file_count"] == 3
    assert catalog.resolve(Resolve(names=["unknown"]))["packages"] == []
    details = catalog.resolve(Resolve(names=["example"]))["packages"][0]
    files = {f["path"]: f for f in details["resources"]}
    args = dict(name="example", set_id=catalog.set_id, digest=entry["digest"])
    text = catalog.read(Read(**args, path="notes.md"))
    assert text["content"] == "Пример"
    assert text["sha256"] == files["notes.md"]["sha256"] == sha256("Пример".encode()).hexdigest()
    binary = catalog.read(Read(**args, path="asset.bin"))
    assert binary["content"] == "/w==" and binary["encoding"] == "base64"


@pytest.mark.parametrize("override", [
    {"name": "another"}, {"source": "relative"}, {"version": "3"}, {"digest": "0" * 64},
    {"approved": "true"}, {"scope": "another"},
])
def test_bad_pin(tmp_path, entry, override):
    """A broken approved item must never create a partially trusted catalog."""
    with pytest.raises(ValueError):
        SkillCatalog(manifest(tmp_path, {**entry, **override}))


def test_approval_and_snapshot(tmp_path, entry):
    """Drafts are invisible. Pinned bytes survive source drift, removal revokes access."""
    draft = {**entry, "name": "private", "source": "not opened", "approved": False}
    path = manifest(tmp_path, draft, entry)
    catalog = SkillCatalog(path)
    assert [p["name"] for p in catalog.resolve(Resolve())["packages"]] == ["example"]
    assert catalog.set_id == SkillCatalog(manifest(tmp_path, entry, draft)).set_id
    manifest(tmp_path, draft, entry)
    (tmp_path / "example" / "notes.md").write_bytes(b"unreviewed")
    request = Read(name="example", digest=entry["digest"], set_id=catalog.set_id, path="notes.md")
    assert catalog.read(request)["content"] == "Пример"
    with pytest.raises(ValueError):
        SkillCatalog(path)
    manifest(tmp_path, draft)
    for action, args in [(catalog.read, request), (catalog.resolve, Resolve()),
                         (catalog.diff, Diff(set_id=catalog.set_id, local={}))]:
        with pytest.raises(ValueError):
            action(args)


def test_diff_and_duplicate_approvals(tmp_path, entry):
    """Duplicates fail closed and a stale installation is distinct from a local edit."""
    with pytest.raises(ValueError):
        SkillCatalog(manifest(tmp_path, entry, entry))
    catalog = SkillCatalog(manifest(tmp_path, entry))
    other = {"example": "a" * 64}
    before = {"example": entry["digest"]}
    result = catalog.diff(Diff(set_id=catalog.set_id, local=other, baseline=before))
    assert result["different"] == result["modified"] == ["example"]
    assert catalog.diff(Diff(set_id=catalog.set_id, local=other))["modified"] == []
    assert catalog.diff(Diff(set_id=catalog.set_id, local={}))["missing"] == ["example"]
    with pytest.raises(ValueError):
        catalog.diff(Diff(set_id="0" * 64, local=other))
    with pytest.raises(ValueError):
        Resolve(scope="other")


def test_ambiguous_manifest(tmp_path):
    """A duplicate JSON key cannot silently change the approval domain."""
    path = manifest(tmp_path)
    path.write_text('{"scope":"one","scope":"two","packages":[]}')
    with pytest.raises(ValueError):
        SkillCatalog(path)
