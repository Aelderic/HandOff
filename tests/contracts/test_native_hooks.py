"""Exercise the documented CLI hook envelopes without starting a coding agent."""

import io
import json
import shutil
import subprocess
from pathlib import Path
from typing import Any

import pytest

from handoff.adapters import guidance_cache, native_hooks
from handoff.adapters.codex_patch import patch_paths
from handoff.application.agent_guidance import Guidance, Rule


def sample_guidance(
    wording: str = "Keep project identifiers stable.", question: str = ""
) -> Guidance:
    return Guidance(
        (Rule("ids", "decisions/ids.md", wording),),
        question,
        snapshot_id="fixture",
        effective_ids=frozenset({"ids"}),
    )


RULE = sample_guidance().context
QUESTION = "Change the accepted decision in decisions/ids.md?"
EDIT = {
    "claude": ("Edit", "file_path"),
    "gemini": ("replace", "file_path"),
    "copilot": ("edit", "path"),
}


def event(provider: str, phase: str, cwd: Path, path: str = "src/model.py") -> dict[str, Any]:
    if provider == "copilot":
        base: dict[str, Any] = {"sessionId": "private-session", "timestamp": 42, "cwd": str(cwd)}
        if phase == "start":
            return {**base, "source": "startup", "initialPrompt": "private-prompt"}
        base.update(toolName="edit", toolArgs={"path": path, "new_str": "private-change"})
        if phase == "after":
            base["toolResult"] = {"resultType": "success", "textResultForLlm": "private-result"}
        return base
    if phase == "start":
        name = "SessionStart"
    elif provider == "claude":
        name = "PreToolUse"
    else:
        name = "AfterTool" if phase == "after" else "BeforeTool"
    base = {
        "session_id": "private-session",
        "cwd": str(cwd),
        "hook_event_name": name,
        "transcript_path": "/private-transcript",
    }
    if phase == "start":
        return {**base, "source": "startup"}
    tool, key = EDIT[provider]
    base.update(tool_name=tool, tool_input={key: path, "content": "private-change"})
    if phase == "after":
        base["tool_response"] = {"llmContent": "private-result"}
    return base


@pytest.fixture(autouse=True)
def private_cache(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    directory = tmp_path / "cache"
    monkeypatch.setattr(guidance_cache, "user_cache_path", lambda *args, **kwargs: directory)
    return directory


@pytest.fixture
def checkout(tmp_path: Path) -> Path:
    root = tmp_path / "project"
    root.mkdir()
    return root


def invoke(
    provider: str, phase: str, root: Path, payload: dict[str, Any], **kwargs: Any
) -> dict[str, Any]:
    output = io.StringIO()
    assert (
        native_hooks.run_native_hook(
            provider, phase, root, stdin=io.StringIO(json.dumps(payload)), stdout=output, **kwargs
        )
        == 0
    )
    return json.loads(output.getvalue())


@pytest.mark.parametrize(
    ("provider", "phase", "expected"),
    [
        (
            "claude",
            "start",
            {"hookSpecificOutput": {"hookEventName": "SessionStart", "additionalContext": RULE}},
        ),
        (
            "claude",
            "before",
            {"hookSpecificOutput": {"hookEventName": "PreToolUse", "additionalContext": RULE}},
        ),
        (
            "codex",
            "start",
            {"hookSpecificOutput": {"hookEventName": "SessionStart", "additionalContext": RULE}},
        ),
        ("gemini", "start", {"hookSpecificOutput": {"additionalContext": RULE}}),
        ("gemini", "after", {"hookSpecificOutput": {"additionalContext": RULE}}),
        ("copilot", "start", {"additionalContext": RULE}),
        ("copilot", "after", {"additionalContext": RULE}),
    ],
)
def test_host_context_envelope_and_relative_path(
    checkout: Path,
    monkeypatch: pytest.MonkeyPatch,
    provider: str,
    phase: str,
    expected: dict[str, Any],
) -> None:
    cwd = checkout / "lib"
    cwd.mkdir()
    storage = checkout.parent / "local"

    expected_provider = provider

    def lookup(root: Path, path: str | None, *, state_dir: Path | None, provider: str) -> Guidance:
        assert provider == expected_provider
        assert root == checkout.resolve() and state_dir == storage
        assert path == (None if phase == "start" else "lib/src/model.py")
        return sample_guidance()

    monkeypatch.setattr(native_hooks, "lookup_guidance", lookup)
    assert (
        invoke(provider, phase, checkout, event(provider, phase, cwd), state_dir=storage)
        == expected
    )


@pytest.mark.parametrize(
    ("provider", "expected"),
    [
        (
            "claude",
            {
                "hookSpecificOutput": {
                    "hookEventName": "PreToolUse",
                    "permissionDecision": "ask",
                    "permissionDecisionReason": QUESTION,
                }
            },
        ),
        ("copilot", {"permissionDecision": "ask", "permissionDecisionReason": QUESTION}),
        ("gemini", {"systemMessage": QUESTION}),
    ],
)
def test_guard_preserves_host_permission_flow_and_never_suppresses_questions(
    checkout: Path, monkeypatch: pytest.MonkeyPatch, provider: str, expected: dict[str, Any]
) -> None:
    monkeypatch.setattr(
        native_hooks, "lookup_guidance", lambda *args, **kwargs: Guidance(question=QUESTION)
    )
    payload = event(provider, "before", checkout, "decisions/ids.md")
    assert invoke(provider, "before", checkout, payload) == {}
    for _ in range(2):
        assert invoke(provider, "before", checkout, payload, guard=True) == expected


@pytest.mark.parametrize("provider", EDIT)
def test_unsupported_tools_unscoped_events_and_escaped_paths_skip_lookup(
    checkout: Path, monkeypatch: pytest.MonkeyPatch, provider: str
) -> None:
    phase = "before" if provider == "claude" else "after"
    monkeypatch.setattr(
        native_hooks, "lookup_guidance", lambda *args, **kwargs: pytest.fail("unexpected lookup")
    )
    payload = event(provider, phase, checkout)
    tool_key = "toolName" if provider == "copilot" else "tool_name"
    for tool in ("bash", "Read", "mcp__files__edit"):
        assert invoke(provider, phase, checkout, {**payload, tool_key: tool}) == {}
    for path in ("", "..", "../external.md", "bad\x00path"):
        assert invoke(provider, phase, checkout, event(provider, phase, checkout, path)) == {}
    assert invoke(provider, phase, checkout, {**payload, "cwd": str(checkout.parent)}) == {}
    assert invoke(provider, phase, checkout, {**payload, "cwd": "."}) == {}
    if provider == "claude":
        # Copilot's VS Code-compatible event may trigger a shared .claude/settings.local.json.
        del payload["transcript_path"]
        assert invoke(provider, phase, checkout, payload) == {}
    elif provider == "gemini":
        assert (
            invoke(provider, phase, checkout, {**payload, "mcp_context": {"server_name": "files"}})
            == {}
        )
        assert (
            invoke(provider, phase, checkout, {**payload, "tool_response": {"error": "failed"}})
            == {}
        )
    else:
        assert (
            invoke(provider, phase, checkout, {**payload, "toolResult": {"resultType": "failure"}})
            == {}
        )


def test_cache_tracks_changed_context_per_session_and_resets_after_clear(
    checkout: Path, private_cache: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    current = sample_guidance("first private rule")
    monkeypatch.setattr(
        native_hooks,
        "lookup_guidance",
        lambda root, path, **kwargs: current if path else Guidance(),
    )
    edit = event("copilot", "after", checkout)
    edit["toolArgs"] = json.dumps(edit["toolArgs"])
    assert invoke("copilot", "after", checkout, edit) == {"additionalContext": current.context}
    assert invoke("copilot", "after", checkout, edit) == {}
    assert invoke("copilot", "after", checkout, {**edit, "sessionId": "another"}) == {
        "additionalContext": current.context
    }
    current = sample_guidance("updated private rule")
    assert invoke("copilot", "after", checkout, edit) == {"additionalContext": current.context}
    assert invoke("copilot", "start", checkout, event("copilot", "start", checkout)) == {}
    assert invoke("copilot", "after", checkout, edit) == {"additionalContext": current.context}
    saved = (private_cache / "hooks" / "receipts.sqlite3").read_bytes()
    for sensitive in (
        str(checkout),
        "private-session",
        "private-change",
        "private-result",
        "src/model.py",
        current.rules[0].wording,
    ):
        assert sensitive.encode() not in saved


def test_unavailable_cache_and_failed_output_do_not_hide_future_advice(
    checkout: Path, private_cache: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(native_hooks, "lookup_guidance", lambda *args, **kwargs: sample_guidance())
    payload = event("copilot", "after", checkout)

    class BrokenOutput(io.StringIO):
        def flush(self) -> None:
            raise BrokenPipeError

    with pytest.raises(BrokenPipeError):
        native_hooks.run_native_hook(
            "copilot",
            "after",
            checkout,
            stdin=io.StringIO(json.dumps(payload)),
            stdout=BrokenOutput(),
        )
    assert invoke("copilot", "after", checkout, payload) == {"additionalContext": RULE}
    (private_cache / "blocked").touch()
    monkeypatch.setattr(
        guidance_cache, "user_cache_path", lambda *args, **kwargs: private_cache / "blocked"
    )
    for _ in range(2):
        assert invoke("copilot", "after", checkout, payload) == {"additionalContext": RULE}


def test_invalid_input_and_unavailable_guidance_fail_open_without_echoing_payload(
    checkout: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    def unavailable(*args: Any, **kwargs: Any) -> Guidance:
        raise OSError("private error")

    monkeypatch.setattr(native_hooks, "lookup_guidance", unavailable)
    for raw in (
        b"private prompt",
        b"[]",
        b"\xff",
        b" " * 1048577,
        json.dumps(event("copilot", "before", checkout, "decisions/ids.md")).encode(),
    ):
        output = io.StringIO()
        assert (
            native_hooks.run_native_hook(
                "copilot", "before", checkout, guard=True, stdin=io.BytesIO(raw), stdout=output
            )
            == 0
        )
        assert json.loads(output.getvalue()) == {}
    assert capsys.readouterr().err == ""


@pytest.mark.parametrize(
    ("provider", "session_field"), [("gemini", "session_id"), ("copilot", "sessionId")]
)
def test_compaction_silently_resets_only_the_current_session(
    checkout: Path, monkeypatch: pytest.MonkeyPatch, provider: str, session_field: str
) -> None:
    lookups = []

    def lookup(root: Path, path: str | None, **kwargs: Any) -> Guidance:
        lookups.append(path)
        return sample_guidance()

    monkeypatch.setattr(native_hooks, "lookup_guidance", lookup)
    edit = event(provider, "after", checkout)
    other = {**edit, session_field: "another-session"}
    assert invoke(provider, "after", checkout, edit)
    assert invoke(provider, "after", checkout, other)
    assert invoke(provider, "after", checkout, edit) == {}
    compact = {"cwd": str(checkout), session_field: edit[session_field], "trigger": "auto"}
    if provider == "gemini":
        compact["hook_event_name"] = "PreCompress"
    before = len(lookups)
    assert invoke(provider, "compact", checkout, compact) == {}
    assert len(lookups) == before
    assert invoke(provider, "after", checkout, other) == {}
    assert invoke(provider, "after", checkout, edit)


def test_unavailable_rules_during_claude_compaction_do_not_suppress_restored_guidance(
    checkout: Path,
) -> None:
    example = Path(__file__).resolve().parents[2] / "examples/customer-project"
    shutil.copytree(example, checkout, dirs_exist_ok=True)
    subprocess.run(["git", "init", "--quiet", str(checkout)], check=True)
    edit = event("claude", "before", checkout, "customer_app/importer.py")
    original = invoke("claude", "before", checkout, edit)
    assert (
        "Keep customer identifiers as strings."
        in original["hookSpecificOutput"]["additionalContext"]
    )
    assert invoke("claude", "before", checkout, edit) == {}

    record = checkout / "docs/decisions/customer-identifiers.md"
    accepted = record.read_bytes()
    record.write_text("An incomplete edit while the session compacts.")
    start = {**event("claude", "start", checkout), "source": "compact"}
    assert invoke("claude", "start", checkout, {**start, "cwd": str(checkout.parent)}) == {}
    record.write_bytes(accepted)
    assert invoke("claude", "before", checkout, edit) == {}

    record.write_text("An incomplete edit while the session compacts.")
    assert invoke("claude", "start", checkout, start) == {}
    record.write_bytes(accepted)
    assert invoke("claude", "before", checkout, edit) == original


@pytest.mark.parametrize("provider", ["gemini", "copilot"])
def test_guard_skips_decision_lookup_before_an_ordinary_code_edit(
    checkout: Path, monkeypatch: pytest.MonkeyPatch, provider: str
) -> None:
    monkeypatch.setattr(
        native_hooks, "lookup_guidance", lambda *args, **kwargs: pytest.fail("unexpected lookup")
    )
    payload = event(provider, "before", checkout, "src/model.py")
    assert invoke(provider, "before", checkout, payload, guard=True) == {}


def codex_patch(cwd: Path, command: str) -> dict[str, Any]:
    return {
        "session_id": "codex-private",
        "transcript_path": None,
        "turn_id": "turn-1",
        "tool_use_id": "call-1",
        "cwd": str(cwd),
        "hook_event_name": "PreToolUse",
        "tool_name": "apply_patch",
        "tool_input": {"command": command},
    }


def test_codex_patch_uses_all_local_headers_in_one_lookup(
    checkout: Path, monkeypatch: pytest.MonkeyPatch, private_cache: Path
) -> None:
    subprocess.run(["git", "init", "--quiet", str(checkout)], check=True)
    cwd = checkout / "nested"
    cwd.mkdir()
    source = checkout / "decisions" / "ids.md"
    command = "\r\n".join(
        (
            "*** Begin Patch",
            "*** Add File: café report.py",
            "+private replacement\u2028*** Delete File: fake.md",
            "+*** Update File: also-fake.md",
            "*** Update File: old.py",
            "*** Move to: moved.py",
            "@@",
            " *** Delete File: this-is-context.md",
            "-private old content",
            "+private new content",
            "*** End of File",
            f"*** Delete File: {source}",
            f"*** Delete File: {checkout.parent / 'external.md'}",
            "*** Delete File: wildcard?.md",
            "*** End Patch",
        )
    )
    calls = []

    def lookup(root: Path, paths: tuple[str, ...], **kwargs: Any) -> Guidance:
        calls.append(paths)
        return sample_guidance(question=QUESTION)

    monkeypatch.setattr(native_hooks, "lookup_guidance", lookup)
    payload = codex_patch(cwd, command)
    expected = {"hookSpecificOutput": {"hookEventName": "PreToolUse", "additionalContext": RULE}}
    assert invoke("codex", "before", checkout, payload) == expected
    assert calls == [
        ("nested/café report.py", "nested/old.py", "nested/moved.py", "decisions/ids.md")
    ]
    for _ in range(2):
        assert invoke("codex", "before", checkout, payload, guard=True) == {
            "systemMessage": QUESTION
        }
    compact = {**payload, "hook_event_name": "PostCompact", "trigger": "auto"}
    assert invoke("codex", "compact", checkout, compact) == {}
    assert len(calls) == 3
    assert invoke("codex", "before", checkout, payload, guard=True) == {
        **expected,
        "systemMessage": QUESTION,
    }
    saved = (private_cache / "hooks" / "receipts.sqlite3").read_bytes()
    assert b"private replacement" not in saved and b"decisions/ids.md" not in saved


def test_codex_does_not_infer_targets_from_shell_content_or_remote_patches(
    checkout: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        native_hooks, "lookup_guidance", lambda *args, **kwargs: pytest.fail("unexpected lookup")
    )
    patch = "*** Begin Patch\n*** Delete File: decisions/ids.md\n*** End Patch"
    for tool in ("Bash", "shell_command", "Edit", "mcp__files__apply_patch"):
        assert (
            invoke(
                "codex",
                "before",
                checkout,
                {**codex_patch(checkout, patch), "tool_name": tool},
                guard=True,
            )
            == {}
        )
    assert (
        invoke(
            "codex",
            "before",
            checkout,
            {**codex_patch(checkout, patch), "tool_target_is_remote": True},
        )
        == {}
    )
    many_paths = "\n".join(f"*** Delete File: files/{n}.md" for n in range(257))
    for command in (
        "apply_patch <<'PATCH'\n" + patch + "\nPATCH",
        patch.replace("*** End Patch", "truncated"),
        patch.replace("decisions/ids.md", "../outside.md"),
        patch.replace("*** Delete File:", "*** Move to:"),
        patch.replace("*** Delete File:", "*** Environment ID: remote\n*** Delete File:"),
        f"*** Begin Patch\n{many_paths}\n*** End Patch",
    ):
        assert invoke("codex", "before", checkout, codex_patch(checkout, command), guard=True) == {}


def test_codex_started_in_subdirectory_guards_sibling_decision(checkout: Path) -> None:
    example = Path(__file__).resolve().parents[2] / "examples/customer-project"
    shutil.copytree(example, checkout, dirs_exist_ok=True)
    subprocess.run(["git", "init", "--quiet", str(checkout)], check=True)
    cwd = checkout / "customer_app"
    payload = codex_patch(
        cwd,
        "*** Begin Patch\n*** Delete File: ../docs/decisions/customer-identifiers.md\n*** End Patch",
    )
    result = invoke("codex", "before", cwd, payload, guard=True)
    assert "docs/decisions/customer-identifiers.md" in result["systemMessage"]
    assert (
        "Keep customer identifiers as strings." in result["hookSpecificOutput"]["additionalContext"]
    )
    assert (checkout / "docs/decisions/customer-identifiers.md").is_file()


def test_codex_delivers_the_delta_and_recovers_matching_rules_after_compaction(
    checkout: Path,
) -> None:
    subprocess.run(["git", "init", "--quiet", str(checkout)], check=True)
    records = checkout / "docs/decisions"
    records.mkdir(parents=True)
    for name, scope, wording in (
        ("global", "**", "Preserve public APIs."),
        ("importer", "import.py", "Keep leading zeros."),
        ("reports", "report.py", "Use UTC timestamps."),
    ):
        (records / f"{name}.md").write_text(
            f"---\nschema_version: 1\nid: {name}\nstatus: accepted\napplies_to: ['{scope}']\n"
            f"---\n# {name}\n\n## Decision\n\n{wording}\n"
        )

    def edit(*paths: str) -> str:
        operations = "\n".join(f"*** Add File: {path}\n+pass" for path in paths)
        event = codex_patch(checkout, f"*** Begin Patch\n{operations}\n*** End Patch")
        response = invoke("codex", "before", checkout, event)
        return response.get("hookSpecificOutput", {}).get("additionalContext", "")

    first = edit("import.py")
    assert "Preserve public APIs." in first and "Keep leading zeros." in first
    second = edit("import.py", "report.py")
    assert "Use UTC timestamps." in second
    assert "Preserve public APIs." not in second and "Keep leading zeros." not in second
    assert edit("import.py") == edit("report.py") == ""
    compact = {
        "session_id": "codex-private",
        "cwd": str(checkout),
        "hook_event_name": "PostCompact",
        "trigger": "auto",
    }
    assert invoke("codex", "compact", checkout, compact) == {}
    assert edit("import.py") == first


@pytest.mark.parametrize("opening", ["", "<<EOF", "<<'EOF'", '<<"EOF"'])
def test_codex_accepts_padded_patch_boundaries_and_literal_eof_envelopes(
    checkout: Path, opening: str
) -> None:
    command = "*** Begin Patch  \n*** Add File: notes.md\n+Notes\n  *** End Patch"
    if opening:
        command = f"{opening}\n{command}\nEOF"
    assert patch_paths(codex_patch(checkout, command)) == ("notes.md",)
