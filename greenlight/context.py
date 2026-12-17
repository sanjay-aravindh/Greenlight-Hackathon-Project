"""Shared state for one GreenLight run: limits, step counting and the event trace.

Every model call and tool call goes through RunContext, so the step limit,
the per-tool timeout and the trace are enforced in one place.
"""

import os
import time
from dataclasses import asdict, dataclass

from greenlight.llm import LLM, CallRecord
from greenlight.sandbox import SandboxResult
from greenlight.tools import ToolError, call_with_timeout


class StepLimitExceeded(Exception):
    pass


@dataclass
class Limits:
    max_attempts: int = 3         # Fixer -> Tester -> Reviewer rounds
    max_steps: int = 40           # model calls + tool calls in the whole run
    max_cost_usd: float = 2.0     # spend cap for the whole run
    tool_timeout_s: float = 300.0  # per tool call (run_tests has its own sandbox timeout too)
    investigator_steps: int = 8   # read/search steps before the Investigator must conclude

    @classmethod
    def from_env(cls) -> "Limits":
        env = os.environ
        return cls(
            max_attempts=int(env.get("GREENLIGHT_MAX_ATTEMPTS", cls.max_attempts)),
            max_steps=int(env.get("GREENLIGHT_MAX_STEPS", cls.max_steps)),
            max_cost_usd=float(env.get("GREENLIGHT_MAX_COST_USD", cls.max_cost_usd)),
            tool_timeout_s=float(env.get("GREENLIGHT_TOOL_TIMEOUT", cls.tool_timeout_s)),
            investigator_steps=int(env.get("GREENLIGHT_INVESTIGATOR_STEPS", cls.investigator_steps)),
        )


class RunContext:
    def __init__(self, llm: LLM, limits: Limits, listener=None):
        self.llm = llm
        self.limits = limits
        self.listener = listener
        self.events: list[dict] = []
        self.steps = 0
        self.started = time.monotonic()
        llm.on_call = self._on_model_call

    def emit(self, kind: str, agent: str | None = None, **data) -> dict:
        event = {"seq": len(self.events) + 1, "t": round(time.monotonic() - self.started, 3),
                 "kind": kind, "agent": agent, **data}
        self.events.append(event)
        if self.listener:
            self.listener(event)
        return event

    def step(self) -> None:
        self.steps += 1
        if self.steps > self.limits.max_steps:
            raise StepLimitExceeded(f"step limit of {self.limits.max_steps} reached")

    def ask(self, agent: str, system: str, messages: list[dict], schema):
        """A model call that counts as one step (its retries do not)."""
        self.step()
        reply = self.llm.ask(agent, system, messages, schema)
        self.emit("agent_output", agent, output=reply.model_dump())
        return reply

    def tool(self, agent: str, name: str, fn, **kwargs):
        """Run a tool with the per-tool timeout and record it in the trace."""
        self.step()
        started = time.monotonic()
        try:
            result = call_with_timeout(fn, self.limits.tool_timeout_s, **kwargs)
        except ToolError as exc:
            self.emit("tool_call", agent, tool=name, args=_short(kwargs), ok=False,
                      error=str(exc), duration_s=round(time.monotonic() - started, 3))
            raise
        self.emit("tool_call", agent, tool=name, args=_short(kwargs), ok=True,
                  duration_s=round(time.monotonic() - started, 3), output=_preview(result))
        return result

    def _on_model_call(self, record: CallRecord) -> None:
        data = record.to_dict()
        self.emit("model_call", data.pop("agent"), **data)

    def to_dict(self) -> dict:
        return {"limits": asdict(self.limits), "steps": self.steps}


def _short(kwargs: dict) -> dict:
    return {key: (value if not isinstance(value, str) or len(value) < 300 else value[:300] + "...")
            for key, value in kwargs.items()}


def _preview(result):
    if isinstance(result, SandboxResult):
        data = result.to_dict()
        data.pop("output")
        return data
    if isinstance(result, str):
        return result if len(result) < 2000 else result[:2000] + "..."
    if isinstance(result, list):
        return result[:50]
    return result
