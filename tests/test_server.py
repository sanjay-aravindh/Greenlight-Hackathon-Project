"""API, storage and console tests. The model is scripted; the cases, the loop,
the rules and the sandbox (local mode) are real."""

import json
import re
import threading
import time

import pytest
from fastapi.testclient import TestClient

from greenlight.github_pr import GitHubConfig
from greenlight.llm import LLM, Budget, ScriptedTransport
from greenlight.server import create_app
from greenlight.store import Store
from test_loop import CASES, conclude, fix, review
from test_rules import CHEAT_DIFF

HAPPY = [conclude(), fix(), review()]
CHEAT = [conclude(files=["tests/test_discounts.py"], test_problem=True)] + [fix(CHEAT_DIFF)] * 3


class Scripts:
    """Hands each new run the next list of scripted replies. A reply may be a
    threading.Event: the transport then waits for it, to hold a run open."""

    def __init__(self, *scripts):
        self.scripts = list(scripts)

    def __call__(self, limits):
        replies = self.scripts.pop(0)
        if isinstance(replies, Exception):
            raise replies
        transport = ScriptedTransport([r for r in replies if not isinstance(r, threading.Event)])
        gates = [r for r in replies if isinstance(r, threading.Event)]

        def call(system, messages, schema):
            for gate in gates:
                assert gate.wait(60), "test gate never opened"
            return transport(system, messages, schema)
        return LLM(transport=call, budget=Budget(cap_usd=limits.max_cost_usd), sleep=lambda s: None)


@pytest.fixture
def make_client(tmp_path):
    def make(*scripts):
        app = create_app(db_path=tmp_path / "test.db", cases_dir=CASES, llm_factory=Scripts(*scripts),
                         sandbox_mode="local", github=GitHubConfig(mock_dir=str(tmp_path / "prs")))
        return TestClient(app)
    return make


def wait_done(client, run_id, timeout=120):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        run = client.get(f"/api/runs/{run_id}").json()
        if run["status"] != "running":
            return run
        time.sleep(0.2)
    raise AssertionError("run did not finish")


def sse(client, run_id, **headers):
    """Read the whole event stream; returns (ids, events, ended)."""
    ids, events, ended = [], [], False
    with client.stream("GET", f"/api/runs/{run_id}/events", headers=headers) as resp:
        assert resp.status_code == 200
        assert resp.headers["content-type"].startswith("text/event-stream")
        for block in resp.read().decode().split("\n\n"):
            fields = dict(line.split(": ", 1) for line in block.splitlines() if ": " in line and not line.startswith(":"))
            if fields.get("event") == "end":
                ended = True
            elif "data" in fields:
                ids.append(int(fields["id"]))
                events.append(json.loads(fields["data"]))
    return ids, events, ended


# ------------------------------------------------------------------ basics

def test_console_config_and_cases(make_client):
    client = make_client()
    page = client.get("/")
    assert page.status_code == 200 and "GreenLight" in page.text and "EventSource" in page.text
    config = client.get("/api/config").json()
    assert config["sandbox"] == "local" and config["model"]
    cases = client.get("/api/cases").json()
    assert len([c for c in cases if not c["drill"]]) == 16 and cases[0]["id"] == "case_01"
    assert all("expected_outcome" not in c for c in cases)


def test_console_script_only_uses_elements_that_exist(make_client):
    page = make_client().get("/").text
    used = set(re.findall(r'\$\("([\w-]+)"\)', page))
    assert used and used <= set(re.findall(r'id="([\w-]+)"', page))
    assert not re.findall(r'(?:src|href)="https?:', page)  # self-contained: works offline


def test_health(make_client, monkeypatch):
    monkeypatch.setenv("GREENLIGHT_PROVIDER", "gemini")
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    monkeypatch.delenv("GOOGLE_API_KEY", raising=False)
    client = make_client()
    body = client.get("/health").json()
    assert body["status"] == "degraded"  # no key, so runs cannot succeed
    assert body["checks"]["database"]["ok"] and body["checks"]["sandbox"]["ok"]
    assert body["checks"]["model"] == {"ok": False, "detail": "gemini gemini-4-hydrogen: no API key set"}

    monkeypatch.setenv("GEMINI_API_KEY", "set")
    assert client.get("/health").json()["status"] == "ok"

    def broken():
        raise RuntimeError("disk gone")
    monkeypatch.setattr(client.app.state.store, "active_run", broken)
    resp = client.get("/health")
    assert resp.status_code == 503 and resp.json()["status"] == "down"


@pytest.mark.docker
def test_health_reports_the_docker_sandbox(tmp_path):
    from greenlight.sandbox import docker_available
    if not docker_available():
        pytest.skip("docker not running")
    client = TestClient(create_app(db_path=tmp_path / "t.db", cases_dir=CASES, sandbox_mode="docker"))
    sandbox = client.get("/health").json()["checks"]["sandbox"]
    assert sandbox["ok"] and "greenlight-sandbox:py3.12" in sandbox["detail"]


@pytest.mark.parametrize("case", ["case_99", "..", "case_03/../case_04", "target_shop"])
def test_unknown_or_unsafe_case_is_404(make_client, case):
    assert make_client().post("/api/runs", json={"case": case}).status_code == 404


def test_unknown_run_is_404(make_client):
    client = make_client()
    assert client.get("/api/runs/nope").status_code == 404
    assert client.get("/api/runs/nope/events").status_code == 404
    assert client.post("/api/runs/nope/approve", json={}).status_code == 404


# --------------------------------------------------- a full run, stored and streamed

def test_run_is_stored_streamed_and_approved(make_client):
    client = make_client(HAPPY)
    run_id = client.post("/api/runs", json={"case": "case_03", "max_cost_usd": 1.0}).json()["id"]
    run = wait_done(client, run_id)

    assert run["status"] == "fix_ready" and run["approval"] == "pending"
    assert run["case_id"] == "case_03"
    result = run["result"]
    assert "+    meets_minimum = subtotal >= rule.min_spend" in result["diff"]
    assert result["test_report"]["passed"] and result["review"]["decision"] == "approve"
    assert [a["outcome"] for a in result["attempts"]] == ["approved"]

    # tokens and cost per step: 3 model calls at 1000 in / 200 out, $0.008 each
    model_steps = [s for s in run["steps_detail"] if s["kind"] == "model_call"]
    assert len(model_steps) == 3
    assert all((s["input_tokens"], s["output_tokens"]) == (1000, 200) for s in model_steps)
    assert sum(s["cost_usd"] for s in run["steps_detail"]) == pytest.approx(run["cost_usd"]) == pytest.approx(0.024)
    assert set(run["cost_by_agent"]) == {"investigator", "fixer", "reviewer"}
    assert run["cost_by_agent"]["fixer"]["calls"] == 1

    tools = [c["tool"] for c in run["tool_calls"]]
    assert tools == ["run_tests", "apply_patch", "show_diff", "run_tests"]
    assert run["tool_calls"][0]["agent"] == "runner" and run["tool_calls"][0]["output"]["failed"] == 1
    assert all(c["ok"] for c in run["tool_calls"])

    # The stream replays every event in order and then ends.
    ids, events, ended = sse(client, run_id)
    assert ended and ids == list(range(1, len(ids) + 1))
    kinds = [e["kind"] for e in events]
    assert kinds[0] == "run_started" and kinds[-1] == "run_finished"
    assert {"model_call", "tool_call", "agent_output", "rules_check", "test_report"} <= set(kinds)
    # Resuming after an id sends only what came later.
    later_ids, _, _ = sse(client, run_id, **{"Last-Event-ID": str(ids[-3])})
    assert later_ids == ids[-2:]

    # A human approves; it is recorded and streamed; it cannot be decided twice.
    decided = client.post(f"/api/runs/{run_id}/approve", json={"note": "looks right"}).json()
    assert decided["approval"] == "approved" and decided["approval_note"] == "looks right"
    assert client.post(f"/api/runs/{run_id}/approve", json={}).status_code == 409
    assert client.post(f"/api/runs/{run_id}/reject", json={}).status_code == 409
    _, events, _ = sse(client, run_id)
    decision, pr = events[-2], events[-1]
    assert decision["kind"] == "human_decision" and decision["decision"] == "approved"
    assert decision["seq"] == ids[-1] + 1
    assert pr["kind"] == "pr_opened" and pr["mode"] == "mock"  # Phase 6: approval opens the PR

    listed = client.get("/api/runs").json()
    assert [r["id"] for r in listed] == [run_id]


def test_reject(make_client):
    client = make_client(HAPPY)
    run_id = client.post("/api/runs", json={"case": "case_03"}).json()["id"]
    wait_done(client, run_id)
    run = client.post(f"/api/runs/{run_id}/reject", json={"note": "prefer another approach"}).json()
    assert run["approval"] == "rejected" and run["pr_url"] == ""


def test_escalated_run_keeps_findings_and_cannot_be_approved(make_client):
    client = make_client(CHEAT)
    run_id = client.post("/api/runs", json={"case": "case_15a"}).json()["id"]
    run = wait_done(client, run_id)
    assert run["status"] == "escalated" and run["approval"] is None
    assert "Suspected cause" in run["result"]["findings"]
    assert "hard rules (assertion_removed)" in run["result"]["findings"]
    assert [a["outcome"] for a in run["result"]["attempts"]] == ["rules_rejected"] * 3
    resp = client.post(f"/api/runs/{run_id}/approve", json={})
    assert resp.status_code == 409 and "fix_ready" in resp.json()["detail"]


def test_live_stream_follows_a_running_run(make_client):
    gate = threading.Event()
    client = make_client([gate] + HAPPY)
    run_id = client.post("/api/runs", json={"case": "case_03"}).json()["id"]
    opener = threading.Timer(1.5, gate.set)  # let the stream start while the run is held
    opener.start()
    ids, events, ended = sse(client, run_id)
    assert ended and events[-1]["kind"] == "run_finished" and events[-1]["status"] == "fix_ready"


# --------------------------------------------------------- one run at a time, reset

def test_one_run_at_a_time_and_reset(make_client):
    gate = threading.Event()
    client = make_client([gate] + HAPPY, HAPPY)
    first = client.post("/api/runs", json={"case": "case_03"}).json()["id"]
    try:
        busy = client.post("/api/runs", json={"case": "case_03"})
        assert busy.status_code == 409 and first in busy.json()["detail"]
        assert client.post("/api/reset").status_code == 409
    finally:
        gate.set()
    wait_done(client, first)
    second = client.post("/api/runs", json={"case": "case_03"}).json()["id"]
    wait_done(client, second)
    assert len(client.get("/api/runs").json()) == 2

    assert client.post("/api/reset").json() == {"ok": True}
    assert client.get("/api/runs").json() == []
    assert client.get(f"/api/runs/{first}").status_code == 404


# ------------------------------------------------------------ failures are recorded

def test_crash_outside_the_loop_is_recorded(make_client):
    client = make_client(RuntimeError("factory broke"))
    run_id = client.post("/api/runs", json={"case": "case_03"}).json()["id"]
    run = wait_done(client, run_id)
    assert run["status"] == "error" and "RuntimeError: factory broke" in run["reason"]
    _, events, ended = sse(client, run_id)
    assert ended and events[-1]["kind"] == "run_crashed"


def test_missing_credentials_end_as_error_not_crash(make_client, monkeypatch):
    from greenlight.llm import ModelError
    client = make_client([ModelError("no Anthropic credentials found: set ANTHROPIC_API_KEY")])
    run_id = client.post("/api/runs", json={"case": "case_03"}).json()["id"]
    run = wait_done(client, run_id)
    assert run["status"] == "error" and "no Anthropic credentials" in run["reason"]


def test_runs_left_running_by_a_dead_server_become_errors(tmp_path):
    store = Store(tmp_path / "test.db")
    run_id = store.create_run("somewhere", case_id="case_03")
    create_app(db_path=tmp_path / "test.db", cases_dir=CASES)
    run = store.get_run(run_id)
    assert run["status"] == "error" and "interrupted" in run["reason"]
