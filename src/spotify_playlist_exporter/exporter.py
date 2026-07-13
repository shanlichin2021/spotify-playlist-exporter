"""Stable, processing-oriented Spotify playlist exports.

The exporter deliberately depends on a very small client interface: an object
with ``iter_playlist_items(playlist_id, cancel_event=None)``.  This keeps file
format concerns separate from OAuth and HTTP concerns and makes exports easy to
exercise with deterministic fakes.
"""

from __future__ import annotations

import csv
import inspect
import json
import os
import re
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Iterable, Mapping, Protocol, Sequence


SCHEMA_VERSION = "1"

CSV_COLUMNS: tuple[str, ...] = (
    "schema_version",
    "exported_at_utc",
    "playlist_id",
    "playlist_name",
    "playlist_uri",
    "playlist_url",
    "playlist_owner_id",
    "playlist_snapshot_id",
    "playlist_position",
    "added_at",
    "added_by_id",
    "item_type",
    "item_status",
    "is_local",
    "track_id",
    "track_uri",
    "track_url",
    "track_name",
    "artist_names",
    "artist_ids",
    "artist_uris",
    "album_id",
    "album_uri",
    "album_name",
    "album_type",
    "album_release_date",
    "album_release_date_precision",
    "disc_number",
    "track_number",
    "duration_ms",
    "explicit",
    "isrc",
)


class PlaylistItemsClient(Protocol):
    """The portion of the Spotify client used by the exporter."""

    def iter_playlist_items(
        self, playlist_id: str, cancel_event: Any | None = None
    ) -> Iterable[Any]: ...


class ExportCancelled(Exception):
    """Internal/export-facing signal that cancellation was requested."""


@dataclass(frozen=True, slots=True)
class ExportProgress:
    """A UI-neutral export progress event."""

    phase: str
    playlist_index: int
    playlist_count: int
    playlist_id: str | None = None
    playlist_name: str | None = None
    playlist_items_exported: int = 0
    total_items_exported: int = 0
    message: str | None = None


@dataclass(frozen=True, slots=True)
class ExportFailure:
    playlist_id: str
    playlist_name: str
    error_type: str
    message: str


@dataclass(frozen=True, slots=True)
class ExportResult:
    run_directory: Path
    playlist_files: tuple[Path, ...]
    combined_file: Path | None
    report_file: Path
    exported_playlist_count: int
    exported_item_count: int
    skipped_playlist_count: int
    cancelled: bool
    errors: tuple[ExportFailure, ...]


ProgressCallback = Callable[[ExportProgress], None]


class PlaylistExporter:
    """Reusable exporter bound to a Spotify client."""

    def __init__(self, client: PlaylistItemsClient) -> None:
        self.client = client

    def export(
        self,
        playlists: Sequence[Any] | Iterable[Any],
        destination: str | os.PathLike[str],
        *,
        cancel_event: Any | None = None,
        progress_callback: ProgressCallback | None = None,
        exported_at: datetime | None = None,
    ) -> ExportResult:
        return export_playlists(
            self.client,
            playlists,
            destination,
            cancel_event=cancel_event,
            progress_callback=progress_callback,
            exported_at=exported_at,
        )


def export_playlists(
    client: PlaylistItemsClient,
    playlists: Sequence[Any] | Iterable[Any],
    destination: str | os.PathLike[str],
    *,
    cancel_event: Any | None = None,
    progress_callback: ProgressCallback | None = None,
    exported_at: datetime | None = None,
) -> ExportResult:
    """Export playlists into a unique snapshot directory.

    A failed playlist never leaves a partial CSV. Other playlists continue to
    export. Cancellation stops at the current playlist boundary (discarding a
    partially written current file), preserves completed files, and always
    produces ``export_report.json``.
    """

    selected = tuple(playlists)
    export_time = _normalise_export_time(exported_at)
    exported_at_text = _format_datetime(export_time)
    run_directory = _create_run_directory(Path(destination), export_time)
    playlists_directory = run_directory / "playlists"
    playlists_directory.mkdir()

    successful: list[tuple[Any, Path, int]] = []
    playlist_reports: list[dict[str, Any]] = []
    failures: list[ExportFailure] = []
    warnings: list[str] = []
    cancelled = False
    total_items = 0

    for selection_index, playlist in enumerate(selected, start=1):
        playlist_id = _playlist_id(playlist)
        playlist_name = _text(_get(playlist, "name")) or "Untitled playlist"

        if _cancel_requested(cancel_event):
            cancelled = True
            warnings.append("Export cancelled by user.")
            _append_not_started_reports(
                playlist_reports, selected[selection_index - 1 :]
            )
            break

        progress = ExportProgress(
            phase="playlist_started",
            playlist_index=selection_index,
            playlist_count=len(selected),
            playlist_id=playlist_id,
            playlist_name=playlist_name,
            total_items_exported=total_items,
        )
        _emit(progress_callback, progress)

        filename = _playlist_filename(playlist_name, playlist_id)
        output_path = _unique_file_path(playlists_directory / filename)
        try:
            item_count = _write_playlist_csv(
                output_path,
                client,
                playlist,
                exported_at_text,
                cancel_event,
                progress_callback,
                selection_index,
                len(selected),
                total_items,
            )
        except BaseException as error:
            if not isinstance(error, Exception):
                raise
            if _is_cancellation(error) or _cancel_requested(cancel_event):
                cancelled = True
                warnings.append("Export cancelled by user.")
                playlist_reports.append(
                    _playlist_report(
                        playlist,
                        status="cancelled",
                        item_count=0,
                        file_path=None,
                    )
                )
                _append_not_started_reports(
                    playlist_reports, selected[selection_index:]
                )
                _emit(
                    progress_callback,
                    ExportProgress(
                        phase="cancelled",
                        playlist_index=selection_index,
                        playlist_count=len(selected),
                        playlist_id=playlist_id,
                        playlist_name=playlist_name,
                        total_items_exported=total_items,
                    ),
                )
                break

            failure = ExportFailure(
                playlist_id=playlist_id,
                playlist_name=playlist_name,
                error_type=type(error).__name__,
                message=_safe_error_message(error),
            )
            failures.append(failure)
            playlist_reports.append(
                _playlist_report(
                    playlist,
                    status="skipped",
                    item_count=0,
                    file_path=None,
                    error=failure,
                )
            )
            _emit(
                progress_callback,
                ExportProgress(
                    phase="playlist_error",
                    playlist_index=selection_index,
                    playlist_count=len(selected),
                    playlist_id=playlist_id,
                    playlist_name=playlist_name,
                    total_items_exported=total_items,
                    message=failure.message,
                ),
            )
            continue

        total_items += item_count
        successful.append((playlist, output_path, item_count))
        playlist_reports.append(
            _playlist_report(
                playlist,
                status="exported",
                item_count=item_count,
                file_path=output_path.relative_to(run_directory),
            )
        )
        _emit(
            progress_callback,
            ExportProgress(
                phase="playlist_completed",
                playlist_index=selection_index,
                playlist_count=len(selected),
                playlist_id=playlist_id,
                playlist_name=playlist_name,
                playlist_items_exported=item_count,
                total_items_exported=total_items,
            ),
        )

    combined_file: Path | None = None
    if len(successful) >= 2 and not cancelled:
        candidate = run_directory / "all_playlists.csv"
        try:
            _write_combined_csv(
                candidate,
                [path for _, path, _ in successful],
                cancel_event,
            )
            combined_file = candidate
        except ExportCancelled:
            cancelled = True
            warnings.append("Export cancelled by user while creating combined CSV.")

    report = {
        "schema_version": int(SCHEMA_VERSION),
        "exported_at_utc": exported_at_text,
        "cancelled": cancelled,
        "requested_playlist_count": len(selected),
        "exported_playlist_count": len(successful),
        "exported_item_count": total_items,
        "skipped_playlist_count": len(failures),
        "playlists": playlist_reports,
        "warnings": _deduplicate(warnings),
        "errors": [
            {
                "playlist_id": failure.playlist_id,
                "playlist_name": failure.playlist_name,
                "type": failure.error_type,
                "message": failure.message,
            }
            for failure in failures
        ],
    }
    report_file = run_directory / "export_report.json"
    _write_json_atomic(report_file, report)

    _emit(
        progress_callback,
        ExportProgress(
            phase="cancelled" if cancelled else "completed",
            playlist_index=len(playlist_reports),
            playlist_count=len(selected),
            total_items_exported=total_items,
        ),
    )

    return ExportResult(
        run_directory=run_directory,
        playlist_files=tuple(path for _, path, _ in successful),
        combined_file=combined_file,
        report_file=report_file,
        exported_playlist_count=len(successful),
        exported_item_count=total_items,
        skipped_playlist_count=len(failures),
        cancelled=cancelled,
        errors=tuple(failures),
    )


def normalise_playlist_item(
    playlist: Any,
    playlist_item: Any,
    *,
    position: int,
    exported_at_utc: str,
) -> dict[str, Any]:
    """Convert a model or raw API playlist item to the stable CSV schema."""

    wrapper = playlist_item
    content = _content_from_wrapper(wrapper)
    album = _get(content, "album") if content is not None else None
    artists = _get(content, "artists") if content is not None else None
    if not isinstance(artists, (list, tuple)):
        artists = []

    supplied_position = _get(wrapper, "position")
    if isinstance(supplied_position, int) and supplied_position >= 1:
        csv_position = supplied_position
    else:
        csv_position = position

    is_local_value = _first_non_none(
        _get(wrapper, "is_local"), _get(content, "is_local"), False
    )
    is_local = bool(is_local_value)
    item_type = _text(
        _first_non_none(_get(wrapper, "item_type"), _get(content, "type"))
    )
    item_status = _text(_get(wrapper, "item_status"))
    if not item_status:
        if content is None or _get(content, "is_playable") is False:
            item_status = "unavailable"
        elif is_local:
            item_status = "local"
        else:
            item_status = "available"

    row: dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "exported_at_utc": exported_at_utc,
        "playlist_id": _playlist_id(playlist),
        "playlist_name": _text(_get(playlist, "name")),
        "playlist_uri": _text(_get(playlist, "uri")),
        "playlist_url": _playlist_url(playlist),
        "playlist_owner_id": _text(
            _first_non_none(
                _get(playlist, "owner_id"), _nested_get(playlist, "owner", "id")
            )
        ),
        "playlist_snapshot_id": _text(_get(playlist, "snapshot_id")),
        "playlist_position": csv_position,
        "added_at": _timestamp_cell(_get(wrapper, "added_at")),
        "added_by_id": _text(
            _first_non_none(
                _get(wrapper, "added_by_id"),
                _nested_get(wrapper, "added_by", "id"),
            )
        ),
        "item_type": item_type,
        "item_status": item_status,
        "is_local": _boolean_cell(is_local),
        "track_id": _text(_get(content, "id")),
        "track_uri": _text(_get(content, "uri")),
        "track_url": _external_spotify_url(content),
        "track_name": _text(_get(content, "name")),
        "artist_names": _json_array(_get(artist, "name") for artist in artists),
        "artist_ids": _json_array(_get(artist, "id") for artist in artists),
        "artist_uris": _json_array(_get(artist, "uri") for artist in artists),
        "album_id": _text(_get(album, "id")),
        "album_uri": _text(_get(album, "uri")),
        "album_name": _text(_get(album, "name")),
        "album_type": _text(_get(album, "album_type")),
        "album_release_date": _text(_get(album, "release_date")),
        "album_release_date_precision": _text(
            _get(album, "release_date_precision")
        ),
        "disc_number": _number_cell(_get(content, "disc_number")),
        "track_number": _number_cell(_get(content, "track_number")),
        "duration_ms": _number_cell(_get(content, "duration_ms")),
        "explicit": _boolean_cell(_get(content, "explicit")),
        "isrc": _text(_nested_get(content, "external_ids", "isrc")),
    }
    return {column: row[column] for column in CSV_COLUMNS}


def sanitize_filename(value: str, *, fallback: str = "untitled-playlist") -> str:
    """Return a Windows-safe filename component without changing Unicode."""

    safe = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", value)
    safe = re.sub(r"\s+", " ", safe).strip().rstrip(". ")
    if not safe:
        safe = fallback
    reserved = {
        "CON",
        "PRN",
        "AUX",
        "NUL",
        *(f"COM{number}" for number in range(1, 10)),
        *(f"LPT{number}" for number in range(1, 10)),
    }
    if safe.split(".", 1)[0].upper() in reserved:
        safe = f"_{safe}"
    return safe[:120].rstrip(". ") or fallback


def _write_playlist_csv(
    path: Path,
    client: Any,
    playlist: Any,
    exported_at_text: str,
    cancel_event: Any | None,
    progress_callback: ProgressCallback | None,
    playlist_index: int,
    playlist_count: int,
    total_items_before: int,
) -> int:
    temporary = _temporary_sibling(path)
    item_count = 0
    try:
        with temporary.open("w", encoding="utf-8-sig", newline="") as handle:
            writer = csv.DictWriter(handle, fieldnames=CSV_COLUMNS, extrasaction="ignore")
            writer.writeheader()
            items = _client_items(client, _playlist_id(playlist), cancel_event)
            for enumerated_position, item in enumerate(items, start=1):
                if _cancel_requested(cancel_event):
                    raise ExportCancelled()
                row = normalise_playlist_item(
                    playlist,
                    item,
                    position=enumerated_position,
                    exported_at_utc=exported_at_text,
                )
                writer.writerow(row)
                item_count += 1
                _emit(
                    progress_callback,
                    ExportProgress(
                        phase="item_exported",
                        playlist_index=playlist_index,
                        playlist_count=playlist_count,
                        playlist_id=_playlist_id(playlist),
                        playlist_name=_text(_get(playlist, "name")),
                        playlist_items_exported=item_count,
                        total_items_exported=total_items_before + item_count,
                    ),
                )
            if _cancel_requested(cancel_event):
                raise ExportCancelled()
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)
    return item_count


def _write_combined_csv(
    path: Path, playlist_files: Sequence[Path], cancel_event: Any | None
) -> None:
    temporary = _temporary_sibling(path)
    try:
        with temporary.open("w", encoding="utf-8-sig", newline="") as output:
            writer = csv.DictWriter(output, fieldnames=CSV_COLUMNS)
            writer.writeheader()
            for playlist_file in playlist_files:
                with playlist_file.open("r", encoding="utf-8-sig", newline="") as source:
                    reader = csv.DictReader(source)
                    for row in reader:
                        if _cancel_requested(cancel_event):
                            raise ExportCancelled()
                        writer.writerow({column: row.get(column, "") for column in CSV_COLUMNS})
            output.flush()
            os.fsync(output.fileno())
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


def _write_json_atomic(path: Path, value: Mapping[str, Any]) -> None:
    temporary = _temporary_sibling(path)
    try:
        with temporary.open("w", encoding="utf-8", newline="\n") as handle:
            json.dump(value, handle, ensure_ascii=False, indent=2)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


def _client_items(
    client: Any, playlist_id: str, cancel_event: Any | None
) -> Iterable[Any]:
    for method_name in (
        "iter_playlist_items",
        "list_playlist_items",
        "get_playlist_items",
    ):
        method = getattr(client, method_name, None)
        if not callable(method):
            continue
        result = _invoke_item_method(method, playlist_id, cancel_event)
        if isinstance(result, Mapping):
            result = result.get("items", ())
        if result is None:
            return ()
        return result
    raise TypeError(
        "Spotify client must provide iter_playlist_items, list_playlist_items, "
        "or get_playlist_items"
    )


def _invoke_item_method(
    method: Callable[..., Iterable[Any]], playlist_id: str, cancel_event: Any | None
) -> Iterable[Any]:
    try:
        signature = inspect.signature(method)
    except (TypeError, ValueError):
        return method(playlist_id)
    parameters = signature.parameters.values()
    accepts_cancel = "cancel_event" in signature.parameters or any(
        parameter.kind is inspect.Parameter.VAR_KEYWORD for parameter in parameters
    )
    if accepts_cancel:
        return method(playlist_id, cancel_event=cancel_event)
    return method(playlist_id)


def _playlist_report(
    playlist: Any,
    *,
    status: str,
    item_count: int,
    file_path: Path | None,
    error: ExportFailure | None = None,
) -> dict[str, Any]:
    value: dict[str, Any] = {
        "playlist_id": _playlist_id(playlist),
        "playlist_name": _text(_get(playlist, "name")),
        "status": status,
        "item_count": item_count,
        "file": file_path.as_posix() if file_path is not None else None,
    }
    if error is not None:
        value["error"] = {"type": error.error_type, "message": error.message}
    return value


def _append_not_started_reports(
    reports: list[dict[str, Any]], playlists: Sequence[Any]
) -> None:
    reports.extend(
        _playlist_report(
            playlist,
            status="not_started",
            item_count=0,
            file_path=None,
        )
        for playlist in playlists
    )


def _create_run_directory(destination: Path, export_time: datetime) -> Path:
    destination = destination.expanduser()
    destination.mkdir(parents=True, exist_ok=True)
    base_name = f"spotify_export_{export_time.strftime('%Y%m%d_%H%M%S')}"
    for suffix in range(0, 10_000):
        name = base_name if suffix == 0 else f"{base_name}_{suffix + 1}"
        candidate = destination / name
        try:
            candidate.mkdir()
        except FileExistsError:
            continue
        return candidate
    raise FileExistsError(f"Could not allocate a unique export folder in {destination}")


def _playlist_filename(playlist_name: str, playlist_id: str) -> str:
    safe_name = sanitize_filename(playlist_name)
    safe_id = sanitize_filename(playlist_id, fallback="unknown-id")
    return f"{safe_name}__{safe_id}.csv"


def _unique_file_path(path: Path) -> Path:
    if not path.exists():
        return path
    for suffix in range(2, 10_000):
        candidate = path.with_name(f"{path.stem}_{suffix}{path.suffix}")
        if not candidate.exists():
            return candidate
    raise FileExistsError(f"Could not allocate a unique filename for {path.name}")


def _temporary_sibling(path: Path) -> Path:
    return path.with_name(f".{path.name}.{uuid.uuid4().hex}.tmp")


def _content_from_wrapper(wrapper: Any) -> Any:
    if isinstance(wrapper, Mapping):
        if "item" in wrapper:
            return wrapper.get("item")
        if "track" in wrapper:
            return wrapper.get("track")
        # A direct track/episode mapping is also accepted for simple clients.
        if any(key in wrapper for key in ("type", "name", "uri", "album")):
            return wrapper
        return None
    item = _get(wrapper, "item")
    if item is not None:
        return item
    raw = _get(wrapper, "raw")
    if isinstance(raw, Mapping):
        if "item" in raw:
            return raw.get("item")
        if "track" in raw:
            return raw.get("track")
    return None


def _playlist_id(playlist: Any) -> str:
    value = _first_non_none(_get(playlist, "id"), _get(playlist, "playlist_id"))
    text = _text(value)
    if not text:
        raise ValueError("Every playlist must have an id")
    return text


def _playlist_url(playlist: Any) -> str:
    return _text(
        _first_non_none(
            _get(playlist, "url"),
            _nested_get(playlist, "external_urls", "spotify"),
        )
    )


def _external_spotify_url(value: Any) -> str:
    return _text(_nested_get(value, "external_urls", "spotify"))


def _get(value: Any, name: str) -> Any:
    if value is None:
        return None
    if isinstance(value, Mapping):
        return value.get(name)
    return getattr(value, name, None)


def _nested_get(value: Any, *names: str) -> Any:
    current = value
    for name in names:
        current = _get(current, name)
        if current is None:
            return None
    return current


def _first_non_none(*values: Any) -> Any:
    for value in values:
        if value is not None:
            return value
    return None


def _text(value: Any) -> str:
    return "" if value is None else str(value)


def _number_cell(value: Any) -> int | float | str:
    return "" if value is None else value


def _boolean_cell(value: Any) -> str:
    if value is None:
        return ""
    return "true" if bool(value) else "false"


def _timestamp_cell(value: Any) -> str:
    if isinstance(value, datetime):
        return _format_datetime(_normalise_export_time(value))
    return _text(value)


def _json_array(values: Iterable[Any]) -> str:
    cleaned = [_text(value) for value in values if value not in (None, "")]
    return json.dumps(cleaned, ensure_ascii=False, separators=(",", ":"))


def _normalise_export_time(value: datetime | None) -> datetime:
    if value is None:
        value = datetime.now(timezone.utc)
    elif value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def _format_datetime(value: datetime) -> str:
    return value.isoformat(timespec="seconds").replace("+00:00", "Z")


def _cancel_requested(cancel_event: Any | None) -> bool:
    if cancel_event is None:
        return False
    is_set = getattr(cancel_event, "is_set", None)
    if callable(is_set):
        return bool(is_set())
    if callable(cancel_event):
        return bool(cancel_event())
    return bool(cancel_event)


def _is_cancellation(error: Exception) -> bool:
    return isinstance(error, ExportCancelled) or type(error).__name__ == "OperationCancelled"


def _safe_error_message(error: Exception) -> str:
    message = " ".join(str(error).split()) or "Unknown export error"
    message = re.sub(
        r"(?i)(bearer\s+)[A-Za-z0-9._~+/=-]+", r"\1[REDACTED]", message
    )
    message = re.sub(
        r"(?i)((?:access|refresh)_token[\"']?\s*[:=]\s*[\"']?)[^\"'\s,}]+",
        r"\1[REDACTED]",
        message,
    )
    return message[:500]


def _emit(callback: ProgressCallback | None, progress: ExportProgress) -> None:
    if callback is not None:
        callback(progress)


def _deduplicate(values: Iterable[str]) -> list[str]:
    return list(dict.fromkeys(values))


__all__ = [
    "CSV_COLUMNS",
    "SCHEMA_VERSION",
    "ExportCancelled",
    "ExportFailure",
    "ExportProgress",
    "ExportResult",
    "PlaylistExporter",
    "PlaylistItemsClient",
    "export_playlists",
    "normalise_playlist_item",
    "sanitize_filename",
]
