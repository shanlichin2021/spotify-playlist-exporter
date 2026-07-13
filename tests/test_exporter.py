from __future__ import annotations

import csv
import json
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable

import pytest

from spotify_playlist_exporter.exporter import (
    CSV_COLUMNS,
    PlaylistExporter,
    export_playlists,
    normalise_playlist_item,
    sanitize_filename,
)
from spotify_playlist_exporter.models import PlaylistItem, PlaylistSummary


FIXED_TIME = datetime(2026, 7, 12, 14, 5, 6, tzinfo=timezone.utc)


def playlist(playlist_id: str, name: str) -> PlaylistSummary:
    return PlaylistSummary(
        id=playlist_id,
        name=name,
        uri=f"spotify:playlist:{playlist_id}",
        url=f"https://open.spotify.com/playlist/{playlist_id}",
        owner_id="owner-1",
        owner_display_name="Owner",
        snapshot_id=f"snapshot-{playlist_id}",
        total_items=0,
    )


def wrapper(payload: dict[str, Any], position: int) -> PlaylistItem:
    return PlaylistItem.from_api(payload, position=position)


def track_item(
    track_id: str,
    name: str,
    *,
    artists: list[dict[str, Any]] | None = None,
    added_at: str = "2026-01-02T03:04:05Z",
) -> dict[str, Any]:
    return {
        "added_at": added_at,
        "added_by": {"id": "adder-1"},
        "is_local": False,
        "item": {
            "type": "track",
            "id": track_id,
            "uri": f"spotify:track:{track_id}",
            "external_urls": {"spotify": f"https://open.spotify.com/track/{track_id}"},
            "name": name,
            "artists": artists
            or [
                {
                    "id": "artist-1",
                    "uri": "spotify:artist:artist-1",
                    "name": "Artist One",
                }
            ],
            "album": {
                "id": "album-1",
                "uri": "spotify:album:album-1",
                "name": "Album, \"One\"",
                "album_type": "album",
                "release_date": "2025-03-04",
                "release_date_precision": "day",
            },
            "disc_number": 1,
            "track_number": 2,
            "duration_ms": 234_567,
            "explicit": False,
            "external_ids": {"isrc": "USABC2500001"},
        },
    }


class FakeClient:
    def __init__(self, values: dict[str, Iterable[Any] | Exception]) -> None:
        self.values = values
        self.calls: list[tuple[str, Any | None]] = []

    def iter_playlist_items(
        self, playlist_id: str, cancel_event: Any | None = None
    ) -> Iterable[Any]:
        self.calls.append((playlist_id, cancel_event))
        value = self.values[playlist_id]
        if isinstance(value, Exception):
            raise value
        return iter(value)


def read_csv(path: Path) -> list[dict[str, str]]:
    with path.open("r", encoding="utf-8-sig", newline="") as handle:
        return list(csv.DictReader(handle))


def test_single_export_has_stable_schema_and_preserves_every_position(tmp_path: Path) -> None:
    selected = playlist("playlist-1", 'Roadtrip, \"夏\"')
    artists = [
        {"id": "a1", "uri": "spotify:artist:a1", "name": "A, One"},
        {"id": "a2", "uri": "spotify:artist:a2", "name": 'B \"Two\"'},
    ]
    duplicate = track_item("track-1", "Line one\nline two", artists=artists)
    episode = {
        "added_at": None,
        "added_by": None,
        "is_local": False,
        "item": {
            "type": "episode",
            "id": "episode-1",
            "uri": "spotify:episode:episode-1",
            "external_urls": {
                "spotify": "https://open.spotify.com/episode/episode-1"
            },
            "name": "Episode One",
            "duration_ms": 1_000,
            "explicit": True,
        },
    }
    local = {
        "is_local": True,
        "item": {
            "type": "track",
            "id": None,
            "uri": "spotify:local:Local Artist:Local Album:Local Song:123",
            "name": "Local Song",
            "artists": [{"id": None, "uri": None, "name": "Local Artist"}],
            "album": {"name": "Local Album"},
            "duration_ms": 123_000,
            "explicit": False,
        },
    }
    unavailable = {"added_at": "2020-01-01T00:00:00Z", "item": None}
    values = [
        wrapper(duplicate, 1),
        wrapper(duplicate, 2),
        wrapper(episode, 3),
        wrapper(local, 4),
        wrapper(unavailable, 5),
    ]

    result = PlaylistExporter(FakeClient({selected.id: values})).export(
        [selected], tmp_path, exported_at=FIXED_TIME
    )

    assert result.run_directory.name == "spotify_export_20260712_140506"
    assert result.exported_playlist_count == 1
    assert result.exported_item_count == 5
    assert result.combined_file is None
    assert len(result.playlist_files) == 1
    output = result.playlist_files[0]
    assert output.read_bytes().startswith(b"\xef\xbb\xbf")
    assert output.name == 'Roadtrip, _夏___playlist-1.csv'

    with output.open("r", encoding="utf-8-sig", newline="") as handle:
        reader = csv.DictReader(handle)
        assert tuple(reader.fieldnames or ()) == CSV_COLUMNS
        rows = list(reader)

    assert [row["playlist_position"] for row in rows] == ["1", "2", "3", "4", "5"]
    assert rows[0]["track_id"] == rows[1]["track_id"] == "track-1"
    assert rows[0]["track_name"] == "Line one\nline two"
    assert json.loads(rows[0]["artist_names"]) == ["A, One", 'B "Two"']
    assert json.loads(rows[0]["artist_ids"]) == ["a1", "a2"]
    assert rows[0]["album_name"] == 'Album, "One"'
    assert rows[0]["explicit"] == "false"
    assert rows[0]["isrc"] == "USABC2500001"

    assert rows[2]["item_type"] == "episode"
    assert rows[2]["track_id"] == "episode-1"
    assert rows[2]["track_name"] == "Episode One"
    assert rows[2]["album_name"] == ""
    assert rows[2]["explicit"] == "true"

    assert rows[3]["item_status"] == "local"
    assert rows[3]["track_id"] == ""
    assert json.loads(rows[3]["artist_names"]) == ["Local Artist"]
    assert json.loads(rows[3]["artist_ids"]) == []

    assert rows[4]["item_type"] == "unknown"
    assert rows[4]["item_status"] == "unavailable"
    assert rows[4]["track_name"] == ""
    assert json.loads(rows[4]["artist_names"]) == []

    report = json.loads(result.report_file.read_text(encoding="utf-8"))
    assert report["schema_version"] == 1
    assert report["exported_at_utc"] == "2026-07-12T14:05:06Z"
    assert report["exported_playlist_count"] == 1
    assert report["exported_item_count"] == 5
    assert report["playlists"][0]["file"] == f"playlists/{output.name}"
    assert report["errors"] == []


def test_multiple_export_combines_successes_and_continues_after_error(
    tmp_path: Path,
) -> None:
    first = playlist("first", "First")
    blocked = playlist("blocked", "Blocked")
    last = playlist("last", "Last")

    class SpotifyForbiddenError(Exception):
        pass

    secret_error = SpotifyForbiddenError(
        "Denied Authorization: Bearer abc.def.ghi access_token=super-secret"
    )
    events: list[str] = []
    client = FakeClient(
        {
            first.id: [wrapper(track_item("t1", "First song"), 1)],
            blocked.id: secret_error,
            last.id: [wrapper(track_item("t2", "Last song"), 1)],
        }
    )

    result = export_playlists(
        client,
        [first, blocked, last],
        tmp_path,
        exported_at=FIXED_TIME,
        progress_callback=lambda progress: events.append(progress.phase),
    )

    assert result.exported_playlist_count == 2
    assert result.skipped_playlist_count == 1
    assert [path.stem for path in result.playlist_files] == [
        "First__first",
        "Last__last",
    ]
    assert result.combined_file is not None
    assert result.combined_file.read_bytes().startswith(b"\xef\xbb\xbf")
    combined_rows = read_csv(result.combined_file)
    assert [row["playlist_id"] for row in combined_rows] == ["first", "last"]
    assert [row["track_id"] for row in combined_rows] == ["t1", "t2"]

    report_text = result.report_file.read_text(encoding="utf-8")
    assert "abc.def.ghi" not in report_text
    assert "super-secret" not in report_text
    report = json.loads(report_text)
    assert report["skipped_playlist_count"] == 1
    assert [entry["status"] for entry in report["playlists"]] == [
        "exported",
        "skipped",
        "exported",
    ]
    assert report["errors"][0]["type"] == "SpotifyForbiddenError"
    assert report["errors"][0]["message"] == (
        "Denied Authorization: Bearer [REDACTED] access_token=[REDACTED]"
    )
    assert events.count("playlist_error") == 1
    assert events[-1] == "completed"
    assert not list(result.run_directory.rglob("*.tmp"))


def test_cancellation_discards_current_partial_file_and_reports_remaining(
    tmp_path: Path,
) -> None:
    cancel_event = threading.Event()
    first = playlist("first", "First")
    current = playlist("current", "Current")
    remaining = playlist("remaining", "Remaining")

    def cancel_mid_playlist() -> Iterable[PlaylistItem]:
        yield wrapper(track_item("written-to-temp", "Temporary"), 1)
        cancel_event.set()
        yield wrapper(track_item("never-written", "Never"), 2)

    client = FakeClient(
        {
            first.id: [wrapper(track_item("complete", "Complete"), 1)],
            current.id: cancel_mid_playlist(),
            remaining.id: [wrapper(track_item("remaining", "Remaining"), 1)],
        }
    )

    result = export_playlists(
        client,
        [first, current, remaining],
        tmp_path,
        exported_at=FIXED_TIME,
        cancel_event=cancel_event,
    )

    assert result.cancelled is True
    assert result.exported_playlist_count == 1
    assert result.exported_item_count == 1
    assert result.combined_file is None
    assert [path.name for path in result.playlist_files] == ["First__first.csv"]
    assert not (result.run_directory / "playlists" / "Current__current.csv").exists()
    assert not list(result.run_directory.rglob("*.tmp"))

    report = json.loads(result.report_file.read_text(encoding="utf-8"))
    assert report["cancelled"] is True
    assert [entry["status"] for entry in report["playlists"]] == [
        "exported",
        "cancelled",
        "not_started",
    ]
    assert report["errors"] == []
    assert [call[0] for call in client.calls] == ["first", "current"]


def test_operation_cancelled_from_client_is_not_reported_as_an_error(
    tmp_path: Path,
) -> None:
    from spotify_playlist_exporter.models import OperationCancelled

    selected = playlist("cancelled", "Cancelled")
    result = export_playlists(
        FakeClient({selected.id: OperationCancelled()}),
        [selected],
        tmp_path,
        exported_at=FIXED_TIME,
    )

    assert result.cancelled is True
    assert result.errors == ()
    report = json.loads(result.report_file.read_text(encoding="utf-8"))
    assert report["playlists"][0]["status"] == "cancelled"
    assert report["errors"] == []


def test_same_timestamp_uses_unique_run_directories(tmp_path: Path) -> None:
    selected = playlist("one", "One")
    client = FakeClient({selected.id: []})

    first = export_playlists(client, [selected], tmp_path, exported_at=FIXED_TIME)
    second = export_playlists(client, [selected], tmp_path, exported_at=FIXED_TIME)

    assert first.run_directory.name == "spotify_export_20260712_140506"
    assert second.run_directory.name == "spotify_export_20260712_140506_2"
    assert first.run_directory != second.run_directory


@pytest.mark.parametrize(
    ("unsafe", "expected"),
    [
        ("../escape\\attempt:*?", ".._escape_attempt___"),
        ("NUL", "_NUL"),
        ("  ", "untitled-playlist"),
        ("日本語 playlist", "日本語 playlist"),
    ],
)
def test_filename_sanitization_is_windows_safe(unsafe: str, expected: str) -> None:
    assert sanitize_filename(unsafe) == expected


def test_raw_mapping_and_fallback_get_method_are_supported(tmp_path: Path) -> None:
    raw_playlist = {
        "id": "raw",
        "name": "Raw",
        "uri": "spotify:playlist:raw",
        "external_urls": {"spotify": "https://open.spotify.com/playlist/raw"},
        "owner": {"id": "raw-owner"},
        "snapshot_id": "raw-snapshot",
    }
    raw_item = track_item("raw-track", "Raw song")

    class GetOnlyClient:
        def get_playlist_items(self, playlist_id: str) -> dict[str, Any]:
            assert playlist_id == "raw"
            return {"items": [raw_item]}

    result = export_playlists(
        GetOnlyClient(), [raw_playlist], tmp_path, exported_at=FIXED_TIME
    )
    row = read_csv(result.playlist_files[0])[0]
    assert row["playlist_owner_id"] == "raw-owner"
    assert row["playlist_url"] == "https://open.spotify.com/playlist/raw"
    assert row["track_id"] == "raw-track"


def test_normalise_playlist_item_uses_empty_scalar_cells_and_json_arrays() -> None:
    row = normalise_playlist_item(
        playlist("p", "P"),
        {"item": None, "is_local": False},
        position=1,
        exported_at_utc="2026-07-12T14:05:06Z",
    )

    assert tuple(row) == CSV_COLUMNS
    assert row["track_id"] == ""
    assert row["explicit"] == ""
    assert row["is_local"] == "false"
    assert row["artist_names"] == "[]"
    assert row["item_status"] == "unavailable"
