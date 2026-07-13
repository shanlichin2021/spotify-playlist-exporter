from __future__ import annotations

from spotify_playlist_exporter.models import (
    OAuthToken,
    PlaylistItem,
    PlaylistSummary,
    UserProfile,
)


def test_oauth_token_expiry_uses_leeway_boundary() -> None:
    token = OAuthToken("access", "Bearer", expires_at=1_000.0)

    assert not token.is_expired(now=939.9, leeway=60.0)
    assert token.is_expired(now=940.0, leeway=60.0)
    assert not token.is_expired(now=999.9, leeway=-10.0)
    assert token.is_expired(now=1_000.0, leeway=-10.0)


def test_playlist_summary_reads_current_items_shape_and_metadata() -> None:
    payload = {
        "id": "playlist-id",
        "name": "Road Trip",
        "uri": "spotify:playlist:custom-uri",
        "external_urls": {"spotify": "https://open.spotify.com/playlist/custom-url"},
        "owner": {"id": "owner-id", "display_name": "Owner"},
        "snapshot_id": "snapshot-1",
        "items": {"total": "12"},
        "tracks": {"total": 99},
        "collaborative": True,
        "public": False,
        "description": "A description",
    }

    summary = PlaylistSummary.from_api(payload)

    assert summary.id == "playlist-id"
    assert summary.name == "Road Trip"
    assert summary.uri == "spotify:playlist:custom-uri"
    assert summary.url == "https://open.spotify.com/playlist/custom-url"
    assert summary.owner_id == "owner-id"
    assert summary.owner_display_name == "Owner"
    assert summary.owner_name == "Owner"
    assert summary.snapshot_id == "snapshot-1"
    assert summary.total_items == 12
    assert summary.collaborative is True
    assert summary.public is False
    assert summary.description == "A description"
    assert summary.raw is payload


def test_playlist_summary_accepts_legacy_tracks_shape_and_builds_urls() -> None:
    payload = {
        "id": "legacy-id",
        "name": "Legacy",
        "owner": {"id": "owner-id"},
        "tracks": {"total": 5},
    }

    summary = PlaylistSummary.from_api(payload)

    assert summary.uri == "spotify:playlist:legacy-id"
    assert summary.url == "https://open.spotify.com/playlist/legacy-id"
    assert summary.total_items == 5
    assert summary.owner_display_name is None
    assert summary.public is None
    assert summary.description is None


def test_playlist_summary_normalizes_malformed_optional_fields() -> None:
    summary = PlaylistSummary.from_api(
        {
            "id": 123,
            "name": None,
            "owner": "not-an-object",
            "items": {"total": -3},
            "collaborative": "false",
            "public": "yes",
            "description": 42,
        }
    )

    assert summary.id == ""
    assert summary.name == ""
    assert summary.uri == ""
    assert summary.url == ""
    assert summary.owner_id == ""
    assert summary.total_items == 0
    assert summary.collaborative is True
    assert summary.public is None
    assert summary.description is None


def test_playlist_summary_does_not_treat_boolean_total_as_an_integer() -> None:
    assert PlaylistSummary.from_api({"items": {"total": True}}).total_items == 0


def test_user_profile_reads_values_and_falls_back_to_generated_uri() -> None:
    payload = {
        "id": "user-id",
        "display_name": "Listener",
        "external_urls": {"spotify": "https://open.spotify.com/user/user-id"},
    }

    profile = UserProfile.from_api(payload)

    assert profile.id == "user-id"
    assert profile.display_name == "Listener"
    assert profile.uri == "spotify:user:user-id"
    assert profile.url == "https://open.spotify.com/user/user-id"
    assert profile.raw is payload


def test_playlist_item_reads_current_available_item() -> None:
    nested = {"type": "track", "id": "track-id", "name": "Song"}
    payload = {
        "added_at": "2026-01-02T03:04:05Z",
        "added_by": {"id": "adder-id"},
        "is_local": False,
        "item": nested,
    }

    item = PlaylistItem.from_api(payload, position=3)

    assert item.position == 3
    assert item.added_at == "2026-01-02T03:04:05Z"
    assert item.added_by_id == "adder-id"
    assert item.is_local is False
    assert item.item is nested
    assert item.item_type == "track"
    assert item.item_status == "available"
    assert item.raw is payload


def test_playlist_item_accepts_legacy_track_field() -> None:
    nested = {"type": "episode", "id": "episode-id"}

    item = PlaylistItem.from_api({"track": nested}, position=2)

    assert item.item is nested
    assert item.item_type == "episode"
    assert item.item_status == "available"


def test_current_null_item_is_unavailable_and_never_uses_legacy_track() -> None:
    item = PlaylistItem.from_api(
        {"item": None, "track": {"type": "track", "id": "wrong"}},
        position=0,
    )

    assert item.position == 1
    assert item.item is None
    assert item.item_type == "unknown"
    assert item.item_status == "unavailable"


def test_local_item_is_marked_local_and_defaults_to_track_type() -> None:
    item = PlaylistItem.from_api(
        {"is_local": True, "item": {"name": "Local song"}}, position=-10
    )

    assert item.position == 1
    assert item.is_local is True
    assert item.item_type == "track"
    assert item.item_status == "local"


def test_restricted_item_is_marked_restricted() -> None:
    item = PlaylistItem.from_api(
        {
            "item": {
                "type": "track",
                "id": "restricted-id",
                "restrictions": {"reason": "market"},
            }
        },
        position=1,
    )

    assert item.item_status == "restricted"


def test_playlist_item_ignores_malformed_wrapper_metadata() -> None:
    item = PlaylistItem.from_api(
        {
            "added_at": 42,
            "added_by": "not-an-object",
            "is_local": 0,
            "item": "not-an-object",
        },
        position=1,
    )

    assert item.added_at is None
    assert item.added_by_id is None
    assert item.item is None
    assert item.item_status == "unavailable"

