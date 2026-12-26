"""TravelFree backend application package."""

from app.config import load_backend_environment

# Package initialization runs before any app submodule reads configuration.
load_backend_environment()
