"""Spotify Authorization Code with PKCE for a native desktop application."""

from __future__ import annotations

import base64
import ctypes
import hashlib
import html
import secrets
import threading
import time
import webbrowser
from collections.abc import Callable, Mapping
from ctypes import wintypes
from http.server import BaseHTTPRequestHandler, HTTPServer
from typing import Any, Protocol
from urllib.parse import parse_qs, urlencode, urlsplit

import requests

from .config import validate_client_id
from .models import OAuthToken, OperationCancelled


AUTHORIZE_URL = "https://accounts.spotify.com/authorize"
TOKEN_URL = "https://accounts.spotify.com/api/token"
SCOPES = ("playlist-read-private", "playlist-read-collaborative")
KEYRING_SERVICE = "Spotify Playlist Exporter"
CALLBACK_HOST = "127.0.0.1"
CALLBACK_PORT = 43827
CALLBACK_PATH = "/callback"
REGISTERED_REDIRECT_URI = (
    f"http://{CALLBACK_HOST}:{CALLBACK_PORT}{CALLBACK_PATH}"
)


class AuthError(Exception):
    """Base class for user-facing authentication failures."""


class AuthenticationRequired(AuthError):
    """Raised when no usable login or refresh token exists."""


class AuthorizationDenied(AuthError):
    """Raised when the user denies Spotify authorization."""

    def __init__(self, reason: str = "access_denied", description: str | None = None) -> None:
        self.reason = reason
        self.description = description
        message = description or "Spotify authorization was denied."
        super().__init__(message)


class AuthorizationTimeout(AuthError):
    """Raised when the browser login does not call back before its deadline."""


class OAuthStateMismatch(AuthError):
    """Raised when the loopback callback does not match the OAuth request."""


class BrowserOpenError(AuthError):
    """Raised when the system browser cannot be opened."""


class CredentialStoreError(AuthError):
    """Raised when Windows Credential Manager cannot be accessed."""


class AuthNetworkError(AuthError):
    """Raised when Spotify's authorization server cannot be reached."""


class TokenExchangeError(AuthError):
    """Raised when Spotify rejects or malforms a token request."""

    def __init__(self, message: str, *, error_code: str | None = None) -> None:
        self.error_code = error_code
        super().__init__(message)


class CancellationSignal(Protocol):
    def is_set(self) -> bool: ...


class RefreshTokenStore(Protocol):
    """Small interface allowing credential-backend-free unit tests."""

    def get(self, client_id: str) -> str | None: ...

    def set(self, client_id: str, refresh_token: str) -> None: ...

    def delete(self, client_id: str) -> None: ...


class _CredentialW(ctypes.Structure):
    _fields_ = (
        ("Flags", wintypes.DWORD),
        ("Type", wintypes.DWORD),
        ("TargetName", wintypes.LPWSTR),
        ("Comment", wintypes.LPWSTR),
        ("LastWritten", wintypes.FILETIME),
        ("CredentialBlobSize", wintypes.DWORD),
        ("CredentialBlob", ctypes.POINTER(ctypes.c_ubyte)),
        ("Persist", wintypes.DWORD),
        ("AttributeCount", wintypes.DWORD),
        ("Attributes", ctypes.c_void_p),
        ("TargetAlias", wintypes.LPWSTR),
        ("UserName", wintypes.LPWSTR),
    )


_CredentialPointer = ctypes.POINTER(_CredentialW)


class WindowsCredentialBackend:
    """Minimal native wrapper for generic credentials in Windows Vault."""

    CRED_TYPE_GENERIC = 1
    CRED_PERSIST_LOCAL_MACHINE = 2
    ERROR_NOT_FOUND = 1168

    def __init__(self) -> None:
        try:
            self._advapi = ctypes.WinDLL("Advapi32.dll", use_last_error=True)
        except (AttributeError, OSError) as exc:
            raise CredentialStoreError(
                "Windows Credential Manager is unavailable on this system."
            ) from exc

        self._cred_read = self._advapi.CredReadW
        self._cred_read.argtypes = (
            wintypes.LPCWSTR,
            wintypes.DWORD,
            wintypes.DWORD,
            ctypes.POINTER(_CredentialPointer),
        )
        self._cred_read.restype = wintypes.BOOL

        self._cred_write = self._advapi.CredWriteW
        self._cred_write.argtypes = (ctypes.POINTER(_CredentialW), wintypes.DWORD)
        self._cred_write.restype = wintypes.BOOL

        self._cred_delete = self._advapi.CredDeleteW
        self._cred_delete.argtypes = (
            wintypes.LPCWSTR,
            wintypes.DWORD,
            wintypes.DWORD,
        )
        self._cred_delete.restype = wintypes.BOOL

        self._cred_free = self._advapi.CredFree
        self._cred_free.argtypes = (ctypes.c_void_p,)
        self._cred_free.restype = None

    @staticmethod
    def _target(service: str, account: str) -> str:
        return f"{service}:{account}"

    def get_password(self, service: str, account: str) -> str | None:
        credential_pointer = _CredentialPointer()
        if not self._cred_read(
            self._target(service, account),
            self.CRED_TYPE_GENERIC,
            0,
            ctypes.byref(credential_pointer),
        ):
            error = ctypes.get_last_error()
            if error == self.ERROR_NOT_FOUND:
                return None
            raise ctypes.WinError(error)

        try:
            credential = credential_pointer.contents
            blob = ctypes.string_at(
                credential.CredentialBlob, credential.CredentialBlobSize
            )
            return blob.decode("utf-8")
        finally:
            self._cred_free(credential_pointer)

    def set_password(self, service: str, account: str, password: str) -> None:
        blob = password.encode("utf-8")
        if not blob:
            raise ValueError("Credential value cannot be empty.")
        blob_buffer = (ctypes.c_ubyte * len(blob)).from_buffer_copy(blob)
        credential = _CredentialW(
            Flags=0,
            Type=self.CRED_TYPE_GENERIC,
            TargetName=self._target(service, account),
            Comment="Spotify OAuth refresh token",
            CredentialBlobSize=len(blob),
            CredentialBlob=ctypes.cast(
                blob_buffer, ctypes.POINTER(ctypes.c_ubyte)
            ),
            Persist=self.CRED_PERSIST_LOCAL_MACHINE,
            AttributeCount=0,
            Attributes=None,
            TargetAlias=None,
            UserName=account,
        )
        if not self._cred_write(ctypes.byref(credential), 0):
            raise ctypes.WinError(ctypes.get_last_error())

    def delete_password(self, service: str, account: str) -> None:
        if self._cred_delete(
            self._target(service, account), self.CRED_TYPE_GENERIC, 0
        ):
            return
        error = ctypes.get_last_error()
        if error != self.ERROR_NOT_FOUND:
            raise ctypes.WinError(error)


class WindowsCredentialStore:
    """Persist refresh tokens in Windows Credential Manager."""

    def __init__(self, backend: Any | None = None) -> None:
        self._backend = backend or WindowsCredentialBackend()

    @staticmethod
    def _account(client_id: str) -> str:
        return f"spotify-client:{client_id}"

    def get(self, client_id: str) -> str | None:
        try:
            return self._backend.get_password(KEYRING_SERVICE, self._account(client_id))
        except Exception as exc:
            raise CredentialStoreError(f"Could not read the saved Spotify login: {exc}") from exc

    def set(self, client_id: str, refresh_token: str) -> None:
        try:
            self._backend.set_password(
                KEYRING_SERVICE, self._account(client_id), refresh_token
            )
        except Exception as exc:
            raise CredentialStoreError(f"Could not securely save the Spotify login: {exc}") from exc

    def delete(self, client_id: str) -> None:
        try:
            self._backend.delete_password(KEYRING_SERVICE, self._account(client_id))
        except Exception as exc:
            raise CredentialStoreError(f"Could not remove the saved Spotify login: {exc}") from exc


class SpotifyAuth:
    """Manage interactive PKCE login and in-memory access-token refresh."""

    def __init__(
        self,
        client_id: str,
        *,
        credential_store: RefreshTokenStore | None = None,
        session: requests.Session | None = None,
        browser_opener: Callable[[str], bool | None] | None = None,
        request_timeout: float | tuple[float, float] = (5.0, 30.0),
        authorization_timeout: float = 180.0,
    ) -> None:
        self.client_id = validate_client_id(client_id)
        self.credential_store = credential_store or WindowsCredentialStore()
        self.session = session or requests.Session()
        self.browser_opener = browser_opener or webbrowser.open
        self.request_timeout = request_timeout
        self.authorization_timeout = max(1.0, float(authorization_timeout))
        self._token: OAuthToken | None = None
        self._lock = threading.RLock()

    @property
    def token(self) -> OAuthToken | None:
        """Return the current in-memory token without exposing persisted data."""

        with self._lock:
            return self._token

    def has_saved_session(self) -> bool:
        """Return whether a refresh token exists in the credential vault."""

        with self._lock:
            return bool(
                (self._token and self._token.refresh_token)
                or self.credential_store.get(self.client_id)
            )

    def login(self, cancel_event: CancellationSignal | None = None) -> OAuthToken:
        """Open Spotify login in a browser and wait for the loopback callback."""

        _check_cancelled(cancel_event)
        verifier = secrets.token_urlsafe(64)
        challenge = base64.urlsafe_b64encode(
            hashlib.sha256(verifier.encode("ascii")).digest()
        ).rstrip(b"=").decode("ascii")
        expected_state = secrets.token_urlsafe(32)
        callback: dict[str, str] = {}

        server = _create_callback_server(callback)
        redirect_uri = REGISTERED_REDIRECT_URI
        authorize_url = f"{AUTHORIZE_URL}?{urlencode({
            'client_id': self.client_id,
            'response_type': 'code',
            'redirect_uri': redirect_uri,
            'scope': ' '.join(SCOPES),
            'state': expected_state,
            'code_challenge_method': 'S256',
            'code_challenge': challenge,
        })}"

        try:
            try:
                opened = self.browser_opener(authorize_url)
            except Exception as exc:
                raise BrowserOpenError(f"Could not open the Spotify login page: {exc}") from exc
            if opened is False:
                raise BrowserOpenError("The system browser could not open the Spotify login page.")

            deadline = time.monotonic() + self.authorization_timeout
            server.timeout = 0.25
            while not callback:
                _check_cancelled(cancel_event)
                if time.monotonic() >= deadline:
                    raise AuthorizationTimeout("Timed out waiting for Spotify authorization.")
                server.handle_request()
        finally:
            server.server_close()

        returned_state = callback.get("state")
        if returned_state is None or not secrets.compare_digest(returned_state, expected_state):
            raise OAuthStateMismatch("Spotify authorization returned an invalid state value.")
        if "error" in callback:
            raise AuthorizationDenied(
                callback["error"], callback.get("error_description")
            )
        code = callback.get("code")
        if not code:
            raise TokenExchangeError("Spotify authorization did not return a code.")

        payload = self._post_token(
            {
                "client_id": self.client_id,
                "grant_type": "authorization_code",
                "code": code,
                "redirect_uri": redirect_uri,
                "code_verifier": verifier,
            },
            cancel_event=cancel_event,
        )
        token = _parse_token(payload)
        if not token.refresh_token:
            raise TokenExchangeError("Spotify did not return a refresh token.")
        if not set(SCOPES).issubset(token.scopes):
            raise TokenExchangeError("Spotify did not grant the required playlist permissions.")

        self.credential_store.set(self.client_id, token.refresh_token)
        with self._lock:
            self._token = token
        return token

    def get_access_token(
        self,
        cancel_event: CancellationSignal | None = None,
        *,
        force_refresh: bool = False,
    ) -> str:
        """Return a valid access token, refreshing a saved session as needed."""

        _check_cancelled(cancel_event)
        with self._lock:
            if self._token and not force_refresh and not self._token.is_expired():
                return self._token.access_token
            return self.refresh_access_token(cancel_event).access_token

    def refresh_access_token(
        self, cancel_event: CancellationSignal | None = None
    ) -> OAuthToken:
        """Exchange the persisted refresh token for a fresh access token."""

        _check_cancelled(cancel_event)
        with self._lock:
            refresh_token = (
                self._token.refresh_token if self._token and self._token.refresh_token else None
            ) or self.credential_store.get(self.client_id)
            if not refresh_token:
                raise AuthenticationRequired("Connect a Spotify account first.")

            try:
                payload = self._post_token(
                    {
                        "client_id": self.client_id,
                        "grant_type": "refresh_token",
                        "refresh_token": refresh_token,
                    },
                    cancel_event=cancel_event,
                )
            except TokenExchangeError as exc:
                if exc.error_code in {"invalid_grant", "invalid_client"}:
                    self._token = None
                    self.credential_store.delete(self.client_id)
                    raise AuthenticationRequired(
                        "The saved Spotify login expired. Connect the account again."
                    ) from exc
                raise

            token = _parse_token(
                payload,
                fallback_refresh_token=refresh_token,
                fallback_scopes=self._token.scopes if self._token else SCOPES,
            )
            if token.refresh_token != refresh_token:
                self.credential_store.set(self.client_id, token.refresh_token or refresh_token)
            self._token = token
            return token

    def logout(self) -> None:
        """Forget local credentials. Spotify has no token-revocation endpoint."""

        with self._lock:
            self._token = None
            self.credential_store.delete(self.client_id)

    def _post_token(
        self,
        data: Mapping[str, str],
        *,
        cancel_event: CancellationSignal | None,
    ) -> Mapping[str, Any]:
        last_error: Exception | None = None
        for attempt in range(3):
            _check_cancelled(cancel_event)
            try:
                response = self.session.post(
                    TOKEN_URL,
                    data=dict(data),
                    headers={"Content-Type": "application/x-www-form-urlencoded"},
                    timeout=self.request_timeout,
                )
            except requests.RequestException as exc:
                last_error = exc
                if attempt < 2:
                    _wait_with_cancel(0.5 * (2**attempt), cancel_event)
                    continue
                raise AuthNetworkError(f"Could not contact Spotify authorization: {exc}") from exc

            if response.status_code >= 500 and attempt < 2:
                _wait_with_cancel(0.5 * (2**attempt), cancel_event)
                continue

            try:
                payload = response.json()
            except ValueError as exc:
                raise TokenExchangeError("Spotify returned an invalid token response.") from exc
            if not isinstance(payload, Mapping):
                raise TokenExchangeError("Spotify returned an invalid token response.")
            if not 200 <= response.status_code < 300:
                error_code = _optional_text(payload.get("error"))
                description = _optional_text(payload.get("error_description"))
                raise TokenExchangeError(
                    description or error_code or f"Spotify token request failed ({response.status_code}).",
                    error_code=error_code,
                )
            return payload

        raise AuthNetworkError(f"Could not contact Spotify authorization: {last_error}")


def _create_callback_server(callback: dict[str, str]) -> HTTPServer:
    class CallbackHandler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:  # noqa: N802 - stdlib handler API
            parsed = urlsplit(self.path)
            if parsed.path != CALLBACK_PATH:
                self.send_error(404)
                return
            values = parse_qs(parsed.query, keep_blank_values=True)
            callback.update({key: items[0] for key, items in values.items() if items})
            succeeded = "code" in callback and "error" not in callback
            heading = "Spotify connected" if succeeded else "Spotify connection was not completed"
            message = "You can close this browser tab and return to the exporter."
            body = (
                "<!doctype html><html><head><meta charset='utf-8'><title>"
                + html.escape(heading)
                + "</title></head><body><h1>"
                + html.escape(heading)
                + "</h1><p>"
                + html.escape(message)
                + "</p></body></html>"
            ).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, _format: str, *args: object) -> None:
            return

    try:
        return HTTPServer((CALLBACK_HOST, CALLBACK_PORT), CallbackHandler)
    except OSError as exc:
        raise AuthError(
            f"Could not start the Spotify login callback at "
            f"{REGISTERED_REDIRECT_URI}. Port {CALLBACK_PORT} is unavailable or "
            "already in use; close the program using it and try again."
        ) from exc


def _parse_token(
    payload: Mapping[str, Any],
    *,
    fallback_refresh_token: str | None = None,
    fallback_scopes: tuple[str, ...] = (),
) -> OAuthToken:
    access_token = _optional_text(payload.get("access_token"))
    token_type = _optional_text(payload.get("token_type")) or "Bearer"
    refresh_token = _optional_text(payload.get("refresh_token")) or fallback_refresh_token
    try:
        expires_in = int(payload.get("expires_in", 0))
    except (TypeError, ValueError) as exc:
        raise TokenExchangeError("Spotify returned an invalid token lifetime.") from exc
    if not access_token or expires_in <= 0:
        raise TokenExchangeError("Spotify returned an incomplete token response.")

    scope_value = _optional_text(payload.get("scope"))
    scopes = tuple(scope_value.split()) if scope_value else tuple(fallback_scopes)
    return OAuthToken(
        access_token=access_token,
        token_type=token_type,
        expires_at=time.time() + expires_in,
        refresh_token=refresh_token,
        scopes=scopes,
    )


def _optional_text(value: object) -> str | None:
    return value if isinstance(value, str) and value else None


def _check_cancelled(cancel_event: CancellationSignal | None) -> None:
    if cancel_event is not None and cancel_event.is_set():
        raise OperationCancelled("Operation cancelled.")


def _wait_with_cancel(seconds: float, cancel_event: CancellationSignal | None) -> None:
    if seconds <= 0:
        _check_cancelled(cancel_event)
        return
    wait = getattr(cancel_event, "wait", None) if cancel_event is not None else None
    if callable(wait):
        if wait(seconds):
            raise OperationCancelled("Operation cancelled.")
    else:
        time.sleep(seconds)
        _check_cancelled(cancel_event)
