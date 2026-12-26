"""Backend-only environment loading for local and deployed configuration."""

from pathlib import Path

from dotenv import load_dotenv


REPOSITORY_ROOT = Path(__file__).resolve().parents[2]
ROOT_ENV_FILE = REPOSITORY_ROOT / ".env"


def load_backend_environment(env_file: Path | None = None) -> bool:
    """Load the repository .env without replacing operating-system variables."""
    return load_dotenv(dotenv_path=env_file or ROOT_ENV_FILE, override=False)
