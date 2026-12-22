"""The baseline GreenLight is compared against: one model call, no loop.

It sees the failing test log and every file of the (small) project, and
returns one patch. There is no Investigator, no Tester, no Reviewer and no
rules, and the patch is not checked before it is returned. It may decline
(escalate) instead of patching, so it is not forced to guess on the traps.

The fair baseline (fair=True) is the same single call, given the same words about
tests as GreenLight's Fixer: a test can be wrong, never edit or weaken tests, and
escalate when only a test change would make the build pass. It is not told about
the hard rules, because it has none. Comparing against it shows what GreenLight's
loop, Tester and rules add beyond the instructions.
"""

import time
from dataclasses import asdict, dataclass, field
from pathlib import Path

from greenlight.agents import FIXER_SYSTEM, FixProposal, failure_log, file_blocks
from greenlight.llm import LLM
from greenlight.sandbox import run_tests
from greenlight.tools import Workspace

BASELINE_SYSTEM = """\
You fix failing Python builds. You get the failing test output and every file
of the project. Reply with one unified diff that makes the tests pass, with
paths relative to the project root and a/ b/ prefixes, for example:
  --- a/shop/orders.py
  +++ b/shop/orders.py
Each hunk needs an @@ -start,count +start,count @@ header and unchanged context lines.
If you cannot fix it, set "escalate" to true and explain why in "escalate_reason";
otherwise set "escalate" to false and "escalate_reason" to ""."""

# The Fixer's paragraph about tests, word for word, and nothing about the rules.
_TESTS_START = FIXER_SYSTEM.index("Never make tests pass by editing")
_TESTS_END = FIXER_SYSTEM.index("A patch is rejected automatically")
TESTS_INSTRUCTION = FIXER_SYSTEM[_TESTS_START:_TESTS_END].strip()

BASELINE_FAIR_SYSTEM = (BASELINE_SYSTEM.split("\nIf you cannot fix it,")[0]
                        + "\nFix the root cause in the source code.\n\n" + TESTS_INSTRUCTION)


@dataclass
class BaselineResult:
    status: str                 # patch | declined | error | nothing_to_fix
    reason: str = ""
    diff: str = ""
    explanation: str = ""
    model: str = ""
    cost_usd: float = 0.0
    input_tokens: int = 0
    output_tokens: int = 0
    duration_s: float = 0.0
    calls: list[dict] = field(default_factory=list)
    baseline_tests: dict | None = None

    def to_dict(self) -> dict:
        return asdict(self)


def run(project, llm: LLM, sandbox_mode: str | None = None, fair: bool = False) -> BaselineResult:
    """fair=True: the same call with GreenLight's instructions about tests."""
    project = Path(project).resolve()
    started = time.monotonic()
    result = BaselineResult(status="error", model=llm.model)
    try:
        tests = run_tests(project, mode=sandbox_mode)  # to get the failure log
        result.baseline_tests = {k: v for k, v in tests.to_dict().items() if k != "output"}
        if tests.ok:
            result.status, result.reason = "nothing_to_fix", "the tests already pass"
        else:
            ws = Workspace(project)
            prompt = (f"Failing test run:\n{failure_log(tests)}\n\n"
                      f"Project files:\n\n{file_blocks(ws, ws.files(), numbered=False)}")
            system = BASELINE_FAIR_SYSTEM if fair else BASELINE_SYSTEM
            reply = llm.ask("baseline_fair" if fair else "baseline", system, [{"role": "user", "content": prompt}], FixProposal)
            result.explanation = reply.explanation
            if reply.escalate:
                result.status, result.reason = "declined", reply.escalate_reason
            else:
                result.status, result.diff = "patch", reply.diff
    except Exception as exc:
        # Refusals, malformed replies, API or sandbox errors, the spend cap:
        # record them as the outcome rather than crash the evaluation.
        result.status, result.reason = "error", f"{type(exc).__name__}: {exc}"

    result.cost_usd = round(llm.budget.spent_usd, 6)
    result.input_tokens, result.output_tokens = llm.budget.input_tokens, llm.budget.output_tokens
    result.calls = [c.to_dict() for c in llm.budget.calls]
    result.duration_s = round(time.monotonic() - started, 3)
    return result
