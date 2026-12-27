"""Optional Gemini provider construction for itinerary explanations."""

import os

from langchain_google_genai import ChatGoogleGenerativeAI
from langchain_google_genai.chat_models import GoogleGenerativeAIError

from app.itinerary_graph import PROVIDER_TIMEOUT_SECONDS, ExplanationDraft, ExplanationProviderError


GEMINI_MODEL = "gemini-3.8-flash"
LLM_ENABLED_ENV = "TRAVELFREE_LLM_ENABLED"
GEMINI_API_KEY_ENV = "GEMINI_API_KEY"


def _llm_enabled() -> bool:
    """Parse the opt-in flag and reject misspelled values."""
    enabled_value = os.environ.get(LLM_ENABLED_ENV, "").strip().lower()
    if enabled_value in {"true", "1", "yes", "on"}:
        return True
    if enabled_value in {"", "false", "0", "no", "off"}:
        return False
    raise ValueError(
        f"{LLM_ENABLED_ENV} must be one of: true, false, 1, 0, yes, no, on, off."
    )


def is_explanation_configured() -> bool:
    """Return whether the feature is enabled and has a non-empty API key."""
    return _llm_enabled() and bool(os.environ.get(GEMINI_API_KEY_ENV, "").strip())


def get_explanation_model():
    """Return a structured Gemini model when explicitly enabled and configured."""
    if not is_explanation_configured():
        return None

    api_key = os.environ.get(GEMINI_API_KEY_ENV, "").strip()
    try:
        model = ChatGoogleGenerativeAI(
            model=GEMINI_MODEL,
            google_api_key=api_key,
            timeout=PROVIDER_TIMEOUT_SECONDS,
            max_retries=1,  # LangChain passes this as the SDK's total attempt count.
        )
        return model.with_structured_output(ExplanationDraft)
    except GoogleGenerativeAIError as exc:
        # Keep provider details out of application-level errors and logs.
        raise ExplanationProviderError("Gemini model setup failed.") from exc
