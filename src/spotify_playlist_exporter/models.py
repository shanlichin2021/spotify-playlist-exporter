"""Typed values shared by authentication, API, and export layers."""

from __future__ import annotations

import time
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any


JsonObject = Mapping[str, Any]


class OperationCancelled(Exception):
    """Raised when a caller-provided cancellation signal is set."""


@dataclass(frozen=True, slots=True)
class OAuthToken:
    """An in-memory Spotify OAuth token set.

    Only the refresh token is persisted, and persistence is delegated to the
    credential store in :mod:`spotify_playlist_exporter.auth`.
    """

    access_token: str
    token_type: str
    expires_at: float
    refresh_token: str | None = None
    scopes: tuple[str, ...] = ()

    def is_expired(self, *, now: float | None = None, leeway: float = 60.0) -> bool:
        """Return whether the access token should be refreshed."""

        current_time = time.time() if now is None else now
        return current_time + max(0.0, leeway) >= self.expires_at


@dataclass(frozen=True, slots=True)
class PlaylistSummary:
    """Metadata returned for a Spotify playlist."""

    id: str
    name: str
    uri: str
    url: str
    owner_id: str
    owner_display_name: str | None
    snapshot_id: str
    total_items: int
    collaborative: bool = False
    public: bool | None = None
    description: str | None = None
    raw: JsonObject = field(default_factory=dict, repr=False, compare=False)

    @property
    def owner_name(self) -> str | None:
        """Short alias used by presentation layers."""

        return self.owner_display_name

    @classmethod
    def from_api(cls, payload: JsonObject) -> PlaylistSummary:
        """Build a summary from either the current or legacy playlist shape."""

        owner = _mapping(payload.get("owner"))
        external_urls = _mapping(payload.get("external_urls"))

        # Spotify renamed this collection descriptor from ``tracks`` to
        # ``items`` in the current playlist API. Accepting the old shape keeps
        # existing exports and test fixtures usable without preferring it.
        collection = _mapping(payload.get("items"))
        if not collection:
            collection = _mapping(payload.get("tracks"))

        playlist_id = _string(payload.get("id"))
        uri = _string(payload.get("uri")) or (
            f"spotify:playlist:{playlist_id}" if playlist_id else ""
        )
        url = _string(external_urls.get("spotify")) or (
            f"https://open.spotify.com/playlist/{playlist_id}" if playlist_id else ""
        )

        public_value = payload.get("public")
        public = public_value if isinstance(public_value, bool) else None

        return cls(
            id=playlist_id,
            name=_string(payload.get("name")),
            uri=uri,
            url=url,
            owner_id=_string(owner.get("id")),
            owner_display_name=_optional_string(owner.get("display_name")),
            snapshot_id=_string(payload.get("snapshot_id")),
            total_items=_nonnegative_int(collection.get("total")),
            collaborative=bool(payload.get("collaborative", False)),
            public=public,
            description=_optional_string(payload.get("description")),
            raw=payload,
        )


@dataclass(frozen=True, slots=True)
class UserProfile:
    """Minimal current-user details needed by the desktop UI."""

    id: str
    display_name: str | None
    uri: str
    url: str
    raw: JsonObject = field(default_factory=dict, repr=False, compare=False)

    @classmethod
    def from_api(cls, payload: JsonObject) -> UserProfile:
        external_urls = _mapping(payload.get("external_urls"))
        user_id = _string(payload.get("id"))
        return cls(
            id=user_id,
            display_name=_optional_string(payload.get("display_name")),
            uri=_string(payload.get("uri")) or (f"spotify:user:{user_id}" if user_id else ""),
            url=_string(external_urls.get("spotify")),
            raw=payload,
        )


@dataclass(frozen=True, slots=True)
class PlaylistItem:
    """One position in a playlist, including unavailable and local entries."""

    position: int
    added_at: str | None
    added_by_id: str | None
    is_local: bool
    item: JsonObject | None
    item_type: str
    item_status: str
    raw: JsonObject = field(default_factory=dict, repr=False, compare=False)

    @classmethod
    def from_api(cls, payload: JsonObject, *, position: int) -> PlaylistItem:
        """Build an item while preserving the unmodified nested API object.

        ``item`` is the current field name. ``track`` is read only when the
        current field is absent, so a current response containing ``item: null``
        remains an unavailable row instead of being silently substituted.
        """

        nested_value = payload["item"] if "item" in payload else payload.get("track")
        item = nested_value if isinstance(nested_value, Mapping) else None
        added_by = _mapping(payload.get("added_by"))
        is_local = bool(payload.get("is_local", False))

        if item is None:
            item_type = "unknown"
            status = "unavailable"
        else:
            item_type = _string(item.get("type")) or ("track" if is_local else "unknown")
            if is_local:
                status = "local"
            elif isinstance(item.get("restrictions"), Mapping):
                status = "restricted"
            else:
                status = "available"

        return cls(
            position=max(1, int(position)),
            added_at=_optional_string(payload.get("added_at")),
            added_by_id=_optional_string(added_by.get("id")),
            is_local=is_local,
            item=item,
            item_type=item_type,
            item_status=status,
            raw=payload,
        )


def _mapping(value: object) -> JsonObject:
    return value if isinstance(value, Mapping) else {}


def _string(value: object) -> str:
    return value if isinstance(value, str) else ""


def _optional_string(value: object) -> str | None:
    return value if isinstance(value, str) else None


def _nonnegative_int(value: object) -> int:
    if isinstance(value, bool):
        return 0
    try:
        return max(0, int(value))
    except (TypeError, ValueError):
        return 0
