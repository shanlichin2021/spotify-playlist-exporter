"""Parsing helpers for Spotify playlist references."""

from __future__ import annotations

import re
from urllib.parse import unquote, urlsplit


_PLAYLIST_ID = re.compile(r"^[A-Za-z0-9]{22}$")
_PLAYLIST_URI = re.compile(r"^spotify:playlist:([A-Za-z0-9]{22})$", re.IGNORECASE)


class PlaylistReferenceError(ValueError):
    """Raised when text is not a supported Spotify playlist reference."""


def parse_playlist_id(reference: str) -> str:
    """Return the ID from a Spotify playlist ID, URI, or open.spotify.com URL."""

    if not isinstance(reference, str):
        raise PlaylistReferenceError("Playlist reference must be text.")

    value = reference.strip()
    if not value:
        raise PlaylistReferenceError("Enter a Spotify playlist URL, URI, or ID.")

    if _PLAYLIST_ID.fullmatch(value):
        return value

    uri_match = _PLAYLIST_URI.fullmatch(value)
    if uri_match:
        return uri_match.group(1)

    try:
        parsed = urlsplit(value)
    except ValueError as exc:
        raise PlaylistReferenceError("The Spotify playlist URL is invalid.") from exc

    hostname = (parsed.hostname or "").lower()
    if parsed.scheme.lower() not in {"http", "https"} or hostname != "open.spotify.com":
        raise PlaylistReferenceError(
            "Use an open.spotify.com playlist URL, spotify:playlist URI, or playlist ID."
        )

    path_parts = [unquote(part) for part in parsed.path.split("/") if part]
    try:
        marker = path_parts.index("playlist")
        playlist_id = path_parts[marker + 1]
    except (ValueError, IndexError) as exc:
        raise PlaylistReferenceError("The URL does not contain a Spotify playlist ID.") from exc

    if marker + 2 != len(path_parts) or not _PLAYLIST_ID.fullmatch(playlist_id):
        raise PlaylistReferenceError("The URL contains an invalid Spotify playlist ID.")
    return playlist_id


def try_parse_playlist_id(reference: str) -> str | None:
    """Return a playlist ID, or ``None`` for an unsupported reference."""

    try:
        return parse_playlist_id(reference)
    except PlaylistReferenceError:
        return None
