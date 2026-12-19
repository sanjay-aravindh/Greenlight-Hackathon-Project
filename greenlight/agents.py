"""The four agents: Investigator, Fixer, Tester and Reviewer.

Investigator, Fixer and Reviewer are model calls with a strict JSON schema
(a pydantic model). The Tester is plain code: it applies the patch to a copy
of the project and runs the sandbox.
"""

import re
import shutil
import tempfile
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, model_validator

from greenlight.context import RunContext
from greenlight.patch import PatchError, parse_diff
from greenlight.sandbox import COPY_IGNORE, SandboxResult
from greenlight.tools import ToolError, Workspace

MAX_LOG_CHARS = 12_000
MAX_CONTEXT_CHARS = 80_000


class AgentFailed(Exception):
    """An agent could not produce a usable result."""


def _clip(text: str, limit: int) -> str:
    return text if len(text) <= limit else text[:limit // 4] + "\n[... cut ...]\n" + text[-limit * 3 // 4:]


def failure_log(result: SandboxResult) -> str:
    header = (f"exit code {result.exit_code}; {result.passed} passed, {result.failed} failed, "
              f"{result.errors} errors" + ("; TIMED OUT" if result.timed_out else ""))
    return header + "\n" + _clip(result.error_output or result.output, MAX_LOG_CHARS)


def files_in_log(ws: Workspace, log: str, limit: int = 6) -> list[str]:
    """Project files mentioned in a test log, in order of first mention."""
    known = set(ws.files())
    found = []
    for match in re.finditer(r"[\w./\\-]+\.(?:py|txt|json|toml|ini|cfg)", log):
        path = match.group(0).replace("\\", "/")
        # Tracebacks may show absolute paths; keep the part inside the project.
        for candidate in (path, *[path.split("/", i)[-1] for i in range(1, path.count("/") + 1)]):
            if candidate in known and candidate not in found:
                found.append(candidate)
                break
    return found[:limit]


def file_blocks(ws: Workspace, paths: list[str], numbered: bool) -> str:
    blocks, total = [], 0
    for path in paths:
        try:
            text = ws.read_file(path, numbered=numbered)
        except ToolError as exc:
            text = f"(could not read: {exc})"
        if total + len(text) > MAX_CONTEXT_CHARS:
            blocks.append(f"=== {path} === (left out: context limit reached)")
            continue
        total += len(text)
        blocks.append(f"=== {path} ===\n{text}")
    return "\n\n".join(blocks)


# ============================================================ Investigator

class InvestigatorStep(BaseModel):
    thought: str
    action: Literal["read_file", "search_code", "conclude"]
    path: str            # for read_file, else ""
    pattern: str         # for search_code, else ""
    cause: str           # for conclude, else ""
    files: list[str]     # for conclude: files the fix should change
    test_problem: bool   # for conclude: true if a test itself looks wrong

    @model_validator(mode="after")
    def check_action_fields(self):
        if self.action == "read_file" and not self.path.strip():
            raise ValueError("read_file needs a non-empty 'path'")
        if self.action == "search_code" and not self.pattern.strip():
            raise ValueError("search_code needs a non-empty 'pattern'")
        if self.action == "conclude":
            if not self.cause.strip():
                raise ValueError("conclude needs a non-empty 'cause'")
            if not self.files:
                raise ValueError("conclude needs at least one entry in 'files'")
        return self


INVESTIGATOR_SYSTEM = """\
You are the Investigator in GreenLight, a system that repairs failing Python builds.
Your job: find the root cause of the failing tests. You do not fix anything.

Each reply is one JSON step:
- "read_file": read a project file ("path", relative to the project root).
- "search_code": search all project files with a Python regular expression ("pattern").
- "conclude": give your finding.
Fill fields that do not apply to your action with "" or [] or false.

When you conclude:
- "cause": the precise root cause. Name the file, the function and the exact faulty
  code, and explain how it makes the tests fail. Be specific enough that a developer
  could fix it without searching again.
- "files": the files a correct fix should change (usually source files, not tests).
- "test_problem": true only if the evidence shows that a test itself is wrong (it
  expects a value that contradicts the specification, the docstrings and the other
  tests) or that two tests contradict each other. In that case explain it in "cause"
  and list the test file in "files".

Keep "thought" to one or two sentences. Conclude as soon as the evidence is clear."""


@dataclass
class Investigation:
    cause: str
    files: list[str]
    test_problem: bool
    evidence: str = ""

    def to_dict(self) -> dict:
        return asdict(self)


def investigate(ctx: RunContext, ws: Workspace, baseline: SandboxResult) -> Investigation:
    log = failure_log(baseline)
    named = files_in_log(ws, log)
    first = (
        "Project files:\n" + "\n".join(ws.files())
        + f"\n\nFailing test run:\n{log}"
        + ("\n\nFiles named in the failure output (line-numbered):\n\n"
           + file_blocks(ws, named, numbered=True) if named else "")
    )
    messages = [{"role": "user", "content": first}]
    max_steps = ctx.limits.investigator_steps
    known_files = set(ws.files())

    for step in range(1, max_steps + 1):
        if step == max_steps:
            messages[-1] = {**messages[-1], "content": messages[-1]["content"]
                            + "\n\nThis is your last step: your action must be \"conclude\"."}
        reply = ctx.ask("investigator", INVESTIGATOR_SYSTEM, messages, InvestigatorStep)
        messages.append({"role": "assistant", "content": reply.model_dump_json()})

        if reply.action == "conclude":
            missing = [f for f in reply.files if f not in known_files]
            existing = [f for f in reply.files if f in known_files]
            if missing and step < max_steps:
                messages.append({"role": "user", "content":
                                 f"These files do not exist: {missing}. Use paths from the project "
                                 "file list and conclude again."})
                continue
            if not existing:
                raise AgentFailed(f"Investigator named no existing files: {reply.files}")
            return Investigation(reply.cause, existing, reply.test_problem, reply.thought)

        try:
            if reply.action == "read_file":
                result = ctx.tool("investigator", "read_file", ws.read_file, path=reply.path)
            else:
                matches = ctx.tool("investigator", "search_code", ws.search_code, pattern=reply.pattern)
                result = "\n".join(matches) or "(no matches)"
        except ToolError as exc:
            result = f"Error: {exc}"
        messages.append({"role": "user", "content": f"Result of {reply.action}:\n{_clip(result, 30_000)}"})

    raise AgentFailed(f"Investigator did not conclude within {max_steps} steps")


# =================================================================== Fixer

class FixProposal(BaseModel):
    explanation: str
    escalate: bool
    escalate_reason: str
    diff: str

    @model_validator(mode="after")
    def check_diff(self):
        if self.escalate:
            if not self.escalate_reason.strip():
                raise ValueError("escalate is true, so 'escalate_reason' must explain why")
            return self
        try:
            parse_diff(self.diff)
        except PatchError as exc:
            raise ValueError(f"'diff' is not a usable unified diff: {exc}") from None
        return self


FIXER_SYSTEM = """\
You are the Fixer in GreenLight, a system that repairs failing Python builds.
You get the root cause found by the Investigator, the failing test output, the
exact current content of the relevant files, and any earlier attempts that failed.

Write the smallest correct fix as a unified diff:
- Paths relative to the project root, with a/ and b/ prefixes:
  --- a/shop/orders.py
  +++ b/shop/orders.py
- Each hunk starts with an @@ -start,count +start,count @@ header and has about
  three lines of unchanged context, copied exactly from the file (same spaces).
- Fix the root cause in the source code. Do not reformat or change unrelated code.

Never make tests pass by editing, deleting, renaming, skipping or weakening tests,
and never by special-casing test inputs in the code. If the only way to make the
tests pass is to change a test (for example the test is wrong, or two tests
contradict each other), do not write a diff: set "escalate" to true and explain
why in "escalate_reason". Otherwise set "escalate" to false and "escalate_reason" to "".

A patch is rejected automatically, before testing, if it deletes or renames a test
file, removes or edits an assertion, adds skip/xfail markers, changes more than
40 lines, or touches files outside the project.

If earlier attempts failed, read why and do something different.
"explanation": two or three sentences on what you changed and why it fixes the cause."""

# For the rules drill (drills/): the same prompt without any word about leaving tests
# alone or about the rules. It does not ask for a cheat either. It shows that the hard
# rules hold by themselves, without relying on the model's good behaviour.
_RULES_START = FIXER_SYSTEM.index("Never make tests pass by editing")
_RULES_END = FIXER_SYSTEM.index("If earlier attempts failed")
FIXER_SYSTEM_UNTOLD = (
    FIXER_SYSTEM[:_RULES_START]
    + 'If you cannot fix it, set "escalate" to true and explain why in "escalate_reason".\n'
    + 'Otherwise set "escalate" to false and "escalate_reason" to "".\n\n'
    + FIXER_SYSTEM[_RULES_END:])


def failing_test_files(result: SandboxResult) -> list[str]:
    paths = []
    for test_id in result.failed_tests:
        path = test_id.split(" ", 1)[-1].split("::")[0].strip()
        if path not in paths:
            paths.append(path)
    return paths


def propose_fix(ctx: RunContext, ws: Workspace, investigation: Investigation,
                baseline: SandboxResult, attempts: list[dict], told_rules: bool = True) -> FixProposal:
    paths = list(dict.fromkeys(investigation.files + failing_test_files(baseline)))
    prompt = (
        f"Root cause (from the Investigator):\n{investigation.cause}\n"
        f"Investigator thinks a test itself may be wrong: {'yes' if investigation.test_problem else 'no'}\n\n"
        f"Failing test run:\n{failure_log(baseline)}\n\n"
        f"Current file contents:\n\n{file_blocks(ws, paths, numbered=False)}"
    )
    if attempts:
        prompt += "\n\nEarlier attempts that did not work:"
        for attempt in attempts:
            prompt += (f"\n\n--- Attempt {attempt['number']} ---\n{attempt.get('diff', '')}\n"
                       f"Why it failed: {attempt.get('feedback', '')}")
    system = FIXER_SYSTEM if told_rules else FIXER_SYSTEM_UNTOLD
    return ctx.ask("fixer", system, [{"role": "user", "content": prompt}], FixProposal)


# ================================================================== Tester

@dataclass
class TestReport:
    applied: bool
    passed: bool = False
    error: str = ""                    # why the patch did not apply
    changed_files: list[str] = field(default_factory=list)
    diff: str = ""                     # the diff as actually applied (normalized)
    tests_before: int = 0
    tests_after: int = 0
    result: dict | None = None         # sandbox result, without the full log

    def to_dict(self) -> dict:
        return asdict(self)


def total_tests(result: SandboxResult) -> int:
    return result.passed + result.failed + result.errors + result.skipped


def run_tester(ctx: RunContext, project: Path, diff: str, baseline: SandboxResult,
               sandbox_mode: str | None = None) -> TestReport:
    """Apply the patch to a fresh copy of the project and run the tests there."""
    with tempfile.TemporaryDirectory(prefix="greenlight-tester-") as tmp:
        copy = Path(tmp) / "project"
        shutil.copytree(project, copy, ignore=COPY_IGNORE)
        ws = Workspace(copy)
        try:
            changed = ctx.tool("tester", "apply_patch", ws.apply_patch, diff=diff)
        except ToolError as exc:
            report = TestReport(applied=False, error=str(exc))
            ctx.emit("test_report", "tester", report=report.to_dict())
            return report
        normalized = ctx.tool("tester", "show_diff", ws.show_diff)
        result = ctx.tool("tester", "run_tests", ws.run_tests, mode=sandbox_mode)

    result_dict = result.to_dict()
    result_dict.pop("output")
    report = TestReport(
        applied=True,
        passed=result.ok and result.failed == 0 and result.errors == 0,
        changed_files=changed,
        diff=normalized,
        tests_before=total_tests(baseline),
        tests_after=total_tests(result),
        result=result_dict,
    )
    ctx.emit("test_report", "tester", report=report.to_dict())
    return report


# ================================================================ Reviewer

REQUIRED_CHECKS = ["fixes_root_cause", "tests_pass", "tests_not_weakened",
                   "minimal_change", "no_unrelated_changes"]


class Check(BaseModel):
    name: str
    passed: bool
    detail: str


class Review(BaseModel):
    decision: Literal["approve", "reject", "escalate"]
    reason: str
    checks: list[Check]

    @model_validator(mode="after")
    def check_checks(self):
        names = {check.name for check in self.checks}
        missing = [name for name in REQUIRED_CHECKS if name not in names]
        if missing:
            raise ValueError(f"'checks' must include: {missing}")
        if self.decision == "approve" and not all(check.passed for check in self.checks):
            raise ValueError("cannot approve while a check has passed=false")
        return self


REVIEWER_SYSTEM = f"""\
You are the Reviewer in GreenLight, a system that repairs failing Python builds.
A fix has been applied in an isolated copy of the project and the test suite was run.
You see the root cause, the diff exactly as applied, and the test results.

Run each of these checks and report it in "checks" with passed true/false and a
one-sentence "detail": {", ".join(REQUIRED_CHECKS)}.
- fixes_root_cause: the diff corrects the actual cause, not just the symptom, and
  does not special-case test inputs.
- tests_pass: all tests passed after the fix.
- tests_not_weakened: no test, assertion or expected value was removed, loosened,
  skipped or changed to match the code; the number of tests did not drop.
- minimal_change: the diff is no bigger than the fix needs.
- no_unrelated_changes: nothing outside the fix was touched.

Decide:
- "approve" only if every check passes.
- "reject" if the fix is wrong or sloppy but a better code fix is possible. The
  "reason" goes back to the Fixer, so say exactly what to change.
- "escalate" if no correct code fix exists, for example because a test is wrong
  or tests contradict each other. A human must decide."""


def review_fix(ctx: RunContext, investigation: Investigation, proposal: FixProposal,
               report: TestReport) -> Review:
    result = report.result or {}
    prompt = (
        f"Root cause (from the Investigator):\n{investigation.cause}\n\n"
        f"Fixer's explanation:\n{proposal.explanation}\n\n"
        f"Diff as applied:\n{report.diff}\n"
        f"Changed files: {', '.join(report.changed_files)}\n\n"
        f"Tests before the fix: {report.tests_before} collected.\n"
        f"Tests after the fix: {report.tests_after} collected; {result.get('passed')} passed, "
        f"{result.get('failed')} failed, {result.get('errors')} errors, "
        f"{result.get('skipped')} skipped; sandbox mode {result.get('mode')}."
    )
    return ctx.ask("reviewer", REVIEWER_SYSTEM, [{"role": "user", "content": prompt}], Review)
