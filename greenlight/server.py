"""GreenLight API and live console.

Endpoints:
  GET  /                         the console (a single HTML page)
  GET  /health                   database, sandbox and model readiness
  GET  /api/config               model, sandbox mode, whether credentials are set
  GET  /api/cases                the cases a run can be started on, and the rules drill
  POST /api/runs                 start a run: {"case": "case_03", "max_cost_usd": 1.0}
  GET  /api/runs                 recent runs
  GET  /api/runs/{id}            one run: totals, result, steps, tool calls, cost per agent
  GET  /api/runs/{id}/events     the run's events as Server-Sent Events (live, resumable)
  POST /api/runs/{id}/approve    a human approves a verified fix: {"note": "..."}; this, and
                                 only this, opens the pull request (see github_pr.py)
  POST /api/runs/{id}/pr         retry the pull request after it failed
  POST /api/runs/{id}/reject     a human rejects it: {"note": "..."}
  POST /api/reset                delete every stored run (refused while a run is going)

Start it with:  uvicorn greenlight.server:create_app --factory --port 8000
(the database is GREENLIGHT_DB, default ./greenlight.db)
"""

import asyncio
import json
import os
import threading
from pathlib import Path

import httpx
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse, StreamingResponse
from pydantic import BaseModel, Field

from greenlight import loop
from greenlight.context import Limits
from greenlight.github_pr import GitHubConfig, PullRequestError, open_pull_request
from greenlight.llm import configured_model, configured_provider, credentials_present, key_variable
from greenlight.sandbox import SandboxConfig, sandbox_status
from greenlight.store import Store

ROOT = Path(__file__).resolve().parent.parent
STATIC = Path(__file__).resolve().parent / "static"
DRILLS = ROOT / "drills"  # shows the hard rules at work; never part of the evaluation
POLL_S = 0.25        # how often the event stream checks for new events
KEEPALIVE_S = 15.0   # comment line so proxies do not close an idle stream


class StartRun(BaseModel):
    case: str
    max_cost_usd: float | None = Field(default=None, gt=0, le=50)


class Decision(BaseModel):
    note: str = ""


def create_app(db_path=None, cases_dir=None, llm_factory=None, sandbox_mode=None,
               github: GitHubConfig | None = None, github_client: httpx.Client | None = None) -> FastAPI:
    """llm_factory(limits) -> LLM lets tests use a scripted model; None means the real API.
    github / github_client override the GitHub settings (default: from the environment)."""
    store = Store(db_path or os.environ.get("GREENLIGHT_DB", ROOT / "greenlight.db"))
    store.mark_interrupted()
    cases_dir = Path(cases_dir or os.environ.get("GREENLIGHT_CASES_DIR", ROOT / "cases"))
    start_lock = threading.Lock()  # one run at a time: they share the sandbox and the budget

    app = FastAPI(title="GreenLight")
    app.state.store = store
    app.state.threads = {}

    def case_folders() -> list[Path]:
        """The evaluation cases, then the drills."""
        return [p for folder in (cases_dir, DRILLS) if folder.is_dir()
                for p in sorted(folder.iterdir()) if (p / "project").is_dir()]

    def find_case(case_id: str) -> Path:
        # Only the name of a listed folder is accepted: no paths, no "..".
        for case in case_folders():
            if case.name == case_id:
                return case
        raise HTTPException(404, f"unknown case {case_id!r}")

    def metadata(case: Path) -> dict:
        file = case / "metadata.json"
        return json.loads(file.read_text(encoding="utf-8")) if file.exists() else {}

    def get_or_404(run_id: str) -> dict:
        run = store.get_run(run_id)
        if run is None:
            raise HTTPException(404, f"unknown run {run_id!r}")
        return run

    def execute(run_id: str, case: Path, max_cost: float | None) -> None:
        limits = Limits.from_env()
        if max_cost is not None:
            limits.max_cost_usd = max_cost
        try:
            llm = llm_factory(limits) if llm_factory else None
            result = loop.run(case / "project", llm=llm, limits=limits, sandbox_mode=sandbox_mode,
                              listener=lambda event: store.add_event(run_id, event),
                              fixer_told_rules=metadata(case).get("fixer_told_rules", True))
            store.finish_run(run_id, result)
        except Exception as exc:  # a bug outside the loop's own handling: record it, never hide it
            store.fail_run(run_id, f"{type(exc).__name__}: {exc}")
            store.add_note(run_id, "run_crashed", agent="server", error=f"{type(exc).__name__}: {exc}")

    @app.get("/")
    def console():
        return FileResponse(STATIC / "console.html")

    @app.get("/health")
    def health():
        """200 while the app and its database work; "degraded" when runs cannot
        succeed yet (no sandbox, no API key). 503 if the database fails."""
        checks, ready = {}, True
        try:
            store.active_run()
            checks["database"] = {"ok": True, "detail": "sqlite ok"}
        except Exception as exc:
            checks["database"] = {"ok": False, "detail": f"{type(exc).__name__}: {exc}"}
            return JSONResponse({"status": "down", "checks": checks}, status_code=503)
        config = SandboxConfig.from_env()
        if sandbox_mode:
            config.mode = sandbox_mode
        ok, detail = sandbox_status(config)
        checks["sandbox"] = {"ok": ok, "detail": detail}
        has_key = credentials_present()
        checks["model"] = {"ok": has_key, "detail": f"{configured_provider()} {configured_model()}"
                           + ("" if has_key else ": no API key set")}
        ready = ok and has_key
        return {"status": "ok" if ready else "degraded", "checks": checks}

    @app.get("/api/config")
    def config():
        return {
            "provider": configured_provider(),
            "model": configured_model(),
            "sandbox": sandbox_mode or os.environ.get("GREENLIGHT_SANDBOX", "docker"),
            "max_cost_usd": Limits.from_env().max_cost_usd,
            "pull_requests": "mock" if (github or GitHubConfig.from_env()).mock else
                             f"github:{(github or GitHubConfig.from_env()).repo}",
            # Only a hint: Anthropic can also use an `ant auth login` profile.
            "api_key_set": credentials_present(),
            "key_variable": key_variable(),
        }

    @app.get("/api/cases")
    def cases():
        found = []
        for case in case_folders():
            meta = metadata(case)
            # expected_outcome is not shown to the agents; it is fine for the human console.
            found.append({"id": case.name, "bug_type": meta.get("bug_type", ""),
                          "description": meta.get("description", ""), "drill": case.parent == DRILLS})
        return found

    @app.post("/api/runs", status_code=201)
    def start_run(body: StartRun):
        case = find_case(body.case)
        with start_lock:
            active = store.active_run()
            if active:
                raise HTTPException(409, f"run {active} is still going; wait for it to finish")
            run_id = store.create_run(str(case / "project"), case_id=body.case,
                                      model=configured_model())
        thread = threading.Thread(target=execute, args=(run_id, case, body.max_cost_usd),
                                  name=f"run-{run_id}", daemon=True)
        app.state.threads[run_id] = thread
        thread.start()
        return {"id": run_id}

    @app.get("/api/runs")
    def list_runs():
        return store.list_runs()

    @app.get("/api/runs/{run_id}")
    def get_run(run_id: str):
        run = get_or_404(run_id)
        run["steps_detail"] = store.steps(run_id)
        run["tool_calls"] = store.tool_calls(run_id)
        run["cost_by_agent"] = store.cost_by_agent(run_id)
        return run

    @app.get("/api/runs/{run_id}/events")
    async def events(run_id: str, request: Request, after: int = 0):
        get_or_404(run_id)
        # A reconnecting browser sends the last id it saw; resume after it.
        after = int(request.headers.get("last-event-id") or after)

        async def stream():
            last, idle = after, 0.0
            while True:
                status = (await asyncio.to_thread(store.get_run, run_id))["status"]
                new = await asyncio.to_thread(store.events, run_id, last)
                for event in new:
                    last = event["seq"]
                    yield f"id: {last}\ndata: {json.dumps(event, default=str)}\n\n"
                # Status was read before the events, so nothing is missed at the end.
                if status != "running":
                    yield "event: end\ndata: {}\n\n"
                    return
                if await request.is_disconnected():
                    return
                idle = 0.0 if new else idle + POLL_S
                if idle >= KEEPALIVE_S:
                    idle = 0.0
                    yield ": keepalive\n\n"
                await asyncio.sleep(POLL_S)

        return StreamingResponse(stream(), media_type="text/event-stream",
                                 headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})

    def decide(run_id: str, approval: str, note: str) -> dict:
        run = get_or_404(run_id)
        if not store.set_approval(run_id, approval, note):
            raise HTTPException(409, f"run is {run['status']} with approval {run['approval']}; "
                                     "only a fix_ready run waiting for a decision can be approved or rejected")
        store.add_note(run_id, "human_decision", decision=approval, note=note)
        return store.get_run(run_id)

    def publish(run_id: str) -> dict:
        """Open the PR for an approved run. A failure is recorded and shown, and can be retried."""
        run = store.get_run(run_id)
        try:
            pr = open_pull_request(run, github or GitHubConfig.from_env(), github_client)
        except (PullRequestError, httpx.HTTPError) as exc:
            store.set_pr_error(run_id, f"{type(exc).__name__}: {exc}")
            store.add_note(run_id, "pr_failed", agent="github", error=f"{type(exc).__name__}: {exc}")
        else:
            store.set_pr(run_id, pr.url, pr.mode, pr.body)
            store.add_note(run_id, "pr_opened", agent="github", mode=pr.mode, url=pr.url, branch=pr.branch)
        return store.get_run(run_id)

    @app.post("/api/runs/{run_id}/approve")
    def approve(run_id: str, body: Decision):
        decide(run_id, "approved", body.note)
        return publish(run_id)  # only reached after a human approved

    @app.post("/api/runs/{run_id}/pr")
    def retry_pr(run_id: str):
        run = get_or_404(run_id)
        if run["approval"] != "approved" or run["pr_url"]:
            raise HTTPException(409, "a pull request can only be retried for an approved run that has none yet")
        return publish(run_id)

    @app.post("/api/runs/{run_id}/reject")
    def reject(run_id: str, body: Decision):
        return decide(run_id, "rejected", body.note)

    @app.post("/api/reset")
    def reset():
        with start_lock:
            active = store.active_run()
            if active:
                raise HTTPException(409, f"run {active} is still going; reset after it finishes")
            store.reset()
        return {"ok": True}

    return app
