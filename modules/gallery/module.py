"""
GalleryModule — orchestrates file scanning, thumbnail generation,
GalleryPanel, and VideoPlayer. Linked to QuickMenuWidget via callbacks.
"""
from __future__ import annotations

from datetime import datetime
import os
import threading
import time

from PyQt6.QtCore import QObject, pyqtSignal

from core import winapi
from core.config import Config
from core.event_bus import EventBus
from modules.gallery import scanner as _scanner
from modules.gallery import stars as _stars
from modules.gallery import thumbnailer as _thumbnailer
from modules.gallery.panel import GalleryPanel
from modules.gallery.player import VideoPlayer
from ui import anim as _anim


class _Bridge(QObject):
    videos_ready   = pyqtSignal(list)
    thumb_ready    = pyqtSignal(str, object, float)     # path, QImage|None, duration_s
    export_start   = pyqtSignal(str, str, float)        # out_path, src_path, duration_s
    config_changed = pyqtSignal()


class GalleryModule:
    def __init__(self, config: Config, bus: EventBus) -> None:
        self._config     = config
        self._bus        = bus
        self._bridge     = _Bridge()
        self._lock       = threading.Lock()
        self._videos:    list[dict] = []
        self._panel:     GalleryPanel | None = None
        self._player:    VideoPlayer  | None = None
        self._qm_widget  = None
        self._subs:      list[tuple] = []
        self._scan_pending = False
        self._scan_queued  = False
        self._pending_play:   dict | None = None
        self._compress_path:  str  | None = None
        self._compress_pct:   int  = -1
        # Synthetic tile for a file ffmpeg is still writing (trim / compress).
        # It sits at the front of the gallery so the export reads as "a new clip
        # is being made", not "the source clip is being altered".
        self._pending_export: dict | None = None
        self._pending_export_scans = 0
        self._panel_paths:    tuple = ()
        self._recordings_path = ""
        self._monitor = 0
        self._config_cb = None
        # Starred clips (%LOCALAPPDATA%\OBSPlay\stars.json), shared with the panel
        self._stars = _stars.StarStore(_stars.default_path())

    def start(self, qm_module) -> None:
        widget = getattr(qm_module, "_widget", None)
        if widget is None:
            return
        self._qm_widget = widget
        self._monitor = int(self._config.get("quick_menu", "monitor", 0) or 0)
        self._recordings_path = (self._config.get("gallery", "recordings_path", "") or "").strip()

        self._panel = GalleryPanel(
            monitor     = self._monitor,
            on_close    = self._on_panel_closed,
            on_play     = self._show_player,
            on_changed  = self._on_file_changed,
            stars       = self._stars,
            on_compress = self._on_bulk_compress,
        )
        self._apply_config()
        self._player = VideoPlayer(monitor=self._monitor)
        self._player.preview_changed.connect(self._on_preview_changed)
        self._player.set_compress_callbacks(
            on_progress = self._on_compress_progress_qt,
            on_done     = self._on_compress_done_qt,
        )
        self._player.set_trim_callback(
            on_progress = self._on_trim_progress_qt,
            on_done     = self._on_trim_done_qt,
        )
        self._player.set_export_start_callback(self._on_export_start)
        self._player.set_frame_saved_callback(self._on_frame_saved)
        self._player.set_before_hide_callback(self._restore_overlay_focus)

        widget.set_gallery_handlers(
            on_open    = self._show_panel,
            on_play    = self._show_player,
            on_changed = self._on_file_changed,
        )
        widget.set_star_checker(self._stars.is_starred)
        widget.add_companion(self._panel)
        widget.add_linked_companion(self._player)
        widget.add_on_show(self._on_overlay_show)

        # Player is a linked companion of the gallery panel too — clicking on
        # the player must not trigger the panel's focus-loss autoclose, and
        # closing the panel must always take the player down with it.
        self._panel.add_linked_companion(self._player)

        qm_module.set_toggle_override(self._on_hotkey_toggle)

        self._bridge.videos_ready.connect(self._on_videos_ready)
        self._bridge.thumb_ready.connect(self._on_thumb_qt)
        self._bridge.export_start.connect(self._on_export_start_qt)
        self._bridge.config_changed.connect(self._apply_config)
        # One stored callable: every `signal.emit` access is a new bound
        # object, so remove_watcher could never find the one registered.
        self._config_cb = self._bridge.config_changed.emit
        self._config.on_change(self._config_cb)

        for ev in ("obs.recording_stopped", "obs.replay_buffer_saved",
                   "obs.file_organized", "obs.connected"):
            h = lambda **_: self._schedule_scan()
            self._bus.subscribe(ev, h)
            self._subs.append((ev, h))
        # Smart Folders moved a clip into its game folder: the star follows.
        # Fired from its worker thread; the store is thread-safe.
        h = self._on_file_organized
        self._bus.subscribe("obs.file_organized", h)
        self._subs.append(("obs.file_organized", h))

        self._schedule_scan()

    def stop(self) -> None:
        if self._config_cb is not None:
            self._config.remove_watcher(self._config_cb)
            self._config_cb = None
        for ev, h in self._subs:
            self._bus.unsubscribe(ev, h)
        self._subs.clear()
        if self._player is not None:
            self._player.shutdown()
            self._player.deleteLater()
            self._player = None
        if self._panel is not None:
            self._panel.shutdown()
            self._panel.deleteLater()
            self._panel = None

    def refresh(self) -> None:
        """Rescan the recordings folder. Safe to call from any thread."""
        self._schedule_scan()

    # ── Stars / storage policy / bulk compress ────────────────────────────────

    def _on_file_organized(self, path: str = "", src: str = "", **_) -> None:
        if src and path:
            self._stars.rename(src, path)
            _thumbnailer.invalidate(src)

    def _apply_config(self) -> None:
        cfg = self._config.get("gallery") or {}
        if self._panel is not None:
            self._panel.set_storage_policy(cfg.get("quota_gb", 0), cfg.get("cleanup_days", 30))
        monitor = int(self._config.get("quick_menu", "monitor", 0) or 0)
        if monitor != self._monitor:
            self._monitor = monitor
            if self._panel is not None:
                self._panel.set_monitor(monitor)
            if self._player is not None:
                self._player.set_monitor(monitor)
        rec_path = (cfg.get("recordings_path", "") or "").strip()
        if rec_path != self._recordings_path:
            self._recordings_path = rec_path
            self._schedule_scan()

    def _on_bulk_compress(self, video: dict) -> None:
        """Gallery bulk Compress: one Balanced job per clip, through the same
        export queue as the player's Export button."""
        if not self._player or video.get("pending") or video.get("kind", "video") != "video":
            return
        path = video.get("path", "")
        dur = float(video.get("duration_s") or 0.0)
        if not dur:
            dur = _thumbnailer.cached_duration(path) or 0.0
        self._player.enqueue_compress(path, dur, "balanced")

    # ── Pending-export placeholder ────────────────────────────────────────────

    def _on_export_start(self, out_path: str, src_path: str, duration_s: float) -> None:
        self._bridge.export_start.emit(out_path, src_path, duration_s)

    def _on_export_start_qt(self, out_path: str, src_path: str,
                            duration_s: float) -> None:
        if not out_path:
            return
        src = None
        with self._lock:
            for v in self._videos:
                if v.get("path") == src_path:
                    src = v
                    break

        now = datetime.now()
        folder = os.path.dirname(out_path)
        root   = self._config.get("gallery", "recordings_path", "") or ""
        try:
            game = os.path.relpath(folder, root) if root else ""
        except ValueError:              # different drive — no sensible relative path
            game = os.path.basename(folder)
        if game == ".":
            game = ""

        self._pending_export = {
            "path":         out_path,
            "filename":     os.path.basename(out_path),
            "game":         game,
            "size_bytes":   0,
            "mtime":        now.timestamp(),
            "mtime_dt":     now,
            # Borrow the source's thumbnail — the output has no frames yet.
            "pixmap":       (src or {}).get("pixmap"),
            "duration_s":   duration_s,
            "duration_str": _thumbnailer.fmt_duration(duration_s) if duration_s else "",
            "kind":         "video",
            "pending":      True,
        }
        self._pending_export_scans = 0
        self._compress_path = out_path
        self._compress_pct  = 0
        self._push_videos()

    def _on_frame_saved(self, png_path: str) -> None:
        """A still landed on disk — pull it into the gallery. Runs on the Qt
        thread already (the player's own bridge marshals it)."""
        self._bus.emit("gallery.frame_saved",
                       filename=os.path.basename(png_path or ""))
        self._schedule_scan()

    def _display_videos(self) -> list[dict]:
        """Current gallery contents, with the in-flight export tile up front."""
        with self._lock:
            vids = list(self._videos)
        if self._pending_export is not None:
            out = os.path.normcase(os.path.normpath(self._pending_export["path"]))
            # Drop a half-written file the scanner may already have picked up
            vids = [v for v in vids
                    if os.path.normcase(os.path.normpath(v.get("path", ""))) != out]
            vids.insert(0, self._pending_export)
        return vids

    def _push_videos(self) -> None:
        """Send the display list to the strip and (if open) the panel, then
        re-apply the progress arc to whichever tile owns the in-flight file."""
        vids = self._display_videos()
        if self._qm_widget:
            self._qm_widget.update_gallery_videos(vids)
        if self._panel and self._panel.isVisible():
            paths = tuple(v.get("path", "") for v in vids)
            if paths != self._panel_paths:
                self._panel_paths = paths
                self._panel.set_videos(vids)
            else:
                self._panel.update_pixmaps(vids)
        if self._compress_path:
            self._apply_compress_to_views(self._compress_path, self._compress_pct)

    def _apply_compress_to_views(self, path: str | None, pct: int) -> None:
        if self._panel and self._panel.isVisible():
            self._panel.set_compress(path, pct)
        if self._qm_widget:
            self._qm_widget._gallery_strip.set_compress(path, pct)

    def _on_export_progress_qt(self, path: str, pct: int) -> None:
        self._compress_path = path
        self._compress_pct  = pct
        self._apply_compress_to_views(path, pct)

    def _on_export_done_qt(self, out_path: str, ok: bool) -> None:
        if ok:
            # Keep the placeholder (now at 100%) until the rescan turns up the
            # finished file, so the tile never blinks out of the gallery.
            self._compress_pct = 100
            self._pending_export_scans = 0
            self._apply_compress_to_views(self._compress_path, 100)
            self._schedule_scan()
        else:
            self._clear_pending_export()
            self._push_videos()

    def _clear_pending_export(self) -> None:
        self._pending_export = None
        self._pending_export_scans = 0
        self._compress_path = None
        self._compress_pct = -1
        self._apply_compress_to_views(None, 0)

    def _on_compress_progress_qt(self, path: str, pct: int) -> None:
        self._on_export_progress_qt(path, pct)
        self._bus.emit("gallery.compress_progress", pct=pct)

    def _on_compress_done_qt(self, out_path: str, ok: bool) -> None:
        self._on_export_done_qt(out_path, ok)
        filename = os.path.basename(out_path) if out_path else ""
        self._bus.emit("gallery.compress_done", ok=ok, filename=filename)

    def _on_trim_progress_qt(self, path: str, pct: int) -> None:
        self._on_export_progress_qt(path, pct)
        self._bus.emit("gallery.trim_progress", pct=pct)

    def _on_trim_done_qt(self, out_path: str, ok: bool) -> None:
        self._on_export_done_qt(out_path, ok)
        filename = os.path.basename(out_path) if out_path else ""
        self._bus.emit("gallery.trim_done", ok=ok, filename=filename)

    # ── Scanning ──────────────────────────────────────────────────────────────

    def _schedule_scan(self) -> None:
        with self._lock:
            if self._scan_pending:
                self._scan_queued = True
                return
            self._scan_pending = True
        threading.Thread(target=self._scan_async, daemon=True,
                         name="GalleryScan").start()

    def _scan_async(self) -> None:
        try:
            cfg = self._config.get("gallery") or {}
            directory = cfg.get("recordings_path", "")
            if not directory:
                return

            videos = _scanner.scan(directory)
            # Files deleted or moved outside OBSPlay lose their star here —
            # only when the folder is reachable (see StarStore.prune_missing).
            if videos or os.path.isdir(directory):
                self._stars.prune_missing(directory, (v["path"] for v in videos))

            for v in videos:
                # Decode QImage off-thread; converted to QPixmap on the Qt main
                # thread in _on_videos_ready (QPixmap is not thread-safe in Qt6).
                img = _thumbnailer.get_sync_image(v["path"])
                if img is not None:
                    v["_image"] = img

            self._bridge.videos_ready.emit(list(videos))

            for v in videos:
                # Stills have no duration by nature — asking for one on every
                # scan would re-request every screenshot forever.
                if "_image" not in v or (v.get("kind", "video") == "video"
                                         and v["duration_s"] == 0.0):
                    _thumbnailer.request(v["path"], self._on_thumb)
        finally:
            with self._lock:
                self._scan_pending = False
                requeue = self._scan_queued
                self._scan_queued  = False
            if requeue:
                time.sleep(0.5)
                self._schedule_scan()

    def _on_thumb(self, path: str, image, duration_s: float) -> None:
        """Called from thumbnailer worker thread — marshal to Qt main thread."""
        self._bridge.thumb_ready.emit(path, image, float(duration_s))

    def _on_thumb_qt(self, path: str, image, duration_s: float) -> None:
        px = _thumbnailer.to_pixmap(image)
        changed = False
        with self._lock:
            updated = list(self._videos)
            for idx, v in enumerate(updated):
                if v["path"] == path:
                    nv = dict(v)
                    if px is not None:
                        nv["pixmap"] = px
                    if duration_s > 0:
                        nv["duration_s"]   = duration_s
                        nv["duration_str"] = _thumbnailer.fmt_duration(duration_s)
                    updated[idx] = nv
                    changed = True
                    break
            if changed:
                self._videos = updated
        if changed:
            self._push_videos()

    def _on_videos_ready(self, videos: list[dict]) -> None:
        # Convert off-thread QImages to QPixmaps strictly on the Qt GUI thread,
        # preserving already-converted QPixmaps for paths whose cache missed.
        with self._lock:
            existing_px = {
                v["path"]: v["pixmap"]
                for v in self._videos
                if v.get("pixmap") is not None
            }
        converted: list[dict] = []
        for v in videos:
            nv = dict(v)
            img = nv.pop("_image", None)
            if img is not None:
                nv["pixmap"] = _thumbnailer.to_pixmap(img)
            elif nv.get("pixmap") is None and nv["path"] in existing_px:
                nv["pixmap"] = existing_px[nv["path"]]
            converted.append(nv)
        with self._lock:
            self._videos = converted
        self._resolve_pending_export(converted)
        self._push_videos()
        self._retry_pending_play(converted)

    def _resolve_pending_export(self, videos: list[dict]) -> None:
        """Retire the placeholder once the finished file lands in a scan (or if
        the file was written outside the scanned root / deleted)."""
        if self._pending_export is None or self._compress_pct < 100:
            return
        raw_out = self._pending_export["path"]
        out = os.path.normcase(os.path.normpath(raw_out))
        for v in videos:
            if os.path.normcase(os.path.normpath(v.get("path", ""))) == out:
                self._clear_pending_export()
                return
        self._pending_export_scans += 1
        if not os.path.exists(raw_out) or self._pending_export_scans >= 2:
            self._clear_pending_export()

    def _on_hotkey_toggle(self) -> None:
        if self._player and self._player.isVisible():
            # Close whichever overlay owns the player — each takes the player
            # down with it.  Fall back to closing the player alone if neither
            # overlay is on screen.
            if self._panel and self._panel.isVisible():
                self._panel.close_silent()
            elif self._qm_widget:
                self._qm_widget.hide_menu()
            else:
                self._player.close_player(force=True)
        elif self._panel and self._panel.isVisible():
            self._panel.close_silent()
        elif self._qm_widget:
            self._qm_widget.toggle()

    def _show_panel(self) -> None:
        if self._qm_widget:
            self._qm_widget.hide_menu()
        if self._panel:
            vids = self._display_videos()
            self._panel_paths = tuple(v.get("path", "") for v in vids)
            self._panel.set_videos(vids)
            if self._compress_path:
                self._panel.set_compress(self._compress_path, self._compress_pct)
            panel = self._panel
            _anim.later(50, panel, panel.show_panel)

    def _on_overlay_show(self) -> None:
        vids = self._display_videos()
        if vids and self._qm_widget:
            self._qm_widget.update_gallery_videos(vids)
            if self._compress_path:
                self._qm_widget._gallery_strip.set_compress(
                    self._compress_path, self._compress_pct,
                )

    def _on_panel_closed(self) -> None:
        if self._qm_widget:
            self._qm_widget.show_menu()

    def _on_file_changed(self, action: str, video: dict,
                         new_path: str | None) -> str | None:
        """A clip was deleted or renamed from the gallery's context menu.

        The in-memory list is patched straight away so the tile disappears (or
        renames) on this frame; the rescan that follows only confirms it.
        """
        path = video.get("path", "")
        if action == "releasing":
            if self._player:
                return self._player.release_file(path)
            return None

        # Stars follow the file (a no-op if the panel already did it).
        if action == "deleted":
            self._stars.forget(path)
            _thumbnailer.invalidate(path)
        elif action in ("renamed", "moved") and new_path:
            self._stars.rename(path, new_path)
            _thumbnailer.invalidate(path)

        with self._lock:
            if action == "deleted":
                self._videos = [v for v in self._videos if v.get("path") != path]
            elif action in ("renamed", "moved") and new_path:
                updated = list(self._videos)
                for idx, v in enumerate(updated):
                    if v.get("path") == path:
                        updated[idx] = dict(v, path=new_path, filename=os.path.basename(new_path))
                        break
                self._videos = updated
        if action != "moved":
            # A bulk move reports file by file and the panel has already
            # patched itself; one rescan settles everything (game, root).
            self._push_videos()
        self._schedule_scan()
        return None

    def _on_preview_changed(self, path: str) -> None:
        if self._panel:
            self._panel.set_preview_path(path or None)
        if self._qm_widget:
            self._qm_widget._gallery_strip.set_preview_path(path or None)

    def _restore_overlay_focus(self) -> None:
        """Return foreground and keyboard focus to whichever overlay remains
        open behind the player (gallery panel or side quick menu), so it
        neither autocloses nor misses a follow-up Esc press."""
        for win in (self._panel, self._qm_widget):
            if (win is not None and win.isVisible()
                    and getattr(win, "_visible_target", False)):
                win.raise_()
                win.activateWindow()
                win.setFocus()
                return

    def _show_player(self, video: dict) -> None:
        if not self._player:
            return
        if video.get("pending"):
            return          # ffmpeg is still writing this file — nothing to play yet
        path = video.get("path", "")
        if video.get("kind", "video") == "image":
            # A saved frame has nothing to play — hand it to the system viewer.
            if path and not os.path.islink(path):
                real = os.path.realpath(path)
                ext = os.path.splitext(real)[1].lower()
                if os.path.isfile(real) and ext in _thumbnailer.IMAGE_EXTS:
                    winapi.allow_set_foreground()
                    try:
                        os.startfile(real)
                    except OSError as exc:
                        print(f"[Gallery] Could not open image '{real}': {exc}")
            return
        if path and not os.path.exists(path):
            # SmartFolders may have moved the file — find updated path in current list
            fname = os.path.basename(path)
            found = None
            with self._lock:
                for v in self._videos:
                    vp = v.get("path", "")
                    if os.path.basename(vp) == fname and os.path.exists(vp):
                        found = v
                        break
            if found:
                video = found
            else:
                # File still in transit — open player now (shows "not found"),
                # then retry once after fresh scan completes
                self._pending_play = video
                self._schedule_scan()
        self._player.show_for(video)

    def _retry_pending_play(self, videos: list[dict]) -> None:
        if self._pending_play is None:
            return
        fname = os.path.basename(self._pending_play.get("path", ""))
        for v in videos:
            vp = v.get("path", "")
            if os.path.basename(vp) == fname and os.path.exists(vp):
                self._pending_play = None   # found — clear
                if self._player and self._player.isVisible():
                    self._player.show_for(v)
                return
        # not found yet — keep pending, next videos_ready will retry

    def is_busy(self) -> bool:
        return bool(self._player and self._player.is_busy())
