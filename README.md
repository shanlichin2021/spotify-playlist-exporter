# Spotify Playlist Exporter

A small Windows desktop app that exports your Spotify playlists to stable, processing-ready CSV files. It preserves playlist order and duplicates, includes Spotify IDs/URIs, and records unusual entries instead of silently dropping them.

## Spotify limitations

Spotify's current Development Mode is intended for personal projects. The Spotify account that owns the developer app must have Premium, and a new app can authorize at most five users. Playlist items are available only when the signed-in user owns or collaborates on the playlist. Followed playlists may appear in the list but can return `403 Forbidden` when exported.

This app exports metadata only. It does not download audio or artwork.

## Spotify setup

1. Sign in at <https://developer.spotify.com/dashboard> with the Premium account that will own the app.
2. Create an app, or use your one available Development Mode app.
3. In the app settings, add this redirect URI exactly:

   ```text
   http://127.0.0.1:43827/callback
   ```

   Add that complete URI, including port `43827`. Do not substitute `localhost` or omit the port.

4. Copy the app's **Client ID**. A client secret is neither requested nor used.
5. Start Spotify Playlist Exporter, paste the Client ID into the first-run setup window, and choose **Save & Connect**.

The browser handles consent. Refresh credentials are stored in Windows Credential Manager; the Client ID and preferred export folder are stored in `%APPDATA%\SpotifyPlaylistExporter\config.json`.

## Run from source

Python 3.12 or newer is required. Python 3.12 is recommended for the packaged build.

```powershell
cd spotify-playlist-exporter
& "$env:LOCALAPPDATA\Programs\Python\Python312\python.exe" -m venv .venv
.\.venv\Scripts\python.exe -m pip install -e ".[dev]"
.\.venv\Scripts\python.exe -m spotify_playlist_exporter
```

## Use the app

- **Connect** signs in through Spotify and loads the account's playlists.
- Type in the search box to filter the visible list.
- Select one or more rows and choose **Export Selected**.
- Choose **Export All Accessible** to attempt every listed playlist; inaccessible followed playlists are skipped and recorded in the report.
- Paste a Spotify playlist URL, `spotify:playlist:` URI, or raw playlist ID and choose **Add**.
- **Cancel** stops an export between API requests while keeping every completed CSV valid.

Every run creates a new `spotify_export_YYYYMMDD_HHMMSS` folder. Runs with at least two successfully exported playlists contain `all_playlists.csv`; every successful playlist also gets its own CSV under `playlists`. Every run includes `export_report.json`, even after cancellation or partial failure.

CSV files use UTF-8 with BOM, standard comma quoting, one row per playlist position, and JSON arrays inside the multi-artist columns. Empty Spotify values remain empty cells. `schema_version` is currently `1`.

## Test and package

```powershell
.\.venv\Scripts\python.exe -m pytest
.\build.ps1
```

The build script runs the test suite and creates `dist\SpotifyPlaylistExporter.exe`. Pass `-SkipTests` only when tests have already passed in the same source state.

## Troubleshooting

- **Invalid Client ID / 400:** recopy only the Client ID, not the client secret.
- **Redirect mismatch:** register `http://127.0.0.1:43827/callback` exactly in the Spotify dashboard.
- **Port 43827 unavailable:** close the other program using that local port, then choose **Connect** again.
- **403 for a playlist:** the signed-in account must own or collaborate on it under current Development Mode restrictions.
- **403 for every API call:** confirm the app owner still has Premium and the signed-in user is on the app's allowlist.
- **429:** leave the app open; it honors Spotify's retry delay and resumes automatically within a bounded retry limit.

## Related project

[Spotify CSV Search for Nicotine+](https://github.com/shanlichin2021/nicotine-spotify-csv-search) is a companion Nicotine+ plugin that reads the schema v1 CSVs this app produces and turns their rows into Soulseek searches.

## License

Released under the MIT License. See [LICENSE](LICENSE).
