from __future__ import annotations

import json
from pathlib import Path

import pytest

import spotify_playlist_exporter.config as config_module
from spotify_playlist_exporter.config import (
    APP_DIRECTORY_NAME,
    CONFIG_SCHEMA_VERSION,
    AppConfig,
    ConfigError,
    ConfigStore,
    get_config_directory,
    load_config,
    save_config,
    validate_client_id,
)


CLIENT_ID = "A1b2C3d4E5f6G7h8"


def test_get_config_directory_prefers_appdata(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("APPDATA", r"C:\Users\Example\AppData\Roaming")

    assert get_config_directory() == Path(
        rf"C:\Users\Example\AppData\Roaming\{APP_DIRECTORY_NAME}"
    )


def test_get_config_directory_has_home_fallback(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("APPDATA", raising=False)
    monkeypatch.setattr(config_module.Path, "home", lambda: Path(r"C:\Users\Example"))

    assert get_config_directory() == Path(
        rf"C:\Users\Example\AppData\Roaming\{APP_DIRECTORY_NAME}"
    )


@pytest.mark.parametrize(
    "value",
    [
        CLIENT_ID,
        "a" * 64,
        "Z" * 16,
        f"  {CLIENT_ID}\n",
    ],
)
def test_validate_client_id_accepts_and_normalizes_valid_values(value: str) -> None:
    assert validate_client_id(value) == value.strip()


@pytest.mark.parametrize(
    "value",
    [
        "",
        "a" * 15,
        "a" * 65,
        "contains-a-dash-123",
        "contains space 1234",
        None,
    ],
)
def test_validate_client_id_rejects_invalid_values(value: object) -> None:
    with pytest.raises(ConfigError, match="16 to 64"):
        validate_client_id(value)  # type: ignore[arg-type]


def test_load_missing_configuration_returns_defaults(tmp_path: Path) -> None:
    assert ConfigStore(tmp_path / "missing.json").load() == AppConfig()


def test_save_and_load_round_trip_is_utf8_and_cleans_temporary_file(
    tmp_path: Path,
) -> None:
    path = tmp_path / "nested" / "config.json"
    expected = AppConfig(client_id=CLIENT_ID, export_directory=r"C:\音楽\Exports")

    save_config(expected, path)

    assert load_config(path) == expected
    assert not path.with_name(".config.json.tmp").exists()
    text = path.read_text(encoding="utf-8")
    assert "音楽" in text
    assert text.endswith("\n")


def test_save_forces_current_schema_version(tmp_path: Path) -> None:
    path = tmp_path / "config.json"

    ConfigStore(path).save(
        AppConfig(client_id=CLIENT_ID, export_directory=None, schema_version=999)
    )

    payload = json.loads(path.read_text(encoding="utf-8"))
    assert payload["schema_version"] == CONFIG_SCHEMA_VERSION


def test_load_strips_client_id_but_preserves_export_directory(tmp_path: Path) -> None:
    path = tmp_path / "config.json"
    path.write_text(
        json.dumps(
            {
                "schema_version": CONFIG_SCHEMA_VERSION,
                "client_id": f"  {CLIENT_ID}  ",
                "export_directory": "  D:/Exports  ",
            }
        ),
        encoding="utf-8",
    )

    loaded = ConfigStore(path).load()

    assert loaded.client_id == CLIENT_ID
    assert loaded.export_directory == "  D:/Exports  "


@pytest.mark.parametrize(
    ("contents", "message"),
    [
        ("{broken", "Could not read configuration"),
        ("[]", "must contain a JSON object"),
        ('{"schema_version": 2}', "Unsupported configuration version"),
        ('{"client_id": 42}', "Client ID must be text"),
        ('{"export_directory": 42}', "export directory must be text or null"),
    ],
)
def test_load_reports_invalid_configuration(
    tmp_path: Path, contents: str, message: str
) -> None:
    path = tmp_path / "config.json"
    path.write_text(contents, encoding="utf-8")

    with pytest.raises(ConfigError, match=message):
        ConfigStore(path).load()


def test_save_is_atomic_and_removes_temporary_file_on_replace_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "config.json"
    path.write_text('{"client_id":"old"}\n', encoding="utf-8")
    original = path.read_text(encoding="utf-8")

    def fail_replace(source: Path, destination: Path) -> None:
        assert Path(source) == path.with_name(".config.json.tmp")
        assert Path(destination) == path
        assert Path(source).exists()
        raise OSError("replace failed")

    monkeypatch.setattr(config_module.os, "replace", fail_replace)

    with pytest.raises(ConfigError, match="Could not save configuration"):
        ConfigStore(path).save(AppConfig(client_id=CLIENT_ID))

    assert path.read_text(encoding="utf-8") == original
    assert not path.with_name(".config.json.tmp").exists()

