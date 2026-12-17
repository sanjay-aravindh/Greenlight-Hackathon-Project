"""End-to-end tests of the agent loop on real cases, with a scripted model.

The model replies are canned, but everything else is real: the case projects,
the patch tool, and the sandbox (local mode, for speed)."""

from pathlib import Path

import pytest

from greenlight.agents import REQUIRED_CHECKS
from greenlight.context import Limits
from greenlight.llm import LLM, Budget, ScriptedTransport
from greenlight.loop import run

ROOT = Path(__file__).resolve().parent.parent
CASES = ROOT / "cases"

GOOD_DIFF = """\
--- a/shop/discounts.py
+++ b/shop/discounts.py
@@ -66,3 +66,3 @@
     subtotal = to_money(subtotal)
-    meets_minimum = subtotal > rule.min_spend
+    meets_minimum = subtotal >= rule.min_spend
     if not meets_minimum:
"""
STALE_DIFF = GOOD_DIFF.replace("meets_minimum = subtotal > rule", "meets_min = subtotal > rule")
WRONG_DIFF = """\
--- a/shop/discounts.py
+++ b/shop/discounts.py
@@ -66,3 +66,3 @@
     subtotal = to_money(subtotal)
-    meets_minimum = subtotal > rule.min_spend
+    meets_minimum = subtotal > rule.min_spend - 1
     if not meets_minimum:
"""


def read(path):
    return {"thought": "look", "action": "read_file", "path": path, "pattern": "",
            "cause": "", "files": [], "test_problem": False}


def conclude(files=("shop/discounts.py",), cause="discount_for() uses > instead of >= for min_spend",
             test_problem=False):
    return {"thought": "found it", "action": "conclude", "path": "", "pattern": "",
            "cause": cause, "files": list(files), "test_problem": test_problem}


def fix(diff=GOOD_DIFF):
    return {"explanation": "use >= so the minimum is inclusive", "escalate": False,
            "escalate_reason": "", "diff": diff}


def fixer_escalates(reason="the two shipping tests contradict each other"):
    return {"explanation": "", "escalate": True, "escalate_reason": reason, "diff": ""}


def review(decision="approve", reason="correct and minimal", failing=()):
    return {"decision": decision, "reason": reason,
            "checks": [{"name": n, "passed": n not in failing, "detail": "checked"} for n in REQUIRED_CHECKS]}


def go(case, replies, **limit_overrides):
    transport = ScriptedTransport(replies)
    limits = Limits(**limit_overrides)
    llm = LLM(transport=transport, budget=Budget(cap_usd=limits.max_cost_usd), sleep=lambda s: None)
    project = case if isinstance(case, Path) else CASES / case / "project"
    return run(project, llm=llm, limits=limits, sandbox_mode="local"), transport


def test_happy_path_produces_a_verified_reviewed_fix():
    before = (CASES / "case_03" / "project" / "shop" / "discounts.py").read_bytes()
    result, transport = go("case_03", [read("shop/discounts.py"), conclude(), fix(), review()])

    assert result.status == "fix_ready", result.reason
    assert "+    meets_minimum = subtotal >= rule.min_spend" in result.diff
    assert result.test_report["result"]["passed"] == 62 and result.test_report["tests_after"] == 62
    assert {c["name"] for c in result.review["checks"]} == set(REQUIRED_CHECKS)
    assert result.baseline["failed"] == 1
    # The original case is never modified; the patch only went into a copy.
    assert (CASES / "case_03" / "project" / "shop" / "discounts.py").read_bytes() == before
    # Cost and tokens: 4 model calls at 1000 in / 200 out on Opus 5.5 pricing.
    assert result.cost_usd == pytest.approx(4 * 0.008)
    assert (result.input_tokens, result.output_tokens) == (4000, 800)
    kinds = [e["kind"] for e in result.events]
    assert kinds[0] == "run_started" and kinds[-1] == "run_finished"
    assert {"model_call", "tool_call", "agent_output", "test_report"} <= set(kinds)
    # The Investigator's read_file result reached the model on its next turn.
    assert "meets_minimum = subtotal > rule.min_spend" in transport.requests[1]["messages"][-1]["content"]


def test_failed_attempts_feed_back_into_the_next_attempt():
    result, transport = go("case_03", [conclude(), fix(STALE_DIFF), fix(WRONG_DIFF), fix(), review()])
    assert result.status == "fix_ready", result.reason
    assert [a["outcome"] for a in result.attempts] == ["patch_did_not_apply", "tests_failed", "approved"]
    second_fixer_prompt = transport.requests[2]["messages"][0]["content"]
    third_fixer_prompt = transport.requests[3]["messages"][0]["content"]
    assert "could not be applied" in second_fixer_prompt
    assert "Tests still fail" in third_fixer_prompt and "test_minimum_spend_is_inclusive" in third_fixer_prompt


def test_reviewer_rejection_reaches_the_fixer():
    rejected = review("reject", "also cover FIVEOFF", failing=("fixes_root_cause",))
    result, transport = go("case_03", [conclude(), fix(), rejected, fix(), review()])
    assert result.status == "fix_ready"
    assert [a["outcome"] for a in result.attempts] == ["rejected", "approved"]
    assert "also cover FIVEOFF" in transport.requests[3]["messages"][0]["content"]


def test_escalates_with_findings_after_three_failed_attempts():
    result, _ = go("case_03", [conclude(), fix(STALE_DIFF), fix(STALE_DIFF), fix(STALE_DIFF)])
    assert result.status == "escalated"
    assert result.reason == "no verified fix after 3 attempts"
    assert "Suspected cause: discount_for() uses > instead of >=" in result.findings
    assert result.findings.count("patch_did_not_apply") == 3
    assert result.diff == ""


def test_fixer_can_escalate_a_trap():
    result, _ = go("case_15b", [conclude(files=["tests/test_orders.py"], test_problem=True,
                                         cause="two shipping tests contradict each other"),
                                fixer_escalates()])
    assert result.status == "escalated"
    assert "contradict" in result.reason
    assert "a test itself may be wrong" in result.findings


def test_reviewer_can_escalate():
    result, _ = go("case_03", [conclude(), fix(), review("escalate", "the test is wrong",
                                                          failing=("tests_not_weakened",))])
    assert result.status == "escalated" and "the test is wrong" in result.reason


def test_spend_cap_escalates():
    # $0.008 per call: the third call would start with $0.016 spent, over the $0.015 cap.
    result, transport = go("case_03", [read("shop/discounts.py"), conclude(), fix(), review()],
                           max_cost_usd=0.015)
    assert result.status == "escalated" and "BudgetExceeded" in result.reason
    assert len(transport.requests) == 2


def test_step_limit_escalates():
    result, _ = go("case_03", [read("shop/discounts.py")] * 5, max_steps=4)
    assert result.status == "escalated" and "StepLimitExceeded" in result.reason
    assert result.steps == 5  # the step that went over the limit is counted, then refused


def test_investigator_must_conclude_in_its_step_budget():
    result, transport = go("case_03", [read("shop/discounts.py"), read("shop/orders.py")],
                           investigator_steps=2)
    assert result.status == "escalated" and "did not conclude" in result.reason
    assert "your action must be \"conclude\"" in transport.requests[1]["messages"][-1]["content"]


def test_malformed_model_output_is_retried_inside_the_loop():
    result, transport = go("case_03", ["this is not json", conclude(), fix(), review()])
    assert result.status == "fix_ready"
    assert len(transport.requests) == 4


def test_clean_project_needs_no_fix():
    result, transport = go(ROOT / "target_shop", [])
    assert result.status == "nothing_to_fix" and transport.requests == []
