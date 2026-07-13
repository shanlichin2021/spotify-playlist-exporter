"""Non-secret application configuration stored in the user's roaming profile."""

from __future__ import annotations

import json
import os
import re
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any


APP_DIRECTORY_NAME = "SpotifyPlaylistExporter"
CONFIG_FILE_NAME = "config.json"
CONFIG_SCHEMA_VERSION = 1
_CLIENT_ID = re.compile(r"^[A-Za-z0-9]{16,64}$")


class ConfigError(Exception):
    """Raised when application configuration cannot be read or written."""


@dataclass(slots=True)
class AppConfig:
    """Persisted, non-secret user preferences."""

    client_id: str = ""
    export_directory: str | None = None
    schema_version: int = CONFIG_SCHEMA_VERSION


def get_config_directory() -> Path:
    """Return the roaming configuration directory without creating it."""

    roaming = os.environ.get("APPDATA")
    base = Path(roaming) if roaming else Path.home() / "AppData" / "Roaming"
    return base / APP_DIRECTORY_NAME


def get_config_path() -> Path:
    return get_config_directory() / CONFIG_FILE_NAME


def validate_client_id(client_id: str) -> str:
    """Normalize and validate a Spotify developer Client ID."""

    value = client_id.strip() if isinstance(client_id, str) else ""
    if not _CLIENT_ID.fullmatch(value):
        raise ConfigError("Spotify Client ID must be 16 to 64 letters or numbers.")
    return value


class ConfigStore:
    """Read and atomically write :class:`AppConfig`."""

    def __init__(self, path: Path | str | None = None) -> None:
        self.path = Path(path) if path is not None else get_config_path()

    def load(self) -> AppConfig:
        if not self.path.exists():
            return AppConfig()
        try:
            payload = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, UnicodeError, json.JSONDecodeError) as exc:
            raise ConfigError(f"Could not read configuration: {exc}") from exc
        if not isinstance(payload, dict):
            raise ConfigError("Configuration file must contain a JSON object.")

        schema_version = payload.get("schema_version", CONFIG_SCHEMA_VERSION)
        if schema_version != CONFIG_SCHEMA_VERSION:
            raise ConfigError(f"Unsupported configuration version: {schema_version!r}.")

        client_id = payload.get("client_id", "")
        export_directory = payload.get("export_directory")
        if not isinstance(client_id, str):
            raise ConfigError("Configured Spotify Client ID must be text.")
        if export_directory is not None and not isinstance(export_directory, str):
            raise ConfigError("Configured export directory must be text or null.")

        return AppConfig(
            client_id=client_id.strip(),
            export_directory=export_directory,
            schema_version=CONFIG_SCHEMA_VERSION,
        )

    def save(self, config: AppConfig) -> None:
        payload: dict[str, Any] = asdict(config)
        payload["schema_version"] = CONFIG_SCHEMA_VERSION
        temporary = self.path.with_name(f".{self.path.name}.tmp")
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            temporary.write_text(
                json.dumps(payload, ensure_ascii=False, indent=2) + "\n",
                encoding="utf-8",
            )
            os.replace(temporary, self.path)
        except OSError as exc:
            try:
                temporary.unlink(missing_ok=True)
            except OSError:
                pass
            raise ConfigError(f"Could not save configuration: {exc}") from exc


def load_config(path: Path | str | None = None) -> AppConfig:
    return ConfigStore(path).load()


def save_config(config: AppConfig, path: Path | str | None = None) -> None:
    ConfigStore(path).save(config)
