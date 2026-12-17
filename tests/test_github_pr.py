"""Pull requests: only after approval, a full description, real GitHub API calls
(against an in-memory fake GitHub) and mock mode."""

import json
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient

from greenlight.context import Limits
from greenlight.github_pr import GitHubConfig, PullRequestError, build_body, open_pull_request
from greenlight.llm import LLM, Budget, ScriptedTransport
from greenlight.loop import run as run_loop
from greenlight.server import create_app
from greenlight.store import Store
from test_loop import CASES, conclude, fix, review
from test_server import HAPPY, Scripts, wait_done

ROOT = Path(__file__).resolve().parent.parent
CASE_FILE = (CASES / "case_03" / "project" / "shop" / "discounts.py").read_text(encoding="utf-8")
FIXED_FILE = (ROOT / "target_shop" / "shop" / "discounts.py").read_text(encoding="utf-8")


class FakeGitHub:
    """Just enough of the GitHub REST API, kept in memory."""

    def __init__(self, files, prefix="", fail=None):
        self.files = {f"{prefix}{k}": v for k, v in files.items()}
        self.refs = {"main": "c0"}
        self.trees, self.commits, self.pulls, self.calls = [], [], [], []
        self.fail = fail or {}  # (method, path suffix) -> (status, message)

    def handler(self, request: httpx.Request) -> httpx.Response:
        assert request.headers["authorization"] == "Bearer t0ken"
        path = request.url.path.removeprefix("/repos/owner/repo")
        self.calls.append((request.method, path))
        for (method, suffix), (status, message) in self.fail.items():
            if request.method == method and path.endswith(suffix):
                return httpx.Response(status, json={"message": message})
        body = json.loads(request.content) if request.content else None
        if path.startswith("/git/ref/heads/"):
            sha = self.refs.get(path.rsplit("/", 1)[1])
            return httpx.Response(200, json={"object": {"sha": sha}}) if sha else httpx.Response(404, json={"message": "Not Found"})
        if path == "/git/commits/c0":
            return httpx.Response(200, json={"sha": "c0", "tree": {"sha": "t0"}})
        if path.startswith("/contents/"):
            name = path.removeprefix("/contents/")
            assert request.url.params["ref"] == "c0"
            if name not in self.files:
                return httpx.Response(404, json={"message": "Not Found"})
            return httpx.Response(200, text=self.files[name])
        if path == "/git/trees":
            self.trees.append(body)
            return httpx.Response(201, json={"sha": "t1"})
        if path == "/git/commits":
            self.commits.append(body)
            return httpx.Response(201, json={"sha": "c1"})
        if path == "/git/refs":
            name = body["ref"].removeprefix("refs/heads/")
            if name in self.refs:
                return httpx.Response(422, json={"message": "Reference already exists"})
            self.refs[name] = body["sha"]
            return httpx.Response(201, json={"ref": body["ref"]})
        if request.method == "PATCH" and path.startswith("/git/refs/heads/"):
            self.refs[path.removeprefix("/git/refs/heads/")] = body["sha"]
            return httpx.Response(200, json={})
        if path == "/pulls":
            self.pulls.append(body)
            return httpx.Response(201, json={"number": 7, "html_url": "https://github.com/owner/repo/pull/7"})
        return httpx.Response(404, json={"message": f"fake has no {path}"})

    def client(self):
        return httpx.Client(transport=httpx.MockTransport(self.handler))


def no_network():
    def refuse(request):
        raise AssertionError(f"unexpected request {request.method} {request.url}")
    return httpx.Client(transport=httpx.MockTransport(refuse))


def github(path=""):
    return GitHubConfig(token="t0ken", repo="owner/repo", path=path, api="https://api.github.test")


@pytest.fixture(scope="module")
def approved_run(tmp_path_factory):
    """A real (scripted-model) run of case_03, stored and approved by a 'human'."""
    limits = Limits()
    llm = LLM(transport=ScriptedTransport([conclude(), fix(), review()]), budget=Budget(cap_usd=2), sleep=lambda s: None)
    result = run_loop(CASES / "case_03" / "project", llm=llm, limits=limits, sandbox_mode="local")
    assert result.status == "fix_ready"
    store = Store(tmp_path_factory.mktemp("db") / "runs.db")
    run_id = store.create_run(str(CASES / "case_03" / "project"), case_id="case_03")
    store.finish_run(run_id, result)
    assert store.set_approval(run_id, "approved", "ship it")
    return store.get_run(run_id)


# ------------------------------------------------------------ description

def test_description_has_cause_diff_tests_and_checks(approved_run):
    body = build_body(approved_run)
    assert "## Cause\n\ndiscount_for() uses > instead of >= for min_spend" in body
    assert "## Fix\n\nuse >= so the minimum is inclusive" in body
    assert "| `shop/discounts.py` | +1 | -1 |" in body and "**+1** | **-1**" in body
    assert "+    meets_minimum = subtotal >= rule.min_spend" in body
    assert "| Before the fix | 61 | 1 | 0 |" in body and "| After the fix | 62 | 0 | 0 |" in body
    assert "- `tests/test_discounts.py::test_minimum_spend_is_inclusive`" in body  # previously failing
    for check in ("fixes root cause", "tests pass", "tests not weakened", "minimal change", "no unrelated changes"):
        assert f"| {check} | ✅ pass |" in body
    assert "Note: ship it" in body and "Hard rules" in body
    assert "$0.0240" in body


# ---------------------------------------------------------- only after approval

@pytest.mark.parametrize("change", [{"approval": "pending"}, {"approval": "rejected"}, {"approval": None},
                                    {"status": "escalated"}])
def test_no_pull_request_without_human_approval(approved_run, change, tmp_path):
    run = {**approved_run, **change}
    with pytest.raises(PullRequestError, match="approved"):
        open_pull_request(run, github(), no_network())
    with pytest.raises(PullRequestError):
        open_pull_request(run, GitHubConfig(mock_dir=str(tmp_path)), no_network())
    assert list(tmp_path.iterdir()) == []


# --------------------------------------------------------------- mock mode

@pytest.mark.parametrize("token,repo", [("", ""), ("", "owner/repo"), ("t0ken", "")])
def test_mock_mode_when_token_or_repo_missing(approved_run, tmp_path, token, repo):
    config = GitHubConfig(token=token, repo=repo, mock_dir=str(tmp_path))
    assert config.mock
    pr = open_pull_request(approved_run, config, no_network())
    assert pr.mode == "mock" and pr.url.startswith("mock://") and pr.branch == f"greenlight/case_03-{approved_run['id']}"
    text = (tmp_path / pr.url.removeprefix("mock://")).read_text(encoding="utf-8")
    assert text.startswith("<!-- MOCK pull request") and f"# {pr.title}" in text and pr.body in text


def test_config_from_env(monkeypatch):
    for var in ("GITHUB_TOKEN", "GREENLIGHT_GITHUB_REPO", "GREENLIGHT_GITHUB_PATH"):
        monkeypatch.delenv(var, raising=False)
    assert GitHubConfig.from_env().mock
    monkeypatch.setenv("GITHUB_TOKEN", "x")
    monkeypatch.setenv("GREENLIGHT_GITHUB_REPO", "a/b")
    monkeypatch.setenv("GREENLIGHT_GITHUB_PATH", "/app/")
    config = GitHubConfig.from_env()
    assert not config.mock and config.repo == "a/b" and config.path == "app" and config.base == "main"


# -------------------------------------------------------------- real mode

@pytest.mark.parametrize("prefix", ["", "app"])
def test_opens_a_branch_and_pr_on_github(approved_run, prefix):
    fake = FakeGitHub({"shop/discounts.py": CASE_FILE}, prefix=f"{prefix}/" if prefix else "")
    pr = open_pull_request(approved_run, github(prefix), fake.client())

    assert pr.mode == "github" and pr.url == "https://github.com/owner/repo/pull/7"
    # One commit on a new branch from main, holding the fixed file.
    path = f"{prefix}/shop/discounts.py" if prefix else "shop/discounts.py"
    assert fake.trees == [{"base_tree": "t0", "tree": [
        {"path": path, "mode": "100644", "type": "blob", "content": FIXED_FILE}]}]
    assert fake.commits[0]["parents"] == ["c0"] and fake.commits[0]["tree"] == "t1"
    assert fake.refs[pr.branch] == "c1"
    assert fake.pulls == [{"title": pr.title, "head": pr.branch, "base": "main", "body": pr.body}]
    assert pr.title.startswith("GreenLight: discount_for() uses > instead of >=")


def test_repo_that_drifted_from_the_tested_code_is_refused(approved_run):
    drifted = CASE_FILE.replace("meets_minimum = subtotal > rule.min_spend", "meets_min = subtotal > rule.min_spend")
    fake = FakeGitHub({"shop/discounts.py": drifted})
    with pytest.raises(PullRequestError, match="no longer matches the tested code"):
        open_pull_request(approved_run, github(), fake.client())
    assert fake.trees == [] and fake.pulls == [] and set(fake.refs) == {"main"}


@pytest.mark.parametrize("fail,expected", [
    (("GET", "/git/ref/heads/main"), "401: Bad credentials"),
    (("POST", "/git/trees"), "422: Invalid tree"),
    (("POST", "/pulls"), "403: Resource not accessible"),
])
def test_github_errors_are_reported(approved_run, fail, expected):
    status = int(expected.split(":")[0])
    fake = FakeGitHub({"shop/discounts.py": CASE_FILE}, fail={fail: (status, expected.split(": ", 1)[1])})
    with pytest.raises(PullRequestError, match=expected):
        open_pull_request(approved_run, github(), fake.client())


def test_missing_file_in_repo_is_reported(approved_run):
    fake = FakeGitHub({})
    with pytest.raises(PullRequestError, match="404: Not Found"):
        open_pull_request(approved_run, github(), fake.client())


# ------------------------------------------------------------- through the API

def make(tmp_path, scripts, **kwargs):
    app = create_app(db_path=tmp_path / "t.db", cases_dir=CASES, llm_factory=Scripts(*scripts),
                     sandbox_mode="local", **kwargs)
    return TestClient(app)


def finished_run(client):
    run_id = client.post("/api/runs", json={"case": "case_03"}).json()["id"]
    assert wait_done(client, run_id)["status"] == "fix_ready"
    return run_id


def test_approve_opens_a_mock_pr_and_reject_opens_none(tmp_path):
    prs = tmp_path / "prs"
    client = make(tmp_path, [HAPPY, HAPPY], github=GitHubConfig(mock_dir=str(prs)), github_client=no_network())
    assert client.get("/api/config").json()["pull_requests"] == "mock"

    rejected = finished_run(client)
    run = client.post(f"/api/runs/{rejected}/reject", json={}).json()
    assert run["pr_url"] == "" and not prs.exists()

    approved = finished_run(client)
    run = client.post(f"/api/runs/{approved}/approve", json={"note": "ok"}).json()
    assert run["approval"] == "approved" and run["pr_mode"] == "mock" and run["pr_url"].startswith("mock://")
    assert "## Reviewer checks" in run["pr_body"]
    assert len(list(prs.iterdir())) == 1
    events = [e for e in client.app.state.store.events(approved)]
    assert [e["kind"] for e in events[-2:]] == ["human_decision", "pr_opened"]
    assert client.post(f"/api/runs/{approved}/pr").status_code == 409  # already has one


def test_approve_opens_a_github_pr_and_a_failure_can_be_retried(tmp_path):
    fake = FakeGitHub({"shop/discounts.py": CASE_FILE}, fail={("POST", "/pulls"): (502, "Server Error")})
    client = make(tmp_path, [HAPPY], github=github(), github_client=fake.client())
    assert client.get("/api/config").json()["pull_requests"] == "github:owner/repo"
    run_id = finished_run(client)
    assert client.post(f"/api/runs/{run_id}/pr").status_code == 409  # not approved yet

    run = client.post(f"/api/runs/{run_id}/approve", json={}).json()
    assert run["approval"] == "approved" and run["pr_url"] == ""
    assert "502: Server Error" in run["pr_error"]

    branch = f"greenlight/case_03-{run_id}"
    assert branch in fake.refs  # the failed try had already made the branch
    fake.fail.clear()
    run = client.post(f"/api/runs/{run_id}/pr").json()
    assert ("PATCH", f"/git/refs/heads/{branch}") in fake.calls  # reused, not a second branch
    assert run["pr_url"] == "https://github.com/owner/repo/pull/7" and run["pr_mode"] == "github"
    assert run["pr_error"] == ""
