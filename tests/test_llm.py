"""Tests for greenlight.llm. No network: the model is ScriptedTransport or a fake SDK client."""

from types import SimpleNamespace

import anthropic
import httpx2
import pytest
from pydantic import BaseModel, field_validator

from greenlight.agents import Review
from greenlight.llm import (LLM, AnthropicTransport, Budget, BudgetExceeded, MalformedOutput,
                            ModelError, ModelRefusal, ModelResponse, ScriptedTransport,
                            TransientModelError, cost_of, strict_schema)


class Answer(BaseModel):
    value: int
    note: str

    @field_validator("value")
    @classmethod
    def positive(cls, v):
        if v <= 0:
            raise ValueError("value must be positive")
        return v


GOOD = {"value": 3, "note": "ok"}
MSG = [{"role": "user", "content": "hi"}]


def make_llm(replies, cap=10.0, **kwargs):
    transport = ScriptedTransport(replies)
    delays = []
    llm = LLM(transport=transport, budget=Budget(cap_usd=cap), sleep=delays.append, **kwargs)
    return llm, transport, delays


# ------------------------------------------------------------------ schema

def test_strict_schema_closes_objects_and_requires_every_field():
    schema = strict_schema(Answer)
    assert schema["additionalProperties"] is False
    assert schema["required"] == ["value", "note"]


def test_strict_schema_inlines_nested_models():
    schema = strict_schema(Review)
    assert "$defs" not in str(schema) and "$ref" not in str(schema)
    check = schema["properties"]["checks"]["items"]
    assert check["additionalProperties"] is False
    assert check["required"] == ["name", "passed", "detail"]


# --------------------------------------------------------- JSON validation

def test_valid_reply_is_parsed():
    llm, transport, _ = make_llm([GOOD])
    assert llm.ask("a", "sys", MSG, Answer) == Answer(**GOOD)
    assert len(transport.requests) == 1


def test_malformed_json_is_retried_once_with_the_error_shown():
    llm, transport, _ = make_llm(["{not json", GOOD])
    assert llm.ask("a", "sys", MSG, Answer).value == 3
    retry = transport.requests[1]["messages"]
    assert retry[-2] == {"role": "assistant", "content": "{not json"}
    assert "could not be used" in retry[-1]["content"]


def test_schema_violation_shows_the_field_error():
    llm, transport, _ = make_llm([{"value": -1, "note": "x"}, GOOD])
    llm.ask("a", "sys", MSG, Answer)
    assert "value must be positive" in transport.requests[1]["messages"][-1]["content"]


def test_second_malformed_reply_gives_up():
    llm, transport, _ = make_llm(["nope", "still nope", GOOD])
    with pytest.raises(MalformedOutput):
        llm.ask("a", "sys", MSG, Answer)
    assert len(transport.requests) == 2  # exactly one retry


def test_truncated_reply_says_so():
    cut = ModelResponse(text='{"value": 3, "no', stop_reason="max_tokens", model="claude-opus-5-5")
    llm, transport, _ = make_llm([cut, GOOD])
    llm.ask("a", "sys", MSG, Answer)
    assert "cut off" in transport.requests[1]["messages"][-1]["content"]


def test_refusal_is_not_retried():
    refused = ModelResponse(text="", stop_reason="refusal", model="claude-opus-5-5")
    llm, transport, _ = make_llm([refused, GOOD])
    with pytest.raises(ModelRefusal):
        llm.ask("a", "sys", MSG, Answer)
    assert len(transport.requests) == 1


# ---------------------------------------------------------------- retries

def test_transient_errors_are_retried_with_exponential_backoff():
    llm, transport, delays = make_llm([TransientModelError("overloaded"),
                                       TransientModelError("overloaded"), GOOD])
    assert llm.ask("a", "sys", MSG, Answer).value == 3
    assert len(delays) == 2
    assert 2.0 <= delays[0] <= 2.5 and 4.0 <= delays[1] <= 5.0  # base 2s, doubling, jitter
    failed = [c for c in llm.budget.calls if not c.ok]
    assert [c.attempt for c in failed] == [1, 2]


def test_retry_after_header_is_honoured():
    llm, _, delays = make_llm([TransientModelError("429", retry_after=7.0), GOOD])
    llm.ask("a", "sys", MSG, Answer)
    assert delays == [7.0]


def test_transient_errors_give_up_after_max_attempts():
    llm, transport, delays = make_llm([TransientModelError("down")] * 5, max_attempts=3)
    with pytest.raises(TransientModelError):
        llm.ask("a", "sys", MSG, Answer)
    assert len(transport.requests) == 3 and len(delays) == 2


def test_permanent_errors_are_not_retried():
    llm, transport, delays = make_llm([ModelError("HTTP 401: bad key"), GOOD])
    with pytest.raises(ModelError):
        llm.ask("a", "sys", MSG, Answer)
    assert len(transport.requests) == 1 and delays == []


# ------------------------------------------------------------ cost, budget

def test_cost_uses_the_price_table():
    response = ModelResponse("", "end_turn", "claude-opus-5-5", input_tokens=1_000_000,
                             output_tokens=100_000, cache_read_tokens=1_000_000)
    assert cost_of(response) == pytest.approx(4.00 + 2.00 + 0.20)


def test_unknown_model_is_priced_at_the_highest_rate():
    known = cost_of(ModelResponse("", "end_turn", "claude-fable-5-2", 1000, 1000))
    unknown = cost_of(ModelResponse("", "end_turn", "some-new-model", 1000, 1000))
    assert unknown >= known


def test_usage_and_cost_are_recorded_per_call():
    seen = []
    llm, _, _ = make_llm([GOOD, GOOD], on_call=seen.append)
    llm.ask("investigator", "sys", MSG, Answer)
    llm.ask("fixer", "sys", MSG, Answer)
    assert [r.agent for r in seen] == ["investigator", "fixer"]
    assert llm.budget.spent_usd == pytest.approx(2 * (1000 * 4 + 200 * 20) / 1e6)
    assert llm.budget.input_tokens == 2000 and llm.budget.output_tokens == 400


def test_spend_cap_stops_further_calls():
    llm, transport, _ = make_llm([GOOD, GOOD, GOOD], cap=0.01)  # each call costs $0.008
    llm.ask("a", "sys", MSG, Answer)
    llm.ask("a", "sys", MSG, Answer)  # allowed: $0.008 spent < $0.01
    with pytest.raises(BudgetExceeded):
        llm.ask("a", "sys", MSG, Answer)
    assert len(transport.requests) == 2


# ------------------------------------------------ Anthropic transport mapping

REQUEST = httpx2.Request("POST", "https://api.anthropic.com/v1/messages")


def status_error(cls, status, headers=None):
    response = httpx2.Response(status, request=REQUEST, headers=headers or {})
    return cls("boom", response=response, body=None)


class FakeMessages:
    def __init__(self, outcome):
        self.outcome = outcome
        self.kwargs = None

    def create(self, **kwargs):
        self.kwargs = kwargs
        if isinstance(self.outcome, Exception):
            raise self.outcome
        return self.outcome


def transport_with(outcome, fallbacks=False):
    messages = FakeMessages(outcome)
    client = SimpleNamespace(messages=messages, beta=SimpleNamespace(messages=messages))
    return AnthropicTransport("claude-opus-5-5", fallbacks=fallbacks, client=client), messages


@pytest.mark.parametrize("error, transient", [
    (status_error(anthropic.RateLimitError, 429, {"retry-after": "7"}), True),
    (status_error(anthropic.InternalServerError, 500), True),
    (status_error(anthropic.APIStatusError, 529), True),
    (anthropic.APIConnectionError(request=REQUEST), True),
    (status_error(anthropic.BadRequestError, 400), False),
    (status_error(anthropic.AuthenticationError, 401), False),
    (TypeError("Could not resolve authentication method. Expected one of api_key..."), False),
])
def test_sdk_errors_are_classified(error, transient):
    transport, _ = transport_with(error)
    with pytest.raises(ModelError) as caught:
        transport("sys", MSG, {})
    assert isinstance(caught.value, TransientModelError) == transient
    if isinstance(error, anthropic.RateLimitError):
        assert caught.value.retry_after == 7.0


def test_sdk_response_is_converted_and_request_is_well_formed():
    usage = SimpleNamespace(input_tokens=50, output_tokens=10, cache_read_input_tokens=None,
                            cache_creation_input_tokens=5)
    response = SimpleNamespace(
        content=[SimpleNamespace(type="thinking"), SimpleNamespace(type="text", text='{"a": 1}')],
        stop_reason="end_turn", model="claude-opus-5-5", usage=usage)
    transport, messages = transport_with(response, fallbacks=True)
    result = transport("sys", MSG, {"type": "object"})
    assert result.text == '{"a": 1}'
    assert (result.input_tokens, result.output_tokens, result.cache_write_tokens) == (50, 10, 5)
    sent = messages.kwargs
    assert sent["output_config"]["format"] == {"type": "json_schema", "schema": {"type": "object"}}
    assert sent["output_config"]["effort"] == "medium"
    assert sent["fallbacks"] == "default" and sent["betas"] == ["server-side-fallback-2026-07-01"]
    assert "thinking" not in sent and "temperature" not in sent
