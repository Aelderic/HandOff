"""Merge checkout hooks and track ownership separately in private HandOff storage."""

from __future__ import annotations

import difflib
import json
import os
import stat
import tempfile
import time
import tomllib
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from handoff.domain.errors import SaveConflict, StorageUnavailable, UnsupportedInput
from handoff.infrastructure.common import digest, fingerprint, is_link
from handoff.infrastructure.git import Checkout, safe_path
from handoff.infrastructure.hook_definitions import (
    SETTINGS_PATHS,
    Agent,
    legacy_entries,
    native_entries,
)
from handoff.infrastructure.locking import try_lock, unlock


def _contents(path: Path) -> bytes | None:
    if is_link(path) or (path.exists() and not path.is_file()):
        raise UnsupportedInput(f"Integration settings must be a regular file: {path.name}")
    try:
        with path.open("rb") as stream:
            raw = stream.read(1_048_577)
    except FileNotFoundError:
        return None
    if len(raw) > 1_048_576:
        raise UnsupportedInput("Integration settings exceed the supported size limit.")
    return raw


def _read_json(path: Path) -> tuple[dict[str, Any], bytes | None]:
    raw = _contents(path)
    if raw is None:
        return {}, None
    try:
        data = json.loads(raw)
    except (ValueError, UnicodeError) as exc:
        raise SaveConflict(f"Repair invalid JSON in {path.name} before updating hooks.") from exc
    if not isinstance(data, dict):
        raise SaveConflict(f"Existing {path.name} must be a JSON object.")
    return data, raw


def _encode(data: dict[str, Any]) -> bytes:
    return (json.dumps(data, indent=2, ensure_ascii=False) + "\n").encode()


def _replace(path: Path, raw: bytes | None, expected: bytes | None) -> None:
    """Compare original bytes immediately before replacing an unrelated editor's file."""
    if _contents(path) != expected:
        raise SaveConflict(f"{path.name} changed while preparing the integration update.")
    if raw == expected:
        return
    if raw is None:
        path.unlink()
        return
    if len(raw) > 1_048_576:
        raise UnsupportedInput("Updated integration settings exceed the supported size limit.")
    path.parent.mkdir(parents=True, exist_ok=True)
    handle, name = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    try:
        with os.fdopen(handle, "wb") as output:
            output.write(raw)
            output.flush()
            os.fsync(output.fileno())
        if expected is not None:
            os.chmod(name, stat.S_IMODE(path.stat().st_mode))
        if _contents(path) != expected:
            raise SaveConflict(f"{path.name} changed before the integration update could be saved.")
        os.replace(name, path)
    finally:
        Path(name).unlink(missing_ok=True)


@contextmanager
def _locked(state_dir: Path, timeout: float = 5) -> Iterator[None]:
    """Coordinate HandOff installers with a bounded, process-wide file lock."""
    state_dir.mkdir(parents=True, exist_ok=True)
    with (state_dir / "integration.lock").open("a+b") as handle:
        deadline = time.monotonic() + timeout
        while True:
            try:
                try_lock(handle.fileno())
                break
            except BlockingIOError:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise StorageUnavailable(
                        "Another HandOff installer holds this checkout's integration lock."
                    ) from None
                time.sleep(min(0.02, remaining))
        try:
            yield
        finally:
            unlock(handle.fileno())


def _manifest_path(state_dir: Path, agent: Agent | None) -> Path:
    return state_dir / (f"integration-{agent.value}.json" if agent else "integration-install.json")


@contextmanager
def checkout_install_lock(git_dir: Path) -> Iterator[None]:
    """Serialize native setup even when two installers request different private stores."""
    with _locked(git_dir / "handoff"):
        yield


def owns_agent_hooks(root: Path, state_dir: Path, agent: Agent) -> bool:
    manifest_path = _manifest_path(state_dir, agent)
    if not manifest_path.exists():
        return False
    _, raw = _read_json(safe_path(root, SETTINGS_PATHS[agent]))
    with _locked(state_dir):
        manifest, _ = _manifest(manifest_path, raw)
    return bool(manifest.get("owned"))


def agent_settings_root(checkout: Checkout, agent: Agent) -> Path:
    """Codex loads project hooks from the main checkout in standard linked worktrees."""
    if agent is Agent.codex and (checkout.git_dir / "commondir").is_file():
        main_record = checkout.git("worktree", "list", "--porcelain", "-z").split(b"\0\0", 1)[0]
        fields = main_record.split(b"\0")
        main = Path(os.fsdecode(fields[0].removeprefix(b"worktree "))).resolve()
        # Codex redirects hooks only when the primary checkout owns the parent
        # of the common Git directory (usually <main>/.git/worktrees/<id>).
        common_dir = Path(
            os.fsdecode(checkout.git("rev-parse", "--git-common-dir").removesuffix(b"\n"))
        )
        if b"bare" not in fields and (checkout.root / common_dir).resolve().parent == main:
            return main
    return checkout.root


def _hook_groups(settings: dict[str, Any]) -> dict[str, Any]:
    hooks = settings.get("hooks", {})
    if not isinstance(hooks, dict):
        raise SaveConflict("Existing hooks must be an object.")
    return hooks


def _codex_inline_hooks(root: Path) -> dict[str, Any]:
    path = safe_path(root, ".codex/config.toml")
    raw = _contents(path)
    if raw is None:
        return {}
    try:
        return _hook_groups(tomllib.loads(raw.decode("utf-8")))
    except (ValueError, UnicodeError) as exc:
        raise SaveConflict(
            "Repair invalid TOML in .codex/config.toml before configuring hooks."
        ) from exc


def _hook_sources(root: Path, agent: Agent) -> list[dict[str, Any]]:
    settings, _ = _read_json(safe_path(root, SETTINGS_PATHS[agent]))
    sources = [_hook_groups(settings)]
    if agent is Agent.codex:
        sources.append(_codex_inline_hooks(root))
    return sources


def _contains(hooks: dict[str, Any], event: str, entry: dict[str, Any]) -> bool:
    groups = hooks.get(event, [])
    if not isinstance(groups, list):
        raise SaveConflict(f"Existing {event} hooks must be an array.")
    return entry in groups


def has_agent_hooks(root: Path, agent: Agent) -> bool:
    """Shared hooks can remain after an uninstall removes all locally owned entries."""
    sources = _hook_sources(root, agent)
    return any(
        _contains(hooks, event, entry)
        for guarded in (False, True)
        for event, entry in native_entries(agent, guarded).items()
        for hooks in sources
    )


def agent_configuration(checkout: Checkout, agent: Agent) -> dict[str, Any]:
    """Report project declarations. Only the host can identify approved, running hooks."""
    status: dict[str, Any] = {"configured": False}
    try:
        root = agent_settings_root(checkout, agent)
        status["settings_path"] = str(root / SETTINGS_PATHS[agent])
        sources = _hook_sources(root, agent)
        for guard in (True, False):
            if all(
                any(_contains(hooks, event, entry) for hooks in sources)
                for event, entry in native_entries(agent, guard).items()
            ):
                status.update(configured=True, guard=guard)
                break
    except (OSError, SaveConflict, UnsupportedInput) as exc:
        status["configuration_error"] = str(exc)
    return status


def _checksum(raw: bytes | None) -> str | None:
    return None if raw is None else digest(raw)


def _manifest(path: Path, settings_raw: bytes | None) -> tuple[dict[str, Any], bytes | None]:
    """Recover either side of an interrupted two-file update without storing user settings."""
    data, raw = _read_json(path)
    pending = data.pop("pending", None)
    if pending is not None:
        if (
            not isinstance(pending, dict)
            or not {"before", "after", "manifest"} <= pending.keys()
            or not isinstance(pending["manifest"], dict)
        ):
            raise SaveConflict(f"Repair the invalid ownership record in {path.name}.")
        checksum = _checksum(settings_raw)
        if checksum == pending["after"]:
            data = pending["manifest"]
        elif checksum != pending["before"]:
            raise SaveConflict(f"Settings changed during an interrupted update. Inspect {path}.")
        restored = _encode(data)
        _replace(path, restored, raw)
        raw = restored
    owned = data.get("owned", [])
    if not isinstance(owned, list) or any(
        not isinstance(item, dict)
        or not isinstance(item.get("event"), str)
        or not isinstance(item.get("entry"), dict)
        or not isinstance(item.get("index"), int)
        or item["index"] < 0
        or fingerprint(item["entry"]) != item.get("installed_sha256")
        for item in owned
    ):
        raise SaveConflict(f"Repair the invalid hook ownership entries in {path.name}.")
    return data, raw


def _diff(expected: Any, actual: Any) -> str:
    before = json.dumps(expected, indent=2, sort_keys=True).splitlines(keepends=True)
    after = json.dumps(actual, indent=2, sort_keys=True).splitlines(keepends=True)
    return "".join(difflib.unified_diff(before, after, fromfile="installed", tofile="current"))


def _merge(
    hooks: dict[str, Any],
    desired: dict[str, Any],
    previous: list[dict[str, Any]],
    existing_events: list[str],
) -> tuple[list[dict[str, Any]], list[str], list[str], list[dict[str, Any]]]:
    owned = {item["event"]: item for item in previous}
    retained, manual, added, removed = [], [], [], []
    for event in dict.fromkeys([*desired, *owned]):
        entry = desired.get(event)
        groups = hooks.get(event, [])
        if not isinstance(groups, list):
            raise SaveConflict(f"Existing {event} hooks must be an array.")
        old = owned.get(event)
        if old:
            if old["entry"] not in groups:
                index = old["index"]
                actual = groups[index] if index < len(groups) else None
                if entry is None and actual is None:
                    # The entry was already removed and no replacement needs review.
                    continue
                manual.append(
                    {
                        "event": event,
                        "reason": "Owned hook was edited or removed.",
                        "diff": _diff(old["entry"], actual),
                    }
                )
                retained.append(old)
                continue
            index = groups.index(old["entry"])
            if entry is None:
                groups.pop(index)
                removed.append(event)
                if not groups and event not in existing_events:
                    hooks.pop(event)
                continue
            groups[index] = entry
        elif entry in groups:
            # An identical hook from another checkout or installer belongs to its author.
            continue
        else:
            index = len(groups)
            hooks.setdefault(event, []).append(entry)
            added.append(event)
        retained.append(
            {"event": event, "index": index, "entry": entry, "installed_sha256": fingerprint(entry)}
        )
    return retained, added, removed, manual


def _check_claude_mode(
    root: Path, state_dir: Path, agent: Agent | None, hooks: dict[str, Any], raw: bytes | None
) -> None:
    """The task-based and native Claude modes share the same settings file."""
    other = None if agent is Agent.claude else Agent.claude
    alternate, _ = _manifest(_manifest_path(state_dir, other), raw)
    alternate_start = (
        legacy_entries(root, state_dir) if other is None else native_entries(other, False)
    )["SessionStart"]
    if alternate.get("owned") or (
        isinstance(hooks.get("SessionStart"), list) and alternate_start in hooks["SessionStart"]
    ):
        command = "handoff uninstall" if other is None else "handoff agent uninstall claude"
        raise SaveConflict(
            f"Remove the existing Claude hook mode first. Owned hooks can be removed with '{command}'."
        )


def _check_guard_mode(
    agent: Agent, hooks: dict[str, Any], desired: dict[str, Any], owned: list[dict[str, Any]]
) -> None:
    # Shared settings can come from another checkout, without a manifest.
    # Do not layer a conflicting guard mode onto those independent entries.
    for mode in (False, True):
        for event, candidate in native_entries(agent, mode).items():
            groups = hooks.get(event, [])
            if (
                candidate != desired.get(event)
                and isinstance(groups, list)
                and candidate in groups
                and not any(item["entry"] == candidate for item in owned)
            ):
                raise SaveConflict(
                    f"Update or remove the independently installed {event} hook before switching guard mode."
                )


def _save_update(
    settings_path: Path,
    raw: bytes | None,
    new_raw: bytes | None,
    manifest_path: Path,
    manifest_raw: bytes | None,
    next_manifest: dict[str, Any],
) -> None:
    """Record ownership together with the settings change, including across crashes."""
    if new_raw != raw:
        pending = {"before": _checksum(raw), "after": _checksum(new_raw), "manifest": next_manifest}
        previous = json.loads(manifest_raw) if manifest_raw is not None else {}
        prepared = _encode({**previous, "pending": pending})
        _replace(manifest_path, prepared, manifest_raw)
        try:
            _replace(settings_path, new_raw, raw)
        except (OSError, SaveConflict, UnsupportedInput):
            # The settings replacement did not commit. Let the next invocation
            # merge the latest external edit using the previous ownership record.
            _replace(manifest_path, manifest_raw, prepared)
            raise
        manifest_raw = prepared
    _replace(manifest_path, _encode(next_manifest), manifest_raw)


def _change(
    root: Path,
    state_dir: Path,
    agent: Agent | None,
    desired: dict[str, Any] | None,
    before_enable: Callable[[], None] | None = None,
) -> dict[str, Any]:
    settings_path = safe_path(root, SETTINGS_PATHS[agent or Agent.claude])
    manifest_path = _manifest_path(state_dir, agent)
    settings, raw = _read_json(settings_path)
    manifest, manifest_raw = _manifest(manifest_path, raw)
    hooks = _hook_groups(settings)
    if desired is not None and agent is not None:
        _check_guard_mode(agent, hooks, desired, manifest.get("owned", []))
    if desired is not None and agent is Agent.codex:
        # Codex combines inline TOML and JSON declarations. Reuse independent
        # inline entries without copying or claiming the user's TOML settings.
        inline = _codex_inline_hooks(root)
        _check_guard_mode(agent, inline, desired, [])
        desired = {
            event: entry for event, entry in desired.items() if not _contains(inline, event, entry)
        }
    if desired is not None and agent in (None, Agent.claude):
        _check_claude_mode(root, state_dir, agent, hooks, raw)
    if (
        agent is Agent.copilot
        and "version" in settings
        and (type(settings["version"]) is not int or settings["version"] != 1)
    ):
        raise SaveConflict("Copilot hooks require version 1. Existing settings were preserved.")

    if desired is None and not manifest.get("owned"):
        return {"removed": [], "manual_review": [], "history_preserved": True}
    # Save only the shape of the containers we modify. This restores preexisting
    # empty events and avoids leaving generated configuration behind on uninstall.
    original = manifest.get("original") if manifest.get("owned") else None
    if original is None:
        original = {
            "file": raw is not None,
            "hooks": "hooks" in settings,
            "version": "version" in settings,
            "events": list(hooks) if not manifest.get("owned") else [],
        }
    previous_bytes = _encode(settings)
    retained, added, removed, manual = _merge(
        hooks, desired or {}, manifest.get("owned", []), original["events"]
    )
    if hooks:
        settings["hooks"] = hooks
    elif not original["hooks"]:
        settings.pop("hooks", None)
    if agent is Agent.copilot:
        if hooks and (desired is not None or retained or not original["file"]):
            settings["version"] = 1
        elif not original["version"]:
            settings.pop("version", None)

    updated = _encode(settings)
    # Avoid rewriting a user's formatting on repeated installs and no-op removals.
    new_raw = raw if updated == previous_bytes else updated
    if not settings and not original["file"] and desired is None:
        new_raw = None
    next_manifest = {
        "schema_version": 1,
        "settings_path": str(settings_path),
        "original": original,
        "installed": desired is not None and not manual,
        "owned": retained,
    }
    if before_enable is not None:
        before_enable()
    _save_update(settings_path, raw, new_raw, manifest_path, manifest_raw, next_manifest)
    if desired is None:
        return {"removed": removed, "manual_review": manual, "history_preserved": True}
    return {
        "installed": not manual,
        "settings_path": str(settings_path),
        "added": added,
        "manual_review": manual,
    }


def install(
    root: Path,
    state_dir: Path,
    *,
    agent: Agent | None = None,
    guard: bool = False,
    before_enable: Callable[[], None] | None = None,
) -> dict[str, Any]:
    """Install native agent hooks or the existing task-based Claude integration."""
    root, state_dir = Path(root).resolve(), Path(state_dir).resolve()
    entries = native_entries(agent, guard) if agent else legacy_entries(root, state_dir)
    with _locked(state_dir):
        return _change(root, state_dir, agent, entries, before_enable)


def uninstall(root: Path, state_dir: Path, *, agent: Agent | None = None) -> dict[str, Any]:
    """Remove matching, owned hooks; preserve user edits and personal history."""
    with _locked(state_dir):
        return _change(Path(root).resolve(), state_dir, agent, None)
