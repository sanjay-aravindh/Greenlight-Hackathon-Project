"""The one place GreenLight talks to a language model.

Every agent calls LLM.ask(), which:
  * asks for JSON that matches a pydantic model (structured outputs) and
    validates the reply with pydantic; if the reply is malformed it retries
    once, showing the model the validation error;
  * retries transient API errors (rate limits, overload, 5xx, network) with
    exponential backoff;
  * counts tokens and cost for every call and enforces a per-run spend cap.

Configuration comes from environment variables, never from code:
  ANTHROPIC_API_KEY        API key (read by the Anthropic SDK; an `ant auth login`
                           profile also works)
  GREENLIGHT_MODEL         model id, default claude-opus-5-5
  GREENLIGHT_EFFORT        low | medium | high | xhigh | max, default medium
  GREENLIGHT_FALLBACKS     1 (default) to let the API re-run a refused request on
                           a fallback model, 0 to turn that off

The network-facing part is the AnthropicTransport class. Tests and demos swap
it for ScriptedTransport, which replays canned replies.
"""

import json
import os
import random
import time
from dataclasses import asdict, dataclass, field
from typing import Callable, TypeVar

from pydantic import BaseModel, ValidationError

DEFAULT_MODEL = "claude-opus-5-5"

# USD per million tokens: (input, output, cache read). Cache writes cost 1.25x input.
PRICES = {
    "claude-opus-5-5": (4.00, 20.00, 0.20),
    "claude-sonnet-5-5": (2.00, 10.00, 0.10),
    "claude-haiku-5-5": (0.10, 0.50, 0.01),
    "claude-opus-5": (5.00, 25.00, 0.50),
    "claude-opus-4-8": (5.00, 25.00, 0.50),
    "claude-sonnet-5": (2.00, 10.00, 0.20),
    "claude-fable-5-2": (8.00, 40.00, 0.20),
}
CACHE_WRITE_MULTIPLIER = 1.25
# A model missing from the table is priced at the most expensive rate, so the
# spend cap errs on the safe side.
UNKNOWN_PRICE = max(PRICES.values())

# Models that accept the server-side refusal fallback (`fallbacks="default"`).
FALLBACK_MODELS = {"claude-opus-5-5", "claude-sonnet-5-5", "claude-fable-5-2", "claude-fable-5-1"}
FALLBACK_BETA = "server-side-fallback-2026-07-01"

T = TypeVar("T", bound=BaseModel)


# ------------------------------------------------------------------ errors

class ModelError(Exception):
    """A model call failed and retrying will not help."""


class TransientModelError(ModelError):
    """A model call failed in a way that may succeed on retry."""

    def __init__(self, message: str, retry_after: float | None = None):
        super().__init__(message)
        self.retry_after = retry_after


class ModelRefusal(ModelError):
    """The model declined the request (stop_reason == "refusal")."""


class MalformedOutput(ModelError):
    """The reply still did not match the schema after the one retry."""


class BudgetExceeded(Exception):
    """The run has spent its budget; no more model calls are allowed."""


# ------------------------------------------------------------ data classes

@dataclass
class ModelResponse:
    text: str
    stop_reason: str
    model: str
    input_tokens: int = 0
    output_tokens: int = 0
    cache_read_tokens: int = 0
    cache_write_tokens: int = 0


@dataclass
class CallRecord:
    """One request to the model, successful or not. Used for traces and cost."""
    agent: str
    model: str
    attempt: int
    ok: bool
    duration_s: float
    input_tokens: int = 0
    output_tokens: int = 0
    cache_read_tokens: int = 0
    cache_write_tokens: int = 0
    cost_usd: float = 0.0
    stop_reason: str = ""
    error: str = ""

    def to_dict(self) -> dict:
        return asdict(self)


@dataclass
class Budget:
    """Per-run spend cap. Checked before every call, so a run can overshoot the
    cap by at most the cost of one call."""
    cap_usd: float
    spent_usd: float = 0.0
    input_tokens: int = 0
    output_tokens: int = 0
    calls: list[CallRecord] = field(default_factory=list)

    def check(self) -> None:
        if self.spent_usd >= self.cap_usd:
            raise BudgetExceeded(f"spend cap reached: ${self.spent_usd:.4f} of ${self.cap_usd:.2f}")

    def add(self, record: CallRecord) -> None:
        self.calls.append(record)
        self.spent_usd += record.cost_usd
        self.input_tokens += record.input_tokens + record.cache_read_tokens + record.cache_write_tokens
        self.output_tokens += record.output_tokens


def cost_of(response: ModelResponse) -> float:
    price_in, price_out, price_cache_read = PRICES.get(response.model, UNKNOWN_PRICE)
    cost = (response.input_tokens * price_in
            + response.output_tokens * price_out
            + response.cache_read_tokens * price_cache_read
            + response.cache_write_tokens * price_in * CACHE_WRITE_MULTIPLIER)
    return cost / 1_000_000


# ------------------------------------------------------------ JSON schema

def strict_schema(model: type[BaseModel]) -> dict:
    """The pydantic model's JSON schema in the form structured outputs expects:
    references inlined, every object closed (additionalProperties: false) and
    every property required. Defaults are dropped; the models declare none."""
    schema = model.model_json_schema()
    defs = schema.pop("$defs", {})

    def fix(node):
        if isinstance(node, dict):
            if "$ref" in node:
                return fix(defs[node["$ref"].split("/")[-1]])
            node = {key: fix(value) for key, value in node.items() if key != "default"}
            if node.get("type") == "object":
                node["additionalProperties"] = False
                node["required"] = list(node.get("properties", {}))
            return node
        if isinstance(node, list):
            return [fix(item) for item in node]
        return node

    return fix(schema)


# -------------------------------------------------------------- transports

class AnthropicTransport:
    """Sends one request to the Anthropic Messages API and returns ModelResponse.

    The SDK's own retries are turned off (max_retries=0) because LLM.ask does
    the retrying, so every attempt is visible in the trace."""

    def __init__(self, model: str, effort: str = "medium", max_tokens: int = 16000,
                 fallbacks: bool = True, timeout: float = 300.0, client=None):
        import anthropic  # imported here so tests without the SDK still work

        self._anthropic = anthropic
        self.client = client or anthropic.Anthropic(max_retries=0, timeout=timeout)
        self.model = model
        self.effort = effort
        self.max_tokens = max_tokens
        self.fallbacks = fallbacks and model in FALLBACK_MODELS

    def __call__(self, system: str, messages: list[dict], schema: dict) -> ModelResponse:
        a = self._anthropic
        request = dict(
            model=self.model,
            max_tokens=self.max_tokens,
            system=system,
            messages=messages,
            output_config={"effort": self.effort,
                           "format": {"type": "json_schema", "schema": schema}},
        )
        try:
            if self.fallbacks:
                # If the model declines, the API re-runs the request on a fallback model.
                response = self.client.beta.messages.create(
                    betas=[FALLBACK_BETA], fallbacks="default", **request)
            else:
                response = self.client.messages.create(**request)
        except (a.RateLimitError, a.InternalServerError, a.APIConnectionError) as exc:
            raise TransientModelError(f"{type(exc).__name__}: {exc}", _retry_after(exc)) from exc
        except a.APIStatusError as exc:
            if exc.status_code in (408, 409, 429) or exc.status_code >= 500:
                raise TransientModelError(f"HTTP {exc.status_code}: {exc.message}", _retry_after(exc)) from exc
            raise ModelError(f"HTTP {exc.status_code}: {exc.message}") from exc
        except TypeError as exc:
            # The SDK raises TypeError when it finds no credentials at all.
            if "authentication" not in str(exc):
                raise
            raise ModelError("no Anthropic credentials found: set ANTHROPIC_API_KEY "
                             "(or sign in with `ant auth login`)") from exc

        usage = response.usage
        return ModelResponse(
            text="".join(block.text for block in response.content if block.type == "text"),
            stop_reason=response.stop_reason or "",
            model=response.model,
            input_tokens=usage.input_tokens or 0,
            output_tokens=usage.output_tokens or 0,
            cache_read_tokens=usage.cache_read_input_tokens or 0,
            cache_write_tokens=usage.cache_creation_input_tokens or 0,
        )


def _retry_after(exc) -> float | None:
    response = getattr(exc, "response", None)
    value = response.headers.get("retry-after") if response is not None else None
    try:
        return float(value) if value is not None else None
    except ValueError:
        return None


class ScriptedTransport:
    """Replays canned replies in order, for tests and offline demos.

    Each item is a reply string (or a dict/BaseModel, sent as JSON), a
    ModelResponse, or an exception to raise. Every request is kept in
    `requests` so tests can inspect what the model was shown."""

    def __init__(self, replies: list, model: str = DEFAULT_MODEL,
                 input_tokens: int = 1000, output_tokens: int = 200):
        self.replies = list(replies)
        self.model = model
        self.input_tokens = input_tokens
        self.output_tokens = output_tokens
        self.requests: list[dict] = []

    def __call__(self, system: str, messages: list[dict], schema: dict) -> ModelResponse:
        self.requests.append({"system": system, "messages": [dict(m) for m in messages], "schema": schema})
        if not self.replies:
            raise ModelError("ScriptedTransport has no replies left")
        reply = self.replies.pop(0)
        if isinstance(reply, Exception):
            raise reply
        if isinstance(reply, ModelResponse):
            return reply
        if isinstance(reply, BaseModel):
            reply = reply.model_dump_json()
        elif isinstance(reply, dict):
            reply = json.dumps(reply)
        return ModelResponse(text=reply, stop_reason="end_turn", model=self.model,
                             input_tokens=self.input_tokens, output_tokens=self.output_tokens)


# --------------------------------------------------------------------- LLM

class LLM:
    def __init__(self, transport: Callable | None = None, budget: Budget | None = None,
                 max_attempts: int = 4, backoff_base: float = 2.0,
                 sleep: Callable[[float], None] = time.sleep,
                 on_call: Callable[[CallRecord], None] | None = None):
        if transport is None:
            transport = AnthropicTransport(
                model=os.environ.get("GREENLIGHT_MODEL", DEFAULT_MODEL),
                effort=os.environ.get("GREENLIGHT_EFFORT", "medium"),
                fallbacks=os.environ.get("GREENLIGHT_FALLBACKS", "1") != "0",
            )
        self.transport = transport
        self.budget = budget or Budget(cap_usd=float(os.environ.get("GREENLIGHT_MAX_COST_USD", "2.0")))
        self.max_attempts = max_attempts
        self.backoff_base = backoff_base
        self.sleep = sleep
        self.on_call = on_call

    @property
    def model(self) -> str:
        return getattr(self.transport, "model", "unknown")

    def ask(self, agent: str, system: str, messages: list[dict], schema: type[T]) -> T:
        """Get a reply that validates against `schema`.

        If the first reply is not valid JSON for the schema, the model is shown
        the error and asked once more. A second invalid reply raises MalformedOutput."""
        json_schema = strict_schema(schema)
        messages = list(messages)
        for try_number in (1, 2):
            response = self._call(agent, system, messages, json_schema)
            if response.stop_reason == "refusal":
                raise ModelRefusal(f"{agent}: the model declined the request")
            try:
                return schema.model_validate_json(response.text)
            except (ValidationError, ValueError) as exc:
                problem = _describe_invalid(response, exc)
                if try_number == 2:
                    raise MalformedOutput(f"{agent}: reply invalid after retry: {problem}") from exc
                messages += [
                    {"role": "assistant", "content": response.text or "(empty reply)"},
                    {"role": "user", "content":
                        f"Your reply could not be used: {problem}\n"
                        "Reply again with only a JSON object that matches the schema."},
                ]
        raise AssertionError("unreachable")

    def _call(self, agent: str, system: str, messages: list[dict], schema: dict) -> ModelResponse:
        """One logical call, retrying transient errors with exponential backoff."""
        for attempt in range(1, self.max_attempts + 1):
            self.budget.check()
            started = time.monotonic()
            try:
                response = self.transport(system, messages, schema)
            except TransientModelError as exc:
                self._record(CallRecord(agent, self.model, attempt, ok=False,
                                        duration_s=time.monotonic() - started, error=str(exc)))
                if attempt == self.max_attempts:
                    raise
                # Exponential backoff with a little jitter; honour Retry-After if given.
                delay = exc.retry_after or self.backoff_base * 2 ** (attempt - 1) * random.uniform(1.0, 1.25)
                self.sleep(min(delay, 60.0))
                continue
            except ModelError as exc:
                self._record(CallRecord(agent, self.model, attempt, ok=False,
                                        duration_s=time.monotonic() - started, error=str(exc)))
                raise
            self._record(CallRecord(
                agent, response.model, attempt, ok=True,
                duration_s=round(time.monotonic() - started, 3),
                input_tokens=response.input_tokens, output_tokens=response.output_tokens,
                cache_read_tokens=response.cache_read_tokens,
                cache_write_tokens=response.cache_write_tokens,
                cost_usd=cost_of(response), stop_reason=response.stop_reason,
            ))
            return response
        raise AssertionError("unreachable")

    def _record(self, record: CallRecord) -> None:
        self.budget.add(record)
        if self.on_call:
            self.on_call(record)


def _describe_invalid(response: ModelResponse, exc: Exception) -> str:
    if response.stop_reason == "max_tokens":
        return "the reply was cut off by the output token limit; keep it shorter"
    if isinstance(exc, ValidationError):
        errors = [f"{'.'.join(str(p) for p in e['loc']) or '(root)'}: {e['msg']}" for e in exc.errors()]
        return "; ".join(errors[:10])
    return str(exc)
