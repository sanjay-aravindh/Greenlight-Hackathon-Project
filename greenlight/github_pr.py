"""Open a pull request for an approved fix. Only ever called after a human approves.

Settings (environment variables):
  GITHUB_TOKEN              a token that can push branches and open PRs; without it -> mock mode
  GREENLIGHT_GITHUB_REPO    "owner/name"; without it -> mock mode
  GREENLIGHT_GITHUB_BASE    the branch to target (default "main")
  GREENLIGHT_GITHUB_PATH    folder inside the repo that holds the project (default: repo root)
  GREENLIGHT_GITHUB_API     API base URL (default https://api.github.com)
  GREENLIGHT_PR_DIR         where mock mode writes its pull requests (default ./pull_requests)

Real mode applies the verified diff to the files as they are on the base branch,
so if the repo no longer matches what was tested the PR fails rather than
overwriting anything. All files go in one commit on a new branch.

Mock mode writes the same title, description and diff to a markdown file.
"""

import os
from dataclasses import dataclass
from pathlib import Path

import httpx

from greenlight.tls import tls_context

from greenlight.patch import PatchError, apply_to_text, parse_diff

ROOT = Path(__file__).resolve().parent.parent


class PullRequestError(Exception):
    pass


@dataclass
class GitHubConfig:
    token: str = ""
    repo: str = ""
    base: str = "main"
    path: str = ""
    api: str = "https://api.github.com"
    mock_dir: str = str(ROOT / "pull_requests")

    @property
    def mock(self) -> bool:
        return not (self.token and self.repo)

    @classmethod
    def from_env(cls) -> "GitHubConfig":
        env = os.environ
        return cls(
            token=env.get("GITHUB_TOKEN", ""),
            repo=env.get("GREENLIGHT_GITHUB_REPO", ""),
            base=env.get("GREENLIGHT_GITHUB_BASE", "main"),
            path=env.get("GREENLIGHT_GITHUB_PATH", "").strip("/"),
            api=env.get("GREENLIGHT_GITHUB_API", "https://api.github.com").rstrip("/"),
            mock_dir=env.get("GREENLIGHT_PR_DIR", str(ROOT / "pull_requests")),
        )


@dataclass
class PullRequest:
    mode: str      # github | mock
    url: str
    branch: str
    title: str
    body: str


# ------------------------------------------------------------ description

def branch_name(run: dict) -> str:
    return f"greenlight/{run.get('case_id') or 'fix'}-{run['id']}"


def build_title(run: dict) -> str:
    cause = (run["result"]["investigation"] or {}).get("cause", "").strip().splitlines()[0:1]
    cause = cause[0] if cause else "fix failing tests"
    return f"GreenLight: {cause[:90]}" + ("…" if len(cause) > 90 else "")


def build_body(run: dict) -> str:
    """The PR description: cause, diff summary, test results and reviewer checks."""
    res = run["result"]
    inv = res["investigation"] or {}
    approved = next((a for a in res["attempts"] if a.get("outcome") == "approved"), {})
    report = res["test_report"] or {}
    after = report.get("result") or {}
    before = res["baseline"] or {}
    review = res["review"] or {}

    lines = ["## Cause", "", inv.get("cause", "(not recorded)"), ""]
    if approved.get("explanation"):
        lines += ["## Fix", "", approved["explanation"], ""]

    lines += ["## Diff summary", "", "| File | Added | Removed |", "|---|---:|---:|"]
    total_add = total_del = 0
    for patch in parse_diff(res["diff"]):
        added = sum(len(h.added) for h in patch.hunks)
        removed = sum(len(h.removed) for h in patch.hunks)
        total_add, total_del = total_add + added, total_del + removed
        lines.append(f"| `{patch.path}` | +{added} | -{removed} |")
    lines += [f"| **Total** | **+{total_add}** | **-{total_del}** |", "",
              "<details><summary>Full diff</summary>", "", "```diff", res["diff"].rstrip("\n"), "```", "",
              "</details>", ""]

    lines += ["## Test results", "",
              "| | Passed | Failed | Errors |", "|---|---:|---:|---:|",
              f"| Before the fix | {before.get('passed', '?')} | {before.get('failed', '?')} | {before.get('errors', '?')} |",
              f"| After the fix | {after.get('passed', '?')} | {after.get('failed', '?')} | {after.get('errors', '?')} |",
              "",
              f"Tests collected before → after: {report.get('tests_before', '?')} → {report.get('tests_after', '?')}. "
              f"Run in the `{after.get('mode', '?')}` sandbox in {after.get('duration', 0):.1f}s.", ""]
    if before.get("failed_tests"):
        # Entries look like "FAILED tests/x.py::test_y"; drop pytest's status word.
        lines += ["Previously failing, now passing:", ""] + \
                 [f"- `{t.split(' ', 1)[-1]}`" for t in before["failed_tests"]] + [""]

    lines += ["## Reviewer checks", "", f"Decision: **{review.get('decision', '?')}**. {review.get('reason', '')}", "",
              "| Check | Result | Detail |", "|---|---|---|"]
    for check in review.get("checks", []):
        detail = check["detail"].replace("|", "\\|").replace("\n", " ")
        lines.append(f"| {check['name'].replace('_', ' ')} | {'✅ pass' if check['passed'] else '❌ fail'} | {detail} |")
    lines += ["", "Hard rules (no deleted or renamed tests, no removed assertions, no skip/xfail, "
              "at most 40 changed lines, nothing outside the project): ✅ passed", ""]

    lines += ["## Approval", "",
              f"Approved by a human in the GreenLight console."
              + (f" Note: {run['approval_note']}" if run.get("approval_note") else ""), "",
              f"<sub>Run `{run['id']}` · {run['model']} · {run['steps']} steps · "
              f"{run['input_tokens']:,} input / {run['output_tokens']:,} output tokens · "
              f"${run['cost_usd']:.4f} · {len(res['attempts'])} attempt(s)</sub>"]
    return "\n".join(lines) + "\n"


# --------------------------------------------------------------- opening

def open_pull_request(run: dict, config: GitHubConfig | None = None,
                      client: httpx.Client | None = None) -> PullRequest:
    """Create the branch and PR for an approved run (or the mock equivalent)."""
    if run.get("status") != "fix_ready" or run.get("approval") != "approved":
        raise PullRequestError("a pull request is only opened for a verified fix a human has approved")
    if not (run.get("result") or {}).get("diff"):
        raise PullRequestError("the run has no verified diff")
    config = config or GitHubConfig.from_env()
    title, body, branch = build_title(run), build_body(run), branch_name(run)
    if config.mock:
        return _write_mock(run, config, title, body, branch)
    own_client = client is None
    client = client or httpx.Client(timeout=30, verify=tls_context())
    try:
        return _open_on_github(run, config, client, title, body, branch)
    finally:
        if own_client:
            client.close()


def _write_mock(run, config, title, body, branch) -> PullRequest:
    folder = Path(config.mock_dir)
    folder.mkdir(parents=True, exist_ok=True)
    file = folder / f"{branch.replace('/', '_')}.md"
    file.write_text(f"<!-- MOCK pull request: no GitHub token or repo set, nothing was pushed -->\n"
                    f"# {title}\n\nBranch: `{branch}` → `{config.base}`\n\n{body}", encoding="utf-8")
    return PullRequest("mock", f"mock://{file.name}", branch, title, body)


def _open_on_github(run, config, client, title, body, branch) -> PullRequest:
    api = f"{config.api}/repos/{config.repo}"
    headers = {"Authorization": f"Bearer {config.token}", "Accept": "application/vnd.github+json",
               "X-GitHub-Api-Version": "2022-11-28"}

    def call(method, url, **kwargs):
        resp = client.request(method, url, headers={**headers, **kwargs.pop("headers", {})}, **kwargs)
        if resp.status_code >= 400:
            message = resp.json().get("message", resp.text) if resp.headers.get("content-type", "").startswith(
                "application/json") else resp.text
            raise PullRequestError(f"GitHub {method} {url.removeprefix(config.api)} -> {resp.status_code}: {message}")
        return resp

    def repo_path(path):
        return f"{config.path}/{path}" if config.path else path

    base_sha = call("GET", f"{api}/git/ref/heads/{config.base}").json()["object"]["sha"]
    base_tree = call("GET", f"{api}/git/commits/{base_sha}").json()["tree"]["sha"]

    # Apply the verified diff to the files as they are on the base branch.
    tree = []
    for patch in parse_diff(run["result"]["diff"]):
        if patch.is_new:
            text = "\n".join(l for h in patch.hunks for l in h.added) + "\n"
        else:
            text = call("GET", f"{api}/contents/{repo_path(patch.old_path)}", params={"ref": base_sha},
                        headers={"Accept": "application/vnd.github.raw+json"}).text
            if patch.is_deleted:
                tree.append({"path": repo_path(patch.old_path), "mode": "100644", "type": "blob", "sha": None})
                continue
            try:
                text = apply_to_text(text, patch)
            except PatchError as exc:
                raise PullRequestError(f"the repo's {config.base} no longer matches the tested code: {exc}") from exc
            if patch.is_rename:
                tree.append({"path": repo_path(patch.old_path), "mode": "100644", "type": "blob", "sha": None})
        tree.append({"path": repo_path(patch.path), "mode": "100644", "type": "blob", "content": text})

    new_tree = call("POST", f"{api}/git/trees", json={"base_tree": base_tree, "tree": tree}).json()["sha"]
    commit = call("POST", f"{api}/git/commits", json={
        "message": f"{title}\n\nVerified by GreenLight run {run['id']} and approved by a human.",
        "tree": new_tree, "parents": [base_sha]}).json()["sha"]
    try:
        call("POST", f"{api}/git/refs", json={"ref": f"refs/heads/{branch}", "sha": commit})
    except PullRequestError as exc:
        # The branch name is unique to this run, so it exists only if an earlier
        # try of this same PR failed later on; point it at the new commit.
        if "Reference already exists" not in str(exc):
            raise
        call("PATCH", f"{api}/git/refs/heads/{branch}", json={"sha": commit, "force": True})
    pr = call("POST", f"{api}/pulls", json={"title": title, "head": branch, "base": config.base,
                                             "body": body}).json()
    return PullRequest("github", pr["html_url"], branch, title, body)
