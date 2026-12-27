import pytest
from langchain_google_genai.chat_models import GoogleGenerativeAIError

from app import llm_provider
from app.itinerary_graph import ExplanationDraft, ExplanationProviderError


@pytest.mark.parametrize("flag", [None, "false", "0", "no", "off", ""])
def test_false_or_missing_configuration_returns_none(monkeypatch, flag):
    if flag is None:
        monkeypatch.delenv("TRAVELFREE_LLM_ENABLED", raising=False)
    else:
        monkeypatch.setenv("TRAVELFREE_LLM_ENABLED", flag)
    monkeypatch.setenv("GEMINI_API_KEY", "test-key")
    monkeypatch.setattr(
        llm_provider,
        "ChatGoogleGenerativeAI",
        lambda **_: pytest.fail("Gemini should not be constructed when disabled"),
    )

    assert llm_provider.get_explanation_model() is None


def test_missing_api_key_returns_none(monkeypatch):
    monkeypatch.setenv("TRAVELFREE_LLM_ENABLED", "true")
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    monkeypatch.setattr(
        llm_provider,
        "ChatGoogleGenerativeAI",
        lambda **_: pytest.fail("Gemini should not be constructed without a key"),
    )

    assert llm_provider.get_explanation_model() is None


@pytest.mark.parametrize("flag", ["true", "1", "yes", "on"])
def test_successful_model_construction_returns_structured_model(monkeypatch, flag):
    monkeypatch.setenv("TRAVELFREE_LLM_ENABLED", flag)
    monkeypatch.setenv("GEMINI_API_KEY", "test-key")
    structured_model = object()

    class FakeChatModel:
        def with_structured_output(self, schema):
            assert schema is ExplanationDraft
            return structured_model

    monkeypatch.setattr(
        llm_provider,
        "ChatGoogleGenerativeAI",
        lambda **_: FakeChatModel(),
    )

    assert llm_provider.get_explanation_model() is structured_model


def test_api_key_is_passed_explicitly(monkeypatch):
    monkeypatch.setenv("TRAVELFREE_LLM_ENABLED", "on")
    monkeypatch.setenv("GEMINI_API_KEY", "test-key")
    captured = {}

    class FakeChatModel:
        def with_structured_output(self, schema):
            return schema

    def fake_chat_model(**kwargs):
        captured.update(kwargs)
        return FakeChatModel()

    monkeypatch.setattr(llm_provider, "ChatGoogleGenerativeAI", fake_chat_model)

    assert llm_provider.get_explanation_model() is ExplanationDraft
    assert captured == {
        "model": llm_provider.GEMINI_MODEL,
        "google_api_key": "test-key",
        "timeout": 15.0,
        "max_retries": 1,
    }


def test_invalid_feature_flag_raises_configuration_error(monkeypatch):
    monkeypatch.setenv("TRAVELFREE_LLM_ENABLED", "sometimes")
    monkeypatch.setenv("GEMINI_API_KEY", "test-key")

    with pytest.raises(ValueError, match="TRAVELFREE_LLM_ENABLED"):
        llm_provider.get_explanation_model()


def test_model_construction_failure_is_propagated(monkeypatch):
    monkeypatch.setenv("TRAVELFREE_LLM_ENABLED", "true")
    monkeypatch.setenv("GEMINI_API_KEY", "test-key")

    def fail_to_construct(**_kwargs):
        raise GoogleGenerativeAIError("fake Gemini construction failure")

    monkeypatch.setattr(llm_provider, "ChatGoogleGenerativeAI", fail_to_construct)

    with pytest.raises(ExplanationProviderError, match="Gemini model setup failed"):
        llm_provider.get_explanation_model()


def test_structured_output_wrapping_failure_is_propagated(monkeypatch):
    monkeypatch.setenv("TRAVELFREE_LLM_ENABLED", "true")
    monkeypatch.setenv("GEMINI_API_KEY", "test-key")

    class FakeChatModel:
        def with_structured_output(self, _schema):
            raise GoogleGenerativeAIError("fake structured-output failure")

    monkeypatch.setattr(
        llm_provider,
        "ChatGoogleGenerativeAI",
        lambda **_kwargs: FakeChatModel(),
    )

    with pytest.raises(ExplanationProviderError, match="Gemini model setup failed"):
        llm_provider.get_explanation_model()
