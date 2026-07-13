from __future__ import annotations

import pytest

from spotify_playlist_exporter.parsing import (
    PlaylistReferenceError,
    parse_playlist_id,
    try_parse_playlist_id,
)


PLAYLIST_ID = "37i9dQZF1DXcBWIGoYBM5M"


@pytest.mark.parametrize(
    ("reference", "expected"),
    [
        (PLAYLIST_ID, PLAYLIST_ID),
        (f"  {PLAYLIST_ID}\t", PLAYLIST_ID),
        (f"spotify:playlist:{PLAYLIST_ID}", PLAYLIST_ID),
        (f"SPOTIFY:PLAYLIST:{PLAYLIST_ID}", PLAYLIST_ID),
        (f"https://open.spotify.com/playlist/{PLAYLIST_ID}", PLAYLIST_ID),
        (f"http://open.spotify.com/playlist/{PLAYLIST_ID}", PLAYLIST_ID),
        (
            f"https://open.spotify.com/playlist/{PLAYLIST_ID}?si=abc123#fragment",
            PLAYLIST_ID,
        ),
        (f"https://OPEN.SPOTIFY.COM/intl-de/playlist/{PLAYLIST_ID}", PLAYLIST_ID),
    ],
)
def test_parse_playlist_id_accepts_supported_references(
    reference: str, expected: str
) -> None:
    assert parse_playlist_id(reference) == expected


@pytest.mark.parametrize(
    "reference",
    [
        None,
        123,
        "",
        "   ",
        "too-short",
        "_7i9dQZF1DXcBWIGoYBM5M",
        f"spotify:album:{PLAYLIST_ID}",
        f"https://example.com/playlist/{PLAYLIST_ID}",
        f"ftp://open.spotify.com/playlist/{PLAYLIST_ID}",
        f"https://open.spotify.com/album/{PLAYLIST_ID}",
        f"https://open.spotify.com/playlist/{PLAYLIST_ID}/extra",
        f"https://open.spotify.com/playlist/{PLAYLIST_ID[:-1]}",
        "https://open.spotify.com/playlist/",
        "https://open.spotify.com/playlist/%2Fnot-an-id",
        "http://[::1",
    ],
)
def test_parse_playlist_id_rejects_unsupported_references(reference: object) -> None:
    with pytest.raises(PlaylistReferenceError):
        parse_playlist_id(reference)  # type: ignore[arg-type]


def test_parse_playlist_id_uses_actionable_empty_input_message() -> None:
    with pytest.raises(PlaylistReferenceError, match="Enter a Spotify playlist"):
        parse_playlist_id("\n")


def test_try_parse_playlist_id_returns_none_instead_of_raising() -> None:
    assert try_parse_playlist_id("not a playlist") is None
    assert try_parse_playlist_id(PLAYLIST_ID) == PLAYLIST_ID

