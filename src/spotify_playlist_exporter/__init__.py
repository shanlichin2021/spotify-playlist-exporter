"""Spotify Playlist Exporter public backend interfaces."""

from __future__ import annotations

from .auth import (
    AuthError,
    AuthenticationRequired,
    AuthorizationDenied,
    AuthorizationTimeout,
    BrowserOpenError,
    CredentialStoreError,
    OAuthStateMismatch,
    SpotifyAuth,
    TokenExchangeError,
)
from .client import (
    SpotifyAPIError,
    SpotifyClient,
    SpotifyForbiddenError,
    SpotifyNetworkError,
    SpotifyNotFoundError,
    SpotifyRateLimitError,
    SpotifyResponseError,
    SpotifyServerError,
    SpotifyUnauthorizedError,
)
from .config import AppConfig, ConfigError, ConfigStore, load_config, save_config
from .models import OAuthToken, OperationCancelled, PlaylistItem, PlaylistSummary, UserProfile
from .parsing import PlaylistReferenceError, parse_playlist_id

__version__ = "0.1.0"

__all__ = [
    "AppConfig",
    "AuthError",
    "AuthenticationRequired",
    "AuthorizationDenied",
    "AuthorizationTimeout",
    "BrowserOpenError",
    "ConfigError",
    "ConfigStore",
    "CredentialStoreError",
    "OAuthStateMismatch",
    "OAuthToken",
    "OperationCancelled",
    "PlaylistItem",
    "PlaylistReferenceError",
    "PlaylistSummary",
    "SpotifyAPIError",
    "SpotifyAuth",
    "SpotifyClient",
    "SpotifyForbiddenError",
    "SpotifyNetworkError",
    "SpotifyNotFoundError",
    "SpotifyRateLimitError",
    "SpotifyResponseError",
    "SpotifyServerError",
    "SpotifyUnauthorizedError",
    "TokenExchangeError",
    "UserProfile",
    "__version__",
    "load_config",
    "parse_playlist_id",
    "save_config",
]
