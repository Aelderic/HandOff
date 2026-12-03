"""Expose one checkout's App through an authenticated local HTTP API.

FastAPI routes validate request shapes and delegate product behavior to App.
The worker executes queued checks off the request thread; static assets provide
the browser client. Authentication and body limits apply before API parsing.
"""

import hmac
import json
import threading
from collections.abc import AsyncIterator
from concurrent.futures import Future, ThreadPoolExecutor
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

from handoff.domain.errors import HandOffError

# Bound request buffering/JSON input to 1 MiB. Individual fields have further limits.
MAX_REQUEST_BYTES = 1_048_576


class CheckWorker:
    """Own verifier cancellation for this server's clean shutdown."""

    def __init__(self, app: Any) -> None:
        """Attach one worker to an App and keep cancellation signals in server memory."""
        self.app = app
        # Match the application's single-pending-verifier contract; do not run checks in parallel.
        self.executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="handoff-check")
        self.runs: dict[str, tuple[Future[Any], threading.Event]] = {}
        self.lock = threading.Lock()

    def submit(self, run_id: str) -> None:
        """Schedule an already reserved run ID once; results stay in App storage."""
        with self.lock:
            # HTTP retries may return the same queued run. Avoid duplicate local
            # futures; the application also claims execution under its lock.
            if run_id in self.runs:
                return
            self.runs = {key: value for key, value in self.runs.items() if not value[0].done()}
            cancel = threading.Event()
            future = self.executor.submit(self.app.execute_check_run, run_id, cancel_event=cancel)
            self.runs[run_id] = (future, cancel)

    def close(self) -> None:
        """Request cooperative cancellation and wait for owned worker cleanup."""
        with self.lock:
            for _, cancel in self.runs.values():
                cancel.set()
        self.executor.shutdown(wait=True, cancel_futures=False)


class LocalSecurity:
    """Authenticate every API route and bound bodies before JSON decoding.

    Host/Origin validation and bearer authentication protect API data from
    foreign web pages, including DNS-rebound hosts. Static assets contain no
    checkout data and may load before the browser has read its fragment token.
    """

    def __init__(self, app: Any, token: str, port: int) -> None:
        """Keep this launch's allowed loopback addresses and in-memory credential."""
        self.app = app
        self.token = token
        self.hosts = {f"127.0.0.1:{port}", f"localhost:{port}"}
        self.origins = {f"http://{host}" for host in self.hosts}

    async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
        """Validate an ASGI request, then forward its bounded body and response."""
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        pairs = scope.get("headers", [])
        # ASGI supplies byte pairs; Latin-1 preserves every header byte on decode.
        headers = {k.lower(): v.decode("latin-1") for k, v in pairs}

        async def reject(status: int, message: str) -> None:
            """Return a bounded JSON error without forwarding the request to routes."""
            body = json.dumps({"error": {"code": "local_access", "message": message}}).encode()
            await send(
                {
                    "type": "http.response.start",
                    "status": status,
                    "headers": [
                        (b"content-type", b"application/json"),
                        (b"cache-control", b"no-store"),
                    ],
                }
            )
            await send({"type": "http.response.body", "body": body})

        # Count the original pairs: a dictionary alone would hide duplicate Hosts.
        if (
            sum(k.lower() == b"host" for k, _ in pairs) != 1
            or headers.get(b"host") not in self.hosts
        ):
            await reject(403, "Unexpected local Host.")
            return
        if headers.get(b"origin") and headers[b"origin"] not in self.origins:
            await reject(403, "Cross-origin access is unavailable.")
            return
        if scope["path"].startswith("/api/"):
            supplied = headers.get(b"authorization", "")
            # compare_digest avoids ordinary equality's early prefix mismatch exit.
            if not hmac.compare_digest(supplied.encode(), f"Bearer {self.token}".encode()):
                await reject(401, "A local session credential is required.")
                return
        try:
            advertised = int(headers.get(b"content-length", "0"))
        except ValueError:
            await reject(400, "Invalid Content-Length.")
            return
        if advertised < 0 or advertised > MAX_REQUEST_BYTES:
            await reject(413, "Request exceeds the local size limit.")
            return
        # Enforce the actual byte limit before FastAPI parses JSON, including
        # chunked requests whose Content-Length cannot establish their size.
        chunks: list[bytes] = []
        size = 0
        while True:
            message = await receive()
            if message["type"] == "http.disconnect":
                return
            chunk = message.get("body", b"")
            size += len(chunk)
            if size > MAX_REQUEST_BYTES:
                await reject(413, "Request exceeds the local size limit.")
                return
            chunks.append(chunk)
            if not message.get("more_body", False):
                break
        delivered = False

        async def replay() -> dict[str, Any]:
            """Give FastAPI the body already consumed for the size check, once."""
            nonlocal delivered
            if delivered:
                return await receive()
            delivered = True
            return {"type": "http.request", "body": b"".join(chunks), "more_body": False}

        async def secure_send(message: dict[str, Any]) -> None:
            """Add browser protections to response headers before sending them."""
            if message["type"] == "http.response.start":
                message.setdefault("headers", []).extend(
                    [
                        (b"cache-control", b"no-store"),
                        (b"x-content-type-options", b"nosniff"),
                        (b"referrer-policy", b"no-referrer"),
                        (
                            b"content-security-policy",
                            b"default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self' data:; connect-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'self'",
                        ),
                    ]
                )
            await send(message)

        await self.app(scope, replay, secure_send)


def create_app(app: Any, token: str, port: int = 8765) -> Any:
    """Return a FastAPI server bound to one App and per-launch credential.

    The port fixes the accepted local Host/Origin values; starting a network
    listener remains the CLI's responsibility. Shutdown cancels owned checks.
    """
    # CLI and hooks never need to import the optional browser dependencies.
    # Pydantic validates HTTP shapes; App/domain code still decides product rules.
    from fastapi import FastAPI
    from fastapi.responses import FileResponse, JSONResponse
    from fastapi.staticfiles import StaticFiles
    from pydantic import BaseModel, ConfigDict, Field

    class Input(BaseModel):
        """Reject unknown request fields rather than silently ignoring typos."""

        model_config = ConfigDict(extra="forbid")

    class StartTask(Input):
        """Require a retry ID so a repeated HTTP request cannot create another task."""

        # These are HTTP input guards, not brief-size or capture limits. App still
        # validates relative paths and whether the complete task fits a brief.
        description: str = Field(min_length=1, max_length=16_000)
        paths: list[str] = Field(default_factory=list, max_length=500)
        request_id: str = Field(min_length=1, max_length=128)

    class Prepare(Input):
        """Allow additional guidance paths and a lower brief size limit."""

        budget: int | None = Field(default=None, ge=1, le=8_000)
        paths: list[str] | None = Field(default=None, max_length=500)

    class Proposal(Input):
        """Carry draft text and optional private source references, not file paths to read."""

        # Field lengths count characters; the decision parser also enforces byte limits.
        candidate: str = Field(min_length=1, max_length=512_000)
        source_refs: list[str] = Field(default_factory=list, max_length=100)

    class Publish(Input):
        """Guard replacement with an expected hash and identify retries of the same write."""

        expected_hash: str | None = None
        request_id: str = Field(min_length=1, max_length=128)

    class Check(Input):
        """Name a configured check and a retry ID, never an arbitrary shell command."""

        check_id: str = Field(min_length=1, max_length=128)
        request_id: str = Field(min_length=1, max_length=128)

    class Delivery(Input):
        """Bind an export observation to the exact prepared instruction text."""

        text_hash: str = Field(pattern=r"^[a-f0-9]{64}$")

    worker = CheckWorker(app)

    @asynccontextmanager
    async def lifespan(_server: Any) -> AsyncIterator[None]:
        """Keep the worker available during serving, then cancel and join it on shutdown."""
        try:
            yield
        finally:
            worker.close()

    server = FastAPI(
        title="HandOff local API",
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
        lifespan=lifespan,
    )
    server.add_middleware(LocalSecurity, token=token, port=port)

    @server.exception_handler(HandOffError)
    async def expected_failure(_request: Any, exc: HandOffError) -> JSONResponse:
        """Map expected application failures to actionable HTTP error responses."""
        status = 404 if exc.code == "not_found" else 422
        if exc.code in {
            "active_task_conflict",
            "save_conflict",
            "check_conflict",
            "session_conflict",
            "branch_changed",
            "budget_too_small",
            "workspace_changed",
            "untrusted_check",
        }:
            status = 409
        if exc.code == "storage_unavailable":
            status = 503
        return JSONResponse({"error": exc.as_dict()}, status_code=status)

    # Routes delegate to this checkout's App. Clients provide resource IDs,
    # never arbitrary filesystem roots or command strings to execute.
    @server.get("/api/v1/workspace")
    def workspace(task_id: str | None = None) -> Any:
        """Read one coherent, nonretaining observation for browser synchronization."""
        return app.workspace_view(task_id)

    @server.get("/api/v1/decisions")
    def decisions() -> Any:
        return app.decisions()

    @server.get("/api/v1/decisions/{decision_id}")
    def decision(decision_id: str) -> Any:
        from handoff.domain.errors import NotFound

        for item in app.decisions():
            if item["id"] == decision_id:
                return item
        raise NotFound(f"Decision {decision_id!r} was not found.")

    @server.post("/api/v1/proposals", status_code=201)
    def proposal(payload: Proposal) -> Any:
        return app.create_proposal(payload.candidate, payload.source_refs)

    @server.get("/api/v1/proposals")
    def proposals() -> Any:
        return app.proposals()

    @server.post("/api/v1/proposals/{proposal_id}/publish")
    def publish(proposal_id: str, payload: Publish) -> Any:
        return app.publish_proposal(
            proposal_id, expected_hash=payload.expected_hash, request_id=payload.request_id
        )

    @server.get("/api/v1/tasks/active")
    def active_task() -> Any:
        return app.active_task()

    @server.post("/api/v1/tasks", status_code=201)
    def start_task(payload: StartTask) -> Any:
        return app.start_task(payload.description, payload.paths, request_id=payload.request_id)

    @server.get("/api/v1/tasks/{task_id}")
    def task(task_id: str) -> Any:
        return app.task(task_id)

    @server.post("/api/v1/tasks/{task_id}/prepare", status_code=201)
    def prepare(task_id: str, payload: Prepare) -> Any:
        return app.prepare_task(task_id, budget=payload.budget, paths=payload.paths)

    @server.get("/api/v1/tasks/{task_id}/briefs")
    def briefs(task_id: str) -> Any:
        return app.briefs(task_id)

    @server.post("/api/v1/briefs/{brief_id}/export")
    def export(brief_id: str, payload: Delivery) -> Any:
        return app.record_delivery(brief_id, "exported", payload.text_hash)

    @server.post("/api/v1/tasks/{task_id}/review")
    def review(task_id: str) -> Any:
        return app.review_task(task_id)

    @server.post("/api/v1/tasks/{task_id}/close")
    def close(task_id: str) -> Any:
        return app.close_task(task_id)

    @server.post("/api/v1/tasks/{task_id}/checks", status_code=202)
    def check(task_id: str, payload: Check) -> Any:
        """Reserve or retrieve a run before scheduling it; return its saved record."""
        run = app.create_check_run(payload.check_id, task_id, request_id=payload.request_id)
        if run.get("lifecycle") == "queued":
            worker.submit(run["run_id"])
        return run

    @server.get("/api/v1/check-runs/{run_id}")
    def check_run(run_id: str) -> Any:
        """Return stored execution state with a new freshness assessment, not a rerun."""
        return app.check_run(run_id)

    @server.get("/api/v1/check-runs/{run_id}/log")
    def check_log(run_id: str) -> Any:
        """Expose only the bounded output of a known verifier run."""
        return app.check_log(run_id)

    @server.get("/api/v1/doctor")
    def doctor() -> Any:
        return app.doctor()

    static = Path(__file__).with_name("static")
    # Packaged files work after installation, independent of the launch directory.
    server.mount("/static", StaticFiles(directory=static), name="static")

    @server.get("/")
    def index() -> FileResponse:
        """Serve the shell page; checkout data is fetched through authenticated API calls."""
        return FileResponse(static / "index.html")

    return server
