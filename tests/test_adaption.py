"""Adaption provider: request shape, response conversion, errors and provider
selection. No network: httpx.MockTransport answers instead of the API."""

import json

import httpx
import pytest
from pydantic import BaseModel

from greenlight.evaluation import _interruption
from greenlight.llm import (LLM, AdaptionTransport, Budget, ModelError, ModelRefusal, TransientModelError,
                            configured_model, configured_provider, credentials_present, key_variable, transport_from_env)

KEYS = ("GREENLIGHT_PROVIDER", "GREENLIGHT_MODEL", "ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN",
        "GEMINI_API_KEY", "GOOGLE_API_KEY", "ADAPTION_API_KEY")


class Answer(BaseModel):
    verdict: str


@pytest.fixture(autouse=True)
def clean_env(monkeypatch):
    for name in KEYS:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("ADAPTION_API_KEY", "test-key")


def reply(content='{"verdict": "ok"}', finish="stop", **message):
    return httpx.Response(200, json={
        "model": "glm-5.2", "choices": [{"index": 0, "finish_reason": finish, "message": {"role": "assistant", "content": content, **message}}],
        "usage": {"prompt_tokens": 1000, "completion_tokens": 200, "total_tokens": 1200, "prompt_tokens_details": {"cached_tokens": 400}}})


def transport(*replies, effort="medium"):
    replies, seen = list(replies), []

    def handler(request):
        seen.append(request)
        item = replies.pop(0)
        if isinstance(item, Exception):
            raise item
        return item
    return AdaptionTransport("glm-5.2", effort=effort, client=httpx.Client(transport=httpx.MockTransport(handler))), seen


def ask(*replies):
    t, seen = transport(*replies)
    llm = LLM(transport=t, budget=Budget(cap_usd=1), sleep=lambda s: None)
    return llm, seen, llm.ask("fixer", "be brief", [{"role": "user", "content": "hi"}], Answer)


def test_request_and_response():
    llm, seen, answer = ask(reply())
    assert answer.verdict == "ok"
    assert str(seen[0].url) == "https://api.prod.adaptionlabs.ai/api/v1/chat/completions"
    assert seen[0].headers["authorization"] == "Bearer test-key"
    body = json.loads(seen[0].content)
    assert body["model"] == "glm-5.2" and body["store"] is False and body["reasoning_effort"] == "medium"
    assert [m["role"] for m in body["messages"]] == ["system", "user"]
    schema = body["response_format"]["json_schema"]
    assert schema["strict"] and schema["schema"]["additionalProperties"] is False
    call = llm.budget.calls[0]
    assert (call.input_tokens, call.cache_read_tokens, call.output_tokens) == (600, 400, 200)
    assert call.cost_usd == pytest.approx((600 * 1.40 + 400 * 0.26 + 200 * 4.40) / 1e6)


def test_a_malformed_reply_is_retried_once():
    _, seen, answer = ask(reply("not json"), reply())
    assert answer.verdict == "ok" and len(seen) == 2


@pytest.mark.parametrize("bad", [reply(None, refusal="no"), reply("", finish="content_filter")])
def test_refusals(bad):
    with pytest.raises(ModelRefusal):
        ask(bad)


def test_transient_errors_are_retried():
    _, seen, _ = ask(httpx.Response(503, text="busy"), httpx.ConnectError("down"), httpx.Response(200, text="<html>"), reply())
    assert len(seen) == 4


def test_retry_after_is_honoured():
    t, _ = transport(httpx.Response(429, text="slow down", headers={"retry-after": "7"}))
    with pytest.raises(TransientModelError) as info:
        t("s", [], {})
    assert info.value.retry_after == 7.0


@pytest.mark.parametrize("code", [400, 401, 402, 403, 404])
def test_other_errors_are_not_retried(code):
    t, _ = transport(httpx.Response(code, text="no"))
    with pytest.raises(ModelError, match=f"HTTP {code}") as info:
        t("s", [], {})
    assert not isinstance(info.value, TransientModelError)
    assert "test-key" not in str(info.value)


def test_running_out_of_credits_pauses_the_eval():
    assert _interruption({"outcome": "error", "reason": "ModelError: HTTP 402: no credits"}) == "quota"


def test_provider_selection(monkeypatch):
    assert configured_provider() == "adaption" and configured_model() == "glm-5.2"  # the only key set
    assert key_variable() == "ADAPTION_API_KEY" and credentials_present()
    assert isinstance(transport_from_env(), AdaptionTransport)
    monkeypatch.setenv("GEMINI_API_KEY", "x")
    assert configured_provider() == "gemini"
    monkeypatch.setenv("GREENLIGHT_PROVIDER", "adaption")
    monkeypatch.delenv("ADAPTION_API_KEY")
    assert configured_provider() == "adaption" and not credentials_present()
    with pytest.raises(ModelError, match="no Adaption API key found"):
        transport_from_env()("s", [], {})
