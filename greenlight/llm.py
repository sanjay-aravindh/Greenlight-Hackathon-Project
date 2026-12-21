"""The one place GreenLight talks to a language model.

Every agent calls LLM.ask(), which:
  * asks for JSON that matches a pydantic model (structured outputs) and
    validates the reply with pydantic; if the reply is malformed it retries
    once, showing the model the validation error;
  * retries transient API errors (rate limits, overload, 5xx, network) with
    exponential backoff;
  * counts tokens and cost for every call and enforces a per-run spend cap.

Three providers are supported: Anthropic (Claude), Google (Gemini) and Adaption
(open models such as GLM and Qwen).

Configuration comes from environment variables, never from code:
  GREENLIGHT_PROVIDER      anthropic | gemini | adaption. If unset: the one whose key
                           is set (Anthropic first, then Gemini, then Adaption)
  GREENLIGHT_MODEL         model id; default claude-opus-5-5 (anthropic),
                           gemini-4-hydrogen (gemini) or glm-5.2 (adaption)
  GREENLIGHT_EFFORT        low | medium | high | xhigh | max, default medium
                           (Gemini, Adaption: xhigh and max become high)
  ANTHROPIC_API_KEY        Anthropic key (an `ant auth login` profile also works)
  GEMINI_API_KEY           Gemini key (GOOGLE_API_KEY also works)
  ADAPTION_API_KEY         Adaption key
  GREENLIGHT_EXTRA_CA_CERTS  Adaption only: an extra certificate file to trust, see tls.py
  GREENLIGHT_FALLBACKS     Anthropic only: 1 (default) lets the API re-run a refused
                           request on a fallback model, 0 turns that off

The network-facing parts are AnthropicTransport, GeminiTransport and AdaptionTransport. Tests and
demos swap them for ScriptedTransport, which replays canned replies.
"""

import json
import os
import random
import re
import time
from dataclasses import asdict, dataclass, field
from datetime import date
from typing import Callable, TypeVar

import httpx
from pydantic import BaseModel, ValidationError

from greenlight.tls import HINT, is_untrusted, tls_context

DEFAULT_MODEL = "claude-opus-5-5"
DEFAULT_GEMINI_MODEL = "gemini-4-hydrogen"
DEFAULT_ADAPTION_MODEL = "glm-5.2"

# USD per million tokens: (input, output, cache read). Cache writes cost 1.25x input.
# Gemini output prices include thinking tokens. Gemini prices are the Standard
# paid tier from ai.google.dev pricing, read on 2026-12-17.
PRICES = {
    "claude-opus-5-5": (4.00, 20.00, 0.20),
    "claude-sonnet-5-5": (2.00, 10.00, 0.10),
    "claude-haiku-5-5": (0.10, 0.50, 0.01),
    "claude-opus-5": (5.00, 25.00, 0.50),
    "claude-opus-4-8": (5.00, 25.00, 0.50),
    "claude-sonnet-5": (2.00, 10.00, 0.20),
    "claude-fable-5-2": (8.00, 40.00, 0.20),
    "gemini-4-carbon": (4.00, 20.00, 0.20),
    "gemini-4-neon": (3.00, 15.00, 0.15),
    "gemini-4-hydrogen": (1.50, 7.50, 0.075),
    "gemini-3.8-flash": (0.75, 3.75, 0.075),
    "gemini-3.6-flash": (0.75, 3.75, 0.075),
    # Adaption prices are in credits, read from docs.adaptionlabs.ai on 2026-12-20.
    # The docs do not give a credit's value; they are counted here as 1 credit = $1.
    "glm-5.2": (1.40, 4.40, 0.26),
    "glm-5.3-flash": (0.15, 0.50, 0.03),
    "qwen3.5-397b": (0.55, 3.50, 0.23),
    "qwen4-35b-a3b": (0.06, 0.36, 0.003),
    "deepseek-v4.1-flash-1017": (0.30, 1.20, 0.006),
    "gemma-4-31b-it": (0.09, 0.34, 0.05),
    "gemma-4-26b-a4b-it": (0.077, 0.26, 0.043),
}
# Announced price changes: model -> (first day, new prices).
PRICE_CHANGES = {
    "gemini-3.8-flash": (date(2027, 1, 1), (1.50, 7.50, 0.15)),
    "gemini-3.6-flash": (date(2027, 1, 1), (1.50, 7.50, 0.15)),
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


def price_of(model: str, today: date | None = None) -> tuple[float, float, float]:
    # Gemini may report a versioned name such as "gemini-4-hydrogen-001".
    base = next((name for name in sorted(PRICES, key=len, reverse=True)
                 if model == name or model.startswith(name + "-")), None)
    if base is None:
        return UNKNOWN_PRICE
    change = PRICE_CHANGES.get(base)
    if change and (today or date.today()) >= change[0]:
        return change[1]
    return PRICES[base]


def cost_of(response: ModelResponse) -> float:
    price_in, price_out, price_cache_read = price_of(response.model)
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


# Gemini's wording when a per-day request limit (not a per-minute one) is used up.
DAILY_QUOTA = re.compile(r"per day limit|PerDay", re.IGNORECASE)


class GeminiTransport:
    """Sends one request to the Gemini API (google-genai SDK) and returns ModelResponse.

    As with Anthropic, the SDK's own retries are off and LLM.ask retries.
    The client is made on first use, so a missing key ends the run with a
    clear ModelError instead of failing when GreenLight starts."""

    # Gemini documents low / medium / high thinking for its current models.
    THINKING = {"low": "LOW", "medium": "MEDIUM", "high": "HIGH", "xhigh": "HIGH", "max": "HIGH"}
    # Finish and block reasons that mean the model declined.
    REFUSALS = {"SAFETY", "PROHIBITED_CONTENT", "BLOCKLIST", "SPII", "RECITATION", "MODEL_ARMOR"}

    def __init__(self, model: str, effort: str = "medium", max_tokens: int = 16000,
                 timeout: float = 300.0, client=None):
        self.model = model
        self.effort = effort
        self.max_tokens = max_tokens
        self.timeout = timeout
        self.client = client

    def _client(self):
        if self.client is None:
            from google import genai
            from google.genai import types
            try:
                self.client = genai.Client(http_options=types.HttpOptions(
                    timeout=int(self.timeout * 1000),  # milliseconds
                    retry_options=types.HttpRetryOptions(attempts=1)))
            except ValueError as exc:
                raise ModelError("no Gemini API key found: set GEMINI_API_KEY") from exc
        return self.client

    def __call__(self, system: str, messages: list[dict], schema: dict) -> ModelResponse:
        from google.genai import errors, types
        import httpx2

        config = types.GenerateContentConfig(
            system_instruction=system,
            max_output_tokens=self.max_tokens,
            response_mime_type="application/json",
            response_json_schema=schema,
            thinking_config=types.ThinkingConfig(thinking_level=self.THINKING.get(self.effort, "MEDIUM")),
        )
        # Gemini calls the assistant role "model".
        contents = [types.Content(role="model" if m["role"] == "assistant" else "user",
                                  parts=[types.Part(text=m["content"])]) for m in messages]
        try:
            response = self._client().models.generate_content(model=self.model, contents=contents, config=config)
        except errors.APIError as exc:
            if exc.code == 429 and DAILY_QUOTA.search(str(exc.message)):
                # Waiting a minute cannot help, so do not retry.
                raise ModelError(f"HTTP 429: daily quota reached: {exc.message}") from exc
            if exc.code in (408, 409, 429) or (exc.code or 0) >= 500:
                raise TransientModelError(f"HTTP {exc.code}: {exc.message}", _gemini_retry_after(exc)) from exc
            raise ModelError(f"HTTP {exc.code}: {exc.message}") from exc
        except httpx2.TransportError as exc:  # network trouble
            raise TransientModelError(f"{type(exc).__name__}: {exc}") from exc
        return self._to_response(response)

    def _to_response(self, response) -> ModelResponse:
        usage = response.usage_metadata
        prompt = (usage.prompt_token_count or 0) if usage else 0
        cached = (usage.cached_content_token_count or 0) if usage else 0
        output = ((usage.candidates_token_count or 0) + (usage.thoughts_token_count or 0)) if usage else 0

        candidate = response.candidates[0] if response.candidates else None
        blocked = response.prompt_feedback and response.prompt_feedback.block_reason
        reason = candidate.finish_reason.name if candidate and candidate.finish_reason else ""
        if blocked or reason in self.REFUSALS:
            stop = "refusal"
        elif reason == "MAX_TOKENS":
            stop = "max_tokens"
        elif reason == "STOP":
            stop = "end_turn"
        else:
            stop = reason.lower()
        # Skip thought summaries; only the answer text is the JSON reply.
        parts = (candidate.content.parts or []) if candidate and candidate.content else []
        text = "".join(p.text for p in parts if p.text and not p.thought)
        return ModelResponse(
            text=text, stop_reason=stop, model=response.model_version or self.model,
            # prompt_token_count includes the cached tokens; price them separately.
            input_tokens=prompt - cached, output_tokens=output, cache_read_tokens=cached,
        )


class AdaptionTransport:
    """Sends one request to Adaption's OpenAI-compatible chat completions endpoint.

    Plain HTTP, because one POST does not justify another SDK. LLM.ask retries."""

    URL = "https://api.prod.adaptionlabs.ai/api/v1/chat/completions"
    EFFORT = {"low": "low", "medium": "medium", "high": "high", "xhigh": "high", "max": "high"}
    STOP = {"stop": "end_turn", "length": "max_tokens", "content_filter": "refusal"}

    def __init__(self, model: str, effort: str = "medium", max_tokens: int = 16000,
                 timeout: float = 300.0, client: httpx.Client | None = None):
        self.model = model
        self.effort = effort
        self.max_tokens = max_tokens
        self.client = client or httpx.Client(timeout=timeout, verify=tls_context())

    def __call__(self, system: str, messages: list[dict], schema: dict) -> ModelResponse:
        key = os.environ.get("ADAPTION_API_KEY")
        if not key:
            raise ModelError("no Adaption API key found: set ADAPTION_API_KEY")
        body = {
            "model": self.model,
            "messages": [{"role": "system", "content": system}, *messages],
            "max_completion_tokens": self.max_tokens,  # reasoning tokens included
            "reasoning_effort": self.EFFORT.get(self.effort, "medium"),
            "response_format": {"type": "json_schema",
                                "json_schema": {"name": "reply", "schema": schema, "strict": True}},
            "store": False,
        }
        try:
            response = self.client.post(self.URL, json=body, headers={"Authorization": f"Bearer {key}"})
        except httpx.TransportError as exc:  # network trouble
            if is_untrusted(exc):
                raise ModelError(f"{HINT} ({exc})") from exc  # trying again cannot help
            raise TransientModelError(f"{type(exc).__name__}: {exc}") from exc
        if response.status_code != 200:
            message = f"HTTP {response.status_code}: {response.text[:500]}"
            if response.status_code in (408, 409, 429) or response.status_code >= 500:
                raise TransientModelError(message, _seconds(response.headers.get("retry-after")))
            raise ModelError(message)
        try:
            data = response.json()
            choice, usage = data["choices"][0], data.get("usage") or {}
            message = choice["message"]
        except (ValueError, KeyError, IndexError) as exc:
            raise TransientModelError(f"unreadable reply from Adaption: {response.text[:200]}") from exc
        cached = (usage.get("prompt_tokens_details") or {}).get("cached_tokens") or 0
        reason = choice.get("finish_reason") or ""
        return ModelResponse(
            text=message.get("content") or "",
            stop_reason="refusal" if message.get("refusal") else self.STOP.get(reason, reason),
            model=data.get("model") or self.model,
            # prompt_tokens includes the cached tokens; price them separately.
            input_tokens=(usage.get("prompt_tokens") or 0) - cached,
            output_tokens=usage.get("completion_tokens") or 0, cache_read_tokens=cached,
        )


def _gemini_retry_after(exc) -> float | None:
    """Gemini puts the wait in a RetryInfo detail such as {"retryDelay": "30s"}."""
    details = (exc.details or {}).get("error", {}).get("details", []) if isinstance(exc.details, dict) else []
    for detail in details:
        delay = str(detail.get("retryDelay", ""))
        if delay.endswith("s"):
            try:
                return float(delay[:-1])
            except ValueError:
                pass
    return _retry_after(exc)


def _retry_after(exc) -> float | None:
    response = getattr(exc, "response", None)
    return _seconds(response.headers.get("retry-after") if response is not None else None)


def _seconds(value: str | None) -> float | None:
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


# ------------------------------------------------------------- provider

# provider -> (default model, environment variables that can hold its key)
PROVIDERS = {
    "anthropic": (DEFAULT_MODEL, ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN")),
    "gemini": (DEFAULT_GEMINI_MODEL, ("GEMINI_API_KEY", "GOOGLE_API_KEY")),
    "adaption": (DEFAULT_ADAPTION_MODEL, ("ADAPTION_API_KEY",)),
}


def _has_key(provider: str) -> bool:
    return any(os.environ.get(name) for name in PROVIDERS[provider][1])


def configured_provider() -> str:
    env = os.environ
    provider = env.get("GREENLIGHT_PROVIDER", "").strip().lower()
    if provider:
        if provider not in PROVIDERS:
            raise ModelError(f"GREENLIGHT_PROVIDER must be anthropic, gemini or adaption, not {provider!r}")
        return provider
    return next((name for name in PROVIDERS if _has_key(name)), "anthropic")


def configured_model() -> str:
    return os.environ.get("GREENLIGHT_MODEL", PROVIDERS[configured_provider()][0])


def key_variable() -> str:
    """The environment variable to set for the configured provider."""
    return PROVIDERS[configured_provider()][1][0]


def credentials_present() -> bool:
    """A hint for the console. Anthropic can also use an `ant auth login` profile."""
    return _has_key(configured_provider())


def transport_from_env():
    effort = os.environ.get("GREENLIGHT_EFFORT", "medium")
    if configured_provider() == "gemini":
        return GeminiTransport(model=configured_model(), effort=effort)
    if configured_provider() == "adaption":
        return AdaptionTransport(model=configured_model(), effort=effort)
    return AnthropicTransport(model=configured_model(), effort=effort,
                              fallbacks=os.environ.get("GREENLIGHT_FALLBACKS", "1") != "0")


# --------------------------------------------------------------------- LLM

class LLM:
    def __init__(self, transport: Callable | None = None, budget: Budget | None = None,
                 max_attempts: int = 4, backoff_base: float = 2.0,
                 sleep: Callable[[float], None] = time.sleep,
                 on_call: Callable[[CallRecord], None] | None = None):
        if transport is None:
            transport = transport_from_env()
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
