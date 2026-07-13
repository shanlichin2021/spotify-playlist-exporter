from __future__ import annotations

import os
from pathlib import Path
import threading
import tkinter as tk
from tkinter import filedialog, messagebox, ttk
import webbrowser
from collections.abc import Callable, Sequence
from typing import Any

from .auth import AuthenticationRequired, REGISTERED_REDIRECT_URI, SpotifyAuth
from .client import SpotifyAPIError, SpotifyClient
from .config import AppConfig, ConfigError, load_config, save_config, validate_client_id
from .exporter import ExportCancelled, ExportProgress, ExportResult, export_playlists
from .models import OperationCancelled, PlaylistSummary, UserProfile
from .parsing import PlaylistReferenceError, parse_playlist_id


APP_TITLE = "Spotify Playlist Exporter"
SPOTIFY_DASHBOARD = "https://developer.spotify.com/dashboard"


class SetupDialog(tk.Toplevel):
    def __init__(
        self,
        parent: tk.Misc,
        current_client_id: str,
        on_save: Callable[[str], None],
    ) -> None:
        super().__init__(parent)
        self.title("Spotify setup")
        self.resizable(False, False)
        self.transient(parent)
        self.grab_set()
        self._on_save = on_save

        frame = ttk.Frame(self, padding=20)
        frame.grid(sticky="nsew")
        ttk.Label(frame, text="Connect a Spotify developer app", style="DialogTitle.TLabel").grid(
            row=0, column=0, columnspan=3, sticky="w", pady=(0, 10)
        )
        instructions = (
            "Create or open your app in Spotify's developer dashboard. In its settings, "
            "register the redirect URI below, then paste the Client ID. A client secret is not used."
        )
        ttk.Label(frame, text=instructions, wraplength=520, justify="left").grid(
            row=1, column=0, columnspan=3, sticky="w", pady=(0, 12)
        )

        ttk.Label(frame, text="Redirect URI").grid(row=2, column=0, sticky="w")
        redirect_var = tk.StringVar(value=REGISTERED_REDIRECT_URI)
        redirect = ttk.Entry(frame, textvariable=redirect_var, width=48, state="readonly")
        redirect.grid(row=3, column=0, columnspan=2, sticky="ew", pady=(3, 10))
        ttk.Button(
            frame,
            text="Copy",
            command=lambda: self._copy(REGISTERED_REDIRECT_URI),
        ).grid(row=3, column=2, padx=(8, 0), pady=(3, 10))

        ttk.Label(frame, text="Client ID").grid(row=4, column=0, sticky="w")
        self.client_id_var = tk.StringVar(value=current_client_id)
        client_entry = ttk.Entry(frame, textvariable=self.client_id_var, width=48)
        client_entry.grid(row=5, column=0, columnspan=3, sticky="ew", pady=(3, 6))
        ttk.Label(
            frame,
            text="Stored locally as configuration; refresh credentials go to Windows Credential Manager.",
            style="Muted.TLabel",
        ).grid(row=6, column=0, columnspan=3, sticky="w")

        buttons = ttk.Frame(frame)
        buttons.grid(row=7, column=0, columnspan=3, sticky="ew", pady=(18, 0))
        ttk.Button(
            buttons,
            text="Open Spotify Dashboard",
            command=lambda: webbrowser.open(SPOTIFY_DASHBOARD),
        ).pack(side="left")
        ttk.Button(buttons, text="Cancel", command=self.destroy).pack(side="right")
        ttk.Button(buttons, text="Save & Connect", style="Accent.TButton", command=self._save).pack(
            side="right", padx=(0, 8)
        )

        self.bind("<Return>", lambda _event: self._save())
        self.bind("<Escape>", lambda _event: self.destroy())
        self.after(50, client_entry.focus_set)
        self.wait_visibility()
        self.geometry(f"+{parent.winfo_rootx() + 80}+{parent.winfo_rooty() + 60}")

    def _copy(self, value: str) -> None:
        self.clipboard_clear()
        self.clipboard_append(value)

    def _save(self) -> None:
        try:
            client_id = validate_client_id(self.client_id_var.get())
        except ConfigError as exc:
            messagebox.showerror(
                "Invalid Client ID",
                str(exc),
                parent=self,
            )
            return
        try:
            self._on_save(client_id)
        except ConfigError as exc:
            messagebox.showerror("Could not save setup", str(exc), parent=self)
            return
        self.destroy()


class SpotifyExporterApp:
    def __init__(self, root: tk.Tk) -> None:
        self.root = root
        self.root.title(APP_TITLE)
        self.root.geometry("960x650")
        self.root.minsize(820, 520)
        self.root.protocol("WM_DELETE_WINDOW", self._on_close)

        try:
            self.config = load_config()
        except ConfigError as exc:
            messagebox.showwarning(
                "Configuration reset",
                f"The saved configuration could not be loaded. Setup will start again.\n\n{exc}",
                parent=self.root,
            )
            self.config = AppConfig()
        self.auth: SpotifyAuth | None = None
        self.client: SpotifyClient | None = None
        self.profile: UserProfile | None = None
        self.playlists: dict[str, PlaylistSummary] = {}
        self.last_export_directory: Path | None = None
        self._busy = False
        self._busy_kind = ""
        self._cancel_event: threading.Event | None = None

        self.status_var = tk.StringVar(value="Set up a Spotify Client ID to begin.")
        self.account_var = tk.StringVar(value="Not connected")
        self.search_var = tk.StringVar()
        self.playlist_reference_var = tk.StringVar()
        self.output_var = tk.StringVar(value=self._initial_output_directory())
        self.progress_var = tk.DoubleVar(value=0)

        self._configure_styles()
        self._build_ui()
        self.search_var.trace_add("write", lambda *_args: self._refresh_tree())
        self.root.after(100, self._initial_start)

    def _configure_styles(self) -> None:
        style = ttk.Style(self.root)
        available = style.theme_names()
        if "vista" in available:
            style.theme_use("vista")
        elif "clam" in available:
            style.theme_use("clam")
        style.configure("Title.TLabel", font=("Segoe UI Semibold", 18))
        style.configure("DialogTitle.TLabel", font=("Segoe UI Semibold", 13))
        style.configure("Muted.TLabel", foreground="#666666")
        style.configure("Status.TLabel", padding=(8, 5))
        style.configure("Treeview", rowheight=28)
        style.configure("Treeview.Heading", font=("Segoe UI Semibold", 9))

    def _build_ui(self) -> None:
        outer = ttk.Frame(self.root, padding=(18, 14, 18, 12))
        outer.pack(fill="both", expand=True)
        outer.columnconfigure(0, weight=1)
        outer.rowconfigure(3, weight=1)

        header = ttk.Frame(outer)
        header.grid(row=0, column=0, sticky="ew", pady=(0, 12))
        header.columnconfigure(0, weight=1)
        ttk.Label(header, text=APP_TITLE, style="Title.TLabel").grid(row=0, column=0, sticky="w")
        ttk.Label(header, textvariable=self.account_var, style="Muted.TLabel").grid(
            row=1, column=0, sticky="w", pady=(2, 0)
        )
        self.connect_button = ttk.Button(header, text="Connect", command=self._connect)
        self.connect_button.grid(row=0, column=1, rowspan=2, padx=(8, 0))
        self.refresh_button = ttk.Button(header, text="Refresh", command=self._refresh_playlists)
        self.refresh_button.grid(row=0, column=2, rowspan=2, padx=(8, 0))
        self.logout_button = ttk.Button(header, text="Log out", command=self._logout)
        self.logout_button.grid(row=0, column=3, rowspan=2, padx=(8, 0))
        self.settings_button = ttk.Button(header, text="Setup", command=self._show_setup)
        self.settings_button.grid(row=0, column=4, rowspan=2, padx=(8, 0))

        search_row = ttk.Frame(outer)
        search_row.grid(row=1, column=0, sticky="ew", pady=(0, 8))
        search_row.columnconfigure(0, weight=1)
        search = ttk.Entry(search_row, textvariable=self.search_var)
        search.grid(row=0, column=0, sticky="ew")
        search.insert(0, "")
        ttk.Label(search_row, text="Search playlists", style="Muted.TLabel").grid(
            row=1, column=0, sticky="w", pady=(3, 0)
        )
        self.open_spotify_button = ttk.Button(
            search_row, text="Open in Spotify", command=self._open_selected_in_spotify
        )
        self.open_spotify_button.grid(row=0, column=1, rowspan=2, padx=(8, 0))

        paste_row = ttk.Frame(outer)
        paste_row.grid(row=2, column=0, sticky="ew", pady=(0, 8))
        paste_row.columnconfigure(0, weight=1)
        ttk.Entry(paste_row, textvariable=self.playlist_reference_var).grid(
            row=0, column=0, sticky="ew"
        )
        self.add_button = ttk.Button(paste_row, text="Add playlist URL / ID", command=self._add_reference)
        self.add_button.grid(row=0, column=1, padx=(8, 0))

        table_frame = ttk.Frame(outer)
        table_frame.grid(row=3, column=0, sticky="nsew")
        table_frame.columnconfigure(0, weight=1)
        table_frame.rowconfigure(0, weight=1)
        self.tree = ttk.Treeview(
            table_frame,
            columns=("owner", "items", "access"),
            show="tree headings",
            selectmode="extended",
        )
        self.tree.heading("#0", text="Playlist")
        self.tree.heading("owner", text="Owner")
        self.tree.heading("items", text="Items")
        self.tree.heading("access", text="Expected access")
        self.tree.column("#0", width=360, minwidth=180)
        self.tree.column("owner", width=190, minwidth=120)
        self.tree.column("items", width=70, minwidth=55, anchor="e")
        self.tree.column("access", width=150, minwidth=115)
        self.tree.grid(row=0, column=0, sticky="nsew")
        scrollbar = ttk.Scrollbar(table_frame, orient="vertical", command=self.tree.yview)
        scrollbar.grid(row=0, column=1, sticky="ns")
        self.tree.configure(yscrollcommand=scrollbar.set)
        self.tree.bind("<Double-1>", lambda _event: self._open_selected_in_spotify())

        output_row = ttk.Frame(outer)
        output_row.grid(row=4, column=0, sticky="ew", pady=(10, 0))
        output_row.columnconfigure(1, weight=1)
        ttk.Label(output_row, text="Save runs under").grid(row=0, column=0, sticky="w")
        ttk.Entry(output_row, textvariable=self.output_var, state="readonly").grid(
            row=0, column=1, sticky="ew", padx=8
        )
        self.browse_button = ttk.Button(output_row, text="Choose folder", command=self._choose_output)
        self.browse_button.grid(row=0, column=2)

        actions = ttk.Frame(outer)
        actions.grid(row=5, column=0, sticky="ew", pady=(12, 0))
        actions.columnconfigure(0, weight=1)
        self.progress = ttk.Progressbar(actions, variable=self.progress_var, maximum=100)
        self.progress.grid(row=0, column=0, sticky="ew", padx=(0, 12))
        self.cancel_button = ttk.Button(actions, text="Cancel", command=self._cancel, state="disabled")
        self.cancel_button.grid(row=0, column=1)
        self.export_selected_button = ttk.Button(
            actions, text="Export Selected", command=self._export_selected
        )
        self.export_selected_button.grid(row=0, column=2, padx=(8, 0))
        self.export_all_button = ttk.Button(
            actions,
            text="Export All Accessible",
            style="Accent.TButton",
            command=self._export_all,
        )
        self.export_all_button.grid(row=0, column=3, padx=(8, 0))

        status = ttk.Frame(self.root, relief="sunken")
        status.pack(fill="x", side="bottom")
        ttk.Label(status, textvariable=self.status_var, style="Status.TLabel", anchor="w").pack(
            side="left", fill="x", expand=True
        )
        self.open_export_button = ttk.Button(
            status, text="Open last export", command=self._open_last_export, state="disabled"
        )
        self.open_export_button.pack(side="right", padx=5, pady=3)
        ttk.Label(status, text="Metadata from Spotify", style="Muted.TLabel").pack(
            side="right", padx=(5, 8)
        )
        self._update_controls()

    def _initial_output_directory(self) -> str:
        if self.config.export_directory:
            return self.config.export_directory
        return str(Path.home() / "Documents" / "Spotify Playlist Exports")

    def _initial_start(self) -> None:
        if not self.config.client_id:
            self._show_setup()
            return
        self._rebuild_client()
        if self.auth and self.auth.has_saved_session():
            self._connect(interactive=False)
        else:
            self.status_var.set("Ready. Choose Connect to sign in through Spotify.")
            self._update_controls()

    def _show_setup(self) -> None:
        SetupDialog(self.root, self.config.client_id, self._save_client_id)

    def _save_client_id(self, client_id: str) -> None:
        changed = client_id != self.config.client_id
        previous_auth = self.auth if changed else None
        previous_client_id = self.config.client_id
        self.config.client_id = client_id
        try:
            save_config(self.config)
        except ConfigError:
            self.config.client_id = previous_client_id
            raise
        if previous_auth:
            try:
                previous_auth.logout()
            except Exception:
                pass
        self.profile = None
        self.playlists.clear()
        self._refresh_tree()
        self._rebuild_client()
        self.status_var.set("Client ID saved. Opening Spotify authorization...")
        self._update_controls()
        self.root.after(100, self._connect)

    def _rebuild_client(self) -> None:
        if not self.config.client_id:
            self.auth = None
            self.client = None
            return
        self.auth = SpotifyAuth(self.config.client_id)
        self.client = SpotifyClient(self.auth)

    def _connect(self, interactive: bool = True) -> None:
        if self._busy:
            return
        if not self.config.client_id:
            self._show_setup()
            return
        if not self.auth or not self.client:
            self._rebuild_client()
        assert self.auth is not None and self.client is not None

        cancel_event = threading.Event()
        self._cancel_event = cancel_event

        def work() -> tuple[UserProfile, list[PlaylistSummary]]:
            if interactive:
                self.auth.login(cancel_event=cancel_event)
            else:
                self.auth.get_access_token(cancel_event=cancel_event)
            profile = self.client.get_current_user(cancel_event=cancel_event)
            playlists = self.client.list_playlists(cancel_event=cancel_event)
            return profile, playlists

        self._start_work(
            "connect",
            "Waiting for Spotify authorization in your browser..." if interactive else "Restoring Spotify session...",
            work,
            self._connected,
        )

    def _connected(self, result: tuple[UserProfile, list[PlaylistSummary]]) -> None:
        self.profile, playlists = result
        self.playlists = {playlist.id: playlist for playlist in playlists}
        self.account_var.set(f"Connected as {self.profile.display_name or self.profile.id}")
        self.status_var.set(f"Loaded {len(playlists)} playlists.")
        self._refresh_tree()

    def _refresh_playlists(self) -> None:
        if self._busy or not self.client or not self.profile:
            return
        cancel_event = threading.Event()
        self._cancel_event = cancel_event
        self._start_work(
            "refresh",
            "Refreshing playlists...",
            lambda: self.client.list_playlists(cancel_event=cancel_event),
            self._playlists_refreshed,
        )

    def _playlists_refreshed(self, playlists: list[PlaylistSummary]) -> None:
        self.playlists = {playlist.id: playlist for playlist in playlists}
        self.status_var.set(f"Loaded {len(playlists)} playlists.")
        self._refresh_tree()

    def _logout(self) -> None:
        if self._busy or not self.auth:
            return
        try:
            self.auth.logout()
        except Exception as exc:
            messagebox.showerror("Logout failed", str(exc), parent=self.root)
            return
        self.profile = None
        self.playlists.clear()
        self.account_var.set("Not connected")
        self.status_var.set("Logged out. Choose Connect to sign in again.")
        self._refresh_tree()
        self._update_controls()

    def _refresh_tree(self) -> None:
        selected = set(self.tree.selection())
        self.tree.delete(*self.tree.get_children())
        query = self.search_var.get().strip().casefold()
        for playlist in sorted(self.playlists.values(), key=lambda item: item.name.casefold()):
            searchable = f"{playlist.name} {playlist.owner_display_name} {playlist.id}".casefold()
            if query and query not in searchable:
                continue
            access = self._access_label(playlist)
            self.tree.insert(
                "",
                "end",
                iid=playlist.id,
                text=playlist.name or "(Untitled playlist)",
                values=(playlist.owner_display_name or playlist.owner_id, playlist.total_items, access),
            )
        for playlist_id in selected:
            if self.tree.exists(playlist_id):
                self.tree.selection_add(playlist_id)

    def _access_label(self, playlist: PlaylistSummary) -> str:
        if self.profile and playlist.owner_id == self.profile.id:
            return "Owned"
        if playlist.collaborative:
            return "Collaborative"
        return "May be restricted"

    def _add_reference(self) -> None:
        if self._busy or not self.client or not self.profile:
            messagebox.showinfo("Connect first", "Connect to Spotify before adding a playlist.", parent=self.root)
            return
        try:
            playlist_id = parse_playlist_id(self.playlist_reference_var.get())
        except PlaylistReferenceError as exc:
            messagebox.showerror("Invalid playlist reference", str(exc), parent=self.root)
            return
        if playlist_id in self.playlists:
            self.search_var.set("")
            self.tree.selection_set(playlist_id)
            self.tree.see(playlist_id)
            self.status_var.set("That playlist is already in the list.")
            return
        cancel_event = threading.Event()
        self._cancel_event = cancel_event
        assert self.client is not None
        self._start_work(
            "add",
            "Loading pasted playlist...",
            lambda: self.client.get_playlist(playlist_id, cancel_event=cancel_event),
            self._reference_added,
        )

    def _reference_added(self, playlist: PlaylistSummary) -> None:
        self.playlists[playlist.id] = playlist
        self.playlist_reference_var.set("")
        self.search_var.set("")
        self._refresh_tree()
        self.tree.selection_set(playlist.id)
        self.tree.see(playlist.id)
        self.status_var.set(f"Added {playlist.name}. Export access is checked when items are requested.")

    def _open_selected_in_spotify(self) -> None:
        selection = self.tree.selection()
        if not selection:
            return
        playlist = self.playlists.get(selection[0])
        if playlist and playlist.url:
            webbrowser.open(playlist.url)

    def _choose_output(self) -> None:
        chosen = filedialog.askdirectory(
            parent=self.root,
            title="Choose export parent folder",
            initialdir=self.output_var.get(),
            mustexist=False,
        )
        if not chosen:
            return
        self.output_var.set(chosen)
        self.config.export_directory = chosen
        save_config(self.config)

    def _export_selected(self) -> None:
        selected = [self.playlists[item_id] for item_id in self.tree.selection() if item_id in self.playlists]
        if not selected:
            messagebox.showinfo("Select a playlist", "Select one or more playlists to export.", parent=self.root)
            return
        self._begin_export(selected)

    def _export_all(self) -> None:
        if not self.playlists:
            messagebox.showinfo("No playlists", "Connect and load playlists before exporting.", parent=self.root)
            return
        self._begin_export(list(self.playlists.values()))

    def _begin_export(self, playlists: Sequence[PlaylistSummary]) -> None:
        if self._busy or not self.client or not self.profile:
            return
        destination = Path(self.output_var.get()).expanduser()
        self.config.export_directory = str(destination)
        save_config(self.config)
        cancel_event = threading.Event()
        self._cancel_event = cancel_event
        self.progress.configure(mode="determinate")
        self.progress_var.set(0)

        def progress_callback(progress: ExportProgress) -> None:
            self.root.after(0, lambda value=progress: self._show_export_progress(value))

        self._start_work(
            "export",
            f"Exporting {len(playlists)} playlist{'s' if len(playlists) != 1 else ''}...",
            lambda: export_playlists(
                self.client,
                playlists,
                destination,
                cancel_event=cancel_event,
                progress_callback=progress_callback,
            ),
            self._export_finished,
        )

    def _show_export_progress(self, progress: ExportProgress) -> None:
        total = max(progress.playlist_count, 1)
        completed = max(progress.playlist_index - 1, 0)
        if progress.phase in {"playlist_completed", "playlist_error", "completed"}:
            completed = progress.playlist_index
        self.progress_var.set(min(completed / total * 100, 100))
        message = getattr(progress, "message", "")
        playlist_name = getattr(progress, "playlist_name", "")
        self.status_var.set(message or (f"Exporting {playlist_name}..." if playlist_name else "Exporting..."))

    def _export_finished(self, result: ExportResult) -> None:
        output_directory = Path(result.run_directory)
        self.last_export_directory = output_directory
        self.open_export_button.configure(state="normal")
        self.progress_var.set(0 if result.cancelled else 100)
        successful = result.exported_playlist_count
        failed = len(result.errors)
        summary = f"Exported {successful} playlist{'s' if successful != 1 else ''}"
        if failed:
            summary += f"; {failed} skipped or failed"
        if result.cancelled:
            summary += "; export cancelled"
        self.status_var.set(f"{summary}. Saved to {output_directory}")
        messagebox.showinfo(
            "Export complete" if not failed and not result.cancelled else "Export completed with warnings",
            f"{summary}.\n\n{output_directory}",
            parent=self.root,
        )

    def _open_last_export(self) -> None:
        if not self.last_export_directory:
            return
        try:
            os.startfile(self.last_export_directory)  # type: ignore[attr-defined]
        except OSError as exc:
            messagebox.showerror("Could not open folder", str(exc), parent=self.root)

    def _cancel(self) -> None:
        if self._cancel_event:
            self._cancel_event.set()
            self.status_var.set("Cancelling after the current request...")
            self.cancel_button.configure(state="disabled")

    def _start_work(
        self,
        kind: str,
        status: str,
        work: Callable[[], Any],
        on_success: Callable[[Any], None],
    ) -> None:
        if self._busy:
            return
        self._busy = True
        self._busy_kind = kind
        self.status_var.set(status)
        self._update_controls()

        def runner() -> None:
            try:
                result = work()
            except Exception as exc:
                self.root.after(0, lambda error=exc: self._work_failed(error))
            else:
                self.root.after(0, lambda value=result: self._work_succeeded(value, on_success))

        threading.Thread(target=runner, name=f"spotify-{kind}", daemon=True).start()

    def _work_succeeded(self, result: Any, on_success: Callable[[Any], None]) -> None:
        self._busy = False
        self._busy_kind = ""
        self._cancel_event = None
        try:
            on_success(result)
        finally:
            self._update_controls()

    def _work_failed(self, error: Exception) -> None:
        kind = self._busy_kind
        self._busy = False
        self._busy_kind = ""
        self._cancel_event = None
        self.progress_var.set(0)
        self._update_controls()
        if isinstance(error, (OperationCancelled, ExportCancelled)):
            self.status_var.set("Operation cancelled. Completed CSV files remain valid.")
            return
        if isinstance(error, AuthenticationRequired) and kind != "connect":
            self.status_var.set("Spotify authorization is required. Choose Connect.")
            messagebox.showwarning("Connect required", str(error), parent=self.root)
            return
        if isinstance(error, SpotifyAPIError) and getattr(error, "status_code", None) == 403:
            detail = (
                "Spotify denied access. For playlist exports, the signed-in user must own or "
                "collaborate on the playlist. Also confirm the app owner has Premium."
            )
        else:
            detail = str(error) or error.__class__.__name__
        self.status_var.set(f"{kind.capitalize() or 'Operation'} failed: {detail}")
        messagebox.showerror(f"{kind.capitalize() or 'Operation'} failed", detail, parent=self.root)

    def _update_controls(self) -> None:
        connected = self.profile is not None and self.client is not None
        normal_if_idle = "normal" if not self._busy else "disabled"
        connected_if_idle = "normal" if connected and not self._busy else "disabled"
        self.connect_button.configure(state="disabled" if self._busy or connected else "normal")
        self.refresh_button.configure(state=connected_if_idle)
        self.logout_button.configure(state=connected_if_idle)
        self.settings_button.configure(state=normal_if_idle)
        self.add_button.configure(state=connected_if_idle)
        self.open_spotify_button.configure(state=connected_if_idle)
        self.browse_button.configure(state=normal_if_idle)
        self.export_selected_button.configure(state=connected_if_idle)
        self.export_all_button.configure(state=connected_if_idle)
        self.cancel_button.configure(state="normal" if self._busy and self._cancel_event else "disabled")

    def _on_close(self) -> None:
        if self._busy:
            if not messagebox.askyesno(
                "Close Spotify Playlist Exporter?",
                "An operation is running. Cancel it and close the app?",
                parent=self.root,
            ):
                return
            if self._cancel_event:
                self._cancel_event.set()
        self.root.destroy()


def main() -> None:
    root = tk.Tk()
    SpotifyExporterApp(root)
    root.mainloop()


if __name__ == "__main__":
    main()
