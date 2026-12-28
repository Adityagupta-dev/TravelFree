"""Backend-only environment loading for local and deployed configuration."""

from pathlib import Path
import os
import re
from urllib.parse import urlsplit

from dotenv import load_dotenv


REPOSITORY_ROOT = Path(__file__).resolve().parents[2]
ROOT_ENV_FILE = REPOSITORY_ROOT / ".env"


def enrichment_cache_path() -> Path:
    """Resolve the cache path relative to the repository when configured."""
    configured = os.environ.get("TRAVELFREE_ENRICHMENT_CACHE", "").strip()
    path = Path(configured).expanduser() if configured else Path("backend/.cache/place_enrichment.sqlite3")
    return (path if path.is_absolute() else REPOSITORY_ROOT / path).resolve()


def explanation_cache_path() -> Path:
    """Resolve the private trip snapshot database independently of place enrichment."""
    configured = os.environ.get("TRAVELFREE_EXPLANATION_CACHE", "").strip()
    path = Path(configured).expanduser() if configured else Path("backend/.cache/trip_explanations.sqlite3")
    return (path if path.is_absolute() else REPOSITORY_ROOT / path).resolve()


def ai_daily_budget() -> int:
    """Local generation attempts per UTC day. New generation requires an explicit limit."""
    value = os.environ.get("TRAVELFREE_AI_DAILY_BUDGET", "").strip()
    if not value:
        return 0
    if not value.isascii() or not value.isdecimal() or int(value) > 2**63 - 1:
        raise ValueError("TRAVELFREE_AI_DAILY_BUDGET must be a non-negative SQLite integer")
    return int(value)


def validate_wikidata_user_agent(value: str) -> str:
    """Check identifier and contact syntax. Deployment must verify contact ownership."""
    if not isinstance(value, str):
        raise ValueError("Wikidata User-Agent must be a string")
    value = value.strip()
    identifier = re.match(r"^[A-Za-z][A-Za-z0-9._-]*(?:/[A-Za-z0-9._-]+)?(?=\s|\()", value)
    email = re.search(r"[^\s()@]+@[^\s()@]+\.[A-Za-z]{2,}(?=[\s)]|$)", value)
    url = re.search(r"https?://[^\s()]+", value)
    try:
        valid_url = bool(url and urlsplit(url.group()).hostname and "." in urlsplit(url.group()).hostname)
    except ValueError:
        valid_url = False
    if (not identifier or not (email or valid_url)
            or any(ord(char) < 32 or ord(char) == 127 for char in value)):
        raise ValueError("Configure TRAVELFREE_WIKIDATA_USER_AGENT with an identifier and real contact URL or email")
    return value


def wikidata_user_agent() -> str:
    """Load the deployment User-Agent from the environment."""
    return validate_wikidata_user_agent(os.environ.get("TRAVELFREE_WIKIDATA_USER_AGENT", ""))


def load_backend_environment(env_file: Path | None = None) -> bool:
    """Load the repository .env without replacing operating-system variables."""
    return load_dotenv(dotenv_path=env_file or ROOT_ENV_FILE, override=False)
