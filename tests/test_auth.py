from __future__ import annotations

import base64
import hashlib
import threading
from collections.abc import Mapping
from typing import Any
from urllib.parse import parse_qs, urlsplit

import pytest
import requests

import spotify_playlist_exporter.auth as auth_module
from spotify_playlist_exporter.auth import (
    AuthError,
    AuthorizationDenied,
    BrowserOpenError,
    OAuthStateMismatch,
    SCOPES,
    AuthenticationRequired,
    WindowsCredentialStore,
    SpotifyAuth,
    TokenExchangeError,
    _parse_token,
)
from spotify_playlist_exporter.models import OAuthToken, OperationCancelled


CLIENT_ID = "A1b2C3d4E5f6G7h8"


def test_windows_credential_store_delegates_to_selected_backend() -> None:
    class Backend:
        def __init__(self) -> None:
            self.value: str | None = None

        def get_password(self, service: str, account: str) -> str | None:
            assert service == "Spotify Playlist Exporter"
            assert account == f"spotify-client:{CLIENT_ID}"
            return self.value

        def set_password(self, service: str, account: str, value: str) -> None:
            assert service == "Spotify Playlist Exporter"
            assert account == f"spotify-client:{CLIENT_ID}"
            self.value = value

        def delete_password(self, service: str, account: str) -> None:
            assert service == "Spotify Playlist Exporter"
            assert account == f"spotify-client:{CLIENT_ID}"
            self.value = None

    backend = Backend()
    store = WindowsCredentialStore(backend)
    assert store.get(CLIENT_ID) is None
    store.set(CLIENT_ID, "refresh-token")
    assert store.get(CLIENT_ID) == "refresh-token"
    store.delete(CLIENT_ID)
    assert store.get(CLIENT_ID) is None


class FakeCredentialStore:
    def __init__(self, refresh_token: str | None = None) -> None:
        self.refresh_token = refresh_token
        self.get_calls: list[str] = []
        self.set_calls: list[tuple[str, str]] = []
        self.delete_calls: list[str] = []

    def get(self, client_id: str) -> str | None:
        self.get_calls.append(client_id)
        return self.refresh_token

    def set(self, client_id: str, refresh_token: str) -> None:
        self.set_calls.append((client_id, refresh_token))
        self.refresh_token = refresh_token

    def delete(self, client_id: str) -> None:
        self.delete_calls.append(client_id)
        self.refresh_token = None


class FakeResponse:
    def __init__(self, status_code: int, payload: Any) -> None:
        self.status_code = status_code
        self.payload = payload

    def json(self) -> Any:
        if isinstance(self.payload, BaseException):
            raise self.payload
        return self.payload


class FakeSession:
    def __init__(self, *results: FakeResponse | requests.RequestException) -> None:
        self.results = list(results)
        self.post_calls: list[dict[str, Any]] = []

    def post(self, url: str, **kwargs: Any) -> FakeResponse:
        self.post_calls.append({"url": url, **kwargs})
        if not self.results:
            raise AssertionError("Unexpected token request")
        result = self.results.pop(0)
        if isinstance(result, requests.RequestException):
            raise result
        return result


class FakeCallbackServer:
    def __init__(self, callback: dict[str, str], result: Mapping[str, str]) -> None:
        self.callback = callback
        self.result = dict(result)
        self.timeout: float | None = None
        self.closed = False
        self.request_count = 0

    def handle_request(self) -> None:
        self.request_count += 1
        self.callback.update(self.result)

    def server_close(self) -> None:
        self.closed = True


def token_payload(
    *,
    access_token: str = "new-access",
    refresh_token: str | None = None,
    scope: str | None = None,
) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "access_token": access_token,
        "token_type": "Bearer",
        "expires_in": 3600,
    }
    if refresh_token is not None:
        payload["refresh_token"] = refresh_token
    if scope is not None:
        payload["scope"] = scope
    return payload


def make_auth(
    store: FakeCredentialStore,
    *responses: FakeResponse | requests.RequestException,
    browser_opener: Any = None,
) -> tuple[SpotifyAuth, FakeSession]:
    session = FakeSession(*responses)
    auth = SpotifyAuth(
        CLIENT_ID,
        credential_store=store,
        session=session,  # type: ignore[arg-type]
        browser_opener=browser_opener,
    )
    return auth, session


def test_has_saved_session_checks_memory_then_credential_store() -> None:
    store = FakeCredentialStore("saved-refresh")
    auth, _session = make_auth(store)

    assert auth.has_saved_session() is True
    assert store.get_calls == [CLIENT_ID]

    store.get_calls.clear()
    auth._token = OAuthToken(  # noqa: SLF001 - intentional state-boundary test
        "access", "Bearer", expires_at=0, refresh_token="memory-refresh"
    )
    assert auth.has_saved_session() is True
    assert store.get_calls == []


def test_get_access_token_returns_unexpired_memory_token_without_io() -> None:
    store = FakeCredentialStore("saved-refresh")
    auth, session = make_auth(store)
    auth._token = OAuthToken(  # noqa: SLF001 - intentional state-boundary test
        "cached-access",
        "Bearer",
        expires_at=10**12,
        refresh_token="cached-refresh",
    )

    assert auth.get_access_token() == "cached-access"
    assert store.get_calls == []
    assert session.post_calls == []


def test_refresh_uses_saved_token_and_preserves_it_when_response_omits_rotation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(auth_module.time, "time", lambda: 1_000.0)
    store = FakeCredentialStore("saved-refresh")
    auth, session = make_auth(store, FakeResponse(200, token_payload()))

    token = auth.refresh_access_token()

    assert token.access_token == "new-access"
    assert token.refresh_token == "saved-refresh"
    assert token.scopes == SCOPES
    assert token.expires_at == 4_600.0
    assert auth.token == token
    assert store.set_calls == []
    assert session.post_calls[0]["data"] == {
        "client_id": CLIENT_ID,
        "grant_type": "refresh_token",
        "refresh_token": "saved-refresh",
    }
    assert session.post_calls[0]["headers"] == {
        "Content-Type": "application/x-www-form-urlencoded"
    }


def test_expired_memory_token_refreshes_and_saves_rotated_refresh_token() -> None:
    store = FakeCredentialStore("vault-refresh")
    auth, session = make_auth(
        store,
        FakeResponse(
            200,
            token_payload(
                access_token="rotated-access",
                refresh_token="rotated-refresh",
                scope="playlist-read-private",
            ),
        ),
    )
    auth._token = OAuthToken(  # noqa: SLF001
        "expired-access",
        "Bearer",
        expires_at=0,
        refresh_token="memory-refresh",
        scopes=("old-scope",),
    )

    assert auth.get_access_token() == "rotated-access"

    assert session.post_calls[0]["data"]["refresh_token"] == "memory-refresh"
    assert store.set_calls == [(CLIENT_ID, "rotated-refresh")]
    assert auth.token is not None
    assert auth.token.scopes == ("playlist-read-private",)


def test_force_refresh_ignores_valid_cached_access_token() -> None:
    store = FakeCredentialStore()
    auth, session = make_auth(
        store, FakeResponse(200, token_payload(access_token="forced-access"))
    )
    auth._token = OAuthToken(  # noqa: SLF001
        "cached-access",
        "Bearer",
        expires_at=10**12,
        refresh_token="memory-refresh",
        scopes=SCOPES,
    )

    assert auth.get_access_token(force_refresh=True) == "forced-access"
    assert len(session.post_calls) == 1


def test_refresh_without_refresh_token_requires_login() -> None:
    store = FakeCredentialStore()
    auth, session = make_auth(store)

    with pytest.raises(AuthenticationRequired, match="Connect a Spotify account"):
        auth.refresh_access_token()

    assert session.post_calls == []


def test_invalid_grant_forgets_saved_login_and_requires_reconnect() -> None:
    store = FakeCredentialStore("expired-refresh")
    auth, _session = make_auth(
        store,
        FakeResponse(
            400,
            {"error": "invalid_grant", "error_description": "Refresh expired"},
        ),
    )
    auth._token = OAuthToken(  # noqa: SLF001
        "old-access", "Bearer", expires_at=0, refresh_token="expired-refresh"
    )

    with pytest.raises(AuthenticationRequired, match="saved Spotify login expired"):
        auth.refresh_access_token()

    assert auth.token is None
    assert store.delete_calls == [CLIENT_ID]


def test_non_session_token_error_does_not_delete_credentials() -> None:
    store = FakeCredentialStore("saved-refresh")
    auth, _session = make_auth(
        store,
        FakeResponse(
            400,
            {"error": "invalid_request", "error_description": "Malformed request"},
        ),
    )

    with pytest.raises(TokenExchangeError, match="Malformed request"):
        auth.refresh_access_token()

    assert store.delete_calls == []
    assert store.refresh_token == "saved-refresh"


def test_logout_clears_memory_and_credential_store() -> None:
    store = FakeCredentialStore("saved-refresh")
    auth, _session = make_auth(store)
    auth._token = OAuthToken(  # noqa: SLF001
        "access", "Bearer", expires_at=10**12, refresh_token="saved-refresh"
    )

    auth.logout()

    assert auth.token is None
    assert store.delete_calls == [CLIENT_ID]
    assert store.refresh_token is None


def test_refresh_honors_pre_set_cancellation_without_io() -> None:
    store = FakeCredentialStore("saved-refresh")
    auth, session = make_auth(store)
    cancelled = threading.Event()
    cancelled.set()

    with pytest.raises(OperationCancelled):
        auth.refresh_access_token(cancelled)

    assert store.get_calls == []
    assert session.post_calls == []


def test_login_builds_valid_pkce_request_without_opening_real_browser(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    verifier = "v" * 64
    expected_state = "expected-state"
    generated = iter([verifier, expected_state])
    monkeypatch.setattr(
        auth_module.secrets, "token_urlsafe", lambda _length: next(generated)
    )
    servers: list[FakeCallbackServer] = []

    def create_server(callback: dict[str, str]) -> FakeCallbackServer:
        server = FakeCallbackServer(
            callback, {"state": expected_state, "code": "authorization-code"}
        )
        servers.append(server)
        return server

    monkeypatch.setattr(auth_module, "_create_callback_server", create_server)
    opened_urls: list[str] = []

    def open_browser(url: str) -> bool:
        opened_urls.append(url)
        return True

    store = FakeCredentialStore()
    auth, session = make_auth(
        store,
        FakeResponse(
            200,
            token_payload(
                access_token="login-access",
                refresh_token="login-refresh",
                scope=" ".join(SCOPES),
            ),
        ),
        browser_opener=open_browser,
    )

    token = auth.login()

    assert token.access_token == "login-access"
    assert token.refresh_token == "login-refresh"
    assert store.set_calls == [(CLIENT_ID, "login-refresh")]
    assert auth.token == token
    assert len(opened_urls) == 1
    authorize = urlsplit(opened_urls[0])
    query = parse_qs(authorize.query)
    expected_challenge = base64.urlsafe_b64encode(
        hashlib.sha256(verifier.encode("ascii")).digest()
    ).rstrip(b"=").decode("ascii")
    assert f"{authorize.scheme}://{authorize.netloc}{authorize.path}" == auth_module.AUTHORIZE_URL
    assert query["client_id"] == [CLIENT_ID]
    assert query["response_type"] == ["code"]
    assert query["redirect_uri"] == [auth_module.REGISTERED_REDIRECT_URI]
    assert query["scope"] == [" ".join(SCOPES)]
    assert query["state"] == [expected_state]
    assert query["code_challenge_method"] == ["S256"]
    assert query["code_challenge"] == [expected_challenge]
    assert "=" not in expected_challenge
    assert session.post_calls[0]["data"] == {
        "client_id": CLIENT_ID,
        "grant_type": "authorization_code",
        "code": "authorization-code",
        "redirect_uri": auth_module.REGISTERED_REDIRECT_URI,
        "code_verifier": verifier,
    }
    assert servers[0].timeout == 0.25
    assert servers[0].request_count == 1
    assert servers[0].closed is True


def test_callback_server_binds_exact_fixed_loopback(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sentinel = object()
    addresses: list[tuple[str, int]] = []

    def create_http_server(address: tuple[str, int], _handler: Any) -> object:
        addresses.append(address)
        return sentinel

    monkeypatch.setattr(auth_module, "HTTPServer", create_http_server)

    assert auth_module._create_callback_server({}) is sentinel
    assert addresses == [(auth_module.CALLBACK_HOST, auth_module.CALLBACK_PORT)]
    assert auth_module.REGISTERED_REDIRECT_URI == (
        "http://127.0.0.1:43827/callback"
    )


def test_callback_server_reports_fixed_port_conflict(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def fail_to_bind(_address: tuple[str, int], _handler: Any) -> object:
        raise OSError("address already in use")

    monkeypatch.setattr(auth_module, "HTTPServer", fail_to_bind)

    with pytest.raises(AuthError, match=r"43827.*already in use"):
        auth_module._create_callback_server({})


def test_login_rejects_state_mismatch_before_token_exchange(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    generated = iter(["verifier", "expected-state"])
    monkeypatch.setattr(
        auth_module.secrets, "token_urlsafe", lambda _length: next(generated)
    )
    servers: list[FakeCallbackServer] = []

    def create_server(callback: dict[str, str]) -> FakeCallbackServer:
        server = FakeCallbackServer(callback, {"state": "wrong-state", "code": "code"})
        servers.append(server)
        return server

    monkeypatch.setattr(auth_module, "_create_callback_server", create_server)
    store = FakeCredentialStore()
    auth, session = make_auth(store, browser_opener=lambda _url: True)

    with pytest.raises(OAuthStateMismatch):
        auth.login()

    assert session.post_calls == []
    assert store.set_calls == []
    assert servers[0].closed is True


def test_login_surfaces_denial_description_without_token_exchange(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    generated = iter(["verifier", "expected-state"])
    monkeypatch.setattr(
        auth_module.secrets, "token_urlsafe", lambda _length: next(generated)
    )

    def create_server(callback: dict[str, str]) -> FakeCallbackServer:
        return FakeCallbackServer(
            callback,
            {
                "state": "expected-state",
                "error": "access_denied",
                "error_description": "User declined",
            },
        )

    monkeypatch.setattr(auth_module, "_create_callback_server", create_server)
    auth, session = make_auth(FakeCredentialStore(), browser_opener=lambda _url: True)

    with pytest.raises(AuthorizationDenied, match="User declined") as caught:
        auth.login()

    assert caught.value.reason == "access_denied"
    assert session.post_calls == []


def test_login_closes_callback_server_when_browser_cannot_open(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    generated = iter(["verifier", "expected-state"])
    monkeypatch.setattr(
        auth_module.secrets, "token_urlsafe", lambda _length: next(generated)
    )
    servers: list[FakeCallbackServer] = []

    def create_server(callback: dict[str, str]) -> FakeCallbackServer:
        server = FakeCallbackServer(callback, {})
        servers.append(server)
        return server

    monkeypatch.setattr(auth_module, "_create_callback_server", create_server)
    auth, _session = make_auth(FakeCredentialStore(), browser_opener=lambda _url: False)

    with pytest.raises(BrowserOpenError):
        auth.login()

    assert servers[0].closed is True


def test_parse_token_applies_fallbacks_and_parses_scope(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(auth_module.time, "time", lambda: 500.0)

    token = _parse_token(
        {
            "access_token": "access",
            "expires_in": "120",
            "scope": "playlist-read-private playlist-read-collaborative",
        },
        fallback_refresh_token="refresh",
        fallback_scopes=("ignored",),
    )

    assert token == OAuthToken(
        access_token="access",
        token_type="Bearer",
        expires_at=620.0,
        refresh_token="refresh",
        scopes=SCOPES,
    )


@pytest.mark.parametrize(
    "payload",
    [
        {},
        {"access_token": "access", "expires_in": 0},
        {"access_token": "access", "expires_in": -1},
        {"access_token": "access", "expires_in": "not-a-number"},
    ],
)
def test_parse_token_rejects_incomplete_or_invalid_payloads(
    payload: dict[str, Any],
) -> None:
    with pytest.raises(TokenExchangeError):
        _parse_token(payload)


def test_token_request_retries_network_errors_without_real_sleep(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    waits: list[float] = []
    monkeypatch.setattr(
        auth_module,
        "_wait_with_cancel",
        lambda seconds, _cancel: waits.append(seconds),
    )
    store = FakeCredentialStore("refresh")
    auth, session = make_auth(
        store,
        requests.ConnectionError("first"),
        requests.ConnectionError("second"),
        FakeResponse(200, token_payload()),
    )

    assert auth.refresh_access_token().access_token == "new-access"
    assert waits == [0.5, 1.0]
    assert len(session.post_calls) == 3


@pytest.mark.parametrize("payload", [ValueError("bad json"), [], "token"])
def test_token_response_must_be_a_json_object(payload: Any) -> None:
    auth, _session = make_auth(
        FakeCredentialStore("refresh"), FakeResponse(200, payload)
    )

    with pytest.raises(TokenExchangeError, match="invalid token response"):
        auth.refresh_access_token()
