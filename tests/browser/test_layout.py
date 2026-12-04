"""Exercise visible workspace spacing with a real browser and local application.

The optional browser dependency group supplies Playwright, without adding a
pytest plugin or changing runtime installation. Chromium must also be installed.
"""

import secrets
import shutil
import socket
import subprocess
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import pytest
import uvicorn

from handoff.application import App
from handoff.web.app import create_app

playwright = pytest.importorskip("playwright.sync_api")


@pytest.fixture
def app(tmp_path: Path) -> App:
    """Keep source inputs and retained evidence outside the development checkout."""
    root = tmp_path / "project"
    source = Path(__file__).resolve().parents[2] / "examples/customer-project"
    shutil.copytree(source, root, ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
    subprocess.run(["git", "init", "-b", "main", str(root)], check=True, capture_output=True)
    return App(root, state_dir=tmp_path / "state")


@pytest.fixture(scope="module")
def browser() -> Iterator[Any]:
    with playwright.sync_playwright() as runtime:
        instance = runtime.chromium.launch()
        try:
            yield instance
        finally:
            instance.close()


@contextmanager
def serve(app: App) -> Iterator[str]:
    """Reserve the actual loopback socket before starting the HTTP server."""
    token = secrets.token_urlsafe(32)
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as listener:
        listener.bind(("127.0.0.1", 0))
        port = listener.getsockname()[1]
        server = uvicorn.Server(
            uvicorn.Config(
                create_app(app, token, port),
                host="127.0.0.1",
                port=port,
                log_level="error",
                access_log=False,
                timeout_graceful_shutdown=5,
            )
        )
        worker = threading.Thread(target=server.run, kwargs={"sockets": [listener]}, daemon=True)
        worker.start()
        try:
            deadline = time.monotonic() + 10
            while not server.started and worker.is_alive() and time.monotonic() < deadline:
                time.sleep(0.01)
            assert server.started, "The local browser-test server did not start"
            yield f"http://127.0.0.1:{port}/#token={token}"
        finally:
            server.should_exit = True
            worker.join(timeout=10)
            assert not worker.is_alive(), "The local browser-test server did not stop"


def assert_separated(upper: Any, lower: Any) -> None:
    """Require visible breathing room, independent of the CSS mechanism used."""
    playwright.expect(upper).to_be_visible()
    playwright.expect(lower).to_be_visible()
    above, below = upper.bounding_box(), lower.bounding_box()
    assert above is not None and below is not None
    gap = below["y"] - (above["y"] + above["height"])
    assert gap >= 12, f"Adjacent content needs at least 12px of space; observed {gap:.2f}px"


def assert_no_horizontal_overflow(page: Any) -> None:
    dimensions = page.evaluate(
        """() => ({
            content: document.documentElement.scrollWidth,
            viewport: window.innerWidth,
        })"""
    )
    assert dimensions["content"] <= dimensions["viewport"] + 1, dimensions


def assert_panels_fit(page: Any) -> None:
    for tab in ("decisions", "task", "review", "history", "settings"):
        page.locator(f'[data-tab="{tab}"]').click()
        playwright.expect(page.locator(f"#panel-{tab}")).to_be_visible()
        assert_no_horizontal_overflow(page)


def assert_history_spacing(page: Any) -> None:
    playwright.expect(page.locator("#panel-history")).to_be_visible()
    assert_separated(page.locator("#run-list > .empty-state"), page.locator("#history-briefs > h2"))
    assert_no_horizontal_overflow(page)


@pytest.mark.parametrize("width", [1440, 375, 320])
def test_task_and_history_layout_preserves_spacing(browser: Any, app: App, width: int) -> None:
    """Cover empty, active and prepared states at desktop and narrow widths."""
    with serve(app) as url:
        context = browser.new_context(viewport={"width": width, "height": 1000})
        page = context.new_page()
        page_errors: list[Any] = []
        page.on("pageerror", lambda error: page_errors.append(error))
        try:
            page.goto(url)
            playwright.expect(page.locator("#connection")).to_contain_text("Connected locally")
            # Explicit refreshes isolate each state transition from the polling timer.
            page.locator("#auto-refresh").uncheck()
            page.locator('[data-tab="history"]').click()
            playwright.expect(page.get_by_role("heading", name="No tasks yet")).to_be_visible()
            playwright.expect(page.locator("#history-task-select")).to_be_hidden()
            page.locator("#history-empty").get_by_role("button", name="Go to current task").click()
            playwright.expect(page.locator("#start-task-form")).to_be_visible()
            assert_panels_fit(page)

            # Valid task text and real filenames can contain uninterrupted identifiers.
            path = "customer_" * 20 + "report.txt"
            (app.root / path).write_text("Preserve the customer's original identifier.\n")
            app.start_task("Prepare reports for " + "customer_identifier_" * 18, [path])
            page.locator('[data-tab="task"]').click()
            page.locator("#refresh-workspace").click()
            history = page.get_by_role("button", name="Inspect task history and check runs")
            assert_separated(history, page.locator("#brief-area > .empty-state"))
            assert_panels_fit(page)

            page.locator('[data-tab="task"]').click()
            history.click()
            assert_history_spacing(page)

            app.prepare_task()
            page.locator('[data-tab="task"]').click()
            page.locator("#refresh-workspace").click()
            playwright.expect(
                page.get_by_role("heading", name="Prepared task brief", exact=True)
            ).to_be_visible()
            assert_separated(history, page.locator("#brief-area > article"))
            assert_panels_fit(page)

            page.locator('[data-tab="task"]').click()
            history.click()
            assert_history_spacing(page)
            playwright.expect(page.locator("#history-briefs > h2")).to_have_text(
                "Retained guidance · 1"
            )

            # Exercise populated run cards as well as their empty-state boundaries.
            app.trust_check("preserve-leading-zeros")
            run = app.create_check_run("preserve-leading-zeros")
            app.execute_check_run(run["run_id"])
            page.locator("#refresh-workspace").click()
            playwright.expect(page.locator("#panel-history .run-card")).to_have_count(1)
            assert_panels_fit(page)
            assert page_errors == []
        finally:
            context.close()


def test_review_actions_follow_the_selected_task(browser: Any, app: App) -> None:
    closed = app.start_task("First task", [])
    app.close_task()
    app.start_task("Second task", [])
    with serve(app) as url:
        page = browser.new_page()
        try:
            page.goto(url)
            page.locator('[data-tab="history"]').click()
            page.go_back()
            playwright.expect(page.locator('[data-tab="decisions"]')).to_have_attribute(
                "aria-current", "page"
            )
            page.go_forward()
            playwright.expect(page.locator("#panel-history")).to_be_visible()
            assert url.split("#token=")[1] not in page.url
            page.locator("#history-task-select").select_option(closed["task_id"])
            page.locator('[data-tab="review"]').click()
            playwright.expect(page.locator("#review-observation")).to_contain_text("First task")
            playwright.expect(page.locator("#refresh-review")).to_be_hidden()
            playwright.expect(page.locator("#check-form")).to_be_hidden()

            page.locator('[data-tab="history"]').click()
            page.locator("#history-task-select").select_option("")
            page.locator('[data-tab="review"]').click()
            playwright.expect(page.locator("#review-observation")).to_contain_text("Second task")
            playwright.expect(page.locator("#refresh-review")).to_be_visible()
            playwright.expect(page.locator("#check-form")).to_be_visible()
        finally:
            page.close()


def test_prepare_and_copy_brief_across_views(browser: Any, app: App) -> None:
    with serve(app) as url:
        context = browser.new_context(permissions=["clipboard-read", "clipboard-write"])
        page = context.new_page()
        try:
            page.goto(url)
            page.locator("#auto-refresh").uncheck()
            page.locator('[data-tab="task"]').click()
            page.locator("#task-description").fill("Update customer imports")
            page.locator("#task-paths").fill("customer_app/importer.py")
            page.locator("#start-task-form button").click()
            page.get_by_role("button", name="Prepare brief", exact=True).click()
            copy = page.locator("#brief-area").get_by_role("button", name="Copy brief")
            copy.click()
            brief = app.briefs(app.active_task()["task_id"])[0]
            assert page.evaluate("navigator.clipboard.readText()") == brief["text"]
            assert not brief["deliveries"]

            page.locator('[data-tab="review"]').click()
            playwright.expect(page.locator("#check-id")).to_have_value("preserve-leading-zeros")
            page.locator('[data-tab="history"]').click()
            page.locator("#history-briefs > details > summary").click()
            # Exercise the fallback for browser policies that deny clipboard writes.
            page.evaluate("() => { navigator.clipboard.writeText = () => Promise.reject(); }")
            page.locator("#history-briefs").get_by_role("button", name="Copy brief").click()
            playwright.expect(page.locator("#notice")).to_contain_text("Brief selected")
            selected = page.get_by_role("textbox", name="Brief text to copy")
            assert (
                selected.evaluate("el => el.value.slice(el.selectionStart, el.selectionEnd)")
                == brief["text"]
            )
        finally:
            context.close()


def test_proposal_template_preserves_unsaved_markdown(browser: Any, app: App) -> None:
    with serve(app) as url:
        page = browser.new_page()
        try:
            page.goto(url)
            open_proposal = page.get_by_role("button", name="Import proposal")
            open_proposal.click()
            use_template = page.get_by_role("button", name="Use template")
            editor = page.get_by_label("Markdown document")
            use_template.click()
            playwright.expect(editor).to_be_focused()
            candidate = editor.input_value().replace("my-decision", "team-rule")
            editor.fill(candidate)
            playwright.expect(use_template).to_be_disabled()
            page.keyboard.press("Escape")
            open_proposal.click()
            playwright.expect(editor).to_have_value(candidate)

            page.get_by_role("button", name="Save local proposal").click()
            playwright.expect(
                page.get_by_role("heading", name="Local proposal saved")
            ).to_be_visible()
            assert app.proposals()[0]["candidate"] == candidate
            page.keyboard.press("Escape")
            open_proposal.click()
            playwright.expect(editor).to_have_value("")
            playwright.expect(use_template).to_be_enabled()
        finally:
            page.close()


def test_decision_puts_the_rule_before_source_metadata(browser: Any, app: App) -> None:
    decision_path = app.root / "docs/decisions/customer-identifiers.md"
    decision_path.write_text(
        decision_path.read_text().replace(
            "Keep customer identifiers as strings.", "Preserve the literal <b>customer ID</b>."
        )
    )
    record = app.decisions()[0]
    with serve(app) as url:
        page = browser.new_page()
        try:
            page.goto(url)
            page.get_by_role("button", name="Preserve customer identifiers", exact=False).click()
            dialog = page.get_by_role("dialog")
            rule = dialog.locator(".detail-protected")
            assert rule.text_content() == record["protected_text"]
            assert rule.locator("b").count() == 0
            playwright.expect(
                dialog.get_by_text("preserve-leading-zeros", exact=True)
            ).to_be_visible()
            raw = dialog.locator("details pre")
            playwright.expect(raw).to_be_hidden()
            dialog.get_by_text("Source and version", exact=True).click()
            assert raw.text_content() == decision_path.read_text()
            playwright.expect(
                dialog.get_by_text(f"SHA-256: {record['document_sha256']}")
            ).to_be_visible()
        finally:
            page.close()


def test_review_links_only_matching_decision_versions(browser: Any, app: App) -> None:
    app.start_task("Add a report", ["customer_app/reports.py"])
    with serve(app) as url:
        page = browser.new_page()
        try:
            page.goto(url)
            page.locator("#auto-refresh").uncheck()
            page.locator('[data-tab="review"]').click()
            review = page.locator("#review-area")
            playwright.expect(review.get_by_text("No review findings")).to_be_visible()

            app.prepare_task()
            importer = app.root / "customer_app/importer.py"
            importer.write_text(importer.read_text() + "\n# Update the importer.\n")
            page.locator("#refresh-workspace").click()
            initial = review.locator("section").filter(
                has=page.get_by_role("heading", name="Missing initial guidance")
            )
            initial.get_by_role("button", name="Preserve customer identifiers").click()
            playwright.expect(page.get_by_role("dialog")).to_be_visible()
            page.keyboard.press("Escape")
            raw = review.locator("details").filter(has_text="Full review record").locator("pre")
            playwright.expect(raw).to_be_hidden()
            review.get_by_text("Changed files · 1", exact=True).click()
            playwright.expect(review.locator("details li code")).to_have_text(
                "customer_app/importer.py"
            )

            source = app.root / "docs/decisions/customer-identifiers.md"
            source.write_text(
                source.read_text().replace("# Preserve customer identifiers", "# Keep customer IDs")
            )
            page.locator("#refresh-workspace").click()
            current = review.locator("section").filter(
                has=page.get_by_role("heading", name="Missing from current briefs")
            )
            playwright.expect(
                current.get_by_role("button", name="Keep customer IDs")
            ).to_be_visible()
            playwright.expect(initial.get_by_role("button")).to_have_count(0)
            playwright.expect(
                initial.get_by_text("customer-identifiers", exact=True)
            ).to_be_visible()
            review.get_by_text("Full review record", exact=True).click()
            playwright.expect(raw).to_contain_text("document_sha256")

            app.close_task()
            refresh = page.locator("#refresh-workspace")
            refresh.click()
            playwright.expect(page.locator("#review-observation")).to_contain_text(
                "Saved final review"
            )
            saved = raw.text_content()

            renamed = source.with_name("identifiers.md")
            source.rename(renamed)
            refresh.click()
            playwright.expect(refresh).to_be_enabled()
            current.get_by_role("button", name="Keep customer IDs").click()
            dialog = page.get_by_role("dialog")
            dialog.get_by_text("Source and version", exact=True).click()
            playwright.expect(
                dialog.get_by_text("docs/decisions/identifiers.md", exact=True)
            ).to_be_visible()
            page.keyboard.press("Escape")

            renamed.write_text("Invalid decision document")
            refresh.click()
            playwright.expect(page.locator("#live-workspace-error")).to_be_visible()
            playwright.expect(current.get_by_role("button")).to_have_count(0)
            assert raw.text_content() == saved
        finally:
            page.close()


def test_library_filters_and_links_to_the_current_task(browser: Any, app: App) -> None:
    decisions = app.root / "docs/decisions"
    proposed = (decisions / "customer-identifiers.md").read_text()
    (decisions / "review-labels.md").write_text(
        proposed.replace("id: customer-identifiers", "id: review-labels")
        .replace("status: accepted", "status: proposed")
        .replace("# Preserve customer identifiers", "# Review labels")
    )
    with serve(app) as url:
        page = browser.new_page()
        try:
            page.goto(url)
            cards = page.locator("#decisions-list .decision-card")
            playwright.expect(cards).to_have_count(2)
            page.locator("#decision-filter").select_option("proposed")
            playwright.expect(cards).to_have_count(1)
            playwright.expect(cards).to_contain_text("Review labels")
            page.locator("#decision-search").fill("customer-identifiers")
            playwright.expect(page.get_by_text("No matching decisions")).to_be_visible()
            playwright.expect(page.locator("#library-count")).to_have_text("0")
            playwright.expect(page.locator("#accepted-count")).to_have_text("1")
            page.locator("#decision-filter").select_option("accepted")
            playwright.expect(cards).to_contain_text("Preserve customer identifiers")

            page.get_by_role("button", name="Start a task", exact=True).click()
            playwright.expect(page.locator("#start-task-form")).to_be_visible()
            page.locator("#task-description").fill("Update imports")
            page.locator("#task-paths").fill("customer_app/importer.py")
            page.locator("#start-task-form button").click()
            page.locator('[data-tab="decisions"]').click()
            playwright.expect(page.locator("#context-task-title")).to_have_text("Update imports")
            playwright.expect(page.locator("#context-task-summary")).to_have_text("1 path in scope")
            page.get_by_role("button", name="Open task", exact=True).click()
            playwright.expect(page.locator("#active-task-card")).to_be_visible()
        finally:
            page.close()
