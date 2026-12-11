"""
Mixed-audio preview for the video editor's multi-track timeline.

QMediaPlayer plays exactly one audio stream, so when the user keeps a subset of
two or more tracks (which export mixes into one with amix) the preview could
only ever play one of them.  This module closes that gap:

  * PreviewMixer  renders the kept tracks with the *same* amix filter the export
                  uses into a temp FLAC, so the preview is what export produces;
  * AudioFollower plays that FLAC on a second, audio-only QMediaPlayer slaved
                  to the video player's state, position and playback rate.

Both live on the Qt thread: the render runs in a QProcess, not a Python thread.
"""
from __future__ import annotations

import hashlib
import os
import threading

from PyQt6.QtCore import QObject, QProcess, QUrl, pyqtSignal

try:
    from PyQt6.QtMultimedia import QAudioOutput, QMediaPlayer
except ImportError:                      # player.py falls back to the system player
    pass

from core import paths as _paths, winapi as _winapi
from modules.gallery.thumbnailer import _find_ffmpeg

_MIX_DIR = _paths.cache_dir("preview_mix")

# The follower re-seeks only past these offsets.  Paused, any visible offset is
# corrected; while playing, a re-seek is an audible glitch, so small drift is
# tolerated rather than chased.
_RESYNC_PAUSED_MS = 15
_RESYNC_PLAYING_MS = 120


def amix_filter(indices: tuple[int, ...]) -> str:
    """The filter export uses for a kept subset; shared so preview == export."""
    inputs = "".join(f"[0:a:{k}]" for k in indices)
    # normalize=0 keeps full loudness (default amix divides by input count).
    return f"{inputs}amix=inputs={len(indices)}:normalize=0[aout]"


class PreviewMixer(QObject):
    """Renders one mix at a time; a new request replaces the running one."""

    ready = pyqtSignal(str, tuple, str)   # src, indices, mix path ("" on failure)

    def __init__(self, parent: QObject | None = None) -> None:
        super().__init__(parent)
        self._proc: QProcess | None = None
        self._job: tuple[str, tuple[int, ...]] | None = None

    def _target(self, src: str, indices: tuple[int, ...]) -> str:
        try:
            st = os.stat(src)
            stamp = f"{st.st_mtime_ns}:{st.st_size}"
        except OSError:
            stamp = ""
        key = f"{os.path.normcase(os.path.abspath(src))}|{stamp}|{indices}"
        name = hashlib.md5(key.encode("utf-8", "replace")).hexdigest()
        return os.path.join(_MIX_DIR, f"{name}.flac")

    def cached(self, src: str, indices: tuple[int, ...]) -> str:
        path = self._target(src, indices)
        return path if os.path.isfile(path) else ""

    def request(self, src: str, indices: tuple[int, ...]) -> None:
        if self._job == (src, indices):
            return
        self.cancel()
        ffmpeg = _find_ffmpeg()
        if not ffmpeg:
            self.ready.emit(src, indices, "")
            return
        out = self._target(src, indices)
        part = out + ".part"
        try:
            os.makedirs(_MIX_DIR, exist_ok=True)
        except OSError:
            self.ready.emit(src, indices, "")
            return

        proc = QProcess(self)
        proc.setProgram(ffmpeg)
        proc.setArguments([
            "-protocol_whitelist", "file",
            "-hide_banner", "-loglevel", "error", "-y",
            "-i", os.path.abspath(src), "-vn",
            "-filter_complex", amix_filter(indices), "-map", "[aout]",
            # Lossless and nearly free to encode: ~1 s for 9 min of 4 tracks.
            "-c:a", "flac", "-compression_level", "0", "-f", "flac", part,
        ])
        proc.started.connect(lambda p=proc: _winapi.assign_pid_to_shared_job(int(p.processId())))
        proc.finished.connect(
            lambda code, _status, p=proc: self._on_finished(p, src, indices, out, part, code))
        proc.errorOccurred.connect(
            lambda err, p=proc: self._on_error(p, src, indices, part, err))
        self._proc = proc
        self._job = (src, indices)
        proc.start()

    def _on_error(self, proc: QProcess, src: str, indices: tuple[int, ...],
                  part: str, err) -> None:
        if err != QProcess.ProcessError.FailedToStart:
            return
        proc.deleteLater()
        if proc is not self._proc:
            return
        self._proc = None
        self._job = None
        _remove(part)
        self.ready.emit(src, indices, "")

    def _on_finished(self, proc: QProcess, src: str, indices: tuple[int, ...],
                     out: str, part: str, code: int) -> None:
        proc.deleteLater()
        if proc is not self._proc:
            return                       # cancelled; cancel() cleaned up after it
        self._proc = None
        self._job = None
        ok = code == 0 and os.path.isfile(part)
        if ok:
            try:
                os.replace(part, out)
            except OSError:
                ok = False
        if not ok:
            _remove(part)
        self.ready.emit(src, indices, out if ok else "")

    def cancel(self) -> None:
        proc, job = self._proc, self._job
        self._proc = None
        self._job = None
        if proc is None:
            return
        if proc.state() != QProcess.ProcessState.NotRunning:
            proc.kill()
            proc.waitForFinished(2000)
        proc.deleteLater()
        if job:
            _remove(self._target(*job) + ".part")

    def clear(self) -> None:
        """Cancel and delete every rendered mix. The follower must be detached
        first: Windows refuses to delete a file the media backend holds."""
        self.cancel()
        _purge_mix_dir()


def _remove(path: str) -> None:
    try:
        os.remove(path)
    except OSError:
        pass


def _purge_mix_dir() -> None:
    try:
        names = os.listdir(_MIX_DIR)
    except OSError:
        return
    for name in names:
        _remove(os.path.join(_MIX_DIR, name))


threading.Thread(target=_purge_mix_dir, daemon=True, name="PreviewMixPurge").start()


class AudioFollower(QObject):
    """Audio-only player that mirrors a master video player."""

    def __init__(self, master: QMediaPlayer, parent: QObject | None = None) -> None:
        super().__init__(parent)
        self._master = master
        self._source = ""
        self._loaded = False
        self._player = QMediaPlayer(self)
        self._out = QAudioOutput(self)
        self._player.setAudioOutput(self._out)
        self._player.mediaStatusChanged.connect(self._on_status)
        master.playbackStateChanged.connect(self._on_master_state)
        master.positionChanged.connect(self._on_master_position)
        master.playbackRateChanged.connect(self._player.setPlaybackRate)

    def source(self) -> str:
        return self._source

    def set_output(self, volume: float, muted: bool) -> None:
        self._out.setVolume(volume)
        self._out.setMuted(muted)

    def attach(self, path: str) -> None:
        if path == self._source:
            return
        self._source = path
        self._loaded = False
        self._player.stop()
        self._player.setSource(QUrl.fromLocalFile(path))
        self._player.setPlaybackRate(self._master.playbackRate())

    def detach(self) -> None:
        if not self._source:
            return
        self._source = ""
        self._loaded = False
        self._player.stop()
        # Release the file handle so the mix can be deleted (see PreviewMixer.clear).
        self._player.setSource(QUrl())

    def _on_status(self, status) -> None:
        if status == QMediaPlayer.MediaStatus.LoadedMedia and self._source and not self._loaded:
            self._loaded = True
            self._player.setPosition(self._master.position())
            self._on_master_state(self._master.playbackState())

    def _on_master_state(self, state) -> None:
        if not self._loaded:
            return
        if state == QMediaPlayer.PlaybackState.PlayingState:
            self._player.setPosition(self._master.position())
            self._player.play()
        elif state == QMediaPlayer.PlaybackState.PausedState:
            self._player.pause()
        else:
            self._player.stop()

    def _on_master_position(self, ms: int) -> None:
        if not self._loaded:
            return
        playing = self._master.playbackState() == QMediaPlayer.PlaybackState.PlayingState
        limit = _RESYNC_PLAYING_MS if playing else _RESYNC_PAUSED_MS
        if abs(self._player.position() - ms) > limit:
            self._player.setPosition(ms)
            if playing and self._player.playbackState() != QMediaPlayer.PlaybackState.PlayingState:
                self._player.play()
