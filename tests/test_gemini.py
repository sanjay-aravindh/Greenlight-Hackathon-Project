"""Gemini provider: request shape, response conversion, costs, errors and
provider selection. No network: the SDK client is replaced by a fake that
returns real google-genai response objects."""

from datetime import date

import httpx2
import pytest
from google.genai import errors, types
from pydantic import BaseModel

from greenlight.llm import (LLM, AnthropicTransport, Budget, GeminiTransport, ModelError, ModelRefusal,
                            TransientModelError, configured_model, configured_provider, cost_of,
                            credentials_present, price_of, strict_schema, transport_from_env, ModelResponse)


class Answer(BaseModel):
    verdict: str
    score: int


def gemini_response(text='{"verdict": "ok", "score": 3}', finish="STOP", thought="", blocked=None,
                    prompt=1200, cached=200, out=150, thoughts=50, model="gemini-4-hydrogen-001"):
    parts = ([types.Part(text=thought, thought=True)] if thought else []) + ([types.Part(text=text)] if text else [])
    return types.GenerateContentResponse(
        candidates=[types.Candidate(content=types.Content(role="model", parts=parts),
                                    finish_reason=types.FinishReason[finish])] if not blocked else [],
        prompt_feedback=types.GenerateContentResponsePromptFeedback(block_reason=types.BlockedReason[blocked])
        if blocked else None,
        usage_metadata=types.GenerateContentResponseUsageMetadata(
            prompt_token_count=prompt, cached_content_token_count=cached,
            candidates_token_count=out, thoughts_token_count=thoughts),
        model_version=model,
    )


class FakeModels:
    def __init__(self, replies):
        self.replies, self.calls = list(replies), []

    def generate_content(self, *, model, contents, config):
        self.calls.append({"model": model, "contents": contents, "config": config})
        reply = self.replies.pop(0)
        if isinstance(reply, Exception):
            raise reply
        return reply


class FakeClient:
    def __init__(self, *replies):
        self.models = FakeModels(replies)


def transport(*replies, effort="medium", model="gemini-4-hydrogen"):
    client = FakeClient(*replies)
    return GeminiTransport(model, effort=effort, client=client), client.models


def api_error(code, message="boom", retry_delay=None):
    error = {"code": code, "message": message, "status": "X"}
    if retry_delay:
        error["details"] = [{"@type": "type.googleapis.com/google.rpc.RetryInfo", "retryDelay": retry_delay}]
    return errors.APIError(code, {"error": error})


# ----------------------------------------------------------------- request

def test_request_is_well_formed():
    t, models = transport(gemini_response(), effort="high")
    schema = strict_schema(Answer)
    t("be brief", [{"role": "user", "content": "hi"}, {"role": "assistant", "content": "{}"},
                   {"role": "user", "content": "again"}], schema)
    call = models.calls[0]
    assert call["model"] == "gemini-4-hydrogen"
    assert [(c.role, c.parts[0].text) for c in call["contents"]] == [("user", "hi"), ("model", "{}"), ("user", "again")]
    config = call["config"]
    assert config.system_instruction == "be brief"
    assert config.response_mime_type == "application/json" and config.response_json_schema == schema
    assert config.thinking_config.thinking_level == types.ThinkingLevel.HIGH
    assert config.max_output_tokens == 16000


@pytest.mark.parametrize("effort,level", [("low", "LOW"), ("medium", "MEDIUM"), ("xhigh", "HIGH"), ("max", "HIGH")])
def test_effort_maps_to_thinking_level(effort, level):
    t, models = transport(gemini_response(), effort=effort)
    t("s", [{"role": "user", "content": "x"}], {})
    assert models.calls[0]["config"].thinking_config.thinking_level == types.ThinkingLevel[level]


# ---------------------------------------------------------------- response

def test_response_is_converted():
    t, _ = transport(gemini_response(thought="let me think"))
    r = t("s", [{"role": "user", "content": "x"}], {})
    assert r.text == '{"verdict": "ok", "score": 3}'  # thought summary left out
    assert r.stop_reason == "end_turn" and r.model == "gemini-4-hydrogen-001"
    # prompt_token_count includes cached tokens; thinking counts as output.
    assert (r.input_tokens, r.cache_read_tokens, r.output_tokens) == (1000, 200, 200)


@pytest.mark.parametrize("finish,stop", [("MAX_TOKENS", "max_tokens"), ("SAFETY", "refusal"),
                                         ("PROHIBITED_CONTENT", "refusal"), ("RECITATION", "refusal"),
                                         ("OTHER", "other")])
def test_finish_reasons(finish, stop):
    t, _ = transport(gemini_response(finish=finish))
    assert t("s", [{"role": "user", "content": "x"}], {}).stop_reason == stop


def test_blocked_prompt_is_a_refusal():
    t, _ = transport(gemini_response(blocked="SAFETY", text=""))
    r = t("s", [{"role": "user", "content": "x"}], {})
    assert r.stop_reason == "refusal" and r.text == ""


# ------------------------------------------------------------------- costs

def test_gemini_cost():
    r = ModelResponse("", "end_turn", "gemini-4-hydrogen-001", input_tokens=1_000_000,
                      output_tokens=1_000_000, cache_read_tokens=1_000_000)
    assert cost_of(r) == pytest.approx(1.50 + 7.50 + 0.075)


def test_announced_price_change_applies_from_its_date():
    assert price_of("gemini-3.8-flash", date(2026, 12, 31)) == (0.75, 3.75, 0.075)
    assert price_of("gemini-3.8-flash", date(2027, 1, 1)) == (1.50, 7.50, 0.15)


def test_unknown_and_lookalike_models_get_the_highest_price():
    highest = max(price_of(m) for m in ("claude-fable-5-2", "gemini-4-carbon"))
    assert price_of("gemini-9-ultra") == highest
    assert price_of("gemini-4-hydrogenx") == highest  # a prefix that is not a version suffix


# ------------------------------------------------------------------ errors

def test_rate_limit_is_transient_with_retry_delay():
    t, _ = transport(api_error(429, "quota", retry_delay="30s"))
    with pytest.raises(TransientModelError) as info:
        t("s", [{"role": "user", "content": "x"}], {})
    assert info.value.retry_after == 30.0 and "429" in str(info.value)


def test_daily_quota_is_not_retried():
    message = "Quota exceeded: Generate content requests per day limit exceeded on Free Tier."
    t, _ = transport(api_error(429, message, retry_delay="2400s"))
    with pytest.raises(ModelError, match="HTTP 429: daily quota reached") as info:
        t("s", [{"role": "user", "content": "x"}], {})
    assert not isinstance(info.value, TransientModelError)


@pytest.mark.parametrize("code", [500, 503, 504])
def test_server_errors_are_transient(code):
    t, _ = transport(api_error(code))
    with pytest.raises(TransientModelError):
        t("s", [{"role": "user", "content": "x"}], {})


@pytest.mark.parametrize("code", [400, 401, 403, 404])
def test_client_errors_are_permanent(code):
    t, _ = transport(api_error(code, "bad"))
    with pytest.raises(ModelError) as info:
        t("s", [{"role": "user", "content": "x"}], {})
    assert not isinstance(info.value, TransientModelError) and f"HTTP {code}: bad" in str(info.value)


def test_network_error_is_transient():
    t, _ = transport(httpx2.ConnectError("refused"))
    with pytest.raises(TransientModelError):
        t("s", [{"role": "user", "content": "x"}], {})


def test_missing_key_is_a_clear_error(monkeypatch):
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    monkeypatch.delenv("GOOGLE_API_KEY", raising=False)
    with pytest.raises(ModelError, match="no Gemini API key found: set GEMINI_API_KEY"):
        GeminiTransport("gemini-4-hydrogen")("s", [{"role": "user", "content": "x"}], {})


# ----------------------------------------------------- through LLM.ask

def test_llm_ask_with_gemini_retries_and_validates():
    t, models = transport(api_error(503), gemini_response('{"verdict": "ok"}'), gemini_response())
    sleeps = []
    llm = LLM(transport=t, budget=Budget(cap_usd=1), sleep=sleeps.append)
    answer = llm.ask("tester", "s", [{"role": "user", "content": "x"}], Answer)
    assert answer == Answer(verdict="ok", score=3)
    assert len(models.calls) == 3 and len(sleeps) == 1  # one backoff, then one schema retry
    assert "score" in models.calls[2]["contents"][-1].parts[0].text  # the error was shown to the model
    assert llm.budget.spent_usd == pytest.approx(2 * (1000 * 1.5 + 200 * 7.5 + 200 * 0.075) / 1e6)


def test_llm_ask_refusal():
    t, _ = transport(gemini_response(finish="SAFETY", text=""))
    with pytest.raises(ModelRefusal):
        LLM(transport=t, budget=Budget(cap_usd=1)).ask("fixer", "s", [{"role": "user", "content": "x"}], Answer)


# ------------------------------------------------------- provider choice

@pytest.fixture
def clean_env(monkeypatch):
    for var in ("GREENLIGHT_PROVIDER", "GREENLIGHT_MODEL", "GEMINI_API_KEY", "GOOGLE_API_KEY",
                "ADAPTION_API_KEY", "ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN"):
        monkeypatch.delenv(var, raising=False)
    return monkeypatch


@pytest.mark.parametrize("env,provider,model", [
    ({}, "anthropic", "claude-opus-5-5"),
    ({"GEMINI_API_KEY": "g"}, "gemini", "gemini-4-hydrogen"),
    ({"GOOGLE_API_KEY": "g"}, "gemini", "gemini-4-hydrogen"),
    ({"GEMINI_API_KEY": "g", "ANTHROPIC_API_KEY": "a"}, "anthropic", "claude-opus-5-5"),
    ({"GEMINI_API_KEY": "g", "ANTHROPIC_API_KEY": "a", "GREENLIGHT_PROVIDER": "gemini"}, "gemini", "gemini-4-hydrogen"),
    ({"GREENLIGHT_PROVIDER": "Gemini", "GREENLIGHT_MODEL": "gemini-4-carbon"}, "gemini", "gemini-4-carbon"),
])
def test_provider_and_model_selection(clean_env, env, provider, model):
    for key, value in env.items():
        clean_env.setenv(key, value)
    assert configured_provider() == provider and configured_model() == model
    t = transport_from_env()
    assert isinstance(t, GeminiTransport if provider == "gemini" else AnthropicTransport)
    assert t.model == model


def test_credentials_hint_follows_the_provider(clean_env):
    clean_env.setenv("GREENLIGHT_PROVIDER", "gemini")
    assert not credentials_present()
    clean_env.setenv("GEMINI_API_KEY", "g")
    assert credentials_present()


def test_bad_provider_is_rejected(clean_env):
    clean_env.setenv("GREENLIGHT_PROVIDER", "openai")
    with pytest.raises(ModelError, match="anthropic, gemini or adaption"):
        configured_provider()
