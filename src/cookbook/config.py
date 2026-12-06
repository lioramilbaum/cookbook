"""Configuration parsing and validation."""

from __future__ import annotations

import argparse
import os
import tomllib
from dataclasses import dataclass
from pathlib import Path

from dotenv import dotenv_values

API_TOKEN_KEY = "INSTAGRAM_API_TOKEN"


@dataclass
class AppConfig:
    """Runtime configuration loaded from TOML."""

    username: str
    reverse: bool
    env_file: str
    request_delay_seconds: float


def parse_args() -> argparse.Namespace:
    """Parse command-line arguments."""

    parser = argparse.ArgumentParser(
        description="Import new Instagram posts using a TOML config file."
    )
    parser.add_argument("--config", default="cookbook.toml", help="Path to TOML config file")
    return parser.parse_args()


def load_config(config_path: Path) -> AppConfig:
    """Load and validate app configuration from TOML.

    Keys that belonged to the removed browser scraper are ignored, so older files still load.
    """

    if not config_path.exists():
        raise FileNotFoundError(f"Config file not found: {config_path}")

    with open(config_path, "rb") as file:
        raw = tomllib.load(file)

    username = raw.get("username", "")
    if not isinstance(username, str) or not username.strip():
        raise ValueError("Config key 'username' is required and must be a non-empty string.")

    reverse = raw.get("reverse", False)
    if not isinstance(reverse, bool):
        raise TypeError("Config key 'reverse' must be true/false.")

    env_file = raw.get("env_file", ".env")
    if not isinstance(env_file, str) or not env_file.strip():
        raise ValueError("Config key 'env_file' must be a non-empty string.")

    request_delay_seconds = raw.get("request_delay_seconds", 1.0)
    if not isinstance(request_delay_seconds, (int, float)) or isinstance(request_delay_seconds, bool):
        raise TypeError("Config key 'request_delay_seconds' must be a number.")
    if request_delay_seconds < 0:
        raise ValueError("Config key 'request_delay_seconds' must be >= 0.")

    return AppConfig(
        username=username.strip(),
        reverse=reverse,
        env_file=env_file.strip(),
        request_delay_seconds=float(request_delay_seconds),
    )


def read_api_token(env_path: Path) -> str:
    """Return ``INSTAGRAM_API_TOKEN``, read from the env file on every call.

    Reading on each run lets a rotated token take effect without a restart. Only this
    one key is taken from the file, and nothing else in the environment is overridden.
    """

    return dotenv_values(env_path).get(API_TOKEN_KEY) or os.environ.get(API_TOKEN_KEY, "")


def resolve_from(base_dir: Path, value: str) -> Path:
    """Resolve a path relative to the config directory when needed."""

    path = Path(value)
    if path.is_absolute():
        return path
    return base_dir / path
