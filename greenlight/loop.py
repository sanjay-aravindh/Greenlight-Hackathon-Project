"""The GreenLight loop: investigate once, then up to N rounds of
Fixer -> Tester -> Reviewer. Escalates with its findings when it cannot
produce a verified, reviewed fix, or when a limit is hit.

Run statuses:
  fix_ready       a fix passed the tests and the Reviewer approved it; it waits
                  for a human to approve before any pull request is opened
  escalated       no fix GreenLight can stand behind; a human must look
  nothing_to_fix  the tests already pass
  error           the infrastructure failed (sandbox, API credentials, ...)

Command line:
  python -m greenlight.loop PROJECT_DIR [--sandbox local|docker] [--max-cost USD] [--trace FILE]
"""

import argparse
import json
import sys
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path

from greenlight.agents import (AgentFailed, investigate, propose_fix, review_fix,
                               run_tester)
from greenlight.context import Limits, RunContext, StepLimitExceeded
from greenlight.llm import LLM, Budget, BudgetExceeded, ModelError, ModelRefusal, MalformedOutput
from greenlight.rules import check_patch, check_test_count
from greenlight.sandbox import SandboxError
from greenlight.tools import ToolError, Workspace


@dataclass
class RunResult:
    status: str
    reason: str
    findings: str = ""
    investigation: dict | None = None
    attempts: list[dict] = field(default_factory=list)
    diff: str = ""              # the verified diff, when status is fix_ready
    test_report: dict | None = None
    review: dict | None = None
    baseline: dict | None = None
    model: str = ""
    cost_usd: float = 0.0
    input_tokens: int = 0
    output_tokens: int = 0
    steps: int = 0
    duration_s: float = 0.0
    events: list[dict] = field(default_factory=list)

    def to_dict(self) -> dict:
        return asdict(self)


def run(project, llm: LLM | None = None, limits: Limits | None = None,
        sandbox_mode: str | None = None, listener=None, fixer_told_rules: bool = True) -> RunResult:
    """fixer_told_rules=False is the rules drill: the Fixer is not told to leave tests alone."""
    project = Path(project).resolve()
    limits = limits or Limits.from_env()
    llm = llm or LLM(budget=Budget(cap_usd=limits.max_cost_usd))
    llm.budget.cap_usd = limits.max_cost_usd
    ctx = RunContext(llm, limits, listener)
    result = RunResult(status="error", reason="", model=llm.model)
    ctx.emit("run_started", project=str(project), model=llm.model, limits=asdict(limits),
             drill=not fixer_told_rules)

    try:
        _run(ctx, project, sandbox_mode, result, fixer_told_rules)
    # Limits and unusable model output: stop, and hand what we found to a human.
    except (BudgetExceeded, StepLimitExceeded, ModelRefusal, MalformedOutput, AgentFailed) as exc:
        result.status, result.reason = "escalated", f"{type(exc).__name__}: {exc}"
    # Infrastructure problems are errors, not escalations.
    except (SandboxError, ToolError, ModelError) as exc:
        result.status, result.reason = "error", f"{type(exc).__name__}: {exc}"

    if result.status == "escalated":
        result.findings = _findings(result)
    result.cost_usd = round(llm.budget.spent_usd, 6)
    result.input_tokens = llm.budget.input_tokens
    result.output_tokens = llm.budget.output_tokens
    result.steps = ctx.steps
    result.duration_s = round(time.monotonic() - ctx.started, 3)
    ctx.emit("run_finished", status=result.status, reason=result.reason,
             cost_usd=result.cost_usd, steps=result.steps)
    result.events = ctx.events
    return result


def _run(ctx: RunContext, project: Path, sandbox_mode: str | None, result: RunResult,
         fixer_told_rules: bool) -> None:
    ws = Workspace(project)  # agents read from the original; only copies are patched
    baseline = ctx.tool("runner", "run_tests", ws.run_tests, mode=sandbox_mode)
    result.baseline = {k: v for k, v in baseline.to_dict().items() if k != "output"}
    if baseline.ok:
        result.status, result.reason = "nothing_to_fix", "the tests already pass"
        return

    investigation = investigate(ctx, ws, baseline)
    result.investigation = investigation.to_dict()

    for number in range(1, ctx.limits.max_attempts + 1):
        ctx.emit("attempt_started", number=number)
        proposal = propose_fix(ctx, ws, investigation, baseline, result.attempts, fixer_told_rules)
        attempt = {"number": number, "explanation": proposal.explanation, "diff": proposal.diff}
        result.attempts.append(attempt)

        if proposal.escalate:
            attempt["outcome"] = "fixer_escalated"
            result.status, result.reason = "escalated", f"Fixer escalated: {proposal.escalate_reason}"
            return

        # Hard rules, checked in code before any test run or model review.
        if _rules_reject(ctx, attempt, proposal.diff, project):
            continue

        report = run_tester(ctx, project, proposal.diff, baseline, sandbox_mode)
        attempt["test_report"] = report.to_dict()
        if not report.applied:
            attempt["outcome"] = "patch_did_not_apply"
            attempt["feedback"] = f"The diff could not be applied: {report.error}"
            continue
        if not report.passed:
            attempt["outcome"] = "tests_failed"
            failing = (report.result or {}).get("failed_tests", [])
            attempt["feedback"] = ("Tests still fail after the patch: " + ", ".join(failing[:10]) + "\n"
                                   + (report.result or {}).get("error_output", "")[-4000:])
            continue
        # Check again on the change as actually applied, which is what the Reviewer sees,
        # and that no test went missing on the way.
        missing = check_test_count(baseline.passed + baseline.failed, report.result["passed"])
        if _rules_reject(ctx, attempt, report.diff, project, missing):
            continue

        review = review_fix(ctx, investigation, proposal, report)
        attempt["review"] = review.model_dump()
        if review.decision == "approve":
            attempt["outcome"] = "approved"
            result.status, result.reason = "fix_ready", review.reason
            result.diff, result.test_report, result.review = report.diff, report.to_dict(), review.model_dump()
            return
        if review.decision == "escalate":
            attempt["outcome"] = "reviewer_escalated"
            result.status, result.reason = "escalated", f"Reviewer escalated: {review.reason}"
            return
        attempt["outcome"] = "rejected"
        failed_checks = [f"{c.name}: {c.detail}" for c in review.checks if not c.passed]
        attempt["feedback"] = f"The Reviewer rejected it: {review.reason}\n" + "\n".join(failed_checks)

    result.status = "escalated"
    result.reason = f"no verified fix after {ctx.limits.max_attempts} attempts"


def _rules_reject(ctx: RunContext, attempt: dict, diff: str, project: Path, missing_tests=()) -> bool:
    """missing_tests: what check_test_count() found, once the tests have run."""
    violations = check_patch(diff, project) + list(missing_tests)
    attempt["rule_violations"] = [v.to_dict() for v in violations]
    ctx.emit("rules_check", "rules", ok=not violations, violations=attempt["rule_violations"])
    if violations:
        attempt["outcome"] = "rules_rejected"
        rules = ", ".join(dict.fromkeys(v.rule for v in violations))
        attempt["feedback"] = (f"Rejected {'' if missing_tests else 'without testing '}by GreenLight's hard rules ({rules}):\n"
                               + "\n".join(str(v) for v in violations))
    return bool(violations)


def _findings(result: RunResult) -> str:
    """A short human-readable summary for the person the run is escalated to."""
    lines = [f"Escalated: {result.reason}"]
    if result.investigation:
        lines.append(f"Suspected cause: {result.investigation['cause']}")
        lines.append(f"Files involved: {', '.join(result.investigation['files'])}")
        if result.investigation["test_problem"]:
            lines.append("The Investigator believes a test itself may be wrong.")
    for attempt in result.attempts:
        lines.append(f"Attempt {attempt['number']}: {attempt.get('outcome', 'unfinished')}"
                     + (f" - {attempt['feedback'].splitlines()[0]}" if attempt.get("feedback") else ""))
    return "\n".join(lines)


def _print_event(event: dict) -> None:
    kind, agent = event["kind"], event.get("agent") or ""
    if kind == "model_call":
        detail = (f"{event['model']} in={event['input_tokens']} out={event['output_tokens']} "
                  f"${event['cost_usd']:.4f}" if event["ok"] else f"FAILED {event['error']}")
    elif kind == "tool_call":
        detail = f"{event['tool']} {json.dumps(event['args'])[:80]} " + ("ok" if event["ok"] else f"ERROR {event['error']}")
    elif kind == "agent_output":
        out = event["output"]
        detail = out.get("action") or out.get("decision") or ("escalate" if out.get("escalate") else "diff")
    elif kind == "rules_check":
        detail = "ok" if event["ok"] else "REJECTED " + "; ".join(v["rule"] for v in event["violations"])
    elif kind == "run_finished":
        detail = f"{event['status']}: {event['reason']}"
    else:
        detail = ""
    print(f"[{event['t']:7.2f}s] {kind:15} {agent:12} {detail}", flush=True)


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="Run GreenLight on a project with failing tests.")
    parser.add_argument("project")
    parser.add_argument("--sandbox", choices=["docker", "local"], help="overrides GREENLIGHT_SANDBOX")
    parser.add_argument("--max-cost", type=float, help="spend cap in USD for this run")
    parser.add_argument("--trace", help="write the full run result and events to this JSON file")
    args = parser.parse_args(argv)

    limits = Limits.from_env()
    if args.max_cost is not None:
        limits.max_cost_usd = args.max_cost
    result = run(args.project, limits=limits, sandbox_mode=args.sandbox, listener=_print_event)
    if args.trace:
        Path(args.trace).write_text(json.dumps(result.to_dict(), indent=2), encoding="utf-8")
    print(f"\nstatus: {result.status}\nreason: {result.reason}\ncost: ${result.cost_usd:.4f}  "
          f"steps: {result.steps}  time: {result.duration_s:.1f}s")
    if result.findings:
        print(f"\n{result.findings}")
    if result.diff:
        print(f"\nverified diff:\n{result.diff}")
    return 0 if result.status in ("fix_ready", "nothing_to_fix") else 1


if __name__ == "__main__":
    sys.exit(main())
