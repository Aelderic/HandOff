"""Translate command-line input and application results with Typer.

Typer reads function annotations and Annotated option metadata to build parsing
and help. importlib.resources loads bundled templates from an installed package,
so commands do not depend on the source checkout's directory layout.
"""

import json
import os
import secrets
import sys
import uuid
from collections.abc import Callable
from importlib.resources import files
from pathlib import Path
from typing import Annotated, Any

import typer
from click.core import ParameterSource

from handoff import __version__, cli_display
from handoff.application import App
from handoff.domain.errors import HandOffError, SaveConflict, StorageUnavailable
from handoff.infrastructure.common import atomic_write
from handoff.infrastructure.hook_definitions import Agent

# Sub-apps group related verbs (for example, `handoff task start`). Each decorator
# below registers a Python function; product rules remain in the application layer.
# Keep unexpected failures visible without automatically dumping local values:
# hook frames can retain private prompts even when the exception message is safe.
cli = typer.Typer(
    no_args_is_help=True,
    pretty_exceptions_show_locals=False,
    context_settings={"help_option_names": ["-h", "--help"]},
    help="Share project decisions and prepare a brief for your coding agent.",
    epilog="Start with handoff init in your project. Run handoff agent --help to connect your coding agent.",
)
decisions_cli = typer.Typer(
    no_args_is_help=True,
    pretty_exceptions_show_locals=False,
    help="Validate shared decisions and review local proposals.",
)
tasks_cli = typer.Typer(
    no_args_is_help=True,
    pretty_exceptions_show_locals=False,
    help="Start, inspect, or close a task in this checkout.",
)
checks_cli = typer.Typer(
    no_args_is_help=True,
    pretty_exceptions_show_locals=False,
    help="Inspect, trust and run supported local checks.",
)
cli.add_typer(decisions_cli, name="decision", rich_help_panel="Daily workflow")
cli.add_typer(tasks_cli, name="task", rich_help_panel="Daily workflow")
cli.add_typer(checks_cli, name="check", rich_help_panel="Daily workflow")
history_cli = typer.Typer(
    no_args_is_help=True,
    pretty_exceptions_show_locals=False,
    help="Inspect or explicitly remove personal history.",
)
cache_cli = typer.Typer(
    no_args_is_help=True,
    pretty_exceptions_show_locals=False,
    help="Remove reproducible caches without erasing evidence.",
)
agents_cli = typer.Typer(
    no_args_is_help=True,
    help="Connect a coding agent to this project's shared decisions.",
)
cli.add_typer(agents_cli, name="agent", rich_help_panel="Integration")
cli.add_typer(history_cli, name="history", rich_help_panel="Maintenance")
cli.add_typer(cache_cli, name="cache", rich_help_panel="Maintenance")


def output(value: Any) -> None:
    """Write JSON to stdout while preserving readable Unicode source text."""
    typer.echo(json.dumps(value, indent=2, ensure_ascii=False))


def present[T](ctx: typer.Context, record: T, summary: Callable[[T], str]) -> None:
    """Keep complete JSON for pipes and explicit requests, summarize interactive output."""
    if ctx.obj["terminal_summary"]:
        typer.echo(summary(record))
    else:
        output(record)


def app_for(ctx: typer.Context) -> App:
    """Open the checkout selected by the shared root/storage command options."""
    # Resolve application storage only when a command needs it, so --help and
    # --version also work outside a Git checkout without creating local state.
    return App(ctx.obj["root"], state_dir=ctx.obj["state_dir"])


def show_version(value: bool) -> None:
    """Handle --version before a subcommand needs application storage."""
    if value:
        typer.echo(f"HandOff {__version__}")
        raise typer.Exit()


@cli.callback()
def configure(
    ctx: typer.Context,
    root: Annotated[
        Path, typer.Option(help="A directory inside the registered Git checkout.")
    ] = Path("."),
    state_dir: Annotated[
        Path | None,
        typer.Option(envvar="HANDOFF_STATE_DIR", help="Override private checkout storage."),
    ] = None,
    json_output: Annotated[
        bool, typer.Option("--json", help="Show full JSON for commands with terminal summaries.")
    ] = False,
    version: Annotated[
        bool,
        typer.Option(
            "--version", callback=show_version, is_eager=True, help="Show the installed version."
        ),
    ] = False,
) -> None:
    """Remember shared options for the selected subcommand without opening storage."""
    # ctx.obj carries shared options to subcommands without constructing App yet.
    ctx.obj = {
        "root": root.resolve(),
        "state_dir": state_dir,
        "terminal_summary": sys.stdout.isatty() and not json_output,
    }


@cli.command(rich_help_panel="Workspace")
def init(
    ctx: typer.Context,
    claude: Annotated[
        bool, typer.Option(help="Install advisory Claude Code hooks after merging settings safely.")
    ] = False,
    preview: Annotated[
        bool, typer.Option(help="Show proposed setup without writing configuration or hooks.")
    ] = False,
) -> None:
    """Create shared configuration in an existing Git checkout."""
    from handoff.infrastructure.git import register, safe_path

    checkout = register(ctx.obj["root"])
    target = safe_path(checkout.root, ".handoff/config.toml")
    template = files("handoff").joinpath("templates/config.toml").read_bytes()
    if preview:
        # Preview returns before App initialization, which would create private storage.
        output(
            {
                "root": str(checkout.root),
                "config": "preserve existing" if target.exists() else template.decode(),
                "install_claude_hooks": claude,
            }
        )
        return
    if not target.exists():
        atomic_write(target, template, 0o644)
    safe_path(checkout.root, "docs/decisions").mkdir(parents=True, exist_ok=True)
    app = app_for(ctx)
    result = {"root": str(app.root), "state_dir": str(app.state_dir), **app.sync_index()}
    if claude:
        from handoff.infrastructure.integration import install

        result["integration"] = install(app.root, app.state_dir)
        output(result)  # The installation record includes any hooks requiring manual review.
    else:
        present(ctx, result, cli_display.initialized)


@cli.command(rich_help_panel="Workspace")
def doctor(ctx: typer.Context) -> None:
    """Show checkout health, storage location, and configured project hooks."""
    output(app_for(ctx).doctor())


@cli.command(rich_help_panel="Maintenance")
def reindex(ctx: typer.Context) -> None:
    """Rebuild current pointers while preserving all personal history."""
    output(app_for(ctx).sync_index())


@decisions_cli.command("validate")
def validate_decisions(ctx: typer.Context) -> None:
    """Validate captured decisions and refresh the current local index."""
    output(app_for(ctx).sync_index())


@decisions_cli.command("list")
def list_decisions(ctx: typer.Context) -> None:
    """List current decisions, including their effective/replaced display states."""
    present(ctx, app_for(ctx).decisions(), cli_display.decisions)


@decisions_cli.command("show")
def show_decision(
    ctx: typer.Context,
    decision_id: str,
    provider: Annotated[
        Agent | None, typer.Option(help="Use this agent's checkout-local capture preferences.")
    ] = None,
) -> None:
    """Print only the current, effective Decision section for one ID."""
    from handoff.application.agent_guidance import decision_wording

    wording = decision_wording(
        ctx.obj["root"], decision_id, state_dir=ctx.obj["state_dir"], provider=provider
    )
    # A byte stream preserves UTF-8 and original line endings on every platform.
    typer.echo(wording.encode("utf-8"), nl=False)


@decisions_cli.command("proposals")
def list_proposals(ctx: typer.Context) -> None:
    """List private draft and publication records stored for this checkout."""
    output(app_for(ctx).proposals())


@decisions_cli.command("propose")
def propose(
    ctx: typer.Context,
    file: Annotated[Path, typer.Option(exists=True, dir_okay=False)],
    source_ref: Annotated[
        list[str] | None, typer.Option(help="Optional private provenance; repeatable.")
    ] = None,
) -> None:
    """Import a proposed decision file as a private draft without publishing it."""
    if file.stat().st_size > 256 * 1024:
        # Reject oversized drafts before reading; the parser enforces the document limit too.
        raise HandOffError("Draft exceeds the 256 KiB decision limit.")
    output(app_for(ctx).create_proposal(file.read_bytes().decode("utf-8"), source_ref))


@decisions_cli.command("publish")
def publish(
    ctx: typer.Context,
    proposal_id: str,
    expected_hash: Annotated[
        str | None, typer.Option(help="Expected original SHA-256 when replacing an existing file.")
    ] = None,
    request_id: Annotated[
        str | None, typer.Option(help="Reuse this ID only when retrying the same action.")
    ] = None,
) -> None:
    """Publish a reviewed proposal into the working tree, without committing."""
    output(
        app_for(ctx).publish_proposal(proposal_id, expected_hash, request_id or uuid.uuid4().hex)
    )


@tasks_cli.command("start")
def start(
    ctx: typer.Context,
    description: Annotated[str, typer.Argument(help="The change you plan to make.")],
    path: Annotated[
        list[str] | None,
        typer.Option(help="A project-relative file you expect to change. Repeat for more files."),
    ] = None,
    session_id: Annotated[
        str | None, typer.Option(help="Bind the task to an agent session.")
    ] = None,
    request_id: Annotated[
        str | None, typer.Option(help="Reuse this ID when retrying the same request.")
    ] = None,
) -> None:
    """Save a work item and capture the current project as its starting baseline."""
    # Typer collects repeated --path options into a list; the application expects
    # an empty list rather than None when no confirmed file scope was supplied.
    present(
        ctx,
        app_for(ctx).start_task(description, path or [], request_id, session_id),
        cli_display.task,
    )


@tasks_cli.command("show")
def task_show(ctx: typer.Context, task_id: str | None = None) -> None:
    """Read a named task, or the active task when no ID is supplied."""
    present(ctx, app_for(ctx).task(task_id), cli_display.task)


@tasks_cli.command("close")
def close(ctx: typer.Context, task_id: str | None = None) -> None:
    """Save the final review and close a task without requiring every finding to clear."""
    present(ctx, app_for(ctx).close_task(task_id), cli_display.task)


@tasks_cli.command("rebind")
def rebind(ctx: typer.Context, session_id: str) -> None:
    """Explicitly move the active task to a new host context generation."""
    output(app_for(ctx).rebind_session(session_id))


@cli.command(rich_help_panel="Daily workflow")
def prepare(
    ctx: typer.Context,
    budget: Annotated[
        int | None, typer.Option(min=1, max=8000, help="Maximum brief size in UTF-8 bytes.")
    ] = None,
    export: Annotated[
        Path | None, typer.Option(help="Write the committed exact brief as Markdown.")
    ] = None,
    path: Annotated[
        list[str] | None, typer.Option(help="Additional confirmed paths for a supplement.")
    ] = None,
    receipt: Annotated[
        bool, typer.Option(help="Print the complete immutable receipt as JSON.")
    ] = False,
) -> None:
    """Print a brief to give your agent for the active task."""
    app = app_for(ctx)
    brief = app.prepare_task(budget=budget, paths=path)
    if export:
        if export.exists():
            raise SaveConflict("Export destination already exists; choose a new path.")
        atomic_write(export, brief["text"].encode(), 0o600)
        # A failed write must not become a successful export observation.
        app.record_delivery(brief["brief_id"], "exported", brief["receipt"]["text_sha256"])
    if receipt:
        output(brief)
    else:
        # Keep the exact brief on stdout; human status belongs on stderr so piping
        # the command into another tool does not alter the prepared artifact.
        typer.echo(brief["text"], nl=False)
        typer.echo(
            f"\nPrepared {brief['brief_id']} • {brief['receipt']['counters']['utf8_bytes']} UTF-8 bytes; delivery is recorded separately.",
            err=True,
        )


@cli.command(rich_help_panel="Daily workflow")
def review(ctx: typer.Context) -> None:
    """Review changed files, missing guidance, and check results."""
    present(ctx, app_for(ctx).review_task(), cli_display.review)


@checks_cli.command("inspect")
def inspect_check(ctx: typer.Context, check_id: str) -> None:
    """Display the execution definition for review without approving or running it."""
    app = app_for(ctx)
    output(app.inspect_check(check_id))


@checks_cli.command("trust")
def trust(ctx: typer.Context, check_id: str) -> None:
    """Approve this exact local recipe/runtime/helper definition."""
    output(app_for(ctx).trust_check(check_id))


@checks_cli.command("run")
def run_check(
    ctx: typer.Context,
    check_id: str,
    request_id: Annotated[
        str | None, typer.Option(help="Reuse this ID when retrying the same request.")
    ] = None,
) -> None:
    """Reserve and execute a trusted check, print its result, and exit nonzero unless passed."""
    app = app_for(ctx)
    # The browser queues these same application operations in a worker; the CLI
    # waits synchronously and maps the final verdict to a shell exit status.
    run = app.create_check_run(check_id, request_id=request_id)
    app.execute_check_run(run["run_id"])
    result = app.check_run(run["run_id"])
    present(ctx, result, cli_display.check_run)
    if result.get("verdict") != "passed":
        raise typer.Exit(1)


@checks_cli.command("show")
def show_check(ctx: typer.Context, run_id: str) -> None:
    """Show an existing run and current freshness without launching another execution."""
    present(ctx, app_for(ctx).check_run(run_id), cli_display.check_run)


@cli.command(rich_help_panel="Integration")
def hook(ctx: typer.Context) -> None:
    """Read one bounded Claude Code event from stdin and emit protocol JSON."""
    from handoff.adapters.claude_code import run_hook

    # Defer App construction: registering storage also takes the checkout lock,
    # and that wait must consume the hook's budget rather than precede its timer.
    raise typer.Exit(run_hook(app_factory=lambda: app_for(ctx)))


@agents_cli.command("install")
def agent_install(
    ctx: typer.Context,
    provider: Agent,
    guard: Annotated[
        bool, typer.Option("--guard", help="Enable the host's pre-edit decision reminder.")
    ] = False,
) -> None:
    """Merge decision hooks into this agent's checkout settings."""
    from handoff.application.agent_setup import configure_agent

    result = configure_agent(ctx.obj["root"], provider, state_dir=ctx.obj["state_dir"], guard=guard)
    present(ctx, result, cli_display.agent_setup)
    if result["manual_review"]:
        raise typer.Exit(1)


@agents_cli.command("uninstall")
def agent_uninstall(ctx: typer.Context, provider: Agent) -> None:
    """Remove this installation's hooks and report any user-modified entries."""
    from handoff.application.agent_setup import configure_agent

    result = configure_agent(ctx.obj["root"], provider, state_dir=ctx.obj["state_dir"], remove=True)
    present(ctx, result, cli_display.agent_setup)
    if result["manual_review"]:
        raise typer.Exit(1)


@agents_cli.command("preview")
def agent_preview(
    ctx: typer.Context,
    path: Annotated[
        list[Path] | None,
        typer.Option(help="File relative to --root. Repeat to preview a multi-file edit."),
    ] = None,
    provider: Annotated[
        Agent | None,
        typer.Option(help="Use this agent's registered capture policy and references."),
    ] = None,
    show_context: Annotated[
        bool,
        typer.Option(
            "--show-context", help="Write only the exact UTF-8 context, with no added newline."
        ),
    ] = False,
) -> None:
    """Measure fresh hook context before session deduplication. Omit paths for startup rules."""
    from handoff.application.agent_guidance import lookup_guidance

    guidance = lookup_guidance(
        ctx.obj["root"],
        tuple(item.as_posix() for item in path or ()),
        state_dir=ctx.obj["state_dir"],
        provider=provider,
    )
    if not guidance.snapshot_id:
        raise StorageUnavailable("The agent's registered private state directory is unavailable.")
    rendered = guidance.render(guidance.rules)
    context_bytes = rendered.text.encode("utf-8")
    if show_context:
        # A byte stream also preserves LF and CRLF verbatim on Windows.
        typer.echo(context_bytes, nl=False)
        return

    delivery = dict.fromkeys(rendered.included_ids, "full")
    delivery.update(dict.fromkeys(rendered.referenced_ids, "reference"))
    delivery.update(dict.fromkeys(rendered.omitted_ids, "omitted"))
    present(
        ctx,
        {
            "context_utf8_bytes": len(context_bytes),
            "budget_utf8_bytes": guidance.budget,
            "decisions": [
                {
                    "id": rule.id,
                    "path": rule.path,
                    "delivery": delivery[rule.id],
                    "full_block_utf8_bytes": len(rule.block.encode("utf-8")),
                }
                for rule in guidance.rules
            ],
        },
        cli_display.agent_preview,
    )


@agents_cli.command("hook", hidden=True)
def agent_hook(ctx: typer.Context, provider: Agent, phase: str, guard: bool = False) -> None:
    """Handle one native agent event from stdin without opening private task storage."""
    from handoff.adapters.native_hooks import run_native_hook

    root = ctx.obj["root"]
    if (
        provider is Agent.claude
        and ctx.find_root().get_parameter_source("root") == ParameterSource.DEFAULT
    ):
        # Read as a path, never interpolate the checkout name into a shell command.
        root = Path(os.environ.get("CLAUDE_PROJECT_DIR") or root)
    raise typer.Exit(
        run_native_hook(provider.value, phase, root, guard=guard, state_dir=ctx.obj["state_dir"])
    )


@cli.command(rich_help_panel="Maintenance")
def uninstall(ctx: typer.Context) -> None:
    """Remove unchanged owned hooks, preserving decisions and task history."""
    from handoff.infrastructure.integration import uninstall as remove_integration

    app = app_for(ctx)
    output(remove_integration(app.root, app.state_dir))


@cache_cli.command("clear")
def cache_clear(ctx: typer.Context) -> None:
    """Remove finished verifier copies; retain objects, logs and evidence."""
    from handoff.infrastructure.maintenance import clear_caches

    output(clear_caches(app_for(ctx).db))


@history_cli.command("stats")
def stats(ctx: typer.Context) -> None:
    """Report local history counts and storage usage without deleting records."""
    from handoff.infrastructure.maintenance import history_stats

    output(history_stats(app_for(ctx).db))


@history_cli.command("delete")
def history_delete(
    ctx: typer.Context,
    confirm: Annotated[
        bool,
        typer.Option(help="Irreversibly delete personal tasks, drafts, captures and evidence."),
    ] = False,
) -> None:
    """Erase personal history after tasks finish; preserve shared files and hooks."""
    from handoff.infrastructure.maintenance import delete_history

    output(delete_history(app_for(ctx).db, confirmed=confirm))


@cli.command(rich_help_panel="Workspace")
def ui(
    ctx: typer.Context,
    port: Annotated[
        int | None,
        typer.Option(
            min=1024, max=65535, help="Use a specific local port. Defaults to 8765 if available."
        ),
    ] = None,
    open_browser: Annotated[bool, typer.Option("--open/--no-open")] = True,
) -> None:
    """Open this checkout in a private browser session. Stop it with Ctrl-C."""
    import errno
    import socket
    import webbrowser

    try:
        import uvicorn

        from handoff.web.app import create_app
    except ImportError as exc:
        raise HandOffError(
            "Install HandOff with its [gui] extra to use the browser interface."
        ) from exc

    host = "127.0.0.1"
    try:
        listener = socket.create_server((host, port or 8765))
    except OSError as exc:
        if exc.errno != errno.EADDRINUSE:
            raise
        if port is not None:
            raise HandOffError(
                f"Port {port} is in use. Omit --port to use an available port."
            ) from exc
        listener = socket.create_server((host, 0))

    # Reserve the port before sharing a session link. Another checkout may be
    # running its own UI, and each credential belongs to exactly one listener.
    with listener:
        bound_port = listener.getsockname()[1]
        token = secrets.token_urlsafe(32)
        server = uvicorn.Server(
            uvicorn.Config(
                create_app(app_for(ctx), token, bound_port),
                host=host,
                port=bound_port,
                access_log=False,
                log_level="warning",
            )
        )
        url = f"http://{host}:{bound_port}/#token={token}"
        typer.echo(f"Private local browser session: {url}")
        if open_browser:
            webbrowser.open(url)
        server.run(sockets=[listener])


def main() -> None:
    """Report CLI failures without using the hook host's blocking exit code."""
    try:
        cli()
    except HandOffError as exc:
        typer.echo(json.dumps({"error": exc.as_dict()}, ensure_ascii=False), err=True)
        sys.exit(1)
    except (OSError, UnicodeError) as exc:
        typer.echo(json.dumps({"error": {"code": "io_error", "message": str(exc)}}), err=True)
        sys.exit(1)
    except SystemExit as exc:
        if exc.code == 2:
            # Typer already printed the usage error. Claude reserves 2 for blocking,
            # so syntax errors use 1 across the CLI, including before hook dispatch.
            raise SystemExit(1) from None
        raise
