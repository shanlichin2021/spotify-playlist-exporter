from __future__ import annotations

from collections.abc import Mapping
from typing import Any

import pytest
import requests

from spotify_playlist_exporter.client import (
    SpotifyClient,
    SpotifyForbiddenError,
    SpotifyNetworkError,
    SpotifyRateLimitError,
    SpotifyResponseError,
    SpotifyServerError,
    SpotifyUnauthorizedError,
)
from spotify_playlist_exporter.models import OperationCancelled


PLAYLIST_ID = "37i9dQZF1DXcBWIGoYBM5M"


class FakeAuth:
    def __init__(self) -> None:
        self.current_token = "old-token"
        self.calls: list[tuple[object | None, bool]] = []

    def get_access_token(
        self, cancel_event: object | None = None, *, force_refresh: bool = False
    ) -> str:
        self.calls.append((cancel_event, force_refresh))
        if force_refresh:
            self.current_token = "refreshed-token"
        return self.current_token


class FakeResponse:
    def __init__(
        self,
        status_code: int,
        payload: Any,
        *,
        headers: Mapping[str, str] | None = None,
    ) -> None:
        self.status_code = status_code
        self.payload = payload
        self.headers = dict(headers or {})

    def json(self) -> Any:
        if isinstance(self.payload, BaseException):
            raise self.payload
        return self.payload


class FakeSession:
    def __init__(self, *results: FakeResponse | requests.RequestException) -> None:
        self.results = list(results)
        self.calls: list[dict[str, Any]] = []

    def get(self, url: str, **kwargs: Any) -> FakeResponse:
        self.calls.append({"url": url, **kwargs})
        if not self.results:
            raise AssertionError("Unexpected HTTP request")
        result = self.results.pop(0)
        if isinstance(result, requests.RequestException):
            raise result
        return result


class WaitSignal:
    def __init__(self, *, set_initially: bool = False, cancel_on_wait: bool = False) -> None:
        self.set_initially = set_initially
        self.cancel_on_wait = cancel_on_wait
        self.waits: list[float] = []

    def is_set(self) -> bool:
        return self.set_initially

    def wait(self, seconds: float) -> bool:
        self.waits.append(seconds)
        return self.cancel_on_wait


def playlist_payload(playlist_id: str, name: str) -> dict[str, Any]:
    return {
        "id": playlist_id,
        "name": name,
        "owner": {"id": "owner-id", "display_name": "Owner"},
        "snapshot_id": f"snapshot-{playlist_id}",
        "items": {"total": 1},
    }


def item_payload(item_id: str) -> dict[str, Any]:
    return {
        "added_at": "2026-01-02T03:04:05Z",
        "added_by": {"id": "adder-id"},
        "item": {"id": item_id, "type": "track", "name": item_id},
    }


def make_client(
    *responses: FakeResponse | requests.RequestException,
    max_retries: int = 3,
    max_retry_after: float = 60.0,
) -> tuple[SpotifyClient, FakeAuth, FakeSession]:
    auth = FakeAuth()
    session = FakeSession(*responses)
    client = SpotifyClient(
        auth,  # type: ignore[arg-type]
        session=session,  # type: ignore[arg-type]
        max_retries=max_retries,
        max_retry_after=max_retry_after,
    )
    return client, auth, session


def test_list_playlists_paginates_using_next_offset() -> None:
    page_one = {
        "offset": 0,
        "items": [playlist_payload("p1", "One"), playlist_payload("p2", "Two")],
        "next": "https://api.spotify.com/v1/me/playlists?limit=50&offset=2",
    }
    page_two = {
        "offset": 2,
        "items": [playlist_payload("p3", "Three")],
        "next": None,
    }
    client, _auth, session = make_client(
        FakeResponse(200, page_one), FakeResponse(200, page_two)
    )

    playlists = client.list_playlists()

    assert [playlist.id for playlist in playlists] == ["p1", "p2", "p3"]
    assert [call["params"]["offset"] for call in session.calls] == [0, 2]
    assert all(call["params"]["limit"] == 50 for call in session.calls)


def test_list_playlist_items_preserves_duplicates_and_continuous_positions() -> None:
    page_one = {
        "offset": 0,
        "items": [item_payload("same"), item_payload("same")],
        "next": "https://api.spotify.com/v1/playlists/id/items?limit=50",
    }
    page_two = {
        "offset": 2,
        "items": [item_payload("last")],
        "next": None,
    }
    client, _auth, session = make_client(
        FakeResponse(200, page_one), FakeResponse(200, page_two)
    )

    items = client.list_playlist_items(PLAYLIST_ID)

    assert [item.position for item in items] == [1, 2, 3]
    assert [item.item["id"] for item in items if item.item] == ["same", "same", "last"]
    assert [call["params"]["offset"] for call in session.calls] == [0, 2]
    assert session.calls[0]["params"]["additional_types"] == "track,episode"


def test_get_current_user_and_playlist_use_expected_endpoints() -> None:
    client, _auth, session = make_client(
        FakeResponse(200, {"id": "user-id", "display_name": "User"}),
        FakeResponse(200, playlist_payload(PLAYLIST_ID, "Playlist")),
    )

    user = client.get_current_user()
    playlist = client.get_playlist(f"spotify:playlist:{PLAYLIST_ID}")

    assert user.id == "user-id"
    assert playlist.id == PLAYLIST_ID
    assert session.calls[0]["url"].endswith("/me")
    assert session.calls[1]["url"].endswith(f"/playlists/{PLAYLIST_ID}")


def test_pagination_rejects_repeated_response_offset() -> None:
    client, _auth, _session = make_client(
        FakeResponse(
            200,
            {
                "offset": 0,
                "items": [playlist_payload("p1", "One")],
                "next": "https://api.spotify.com/v1/me/playlists?offset=1",
            },
        ),
        FakeResponse(
            200,
            {
                "offset": 0,
                "items": [playlist_payload("p2", "Two")],
                "next": None,
            },
        ),
    )

    with pytest.raises(SpotifyResponseError, match="repeated an offset"):
        client.list_playlists()


@pytest.mark.parametrize(
    "payload",
    [
        {"offset": 0, "items": "not-a-list", "next": None},
        {"offset": 0, "next": None},
    ],
)
def test_pagination_requires_items_list(payload: dict[str, Any]) -> None:
    client, _auth, _session = make_client(FakeResponse(200, payload))

    with pytest.raises(SpotifyResponseError, match="items list"):
        client.list_playlists()


def test_pagination_rejects_next_link_when_page_is_empty() -> None:
    client, _auth, _session = make_client(
        FakeResponse(
            200,
            {
                "offset": 0,
                "items": [],
                "next": "https://api.spotify.com/v1/me/playlists?offset=50",
            },
        )
    )

    with pytest.raises(SpotifyResponseError, match="invalid next-page link"):
        client.list_playlists()


def test_invalid_entry_shapes_are_rejected() -> None:
    playlist_client, _auth, _session = make_client(
        FakeResponse(200, {"offset": 0, "items": [None], "next": None})
    )
    item_client, _auth2, _session2 = make_client(
        FakeResponse(200, {"offset": 0, "items": ["bad"], "next": None})
    )

    with pytest.raises(SpotifyResponseError, match="invalid playlist entry"):
        playlist_client.list_playlists()
    with pytest.raises(SpotifyResponseError, match="invalid playlist item"):
        item_client.list_playlist_items(PLAYLIST_ID)


def test_401_forces_exactly_one_refresh_then_retries_with_new_token() -> None:
    client, auth, session = make_client(
        FakeResponse(401, {"error": {"message": "expired"}}),
        FakeResponse(200, {"id": "user-id"}),
    )

    assert client.get_current_user().id == "user-id"

    assert [force for _event, force in auth.calls] == [False, True, False]
    assert [call["headers"]["Authorization"] for call in session.calls] == [
        "Bearer old-token",
        "Bearer refreshed-token",
    ]


def test_second_401_is_reported_without_refresh_loop() -> None:
    client, auth, session = make_client(
        FakeResponse(401, {"error": {"message": "expired"}}),
        FakeResponse(401, {"error": {"message": "still expired", "reason": "token"}}),
    )

    with pytest.raises(SpotifyUnauthorizedError) as caught:
        client.get_current_user()

    assert caught.value.status_code == 401
    assert caught.value.reason == "token"
    assert str(caught.value) == "still expired"
    assert len(session.calls) == 2
    assert [force for _event, force in auth.calls].count(True) == 1


def test_403_preserves_spotify_message_and_reason() -> None:
    client, _auth, _session = make_client(
        FakeResponse(
            403,
            {"error": {"message": "Not an owner", "reason": "permission_denied"}},
        )
    )

    with pytest.raises(SpotifyForbiddenError) as caught:
        client.get_playlist(PLAYLIST_ID)

    assert str(caught.value) == "Not an owner"
    assert caught.value.status_code == 403
    assert caught.value.reason == "permission_denied"


def test_429_above_retry_after_bound_fails_without_waiting() -> None:
    client, _auth, session = make_client(
        FakeResponse(429, {}, headers={"Retry-After": "61"}),
        max_retries=3,
        max_retry_after=60,
    )
    signal = WaitSignal()

    with pytest.raises(SpotifyRateLimitError) as caught:
        client.get_current_user(cancel_event=signal)

    assert caught.value.retry_after == 61.0
    assert caught.value.status_code == 429
    assert signal.waits == []
    assert len(session.calls) == 1


def test_429_retries_are_bounded() -> None:
    client, _auth, session = make_client(
        FakeResponse(429, {}, headers={"Retry-After": "0"}),
        FakeResponse(429, {}, headers={"Retry-After": "0"}),
        max_retries=1,
    )
    signal = WaitSignal()

    with pytest.raises(SpotifyRateLimitError):
        client.get_current_user(cancel_event=signal)

    assert signal.waits == [0.0]
    assert len(session.calls) == 2


def test_429_retry_can_succeed() -> None:
    client, _auth, session = make_client(
        FakeResponse(429, {}, headers={"Retry-After": "0.25"}),
        FakeResponse(200, {"id": "user-id"}),
        max_retries=1,
    )
    signal = WaitSignal()

    assert client.get_current_user(cancel_event=signal).id == "user-id"
    assert signal.waits == [0.25]
    assert len(session.calls) == 2


def test_cancellation_before_request_avoids_auth_and_http() -> None:
    client, auth, session = make_client(FakeResponse(200, {"id": "unused"}))
    signal = WaitSignal(set_initially=True)

    with pytest.raises(OperationCancelled):
        client.get_current_user(cancel_event=signal)

    assert auth.calls == []
    assert session.calls == []


def test_cancellation_during_retry_wait_stops_immediately() -> None:
    client, _auth, session = make_client(
        FakeResponse(429, {}, headers={"Retry-After": "1"}),
        FakeResponse(200, {"id": "unused"}),
    )
    signal = WaitSignal(cancel_on_wait=True)

    with pytest.raises(OperationCancelled):
        client.get_current_user(cancel_event=signal)

    assert signal.waits == [1.0]
    assert len(session.calls) == 1


def test_network_retries_are_bounded() -> None:
    client, _auth, session = make_client(
        requests.ConnectionError("one"),
        requests.ConnectionError("two"),
        requests.ConnectionError("three"),
        max_retries=2,
    )
    signal = WaitSignal()

    with pytest.raises(SpotifyNetworkError, match="Could not contact Spotify"):
        client.get_current_user(cancel_event=signal)

    assert signal.waits == [0.5, 1.0]
    assert len(session.calls) == 3


def test_server_retries_are_bounded_and_preserve_error() -> None:
    client, _auth, session = make_client(
        FakeResponse(503, {"error": {"message": "maintenance", "reason": "down"}}),
        FakeResponse(503, {"error": {"message": "maintenance", "reason": "down"}}),
        max_retries=1,
    )
    signal = WaitSignal()

    with pytest.raises(SpotifyServerError) as caught:
        client.get_current_user(cancel_event=signal)

    assert str(caught.value) == "maintenance"
    assert caught.value.reason == "down"
    assert caught.value.status_code == 503
    assert signal.waits == [0.5]
    assert len(session.calls) == 2


@pytest.mark.parametrize("payload", [ValueError("bad json"), [], "text", None])
def test_success_response_must_be_a_json_object(payload: Any) -> None:
    client, _auth, _session = make_client(FakeResponse(200, payload))

    with pytest.raises(SpotifyResponseError):
        client.get_current_user()

