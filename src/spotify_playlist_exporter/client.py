"""Resilient, cancellation-aware client for the Spotify Web API."""

from __future__ import annotations

import time
from collections.abc import Iterator, Mapping
from email.utils import parsedate_to_datetime
from typing import Any
from urllib.parse import parse_qs, urlsplit

import requests

from .auth import CancellationSignal, SpotifyAuth
from .models import OperationCancelled, PlaylistItem, PlaylistSummary, UserProfile
from .parsing import parse_playlist_id


API_BASE_URL = "https://api.spotify.com/v1"


class SpotifyAPIError(Exception):
    """Base class for errors returned by or while contacting Spotify."""

    def __init__(
        self,
        message: str,
        *,
        status_code: int | None = None,
        reason: str | None = None,
        retry_after: float | None = None,
    ) -> None:
        self.status_code = status_code
        self.reason = reason
        self.retry_after = retry_after
        super().__init__(message)


class SpotifyNetworkError(SpotifyAPIError):
    """Raised after bounded retries fail to reach Spotify."""


class SpotifyResponseError(SpotifyAPIError):
    """Raised when a successful response has an invalid JSON shape."""


class SpotifyUnauthorizedError(SpotifyAPIError):
    """Raised when Spotify still returns 401 after one token refresh."""


class SpotifyForbiddenError(SpotifyAPIError):
    """Raised for an inaccessible playlist or missing permission."""


class SpotifyNotFoundError(SpotifyAPIError):
    """Raised when the requested Spotify resource does not exist."""


class SpotifyRateLimitError(SpotifyAPIError):
    """Raised when retrying would exceed configured rate-limit bounds."""


class SpotifyServerError(SpotifyAPIError):
    """Raised when Spotify continues returning a server error."""


class SpotifyClient:
    """Read playlists using an authenticated :class:`SpotifyAuth` session."""

    def __init__(
        self,
        auth: SpotifyAuth,
        *,
        session: requests.Session | None = None,
        request_timeout: float | tuple[float, float] = (5.0, 30.0),
        max_retries: int = 3,
        max_retry_after: float = 60.0,
    ) -> None:
        self.auth = auth
        self.session = session or requests.Session()
        self.request_timeout = request_timeout
        self.max_retries = max(0, int(max_retries))
        self.max_retry_after = max(0.0, float(max_retry_after))

    def get_current_user(
        self, *, cancel_event: CancellationSignal | None = None
    ) -> UserProfile:
        payload = self._request_json("/me", cancel_event=cancel_event)
        return UserProfile.from_api(payload)

    def iter_playlists(
        self, *, cancel_event: CancellationSignal | None = None
    ) -> Iterator[PlaylistSummary]:
        """Yield all owned and followed playlists in Spotify's order."""

        for _offset, items in self._iter_pages(
            "/me/playlists", params={"limit": 50}, cancel_event=cancel_event
        ):
            for payload in items:
                _check_cancelled(cancel_event)
                if not isinstance(payload, Mapping):
                    raise SpotifyResponseError("Spotify returned an invalid playlist entry.")
                yield PlaylistSummary.from_api(payload)

    def list_playlists(
        self, *, cancel_event: CancellationSignal | None = None
    ) -> list[PlaylistSummary]:
        return list(self.iter_playlists(cancel_event=cancel_event))

    def get_playlist(
        self,
        playlist_id: str,
        *,
        cancel_event: CancellationSignal | None = None,
    ) -> PlaylistSummary:
        """Return metadata for a playlist ID, URI, or open.spotify.com URL."""

        normalized_id = parse_playlist_id(playlist_id)
        payload = self._request_json(
            f"/playlists/{normalized_id}", cancel_event=cancel_event
        )
        return PlaylistSummary.from_api(payload)

    def iter_playlist_items(
        self,
        playlist_id: str,
        *,
        cancel_event: CancellationSignal | None = None,
    ) -> Iterator[PlaylistItem]:
        """Yield every playlist position, preserving order and duplicates."""

        normalized_id = parse_playlist_id(playlist_id)
        for offset, items in self._iter_pages(
            f"/playlists/{normalized_id}/items",
            params={"limit": 50, "additional_types": "track,episode"},
            cancel_event=cancel_event,
        ):
            for page_index, payload in enumerate(items):
                _check_cancelled(cancel_event)
                if not isinstance(payload, Mapping):
                    raise SpotifyResponseError("Spotify returned an invalid playlist item.")
                yield PlaylistItem.from_api(payload, position=offset + page_index + 1)

    def list_playlist_items(
        self,
        playlist_id: str,
        *,
        cancel_event: CancellationSignal | None = None,
    ) -> list[PlaylistItem]:
        return list(
            self.iter_playlist_items(playlist_id, cancel_event=cancel_event)
        )

    def _iter_pages(
        self,
        endpoint: str,
        *,
        params: Mapping[str, Any],
        cancel_event: CancellationSignal | None,
    ) -> Iterator[tuple[int, list[Any]]]:
        request_params = dict(params)
        request_params.setdefault("offset", 0)
        seen_offsets: set[int] = set()

        while True:
            _check_cancelled(cancel_event)
            payload = self._request_json(
                endpoint, params=request_params, cancel_event=cancel_event
            )
            items = payload.get("items")
            if not isinstance(items, list):
                raise SpotifyResponseError("Spotify returned a page without an items list.")

            offset = _coerce_nonnegative_int(
                payload.get("offset"), fallback=_coerce_nonnegative_int(request_params["offset"])
            )
            if offset in seen_offsets:
                raise SpotifyResponseError("Spotify pagination repeated an offset.")
            seen_offsets.add(offset)
            yield offset, items

            next_url = payload.get("next")
            if not next_url:
                return
            if not isinstance(next_url, str) or not items:
                raise SpotifyResponseError("Spotify returned an invalid next-page link.")

            next_offset = _offset_from_next_url(next_url)
            if next_offset is None:
                next_offset = offset + len(items)
            if next_offset <= offset:
                raise SpotifyResponseError("Spotify pagination did not advance.")
            request_params["offset"] = next_offset

    def _request_json(
        self,
        endpoint: str,
        *,
        params: Mapping[str, Any] | None = None,
        cancel_event: CancellationSignal | None = None,
    ) -> Mapping[str, Any]:
        _check_cancelled(cancel_event)
        url = endpoint if endpoint.startswith("https://") else f"{API_BASE_URL}/{endpoint.lstrip('/')}"
        transient_attempts = 0
        refreshed_after_401 = False

        while True:
            _check_cancelled(cancel_event)
            access_token = self.auth.get_access_token(cancel_event)
            try:
                response = self.session.get(
                    url,
                    params=dict(params or {}),
                    headers={
                        "Authorization": f"Bearer {access_token}",
                        "Accept": "application/json",
                        "User-Agent": "SpotifyPlaylistExporter/0.1.0",
                    },
                    timeout=self.request_timeout,
                )
            except requests.RequestException as exc:
                if transient_attempts < self.max_retries:
                    _wait_with_cancel(_backoff(transient_attempts), cancel_event)
                    transient_attempts += 1
                    continue
                raise SpotifyNetworkError(f"Could not contact Spotify: {exc}") from exc

            status = response.status_code
            if status == 401 and not refreshed_after_401:
                self.auth.get_access_token(cancel_event, force_refresh=True)
                refreshed_after_401 = True
                continue

            if status == 429:
                retry_after = _parse_retry_after(response.headers.get("Retry-After"))
                delay = retry_after if retry_after is not None else _backoff(transient_attempts)
                if delay > self.max_retry_after or transient_attempts >= self.max_retries:
                    raise SpotifyRateLimitError(
                        "Spotify rate limiting prevented this request. Try again later.",
                        status_code=429,
                        reason="rate_limited",
                        retry_after=retry_after,
                    )
                _wait_with_cancel(delay, cancel_event)
                transient_attempts += 1
                continue

            if 500 <= status < 600:
                if transient_attempts < self.max_retries:
                    _wait_with_cancel(_backoff(transient_attempts), cancel_event)
                    transient_attempts += 1
                    continue
                message, reason = _response_error_details(response)
                raise SpotifyServerError(
                    message or "Spotify is temporarily unavailable.",
                    status_code=status,
                    reason=reason,
                )

            if not 200 <= status < 300:
                raise _error_from_response(response)

            try:
                payload = response.json()
            except ValueError as exc:
                raise SpotifyResponseError(
                    "Spotify returned invalid JSON.", status_code=status
                ) from exc
            if not isinstance(payload, Mapping):
                raise SpotifyResponseError(
                    "Spotify returned an invalid response object.", status_code=status
                )
            return payload


def _error_from_response(response: requests.Response) -> SpotifyAPIError:
    message, reason = _response_error_details(response)
    status = response.status_code
    if status == 401:
        error_type = SpotifyUnauthorizedError
        default = "Spotify authentication failed. Reconnect the account."
    elif status == 403:
        error_type = SpotifyForbiddenError
        default = "This playlist is only available to its owner or a collaborator."
    elif status == 404:
        error_type = SpotifyNotFoundError
        default = "The Spotify playlist could not be found."
    else:
        error_type = SpotifyAPIError
        default = f"Spotify request failed ({status})."
    return error_type(message or default, status_code=status, reason=reason)


def _response_error_details(response: requests.Response) -> tuple[str | None, str | None]:
    try:
        payload = response.json()
    except ValueError:
        return None, None
    if not isinstance(payload, Mapping):
        return None, None
    error = payload.get("error")
    if isinstance(error, Mapping):
        message = error.get("message")
        reason = error.get("reason")
        return (
            message if isinstance(message, str) else None,
            reason if isinstance(reason, str) else None,
        )
    if isinstance(error, str):
        description = payload.get("error_description")
        return (
            description if isinstance(description, str) else None,
            error,
        )
    return None, None


def _offset_from_next_url(url: str) -> int | None:
    try:
        values = parse_qs(urlsplit(url).query)
        raw_offset = values.get("offset", [None])[0]
        return _coerce_nonnegative_int(raw_offset) if raw_offset is not None else None
    except (TypeError, ValueError):
        return None


def _coerce_nonnegative_int(value: object, *, fallback: int = 0) -> int:
    if isinstance(value, bool):
        return fallback
    try:
        return max(0, int(value))
    except (TypeError, ValueError):
        return fallback


def _parse_retry_after(value: str | None) -> float | None:
    if not value:
        return None
    try:
        return max(0.0, float(value))
    except ValueError:
        try:
            retry_at = parsedate_to_datetime(value)
            return max(0.0, retry_at.timestamp() - time.time())
        except (TypeError, ValueError, OverflowError):
            return None


def _backoff(attempt: int) -> float:
    return min(8.0, 0.5 * (2 ** max(0, attempt)))


def _check_cancelled(cancel_event: CancellationSignal | None) -> None:
    if cancel_event is not None and cancel_event.is_set():
        raise OperationCancelled("Operation cancelled.")


def _wait_with_cancel(seconds: float, cancel_event: CancellationSignal | None) -> None:
    wait = getattr(cancel_event, "wait", None) if cancel_event is not None else None
    if callable(wait):
        if wait(max(0.0, seconds)):
            raise OperationCancelled("Operation cancelled.")
    else:
        time.sleep(max(0.0, seconds))
        _check_cancelled(cancel_event)
