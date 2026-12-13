"""Contract checks for the folder scanner and inventory command data."""

import json
import os
from pathlib import Path

import pytest

from gateway import skill_packages as packages
from gateway.skill_packages import PackageError, inventory, scan_package


def make_package(root: Path, name: str = "sample") -> Path:
    """Create an ordinary portable skill with a multiline description and data resource."""
    directory = root / name
    (directory / "references").mkdir(parents=True)
    (directory / "SKILL.md").write_bytes(
        f"---\nname: {name}\ndescription: >-\n  Handle\n  a task\nmetadata:\n  version: '2.0'\n---\nprivate".encode()
    )
    (directory / "references" / "data.bin").write_bytes(b"\x00\xff")
    return directory


def test_invalid_yaml_escape_is_local_to_one_package(tmp_path):
    """A bad Unicode escape must not discard other packages in the same root."""
    make_package(tmp_path, "good")
    broken = make_package(tmp_path, "bad")
    (broken / "SKILL.md").write_bytes(b'---\nname: bad\ndescription: "\\U00110000"\n---\n')
    report = inventory({"client": tmp_path})
    assert [row["status"] for row in report["skills"]] == ["invalid", "matching"]
    assert report["errors"][0]["error"] == "Invalid SKILL.md frontmatter"


def test_snapshot_covers_all_names_and_bytes_without_running_scripts(tmp_path):
    """Directory order, timestamps and absolute locations cannot affect a package identity."""
    first = make_package(tmp_path / "left")
    script = first / "read.py"
    script.write_bytes(b"raise SystemExit(1)")
    other = tmp_path / "right" / "sample"
    other.mkdir(parents=True)
    (other / "read.py").write_bytes(script.read_bytes())
    make_package(other.parent)
    snapshot = scan_package(first)
    assert (snapshot.name, snapshot.description, snapshot.version) == ("sample", "Handle a task", "2.0")
    assert snapshot.files["references/data.bin"] == b"\x00\xff"
    assert len(snapshot.digest) == 64
    assert snapshot.digest == scan_package(other).digest

    other_data = other / "references" / "data.bin"
    other_data.write_bytes(b"\x00\xfe")
    changed = scan_package(other)
    assert changed.digest != snapshot.digest
    other_data.rename(other / "data.bin")
    assert scan_package(other).digest not in {snapshot.digest, changed.digest}
    assert changed.files["references/data.bin"] == b"\x00\xfe"


@pytest.mark.parametrize("header", [
    "name: wrong\ndescription: private",
    "name: sample\ndescription: [private",
    "name: sample\nname: sample\ndescription: private",
    "name: sample\ndescription: !!python/object/apply:private []",
    "name: sample\ndescription: x\nmetadata: [private]",
    "name: sample\ndescription: ''",
    "name: sample\ndescription: x\n# private" + "x" * 16384,
])
def test_bad_metadata_has_a_sanitized_error(tmp_path, header):
    """Neither a malformed value nor the source directory escapes through an exception."""
    directory = make_package(tmp_path)
    (directory / "SKILL.md").write_bytes(f"---\n{header}\n---\n".encode())
    with pytest.raises(PackageError) as error:
        scan_package(directory)
    assert "private" not in str(error.value)
    assert str(tmp_path) not in str(error.value)


@pytest.mark.parametrize("link", ["root", "file", "directory", "hardlink"])
def test_scanner_rejects_indirection(tmp_path, link):
    """Never use another package's files via links, including directory links."""
    directory = make_package(tmp_path)
    foreign = make_package(tmp_path / "other")
    if link == "root":
        alias = tmp_path / "alias" / "sample"
        alias.parent.mkdir()
        alias.symlink_to(directory, target_is_directory=True)
        directory = alias
    elif link == "directory":
        (directory / "docs").symlink_to(foreign, target_is_directory=True)
    elif link == "file":
        (directory / "outside").symlink_to(foreign / "SKILL.md")
    else:
        (directory / "outside").hardlink_to(foreign / "SKILL.md")
    with pytest.raises(PackageError):
        scan_package(directory)


@pytest.mark.skipif(os.name != "posix", reason="POSIX special files and non-portable paths")
@pytest.mark.parametrize("name", ["name\\other", "con.txt", ".env", "trailing.", "fifo"])
def test_nonportable_entries_fail_closed(tmp_path, name):
    """Reject alternate path syntax and non-regular files before attempting to open."""
    directory = make_package(tmp_path)
    if name == "fifo":
        os.mkfifo(directory / name)
    else:
        (directory / name).touch()
    with pytest.raises(PackageError):
        scan_package(directory)


@pytest.mark.parametrize("limit,value", [
    ("MAX_FILE_BYTES", 10), ("MAX_PACKAGE_BYTES", 5), ("MAX_FILES", 1),
    ("MAX_ENTRIES", 2), ("MAX_DEPTH", 0), ("MAX_RESOURCE_PATH", 12),
])
def test_limits_reject_entire_package(tmp_path, monkeypatch, limit, value):
    """Partial snapshots must not be presented as complete packages."""
    monkeypatch.setattr(packages, limit, value)
    with pytest.raises(PackageError):
        scan_package(make_package(tmp_path))


def test_inventory_compares_all_clients_and_preserves_errors(tmp_path):
    """Different reference data is a conflict even when version and entrypoint match."""
    roots = {"cursor": tmp_path / "right", "codex": tmp_path / "left"}
    for root in roots.values():
        make_package(root, "same")
        make_package(root, "conflict")
        make_package(root, "bad")
        (root / ".system").mkdir()
        (root / "README.md").touch()
    make_package(roots["codex"], "unique")
    (roots["cursor"] / "conflict" / "references" / "data.bin").write_bytes(b"other")
    (roots["cursor"] / "bad" / "SKILL.md").write_bytes(b"private")
    result = inventory(roots)
    assert result["clients"] == ["codex", "cursor"]
    assert result["unavailable"] == []
    rows = {item["name"]: item for item in result["skills"]}
    assert {name: row["status"] for name, row in rows.items()} == {
        "same": "matching", "conflict": "conflict", "unique": "missing", "bad": "invalid",
    }
    assert rows["unique"]["missing"] == ["cursor"]
    assert rows["bad"]["invalid"] == ["cursor"]
    assert rows["bad"]["missing"] == []
    assert len(result["errors"]) == 1
    assert rows["same"]["copies"]["cursor"] == {
        "digest": scan_package(roots["cursor"] / "same").digest, "file_count": 2, "version": "2.0",
    }
    report = json.dumps(result)
    assert "private" not in report and "Handle a task" not in report and str(tmp_path) not in report


def test_unavailable_root_is_distinct_from_missing_package(tmp_path):
    """A failed root scan cannot prove absence or agreement."""
    make_package(tmp_path)
    result = inventory({"client": tmp_path, "offline": tmp_path / "absent"})
    assert result["unavailable"] == ["offline"]
    assert result["errors"][0]["client"] == "offline"
    assert result["skills"][0]["status"] == "invalid"
    assert result["skills"][0]["missing"] == []
