# OBSPlay: CLAUDE.md (context for new sessions)

## What this is
An NVIDIA ShadowPlay replacement built on OBS Studio. Python 3.11 + PyQt6,
Windows. The only thing the user must have is OBS 28+; the app configures
everything else itself.

## One entry point
`obsplay.py` is the only entry point, both for running from source and for
PyInstaller. The second entry (`overlay.py`) and the OBS script
(`obsplay_settings.py`) were removed on 2026-08-09 together with the UDP
transport: the two versions drifted apart in features, and fixes were tested in
a different environment from the one the user actually ran.

Since 2026-08-30 there is a supported Windows distribution: PyInstaller onedir
plus a per-user Inno Setup installer. The installed build reads resources from
`_MEIPASS` and settings only from `%LOCALAPPDATA%\OBSPlay`. The external FFmpeg
always stays isolated in `vendor/bin`: never let PyInstaller copy its DLLs into
the root of `_internal`, or they replace the Qt Multimedia DLLs.

```bash
py -3.11 obsplay.py          # normal run
py -3.11 obsplay.py --setup  # run the first-launch wizard again
py -3.11 obsplay.py --test   # fire every notification for a visual check
.\build.ps1                  # updater helper + app + Inno installer
```
`python` on PATH is 3.14 without PyQt6: always use `py -3.11`.

## Distribution and updates

- Version and publisher live only in `core/version.py`; before a build
  `tools/sync_release_metadata.py` generates the Inno/PE metadata.
- `obsplay.spec` builds the onedir app, `updater.spec` a separate onefile
  helper. The helper is copied to a writable update dir, waits for the parent
  to exit, runs Inno and, on success, starts the new version. Never launch Inno
  straight from OBSPlay: its `AppMutex` is checked before the process manages
  to close.
- The update manifest is signed with Ed25519 and also pins the HTTPS URL, size,
  SHA-256 and an expiry (90 days). Since 2026-12-11 the FleuWhite/OBSPlay
  repository is public; the feed is the `obsplay-update.json` asset of the
  latest release (`releases/latest/download/...`).
- Releasing: bump `APP_VERSION`, push a `vX.Y.Z` tag; the release workflow
  builds a draft containing the installer and source zip. CI does **not** sign
  the manifest: download the installer from the draft, sign locally with
  `tools/make_update_manifest.py` (ask the owner for the key passphrase), verify
  it with `core.updates.parse_signed_feed`, and upload `obsplay-update.json`.
  Only then publish the draft with `gh release edit vX.Y.Z --draft=false --latest`.
  Publishing without the manifest breaks `releases/latest/download/...` for
  every installed client. If there is no new release within 90 days, re-sign
  the manifest or clients will reject it.
- Private key: `%USERPROFILE%\keys\obsplay_update.pem`, encrypted with the
  owner's passphrase, ACL limited to the owner's account. Never committed;
  uploading it to GitHub Actions Secrets needs separate explicit permission
  from the owner.
- Before an upgrade Inno clears only `{app}\_internal` and the main EXE. Data,
  the OBS profile, backups and clips live outside `{app}`, and uninstall does
  not remove them.
- The repository and its docs are in English. Russian strings in the code are
  functional (Cyrillic key symbols for the RU layout, the localized Windows
  microphone name) and must stay.

## OBS link (websocket, not UDP)
`core/obs_ws.py` is an obs-websocket v5 client, built into OBS 28+. A single
supervisor thread owns the socket and reconnects on its own; events are
forwarded to the EventBus as `obs.*`. Requests from other threads are
serialized by a lock and matched by requestId.

First launch (`bootstrap.needs_full_setup`) opens the wizard: it creates a
separate OBS profile named `OBSPlay`, enables the websocket and restarts OBS.
The user's existing profile is not touched.

## Layout
```
obsplay.py                  # entry point, owns the lifecycle of every module
core/
  obs_ws.py                 # obs-websocket v5 client
  bootstrap.py              # first launch, OBS provisioning
  obs_setup.py              # writes the OBS profile (quality, fps, replay length)
  obs_locator.py            # finds the installed OBS
  obs_launcher.py           # starts/restarts OBS
  config.py                 # config.json + poll every 2 s
  version.py                # single version, publisher, update feed/key
  updates.py                # signed feed, download, updater hand-off
  obs_backup.py             # transactional snapshot/restore of OBS config
  fileops.py                # free_path / move_file: moves without shutil.move
  event_bus.py              # synchronous event bus
  hotkeys.py                # RegisterHotKey + keyboard-hook fallback for conflicts
  single_instance.py        # named mutex
  tray.py, paths.py, winapi.py, autostart.py
modules/
  quick_menu/               # overlay panel (hotkey ctrl+shift+z)
  gallery/                  # clip library, player, trim/compress, stars.py
  notifications/            # toasts: icon in a coloured circle, title, detail
  status_indicator/         # status capsule: Replay · REC timer · export
  smart_folders/            # sorts recordings into per-game folders
  app_audio/                # captures the active app's audio on its own track
ui/
  tokens.py                 # THE palette, fonts, fmt_clock/fmt_hms
  glyphs.py                 # stroke icons on a 24×24 grid (QPainter)
  backdrop.py               # dimming backdrop behind the menu and gallery
  zoom.py                   # tile <-> player transition (ghost window)
  controls.py               # HotkeyEdit, Switch, Segmented, Card, ScreenPicker, Disclosure
  settings_window.py, wizard.py, theme.py
```

## Design system
**A new mockup is approved but not yet ported to code (2026-12-03).**
Direction A, "studio recorder": https://claude.ai/artifact/5BK2V3mBrKM6fC53TmjH7k,
approved version `1796306238-a541`. It covers the menu, toasts and capsule,
gallery, player with trimming, and settings. Boards B (light contact sheet) and
C (strip over the game) in the same mockup were rejected. The owner considers
the old lime look too "AI-generated"; do not extend it. What changes when
porting:
- a graphite palette without lime; one light primary button per screen, red
  `#e5484d` only for recording, amber `#ffb224` only for attention;
- IBM Plex Sans and IBM Plex Mono instead of Segoe UI and Cascadia Mono, with
  the fonts shipped in the installer (OFL license);
- thin dividers instead of nested cards, no pills, no hatching, no all-caps
  headings;
- a square status indicator: white for the buffer, red for recording, amber for
  warnings; the same square appears in toasts, the capsule and on the playhead;
- the Instant replay block holds only the buffer timer and the Save replay and
  Hold to stop buttons. The owner rejected the 5-minute loudness strip; do not
  bring it back.

Below is the current code, which still follows the old mockup:
https://claude.ai/artifact/Yc7hKrcHtNqU4y9Hv3Bfve (Claude Design).
- All colours come from `ui/tokens.py`. Colour carries meaning: **lime**
  `#C6F432` is Instant Replay, export and primary buttons; **coral** `#FF5C40`
  is recording; **amber** `#FFB53D` needs attention; grey is plain information.
  Do not bring back the old `#76B900` / `#4CAF50`: there used to be two
  different greens.
- Fonts: Segoe UI Variable (fallback Segoe UI), mono is Cascadia Mono /
  Consolas. Timecodes, sizes and hotkeys are always mono.
- Looping animations (LIVE ping, buffer bars, REC blink) run off one timer at
  the monitor refresh rate and only while the window is visible
  (`QuickMenuWidget._frame`, `IndicatorWidget._frame`).
- Offscreen rendering without fonts draws boxes: set
  `QT_QPA_FONTDIR=C:/Windows/Fonts`.

## Thread safety (CRITICAL)
- The websocket and ffmpeg workers live in background threads.
- Any Qt call from a non-Qt thread is marshalled through a `QObject` with a
  `pyqtSignal` (the `_Bridge` pattern). `QTimer.singleShot` from a foreign
  thread **does not work**.
- Examples: `modules/gallery/module.py::_Bridge`, `_EditPanel._sig_*`,
  `_FrameBridge`, `_PosterBridge` in `player.py`.
- `QPixmap` is created only on the GUI thread. In workers `thumbnailer` decodes
  a `QImage` and passes it to callbacks; the consumer converts it to a
  `QPixmap` with `thumbnailer.to_pixmap()` inside the slot.
- PyQt6 has no `QTimer.singleShot(ms, context, slot)`: such a call raises
  TypeError, and an exception in a slot without `sys.excepthook` kills the
  process. A deferred call into a widget that may be deleted goes through
  `ui.anim.later(ms, owner, fn)`. `obsplay.main` installs a `sys.excepthook`
  that logs the exception instead of crashing.

## Widget pattern
- Overlay widgets are **top-level** (no parent), otherwise `setWindowOpacity()`
  does not work.
- Win32 click-through: `WS_EX_TRANSPARENT | WS_EX_LAYERED | WS_EX_TOOLWINDOW | WS_EX_NOACTIVATE`,
  applied after `show()`.
- Positioning uses `screen.availableGeometry()` (accounts for the taskbar).
- Animations go **only through `ui/anim.py`**: `anim.tween(ms, fn, easing, on_done)`
  for transitions, `anim.precise_timer()` for loops. They step at the monitor
  refresh rate (100 Hz here; `QPropertyAnimation` always ticks at 60 Hz, and
  PyQt6 does not allow replacing `QAnimationDriver`). Everything is computed
  from time, not frame count; `on_done` is reliable, so `singleShot(dur + 20)`
  hacks are not needed.
- `anim.rise` translates and fades the painted subtree through a temporary
  graphics effect. It never moves layout-owned widgets or restores cached
  positions: OBS audio inputs and clip rows can arrive during the entrance.
- Save replay reserves the same label and shortcut/status slots in idle,
  saving and saved states. The saving arc morphs into the check without
  recentering the label.
- Audio level bars and peak markers use a visual-only envelope on the shared
  menu frame clock. OBS packets update targets, never painted positions;
  attack/release interpolation is time-based and stale inputs fade to zero.
  This must not change OBS volume, capture, or recorded audio.
- Modules are imported **before** `QApplication`: no `T.font()` /
  `T.css_font()` at module or class level, because `QFontDatabase` without an
  application crashes the process.

## Gallery multi-select
- Selection and focus are stored in `GalleryPanel` by **path** (`_sel`,
  `_focus_path`, `_anchor_path`) and survive grid rebuilds; `_sync_selection`
  brings the tiles and the `_BulkBar` in line.
- Clicking a tile opens the player; the circle, Ctrl+click, or any click while
  something is selected toggles selection; Shift selects a range.
- Keys (focus on the panel itself): arrows move spatially between tiles across
  months, Space, Enter, Del, Ctrl+A, `/` or Ctrl+F for search, Esc first clears
  the selection and then closes the panel. The focus ring appears only after a
  key press (`_kb_focus`).
- An unfinished export tile (`pending`) can be focused but not selected. Bulk
  delete is `confirm_delete_many`: each file goes to the Recycle Bin on its own,
  so one locked file does not hold back the rest.
- The `_BulkBar` follows the mockup: "N selected · size", Star, Compress,
  Move to…, Delete, ✕. "Show in folder" stays only in the context menu.
  - **Star** (also the `S` key: the selection, or the focused tile if nothing
    is selected) stars everything and unstars only if all are already starred
    (the button then reads "Unstar").
  - **Compress** is the `on_compress(video)` callback from `module.py`, called
    for every *video* in the selection (frames and `pending` are skipped) ->
    `VideoPlayer.enqueue_compress(path, dur, "balanced")` -> the same
    `_EditPanel` queue as the Export button: the progress tile, capsule and
    toast behave as for a single export. Audio is copied whole (`0:a?`).
  - **Move to…** is a `QFileDialog` under `set_modal_active`, with the move on
    a thread (`core/fileops.move_file`: `os.replace`; across drives a copy to
    `.part` then replace; an existing file is never overwritten, `_1`, `_2`…
    are appended), results via `_MoveBridge`. The module receives
    `on_changed("moved", …)`: it patches the list and rescans once.
- Stars: `modules/gallery/stars.py::StarStore`, file
  `%LOCALAPPDATA%\OBSPlay\stars.json` (atomic, temp + `os.replace`), key is
  `normcase(abspath)`. A star follows its file: rename / move / delete in the
  panel and in `module._on_file_changed`, Smart Folders moves through `src` in
  the `obs.file_organized` event; on scan `prune_missing` drops stars of files
  that vanished inside the recordings folder (only if the folder is reachable).
  The "Starred N" chip is always last in the chip row.
- The storage card (`_StorageCard`) is visible only when
  `gallery.quota_gb > 0`: a used/quota ring (amber from 75 %, grey below),
  "Clean-up can free X". Candidates are unstarred, not `pending`, older than
  `gallery.cleanup_days`. **Nothing is deleted automatically**: Review opens a
  `confirm_delete_many` sheet with the list, and only confirming sends files to
  the Recycle Bin. The module passes quota and days to `set_storage_policy` and
  resends them on `config.on_change`.
- Tile hover: 8 segments along the top light up in turn (3.6 s cycle) and a
  glint sweeps across (1.4 s); one `_motion` precise_timer per panel, ticking
  only while some tile is under the cursor.

## Overlay auto-close (easy to break)
The quick menu and gallery panels close when they lose focus (`_poll_focus`,
`changeEvent`). To keep this from firing at the wrong time:
- `_companions`: windows that keep the panel alive while they have focus;
- `_linked_companions`: windows that close **together** with the panel (the
  player is here: "overlay closed means player closed");
- `is_busy()` on a companion blocks **auto**-close on focus loss (an export is
  running); an explicit overlay close (click outside, hotkey, close button)
  always closes the player with `force=True`, and the export continues without
  a window;
- `set_drag_active()` / `set_modal_active()` pause auto-close during DnD or a
  modal sheet inside the overlay.

## Global hotkey conflicts

`core.hotkeys.HotkeyManager` first uses `RegisterHotKey`. NVIDIA Overlay can
already own Alt+F9/F10 even when Instant Replay is off. On Win32 error 1409,
the manager installs one `WH_KEYBOARD_LL` hook for the failed combinations.
It consumes only their exact key-down, repeats and key-up, then posts
`WM_HOTKEY` to its own pump. Callbacks never run inside the hook. Extra
modifiers and unrelated keys pass through. Hook lifetime and native
registrations belong to the same pump thread and are cleaned up together.
Do not edit NVIDIA settings or terminate its helper to resolve this conflict.

## Gallery data contract
`scanner.scan()` returns a list of dicts:
```
path, filename, game, size_bytes, mtime, mtime_dt, pixmap,
duration_s, duration_str,
kind: "video" | "image"     # image: a PNG frame saved from the player
pending: bool               # optional: tile of a file ffmpeg is still writing
```
Always read `kind` as `v.get("kind", "video")`: the synthetic export tile has
the field, but other code may build a dict without it.
`pending` tiles cannot be opened or dragged.
The star is not in the dict and does not need to be: the tile asks
`StarStore.is_starred(path)` when painting, so the `scan()` contract stays the
same.

## thumbnailer: three caches, not one
- `get_sync(path)`: 360 px thumbnails for tiles. **Never** load 1280 px here:
  262 clips × 3.5 MB = ~1 GB RSS, which is exactly how the app used to bloat.
- `get_poster(path)` / `request_poster(path, cb)`: a 1280 px frame for the
  player, generated on demand. `get_poster` blocks; call the async version from
  the UI.
- `request_scrub_frames(path, count, cb)`: frames for the hover preview.
- All caches (thumbnails, posters, scrub, waveforms, `durations_v1.json`) live
  in `%LOCALAPPDATA%\OBSPlay\cache`; the key includes path, mtime and size. At
  startup a background sweep keeps them within size and age limits.
- Durations are filled in right inside `scan()`. Without this cache every scan
  ran ffprobe over the whole library.
- Background work goes through pools (thumbnails, posters, scrub) and the
  `_SEM` semaphore, not a thread per file. Every ffmpeg/ffprobe joins the shared
  kill-on-close job (`winapi.assign_process_to_shared_job`), so they are not
  orphaned if OBSPlay crashes. Every `-i` is preceded by
  `-protocol_whitelist file`.

## Export (trim / compress / frame)
- Player and editor are **one screen**; there is no "edit mode". Under the
  video and transport there is always a timeline: the "Clip" row
  (`_RangeScrubber`) is both the seek bar (click/drag send the same
  `seek_started/seek/seek_ended` as the thin `_Scrubber`) and the trim handles
  at its edges (thin while there is no selection). The thin `_Scrubber` is
  visible only in fullscreen.
- Layout as in the mockup: the header has the clip name, a mono line
  "game · length · size" (statuses like "Saving frame…" temporarily take it
  over), and on the right Save frame, folder, close. Above the timeline is the
  line "TIMELINE In / Out / length · Clear" and key hints; tracks are always
  expanded.
- Everything that crosses timeline rows is drawn by one `_TimelineOverlay` on
  top of the filmstrip and tracks (mouse passes through it): dimming outside
  the selection, a lime frame with tab handles outside, a dashed line down the
  tracks, one playhead with a knob. `_RangeScrubber` draws only frames and the
  hover line and emits `changed`/`hovered`; tracks no longer draw their own dim
  or playhead.
  The hover frame card (`_HoverCard`) is a separate tooltip window: the native
  video surface would cover a regular child widget. For the same reason the
  transport (`_Osd`) and the video corner rounding (`_Corner` x4) are windows
  owned by the player (Tool + no-activate: always above it and never steal
  focus). `_set_satellites` / `_place_satellites` keep them in place; after the
  zoom they are enabled in `_after_zoom_in`, and the ghost snapshot
  (`_snapshot`) already contains them. In fullscreen the OSD and cursor hide
  after 2 s without movement (`_osd_idle` / `_osd_wake`).
  Satellites also follow player activation and visibility: a late zoom or
  fullscreen callback must never show them over a closed player. Activation
  events are handled in `_PlayerAppFilter`, not `changeEvent`.
- The video area takes the clip's aspect ratio (`_aspect` from the thumbnail,
  1.2–2.6) with 20/18 px margins; fullscreen drops the margins.
- Each track's waveform is normalized to its own peak (`_WaveformView._gain`,
  floor 0.08), so a quiet microphone is still fully visible.
- Track names ("Desktop + Mic", "Discord") come from OBS
  (`core/track_names.py`), which does not write them into the file
  (`SoundHandler`). The k-th audio stream is the k-th enabled track in
  `AdvOut/RecTracks`; its label is the inputs ticked for that track in Advanced
  Audio Properties. Game/window captures with `capture_audio` off are skipped,
  otherwise they hang on every track. The layout is captured on
  `obs.replay_buffer_saved` / `obs.recording_stopped` (on a worker thread: the
  bus calls handlers from the websocket thread) and stored in
  `%LOCALAPPDATA%\OBSPlay\track_names.json` by file **name**, because Smart
  Folders moves files without renaming them. Exports inherit the source labels
  (`derive`, via `_ExportJob.audio_layout`); old clips without a snapshot use
  the current layout (`refresh` on every connect).
- Selection: handles or I / O at the playhead; Esc clears in levels:
  fullscreen -> selection -> close player (focus returns to the side menu or
  the gallery panel). Holding Space temporarily plays at 2×.
- The export panel (`_EditPanel.sidebar` in `_Slot`) is always to the right of
  the video in windowed mode. Fullscreen is view-only: the timeline and panel
  go away, and the selection does not limit playback.
- One Export button: full range + a re-encoding preset -> a `compress` job
  (folder and name as before), otherwise `trim` (Insta = stream copy).
- The queue lives in `_EditPanel` (`_ExportJob`, `_enqueue`, `_start_next`,
  `_cancel_active`, `_cancel_queued`). A second export is queued, not lost.
- The output path is chosen when the job starts, not when it is queued;
  otherwise two identical jobs would resolve to the same name.
- Callbacks going out: `_export_start_cb(out, src, dur)`,
  `*_progress_cb(out, pct)`, `*_done_cb(out, ok)`. Progress is tagged with the
  **output** file, not the source: the new clip's tile in the gallery relies on
  this (`_pending_export` in `module.py`).
- Cancel = `ok=False` outward, ffmpeg terminate, the partial file is deleted.
- The audio preview matches what a regular player will play from the export
  (`_preview_plan`): all tracks ticked -> the first one (the export keeps them
  separate, and players open the first); one -> that one; a subset of 2 or
  more -> the same `amix` (`preview_mix.amix_filter`), rendered into a
  temporary FLAC and played by a second `QMediaPlayer` (`AudioFollower`) slaved
  to the video, with the video's own audio set to `-1`. **Do not mix "all"**:
  in the OBS layout track 1 is the full mix (Desktop + Mic, and Desktop already
  carries the game and Discord), the others are stems of the same sound, so
  mixing all of them doubles the audio. There are no "listen to one" buttons;
  they were removed.
  While peak extraction is still running, the preview is silent
  (`_route_pending`).

## Settings window (autosave)
- There are no Save/Close buttons: any control change -> `_touch` -> 400 ms
  debounce -> `_commit`: `config.update` of every section, `config.save()` and
  `config.notify_watchers()` (save() rebases the mtime, so the poller would not
  see the change). The lime "Saved automatically" flash is
  `_SavedBadge.flash`. Nothing is written without changes (`_last_values`).
  Hiding the window flushes the pending debounce.
- The recordings folder and replay length go to OBS immediately
  (`SetRecordDirectory` in the background, `SetProfileParameter RecRBTime`);
  without the websocket it is a background `obs_setup.write_profile` (it runs
  encoder probes, so not on the UI thread).
- OBS reads quality and fps only at startup: a change does **not** restart OBS
  but raises an amber banner (`_RestartBanner`). "Later" hides it and the change
  stays pending (an amber dot next to Recording); "Restart OBS" writes the
  profile in the background and **then** calls `obs_launcher.restart()`.
- Hotkeys and the Enabled flags of overlays apply after restarting OBSPlay; the
  rows say so, do not promise "immediately".
- Search filters card entries (`Card.add(widget, search_text)`) on every page,
  jumps to the first page with a match; Esc clears it.
- The card grid (`_CardGrid`): two columns, one below 820 px width. `relayout`
  from `resizeEvent` only via `singleShot(0)`: the resize arrives in the middle
  of painting the `anim.rise` opacity effect, and relayout removes those
  effects; doing it synchronously crashed with an access violation. For the
  same reason `Disclosure.about_to_toggle` stops the page's rise before
  expanding.
- Controls in `ui/controls.py` paint themselves (not QSS): `Switch`,
  `Segmented` (sliding highlight), `Card`, `ScreenPicker` (a tile per monitor in
  `QApplication.screens()` order, corners and a mini toast on a 4 s loop, the
  timer runs only while visible), `HotkeyEdit` (key caps, "listening" with a
  pulse), `Disclosure`. QSS font sizes must be whole px: Qt silently drops
  fractional ones. The test toast is `NotificationsModule.show_test` (bypasses
  the bus so the gallery and Smart Folders do not take it for a save).

## Guarding destructive actions
Instant Replay is turned off by **holding** "Hold to disable" for 1.2 s
(`_HoldButton` in `menu.py`): the fill grows while the button is held; release,
moving the cursor away, closing the menu or the buffer stopping externally
cancels it and the fill drains. A single or double click can no longer turn the
buffer off. Turning it on is one click: the gate is only on the destructive
direction. The `toggle_replay_buffer` hotkey cannot do a hold (RegisterHotKey
gives no key-up), so it is empty by default, and settings say plainly that it
turns the buffer off without asking.

## Modules: status
| # | Module | Status |
|---|--------|--------|
| 1 | Notifications Overlay | ✅ |
| 2 | Status Indicator | ✅ (also shows export progress) |
| 3 | Smart Folders | ✅ |
| 4 | Gallery + player + editor | ✅ |
| 5 | Hotkey HUD | 📋 not started |
| 6 | Performance Monitor | 📋 not started |

## Known pitfalls
- `→` and other non-ASCII in `print()` crash on a cp1252 console; write `->`.
- Python 3.14 cannot run PyQt6 in this environment; 3.11 is required.
- On Windows `shutil.move` hitting `WinError 32` **silently copies** and leaves
  the source behind; that is how the library grew 26 GB of duplicates. Every
  clip move goes through `core/fileops.move_file` (rename without overwrite,
  WinError 32 retries, across drives a copy to a unique `.part`). Do not bring
  back `shutil.move`.
- Menu buttons (`_Pressable`) fire on **release** inside themselves: a misclick
  is undone by moving the cursor away before releasing. Do not change to press.
- The tile <-> player transition animates a ghost window (`ui/zoom.py`), not
  the player itself: resizing a `QVideoWidget` every frame stutters. A tile that
  opens the player must call `zoom.remember_origin` before `on_play`.

## Tests
Unit tests live in `tests/` and cover settings migration/atomicity, OBS
snapshot/restore and the cryptographic contract of the update feed:

```bash
py -3.11 -m unittest discover -s tests -v
```

`tests/test_app_smoke.py` runs `tests/app_smoke.py` in a separate process:
every module starts against a fake OBS, with temporary LOCALAPPDATA and
recordings folder, and goes through the gallery, player, export, frame save and
shutdown. It catches what unit tests miss: calling a removed method from
another module, a Qt overload that does not exist. It needs the bundled ffmpeg
from `vendor/bin`.

UI checks still use offscreen runs:
```python
os.environ["QT_QPA_PLATFORM"] = "offscreen"
sys.path.insert(0, REPO_ROOT)  # path to this checkout
```
run with `py -3.11`. Covered this way: overlay <-> player linkage, fullscreen,
the export tile, queue and cancel, SAFE-01, sorting, rename, frame export,
hover preview, Smart Folders moves, stars and the Starred chip, bulk Star /
Compress / Move to…, the storage card and Review.

## What's next (from the audit)
Deliberately not done: a Gallery tab in settings (waits for moving settings out
of OBS), automatic library clean-up by quota (there is only the manual Review in
the storage card, and it should stay that way), auto-hiding controls in
fullscreen.

The redesign to the earlier (lime) Claude Design mockup was ported in full:
menu, toasts, capsule, gallery with multi-select, player with a single
timeline, settings, wizard. The wizard locks Browse / Locate OBS / Cancel while
setup is running; otherwise the folder or the OBS path changed under a running
worker.
