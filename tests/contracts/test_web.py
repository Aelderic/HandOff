"""Check local HTTP access, request validation, task actions and browser asset delivery.

An in-process HTTP client calls a real App with temporary project/state files;
no listening browser server or external service is required.
"""

import io
import json
import shutil
import socket
import subprocess
import threading
from pathlib import Path
from typing import Any

import pytest
import uvicorn
from fastapi.testclient import TestClient
from typer.testing import CliRunner

from handoff.adapters.claude_code import run_hook
from handoff.application import App
from handoff.cli import cli
from handoff.domain.errors import HandOffError
from handoff.web.app import CheckWorker, create_app

# Fixed test-only values let the in-process client exercise authentication and
# origin checks. They are not credentials for a running user server.
TOKEN = "test-local-session-with-enough-entropy"
ORIGIN = "http://127.0.0.1:8765"


@pytest.fixture
def app(tmp_path: Path) -> App:
    """Create real application storage for a tiny project, separate from the HTTP client."""
    root = tmp_path / "project"
    root.mkdir()
    subprocess.run(["git", "init", "-b", "main", str(root)], check=True, capture_output=True)
    (root / ".handoff").mkdir()
    (root / ".handoff/config.toml").write_text(
        'schema_version = 1\ndecision_dirs = ["docs/decisions"]\n'
    )
    (root / "docs/decisions").mkdir(parents=True)
    (root / "README.md").write_text("Existing dirty input.\n")
    return App(root, tmp_path / "state")


@pytest.fixture
def client(app: App) -> Any:
    """Run the local API in-process and close its background worker after the test."""
    with TestClient(create_app(app, TOKEN), base_url=ORIGIN) as instance:
        yield instance


def auth(origin: str | None = ORIGIN) -> dict[str, str]:
    """Supply the test token and optionally an Origin header to exercise access checks."""
    result = {"Authorization": f"Bearer {TOKEN}"}
    if origin:
        result["Origin"] = origin
    return result


def test_reads_and_writes_require_credentials(client: TestClient) -> None:
    assert client.get("/api/v1/doctor").status_code == 401
    assert client.get("/api/v1/decisions").status_code == 401
    assert client.post("/api/v1/tasks", json={}).status_code == 401
    assert client.get("/api/v1/doctor", headers=auth()).status_code == 200


def test_host_origin_and_no_cors(client: TestClient) -> None:
    assert (
        client.get("/api/v1/doctor", headers={**auth(), "Host": "attacker.test:8765"}).status_code
        == 403
    )
    assert client.get("/api/v1/doctor", headers=auth("https://attacker.test")).status_code == 403
    response = client.get("/api/v1/doctor", headers=auth(None))
    assert response.status_code == 200
    assert "access-control-allow-origin" not in response.headers
    assert response.headers["cache-control"] == "no-store"
    assert "frame-ancestors 'none'" in response.headers["content-security-policy"]


def test_actual_chunked_body_is_bounded(client: TestClient) -> None:
    # Exercise streamed bytes, not just a Content-Length header supplied by a client.
    response = client.post(
        "/api/v1/tasks", headers=auth(), content=iter([b"x" * 600_000, b"y" * 600_000])
    )
    assert response.status_code == 413


def test_api_mutations_are_validated_and_repeat_safe(client: TestClient) -> None:
    invalid = client.post(
        "/api/v1/tasks", headers=auth(), json={"description": "", "request_id": "start"}
    )
    assert invalid.status_code == 422
    assert invalid.json()["detail"][0]["loc"][-1] == "description"
    payload = {"description": "Build report", "paths": ["README.md"], "request_id": "start"}
    first = client.post("/api/v1/tasks", headers=auth(), json=payload)
    again = client.post("/api/v1/tasks", headers=auth(), json=payload)
    assert first.status_code == again.status_code == 201
    assert first.json()["task_id"] == again.json()["task_id"]
    conflict = client.post(
        "/api/v1/tasks", headers=auth(), json={**payload, "description": "Different body"}
    )
    assert conflict.status_code == 409
    task_id = first.json()["task_id"]
    assert client.get("/api/v1/tasks/active", headers=auth()).json()["task_id"] == task_id
    brief = client.post(f"/api/v1/tasks/{task_id}/prepare", headers=auth(), json={})
    assert brief.status_code == 201
    body = brief.json()
    exported = client.post(
        f"/api/v1/briefs/{body['brief_id']}/export",
        headers=auth(),
        json={"text_hash": body["receipt"]["text_sha256"]},
    )
    assert exported.status_code == 200
    assert exported.json()["event"] == "exported"
    assert client.post(f"/api/v1/tasks/{task_id}/review", headers=auth()).status_code == 200
    assert client.post(f"/api/v1/tasks/{task_id}/close", headers=auth()).status_code == 200
    assert client.get("/api/v1/tasks/active", headers=auth()).json() is None


def test_source_rendering_and_session_bootstrap_assets(client: TestClient) -> None:
    # Inspect served assets for these contracts; this is not a browser interaction test.
    page = client.get("/")
    assert page.status_code == 200
    assert "Decisions that carry forward" in page.text
    script = client.get("/static/app.js")
    assert script.status_code == 200
    assert "history.replaceState" in script.text
    assert "textContent" in script.text
    assert "localStorage" not in script.text and "sessionStorage" not in script.text
    assert client.get("/static/../app.py").status_code == 404
    assert client.get("/api/v1/decisions/missing", headers=auth()).status_code == 404


def test_untrusted_check_cannot_be_launched(client: TestClient) -> None:
    task = client.post(
        "/api/v1/tasks", headers=auth(), json={"description": "Work", "request_id": "start"}
    ).json()
    response = client.post(
        f"/api/v1/tasks/{task['task_id']}/checks",
        headers=auth(),
        json={"check_id": "missing", "request_id": "check"},
    )
    assert response.status_code in {404, 422}


def test_real_application_hook_generations_and_delivery(app: App) -> None:
    # Use real storage here to connect the hook response with retained brief
    # receipts, delivery observations and a new generation after compaction.
    (app.root / "docs/decisions/global.md").write_text(
        "---\nschema_version: 1\nid: global-rule\nstatus: accepted\n"
        'applies_to: ["**"]\nchecks: []\nsupersedes: []\n---\n'
        "# A global rule\n\n## Decision\n\nPreserve explicit qualifications.\n"
    )
    task = app.start_task("Build the report", ["README.md"])
    payload = {
        "hook_event_name": "SessionStart",
        "session_id": "real-session",
        "cwd": str(app.root),
        "source": "startup",
    }
    output = io.StringIO()
    assert run_hook(app, io.StringIO(json.dumps(payload)), output, io.StringIO()) == 0
    context = json.loads(output.getvalue())["hookSpecificOutput"]["additionalContext"]
    assert "Preserve explicit qualifications." in context
    first = app.briefs(task["task_id"])
    assert first[-1]["delivery_state"] == "adapter_returned"
    assert first[-1]["receipt"]["snapshot_id"] != task["baseline_snapshot_id"]
    generation = first[-1]["receipt"]["context_generation"]
    payload["source"] = "compact"
    assert run_hook(app, io.StringIO(json.dumps(payload)), io.StringIO(), io.StringIO()) == 0
    after = app.briefs(task["task_id"])
    assert after[-1]["receipt"]["context_generation"] == generation + 1
    assert app.active_task() is not None


def test_local_proposals_survive_refresh_and_publish_as_proposed(client: TestClient) -> None:
    raw = (
        "---\nschema_version: 1\nid: draft-rule\nstatus: proposed\n"
        'applies_to: ["**"]\nchecks: []\nsupersedes: []\n---\n'
        "# Draft rule\n\n## Decision\n\nA human reviews this proposal.\n"
    )
    proposed = client.post(
        "/api/v1/proposals", headers=auth(), json={"candidate": raw, "source_refs": []}
    )
    assert proposed.status_code == 201
    proposal_id = proposed.json()["proposal_id"]
    proposals = client.get("/api/v1/proposals", headers=auth()).json()
    assert proposals[0]["proposal_id"] == proposal_id
    assert proposals[0]["candidate"] == raw
    body = {"request_id": "publish", "expected_hash": None}
    first = client.post(f"/api/v1/proposals/{proposal_id}/publish", headers=auth(), json=body)
    again = client.post(f"/api/v1/proposals/{proposal_id}/publish", headers=auth(), json=body)
    assert first.status_code == again.status_code == 200
    decisions = client.get("/api/v1/decisions", headers=auth()).json()
    assert decisions[0]["status"] == "proposed"


def test_clean_shutdown_cancels_and_waits_for_owned_worker() -> None:
    # Synchronize with events rather than a timing guess: shutdown must request
    # cancellation and wait for this worker before returning.
    entered = threading.Event()
    cancelled = threading.Event()

    class Runner:
        def execute_check_run(self, run_id: str, cancel_event: threading.Event) -> None:
            assert run_id == "run"
            entered.set()
            assert cancel_event.wait(5)
            cancelled.set()

    worker = CheckWorker(Runner())
    worker.submit("run")
    worker.submit("run")
    assert entered.wait(5)
    worker.close()
    assert cancelled.is_set()


def install_customer_fixture(app: App) -> None:
    """Use the real supported stdlib fixture for live-evidence browser contracts."""
    source = Path(__file__).resolve().parents[2] / "examples/customer-project"
    shutil.copytree(
        source, app.root, dirs_exist_ok=True, ignore=shutil.ignore_patterns("__pycache__")
    )


def retained_evidence(app: App) -> dict[str, Any]:
    """Count both history rows and exact retained source objects."""
    tables = ("tasks", "snapshots", "briefs", "check_runs", "decision_versions")
    return {
        **{
            table: app.db.rows(f"SELECT COUNT(*) AS count FROM {table}")[0]["count"]
            for table in tables
        },
        "objects": sorted(
            str(path.relative_to(app.objects.root))
            for path in app.objects.root.rglob("*")
            if path.is_file()
        ),
        "task_payloads": app.db.rows("SELECT payload FROM tasks ORDER BY rowid"),
    }


def test_workspace_observes_external_work_without_retaining_poll_history(
    app: App, client: TestClient
) -> None:
    install_customer_fixture(app)
    task = app.start_task("Build report", ["customer_app/reports.py"])
    brief = app.prepare_task()
    importer = app.root / "customer_app/importer.py"
    importer.write_text(
        importer.read_text().replace('row["customer_id"]', 'str(int(row["customer_id"]))', 1)
    )
    before = retained_evidence(app)
    for _ in range(2):
        response = client.get("/api/v1/workspace", headers=auth())
        assert response.status_code == 200
        view = response.json()
        assert view["observation_error"] is None
        assert view["active_task"]["task_id"] == task["task_id"]
        assert view["selected_task"]["task_id"] == task["task_id"]
        assert view["briefs"][0]["brief_id"] == brief["brief_id"]
        assert view["review"]["changed_paths"] == ["customer_app/importer.py"]
        assert view["review"]["findings"]["missing_initial_guidance"]
        assert view["check_runs"] == []
        assert len(view["decisions"]) == 1
    assert retained_evidence(app) == before
    # Freshness must follow later files even for runs started outside the GUI.
    app.trust_check("preserve-leading-zeros")
    run = app.create_check_run("preserve-leading-zeros")
    app.execute_check_run(run["run_id"])
    current = client.get("/api/v1/workspace", headers=auth()).json()
    assert current["check_runs"][0]["verdict"] == "failed"
    assert current["check_runs"][0]["freshness"] == "matches_recorded_inputs"
    importer.write_text(importer.read_text() + "\n# Changed after the check.\n")
    before = retained_evidence(app)
    view = client.get("/api/v1/workspace", headers=auth()).json()
    assert view["check_runs"][0]["verdict"] == "failed"
    assert view["check_runs"][0]["freshness"] == "historical"
    assert retained_evidence(app) == before


def test_workspace_preserves_closed_review_and_selects_history(
    app: App, client: TestClient
) -> None:
    install_customer_fixture(app)
    task = app.start_task("Preserve identifiers", ["customer_app/importer.py"])
    app.prepare_task()
    app.trust_check("preserve-leading-zeros")
    run = app.create_check_run("preserve-leading-zeros")
    app.execute_check_run(run["run_id"])
    closed = app.close_task()
    assert closed["final_review"]["check_runs"][0]["freshness"] == "matches_recorded_inputs"
    importer = app.root / "customer_app/importer.py"
    importer.write_text(importer.read_text() + "\n# Post-closure change.\n")
    next_task = app.start_task("Next task", ["README.md"])
    view = client.get(
        "/api/v1/workspace", headers=auth(), params={"task_id": task["task_id"]}
    ).json()
    assert view["history_total"] == 2
    assert view["active_task"]["task_id"] == next_task["task_id"]
    assert view["selected_task"]["state"] == "closed"
    assert view["tasks"][0]["task_id"] == next_task["task_id"]
    assert view["review"] == closed["final_review"]
    assert view["check_runs"][0]["verdict"] == "passed"
    assert view["check_runs"][0]["freshness"] == "historical"
    assert (
        client.get("/api/v1/workspace", headers=auth()).json()["selected_task"]["task_id"]
        == next_task["task_id"]
    )
    assert client.get("/api/v1/workspace?task_id=missing", headers=auth()).status_code == 404
    assert client.get("/api/v1/workspace").status_code == 401


def test_workspace_keeps_history_when_current_configuration_is_invalid(
    app: App, client: TestClient
) -> None:
    task = app.start_task("Work", ["README.md"])
    app.prepare_task()
    closed = app.close_task()
    (app.root / ".handoff/config.toml").write_text("not valid TOML {{{")
    before = retained_evidence(app)
    view = client.get("/api/v1/workspace", headers=auth()).json()
    assert view["observation_error"]["code"] == "invalid_configuration"
    assert view["selected_task"]["task_id"] == task["task_id"]
    assert len(view["briefs"]) == 1
    assert view["review"] == closed["final_review"]
    assert view["configuration"] is None
    assert retained_evidence(app) == before


def test_check_logs_are_authenticated_bounded_and_confined(app: App, client: TestClient) -> None:
    install_customer_fixture(app)
    app.start_task("Check identifiers", ["customer_app/importer.py"])
    app.trust_check("preserve-leading-zeros")
    run = app.create_check_run("preserve-leading-zeros")
    route = f"/api/v1/check-runs/{run['run_id']}/log"
    assert client.get(route).status_code == 401
    assert client.get("/api/v1/check-runs/missing/log", headers=auth()).status_code == 404
    assert client.get(route, headers=auth()).json() == {
        "available": False,
        "text": "",
        "truncated": False,
    }
    log = app.state_dir / "runs" / run["run_id"] / "output.log"
    log.parent.mkdir(parents=True)
    log.write_bytes(b"x" * (256 * 1024 + 100))
    response = client.get(route, headers=auth()).json()
    assert response["available"] is True and response["truncated"] is True
    assert len(response["text"]) == 256 * 1024
    log.unlink()
    outside = app.state_dir.parent / "outside.log"
    outside.write_text("Must not be exposed")
    log.symlink_to(outside)
    assert client.get(route, headers=auth()).status_code == 422


def test_ui_uses_its_own_listener_before_issuing_a_session_link(
    app: App, monkeypatch: pytest.MonkeyPatch
) -> None:
    create_server = socket.create_server
    with create_server(("127.0.0.1", 0)) as occupied:
        busy_port = occupied.getsockname()[1]
        served_ports = []

        def listen(address: tuple[str, int]) -> socket.socket:
            host, port = address
            return create_server((host, busy_port if port == 8765 else port))

        def serve(server: uvicorn.Server, sockets: list[socket.socket]) -> None:
            served_ports.append(sockets[0].getsockname()[1])
            assert server.config.port == served_ports[0]

        monkeypatch.setattr(socket, "create_server", listen)
        monkeypatch.setattr(uvicorn.Server, "run", serve)
        args = ["--root", str(app.root), "--state-dir", str(app.state_dir), "ui", "--no-open"]
        runner = CliRunner()
        pinned = runner.invoke(cli, [*args, "--port", str(busy_port)])
        assert isinstance(pinned.exception, HandOffError)
        assert "in use" in str(pinned.exception)
        assert "#token=" not in pinned.output
        assert not served_ports

        automatic = runner.invoke(cli, args)
        assert automatic.exit_code == 0, automatic.exception
        assert len(served_ports) == 1 and served_ports[0] != busy_port
        assert f"http://127.0.0.1:{served_ports[0]}/#token=" in automatic.output
