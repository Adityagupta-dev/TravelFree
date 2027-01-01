import asyncio
import json

import httpx
import pytest
from pydantic import ValidationError

from app import llm_provider as provider
from app.itinerary_graph import ExplanationDraft, ExplanationProviderError, ProviderAPIError


@pytest.fixture(autouse=True)
def config(monkeypatch):
    monkeypatch.setenv("TRAVELFREE_LLM_ENABLED", "true")
    monkeypatch.setenv("OPENROUTER_API_KEY", "fake-key")
    monkeypatch.delenv("OPENROUTER_MODEL", raising=False)
    monkeypatch.delenv("OPENROUTER_BASE_URL", raising=False)


@pytest.mark.parametrize("key,value", [
    ("TRAVELFREE_LLM_ENABLED", "false"), ("OPENROUTER_API_KEY", " "),
])
def test_disabled_or_missing_key(monkeypatch, key, value):
    monkeypatch.setenv(key, value)
    assert provider.get_explanation_model() is None


@pytest.mark.parametrize("key,value", [
    ("OPENROUTER_MODEL", "nvidia/paid"),
    ("OPENROUTER_MODEL", "openrouter/free"),
    ("OPENROUTER_BASE_URL", "https://other.invalid"),
    ("OPENROUTER_API_KEY", "bad\nkey"),
])
def test_unsafe_configuration(monkeypatch, key, value):
    monkeypatch.setenv(key, value)
    with pytest.raises(ExplanationProviderError):
        provider.get_explanation_model()


def test_bad_flag(monkeypatch):
    monkeypatch.setenv("TRAVELFREE_LLM_ENABLED", "maybe")
    with pytest.raises(ValueError):
        provider.get_explanation_model()


def mock_client(monkeypatch, handler):
    original = httpx.AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kwargs: original(
        **kwargs, transport=httpx.MockTransport(handler),
    ))


@pytest.mark.asyncio
async def test_structured_request(monkeypatch):
    assert provider.get_explanation_model().model == "nvidia/nemotron-3.5-super-vl:free"
    monkeypatch.setenv("OPENROUTER_MODEL", "nvidia/example:free")

    def respond(request):
        assert request.method == "POST"
        assert str(request.url) == "https://openrouter.ai/api/v1/chat/completions"
        assert request.headers["authorization"] == "Bearer fake-key"
        assert request.extensions["timeout"]["read"] == 35
        assert request.extensions["timeout"]["connect"] == 5
        body = json.loads(request.content)
        assert body["model"] == "nvidia/example:free"
        assert "reasoning" not in body
        assert body["messages"][-1] == {"role": "user", "content": "prompt"}
        assert body["response_format"]["type"] == "json_object"
        assert body["provider"]["max_price"] == {"prompt": 0, "completion": 0}
        assert "fake-key" not in str(body)
        return httpx.Response(200, json={
            "model": body["model"], "choices": [{"message": {"content": '{"summary":"Trip"}'}}],
        })

    mock_client(monkeypatch, respond)
    model = provider.get_explanation_model()
    assert await model.ainvoke("prompt") == ExplanationDraft(summary="Trip")
    assert model.reported_model == "nvidia/example:free"


@pytest.mark.asyncio
@pytest.mark.parametrize("code", [401, 403, 404, 429, 500, 503, 504])
async def test_no_retry_or_error_leak(monkeypatch, code):
    calls = []

    def respond(request):
        calls.append(request.method)
        return httpx.Response(code, text="sensitive")

    mock_client(monkeypatch, respond)
    with pytest.raises(ProviderAPIError) as raised:
        await provider.get_explanation_model().ainvoke("prompt")
    assert raised.value.code == code and calls == ["POST"]
    assert "sensitive" not in str(raised.value)


@pytest.mark.asyncio
@pytest.mark.parametrize("body,error", [
    ("broken", ProviderAPIError), ("{}", ProviderAPIError),
    ('{"choices":[]}', ProviderAPIError),
    ('{"choices":[{"message":{"content":""}}]}', ProviderAPIError),
    ('{"choices":[{"message":{"content":"not JSON"}}]}', ValidationError),
    ('{"choices":[{"message":{"content":"{}"}}]}', ValidationError),
])
async def test_invalid_response(monkeypatch, body, error):
    mock_client(monkeypatch, lambda request: httpx.Response(200, text=body))
    with pytest.raises(error):
        await provider.get_explanation_model().ainvoke("prompt")


@pytest.mark.asyncio
@pytest.mark.parametrize("error", [httpx.ReadTimeout, asyncio.CancelledError])
async def test_timeout_or_cancellation(monkeypatch, error):
    def respond(request):
        raise error("interrupted")

    mock_client(monkeypatch, respond)
    with pytest.raises(error):
        await provider.get_explanation_model().ainvoke("prompt")


@pytest.mark.asyncio
async def test_default_model_requests_short_response_and_logs_only_safe_counts(monkeypatch, caplog):
    from app import latency
    from app.explanation_store import LEASE_TTL
    from app.itinerary_graph import MODEL_DEADLINE_SECONDS

    monkeypatch.setattr(latency.logger, "handlers", [caplog.handler])
    monkeypatch.setattr(latency.logger, "propagate", False)
    monkeypatch.setattr(latency.logger, "level", 20)
    calls = []

    def respond(request):
        body = json.loads(request.content)
        calls.append(body["model"])
        assert body["reasoning"] == {"effort": "none"}
        assert "one short sentence" in body["messages"][0]["content"]
        assert request.extensions["timeout"] == dict(connect=5, write=5, read=35, pool=5)
        assert 35 < MODEL_DEADLINE_SECONDS < LEASE_TTL.total_seconds()
        return httpx.Response(200, json={
            "choices": [{"message": {"content": '{"summary":"private response"}'}}],
            "usage": {"prompt_tokens": 300, "completion_tokens": 30, "private": "hidden",
                      "completion_tokens_details": {"reasoning_tokens": 0}},
        })

    mock_client(monkeypatch, respond)
    await provider.get_explanation_model().ainvoke("private prompt")
    assert calls == [provider.DEFAULT_MODEL]
    events = {e["stage"]: e for e in (json.loads(r.getMessage()) for r in caplog.records
                                     if r.name == "app.latency")}
    assert events["trip.ai.graph.model.http"]["http_status"] == 200
    counts = events["trip.ai.graph.model.decode"]
    assert (counts["prompt_tokens"], counts["completion_tokens"], counts["reasoning_tokens"]) == (300, 30, 0)
    for secret in ("fake-key", "private prompt", "private response", "hidden"):
        assert secret not in caplog.text
