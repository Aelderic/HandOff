"""Short terminal views of the records returned by the application."""

from typing import Any

from handoff.infrastructure.hook_definitions import Agent

_FINDING_FIELDS = ("decision_id", "check_id", "brief_id", "path", "change", "freshness")


def _inline(text: str) -> str:
    """Keep project text on one line and escape terminal control characters."""
    return "".join(char if char.isprintable() else ascii(char)[1:-1] for char in text)


def _items(values: list[str], limit: int = 8) -> list[str]:
    lines = [f"  {_inline(value)}" for value in values[:limit]]
    if len(values) > limit:
        lines.append(f"  … and {len(values) - limit} more")
    return lines


def initialized(result: dict[str, Any]) -> str:
    lines = [
        f"Workspace ready in {_inline(result['root'])}",
        f"Effective decisions: {result['effective']} of {result['decisions']}",
    ]
    if result["findings"]:
        lines.append("Run handoff decision validate to inspect decision findings.")
    if not result["decisions"]:
        lines.append("Add a Markdown decision to a directory listed in .handoff/config.toml.")
    if result.get("integration"):
        lines.append('Start a task with handoff task start "Describe your change" --path FILE.')
    else:
        providers = ", ".join(agent.value for agent in Agent)
        lines.append(f"Connect your agent with handoff agent install <provider> ({providers}).")
    return "\n".join(lines)


def agent_setup(result: dict[str, Any]) -> str:
    if result["manual_review"]:
        events = ", ".join(_inline(item["event"]) for item in result["manual_review"])
        return f"Review the edited hooks in your agent settings ({events}). Use --json to see the differences."
    if "settings_path" in result:
        next_step = result.get("next_step", "Start a new agent session in this checkout.")
        return f"Hooks configured in {_inline(result['settings_path'])}.\n{_inline(next_step)}"
    removed = f"Removed {len(result['removed'])} owned hook entries."
    return f"{removed}\n{_inline(result['next_step'])}" if result.get("next_step") else removed


def agent_preview(result: dict[str, Any]) -> str:
    lines = [
        f"Fresh hook context · {result['context_utf8_bytes']:,} of "
        f"{result['budget_utf8_bytes']:,} UTF-8 bytes"
    ]
    if not result["decisions"]:
        lines.append("No matching decisions.")
    for decision in result["decisions"]:
        lines.append(
            f"  {_inline(decision['id'])}  [{decision['delivery']}]\n"
            f"    {_inline(decision['path'])} · {decision['full_block_utf8_bytes']:,} bytes for the full rule"
        )
    return "\n".join(lines)


def decisions(records: list[dict[str, Any]]) -> str:
    if not records:
        return "No decisions yet. Check the decision directories in .handoff/config.toml."
    return "\n".join(
        f"{_inline(record['title'])}  [{_inline(record['effective_state'])}]\n"
        f"  {_inline(record['path'])}"
        for record in records
    )


def task(record: dict[str, Any]) -> str:
    lines = [
        f"{record['state'].capitalize()} task · {_inline(record['description'])}",
        record["task_id"],
    ]
    if record["paths"]:
        lines.extend(["Planned files", *_items(record["paths"])])
    if record["state"] == "active":
        lines.append("Run handoff prepare to get the brief for your agent.")
    return "\n".join(lines)


def _check_line(run: dict[str, Any]) -> str:
    outcome = run.get("verdict") or run["lifecycle"]
    freshness = run["freshness"].replace("_", " ")
    return f"{run['check_id']} · {outcome.replace('_', ' ')} · {freshness}"


def check_run(run: dict[str, Any]) -> str:
    lines = [_inline(_check_line(run)), run["run_id"]]
    if run.get("reason"):
        lines.append(_inline(run["reason"]))
    if run.get("bounded_log_ref"):
        lines.append(f"Log: {_inline(run['bounded_log_ref'])}")
    return "\n".join(lines)


def review(record: dict[str, Any]) -> str:
    changed = record["changed_paths"]
    lines = [f"Changed files ({len(changed)})", *_items(changed)]
    if record["unobserved"]:
        lines.append(f"Files outside the current capture: {len(record['unobserved'])}")
    for category, findings in record["findings"].items():
        if findings:
            lines.append(f"{category.replace('_', ' ').capitalize()} ({len(findings)})")
            items = [
                " · ".join(str(item[key]) for key in _FINDING_FIELDS if item.get(key))
                for item in findings
            ]
            lines.extend(_items(items))
    if record["check_runs"]:
        lines.extend(["Check runs", *_items([_check_line(run) for run in record["check_runs"]])])
    if not any(record["findings"].values()):
        lines.append("No review findings.")
    lines.append("Use handoff --json review for the complete review record.")
    return "\n".join(lines)
