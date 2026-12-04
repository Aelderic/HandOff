"""Check file capture using real Git discovery and retained content objects.

Cover starting edits, capture exclusions, input identity and unsupported files
without relying on mocked Git output.
"""

from __future__ import annotations

import errno
import os
import subprocess
from pathlib import Path

import pytest

import handoff.infrastructure.snapshots as snapshots
from handoff.domain.errors import StorageUnavailable, UnsupportedInput, WorkspaceChanged
from handoff.infrastructure.git import Checkout, register
from handoff.infrastructure.snapshots import DEFAULT_POLICY, ObjectStore, capture_snapshot


def git(root: Path, *args: str) -> str:
    """Run real Git commands so capture tests exercise discovery rather than mocked output."""
    completed = subprocess.run(
        ["git", "-C", str(root), *args],
        check=True,
        capture_output=True,
        text=True,
    )
    return completed.stdout.strip()


@pytest.fixture
def repo(tmp_path: Path) -> tuple[Checkout, ObjectStore]:
    """Pair an empty registered checkout with an object store outside its working files."""
    root = tmp_path / "repo"
    root.mkdir()
    git(root, "init", "-b", "main")
    git(root, "config", "user.name", "HandOff Tests")
    git(root, "config", "user.email", "handoff-tests@example.invalid")
    return register(root), ObjectStore(tmp_path / "objects")


def entries(snapshot: dict) -> dict:
    """Index a snapshot by path to make comparisons independent of entry order."""
    return {file["path"]: file for file in snapshot["files"]}


def test_dirty_baseline_survives_later_commit_and_objects_are_independent(
    repo: tuple[Checkout, ObjectStore], tmp_path: Path
) -> None:
    # Capture the pre-task dirty contents, then commit a later edit. Git becoming
    # clean must not replace those retained starting bytes.
    checkout, objects = repo
    file = checkout.root / "source.py"
    file.write_bytes(b"original\r\n")
    git(checkout.root, "add", ".")
    git(checkout.root, "commit", "-m", "initial")
    file.write_bytes(b"already dirty\r\n")
    baseline = capture_snapshot(checkout, objects)
    original = entries(baseline)["source.py"]["sha256"]
    file.write_bytes(b"task change\r\n")
    git(checkout.root, "add", ".")
    git(checkout.root, "commit", "-m", "task")
    current = capture_snapshot(checkout, objects)
    assert objects.get(original) == b"already dirty\r\n"
    assert entries(current)["source.py"]["sha256"] != original
    assert git(checkout.root, "status", "--porcelain") == ""
    objects.materialize(baseline, tmp_path / "copy")
    (tmp_path / "copy/source.py").write_bytes(b"run changed its writable copy")
    assert objects.get(original) == b"already dirty\r\n"


def test_baseline_paths_remain_observed_after_new_gitignore(
    repo: tuple[Checkout, ObjectStore],
) -> None:
    checkout, objects = repo
    (checkout.root / "notes.txt").write_text("baseline")
    baseline = capture_snapshot(checkout, objects)
    (checkout.root / ".gitignore").write_text("notes.txt\n")
    (checkout.root / "notes.txt").write_text("changed while now ignored")
    current = capture_snapshot(checkout, objects, baseline_paths=list(entries(baseline)))
    assert "notes.txt" not in checkout.paths()
    assert "notes.txt" in entries(current)
    assert entries(current)["notes.txt"]["sha256"] != entries(baseline)["notes.txt"]["sha256"]


def test_policy_exclusion_is_unobserved_not_a_disappearing_input(
    repo: tuple[Checkout, ObjectStore],
) -> None:
    # A changed capture boundary leaves this path unknown, not proven deleted.
    checkout, objects = repo
    (checkout.root / "notes.txt").write_text("baseline")
    baseline = capture_snapshot(checkout, objects)
    policy = {
        **DEFAULT_POLICY,
        "exclude_patterns": [*DEFAULT_POLICY["exclude_patterns"], "notes.txt"],
    }
    current = capture_snapshot(
        checkout, objects, policy=policy, baseline_paths=list(entries(baseline))
    )
    assert current["unobserved"] == ["notes.txt"]
    assert "notes.txt" not in entries(current)
    assert current["capture_policy_digest"] != baseline["capture_policy_digest"]


def test_digest_excludes_observation_metadata_but_includes_kind_and_mode(
    repo: tuple[Checkout, ObjectStore],
) -> None:
    # Capture time describes an observation; executable flags and capture kind
    # change the identity of the inputs being represented.
    checkout, objects = repo
    file = checkout.root / "script.py"
    file.write_text("print('same')\n")
    first = capture_snapshot(checkout, objects)
    second = capture_snapshot(checkout, objects)
    assert first["snapshot_id"] == second["snapshot_id"]
    assert first["metadata"]["captured_at"] != second["metadata"]["captured_at"]
    if os.name == "nt":
        # NTFS does not expose a POSIX execute bit. Capture kind still changes identity.
        assert (
            capture_snapshot(checkout, objects, kind="brief_inputs")["snapshot_id"]
            != first["snapshot_id"]
        )
        return
    file.chmod(0o755)
    executable = capture_snapshot(checkout, objects)
    assert executable["snapshot_id"] != first["snapshot_id"]
    assert entries(executable)["script.py"]["executable"] is True
    assert entries(executable)["script.py"]["sha256"] == entries(first)["script.py"]["sha256"]
    assert (
        capture_snapshot(checkout, objects, kind="brief_inputs")["snapshot_id"]
        != first["snapshot_id"]
    )


def test_unborn_detached_and_linked_worktree_registration(
    repo: tuple[Checkout, ObjectStore], tmp_path: Path
) -> None:
    checkout, objects = repo
    unborn = capture_snapshot(checkout, objects)
    assert unborn["metadata"]["head"] is None
    (checkout.root / "file").write_text("content")
    git(checkout.root, "add", ".")
    git(checkout.root, "commit", "-m", "initial")
    git(checkout.root, "checkout", "--detach")
    detached = capture_snapshot(checkout, objects)
    assert detached["metadata"]["branch"] is None
    worktree_root = tmp_path / "linked"
    git(checkout.root, "worktree", "add", "-b", "linked", str(worktree_root))
    linked = register(worktree_root)
    assert (worktree_root / ".git").is_file()
    assert linked.identity != checkout.identity
    assert linked.git_dir != checkout.git_dir
    assert (
        entries(capture_snapshot(linked, objects))["file"]["sha256"]
        == entries(detached)["file"]["sha256"]
    )


@pytest.mark.skipif(os.name == "nt", reason="Windows filenames cannot include line breaks")
def test_newline_and_space_filenames_roundtrip(repo: tuple[Checkout, ObjectStore]) -> None:
    checkout, objects = repo
    name = "with space\nand newline.txt"
    (checkout.root / name).write_bytes(b"exact\r\nbytes")
    snapshot = capture_snapshot(checkout, objects)
    assert list(entries(snapshot)) == [name]
    assert objects.get(entries(snapshot)[name]["sha256"]) == b"exact\r\nbytes"


def test_symlink_inputs_and_parent_symlinks_are_rejected(
    repo: tuple[Checkout, ObjectStore], tmp_path: Path
) -> None:
    checkout, objects = repo
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "file").write_text("outside")
    (checkout.root / "link").symlink_to(outside, target_is_directory=True)
    with pytest.raises(UnsupportedInput, match="Symlinks"):
        capture_snapshot(checkout, objects)
    (checkout.root / "link").unlink()
    tracked = checkout.root / "parent"
    tracked.mkdir()
    (tracked / "file").write_text("inside")
    git(checkout.root, "add", ".")
    (tracked / "file").unlink()
    tracked.rmdir()
    tracked.symlink_to(outside, target_is_directory=True)
    with pytest.raises(UnsupportedInput, match="Symlinks"):
        capture_snapshot(checkout, objects)


def test_excluded_tracked_symlink_is_outside_declared_input_set(
    repo: tuple[Checkout, ObjectStore], tmp_path: Path
) -> None:
    checkout, objects = repo
    environment = checkout.root / ".venv"
    environment.mkdir()
    (environment / "python").symlink_to(tmp_path / "external-python")
    git(checkout.root, "add", "--force", ".venv/python")
    snapshot = capture_snapshot(checkout, objects)
    assert not snapshot["files"]


def test_submodule_is_unsupported_even_when_not_materialised(
    repo: tuple[Checkout, ObjectStore],
) -> None:
    checkout, objects = repo
    (checkout.root / "file").write_text("initial")
    git(checkout.root, "add", ".")
    git(checkout.root, "commit", "-m", "initial")
    head = git(checkout.root, "rev-parse", "HEAD")
    git(checkout.root, "update-index", "--add", "--cacheinfo", f"160000,{head},vendor")
    assert not (checkout.root / "vendor").exists()
    with pytest.raises(UnsupportedInput, match="[Ss]ubmodules"):
        capture_snapshot(checkout, objects)


@pytest.mark.parametrize(
    "bounds",
    [
        {"max_file_bytes": 2},
        {"max_total_bytes": 4},
        {"max_files": 1},
    ],
)
def test_capture_limits_fail_explicitly(repo: tuple[Checkout, ObjectStore], bounds: dict) -> None:
    checkout, objects = repo
    (checkout.root / "one").write_bytes(b"abc")
    (checkout.root / "two").write_bytes(b"def")
    with pytest.raises(UnsupportedInput, match="limit"):
        capture_snapshot(checkout, objects, policy={**DEFAULT_POLICY, **bounds})


def test_unstable_capture_has_no_successful_manifest(
    repo: tuple[Checkout, ObjectStore], monkeypatch: pytest.MonkeyPatch
) -> None:
    checkout, objects = repo
    file = checkout.root / "moving.txt"
    file.write_text("a")
    original_read = snapshots.read_regular
    calls = 0

    def racing_read(root: Path, relative: str, maximum: int) -> tuple[bytes, bool] | None:
        nonlocal calls
        result = original_read(root, relative, maximum)
        calls += 1
        file.write_text("a" if calls % 2 == 0 else "b")
        return result

    # Force each repeated scan to see different bytes; three attempts mean six
    # scans and must end in an explicit retry error, not an accepted inventory.
    monkeypatch.setattr(snapshots, "read_regular", racing_read)
    with pytest.raises(WorkspaceChanged):
        capture_snapshot(checkout, objects, attempts=3)
    assert calls == 6


def test_corrupt_object_fails(repo: tuple[Checkout, ObjectStore]) -> None:
    checkout, objects = repo
    key = objects.put(b"immutable")
    object_path = objects.root / key[:2] / key[2:]
    object_path.chmod(0o600)
    object_path.write_bytes(b"corrupt")
    with pytest.raises(StorageUnavailable, match="changed"):
        objects.get(key)


@pytest.mark.skipif(os.name == "nt", reason="Windows filenames use Unicode, not POSIX byte names")
def test_non_utf8_filename_is_rejected_when_filesystem_supports_it(
    repo: tuple[Checkout, ObjectStore],
) -> None:
    checkout, objects = repo
    bad_name = os.fsencode(checkout.root) + b"/bad-\xff"
    try:
        fd = os.open(bad_name, os.O_WRONLY | os.O_CREAT, 0o600)
    except (OSError, UnicodeError) as exc:
        expected_errnos = {errno.EACCES, errno.EPERM, errno.EILSEQ}
        if isinstance(exc, OSError) and exc.errno not in expected_errnos:
            raise
        pytest.skip("This filesystem rejects non-UTF8 names before Git can observe them")
    os.close(fd)
    with pytest.raises(UnsupportedInput, match="not UTF-8"):
        capture_snapshot(checkout, objects)


@pytest.mark.parametrize(
    "relative",
    [
        ".aws/private\nkey",
        ".venv/bin/python\ncopy",
        "nested\nfolder/node_modules/cache.js",
        "nested\nfolder/__pycache__/module.pyc",
    ],
)
@pytest.mark.skipif(os.name == "nt", reason="Windows filenames cannot include line breaks")
def test_capture_exclusions_cannot_be_bypassed_by_newline_filenames(
    repo: tuple[Checkout, ObjectStore], relative: str
) -> None:
    checkout, objects = repo
    file = checkout.root / relative
    file.parent.mkdir(parents=True, exist_ok=True)
    file.write_bytes(b"generated fixture content outside the capture boundary")
    git(checkout.root, "add", "--force", relative)
    assert capture_snapshot(checkout, objects)["files"] == []
    assert list(objects.root.iterdir()) == []


@pytest.mark.skipif(os.name != "nt", reason="Windows path rules")
@pytest.mark.parametrize("name", ["C:outside", "a\\b", "data:stream", "CON", "dir./file", "end "])
def test_capture_rejects_nonportable_windows_components(tmp_path: Path, name: str) -> None:
    from handoff.infrastructure.git import safe_path

    with pytest.raises(UnsupportedInput):
        safe_path(tmp_path, name)


@pytest.mark.skipif(os.name != "nt", reason="Windows derives execute flags from file extensions")
def test_capture_preserves_windows_command_file_mode(repo: tuple[Checkout, ObjectStore]) -> None:
    checkout, objects = repo
    path = checkout.root / "build.cmd"
    path.write_bytes(b"@echo off\r\n")
    snapshot = capture_snapshot(checkout, objects)
    assert entries(snapshot)["build.cmd"]["executable"] == bool(path.lstat().st_mode & 0o111)
