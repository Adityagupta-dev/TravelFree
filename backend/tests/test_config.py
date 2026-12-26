import os
from pathlib import Path

from app import config


def test_repository_root_dotenv_is_loaded(monkeypatch, tmp_path):
    env_file = tmp_path / ".env"
    env_file.write_text("TRAVELFREE_TEST_DOTENV=loaded\n", encoding="utf-8")
    monkeypatch.setattr(config, "ROOT_ENV_FILE", env_file)
    monkeypatch.delenv("TRAVELFREE_TEST_DOTENV", raising=False)

    assert config.load_backend_environment() is True
    assert os.environ["TRAVELFREE_TEST_DOTENV"] == "loaded"


def test_existing_environment_values_take_precedence(monkeypatch, tmp_path):
    env_file = tmp_path / ".env"
    env_file.write_text("TRAVELFREE_TEST_PRECEDENCE=dotenv\n", encoding="utf-8")
    monkeypatch.setenv("TRAVELFREE_TEST_PRECEDENCE", "operating-system")

    config.load_backend_environment(env_file)

    assert os.environ["TRAVELFREE_TEST_PRECEDENCE"] == "operating-system"


def test_missing_dotenv_does_not_prevent_startup(tmp_path):
    missing_file = tmp_path / "missing.env"

    assert config.load_backend_environment(missing_file) is False


def test_default_dotenv_path_is_repository_root():
    assert config.ROOT_ENV_FILE == Path(__file__).resolve().parents[2] / ".env"
