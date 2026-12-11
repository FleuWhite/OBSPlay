# OBSPlay

Instant replay, hotkeys, an in-game overlay and a clip library on top of OBS
Studio, in the spirit of NVIDIA ShadowPlay. You only need Windows 10/11 and OBS
Studio 28 or newer: Python, PyQt6 and FFmpeg ship inside the installer.

## Features

- **Overlay** on `Ctrl+Shift+Z`: recording, the replay buffer and recent clips.
  Turning the buffer off takes a press-and-hold, so a stray click cannot lose it.
- **Hotkeys**: `Alt+F10` saves a replay, `Alt+F9` starts or stops recording.
  Both can be changed in Settings.
- **Gallery**: your recordings with hover previews, search, folders, stars,
  sorting by date, size, length or name, and multi-select for bulk star,
  compress, move and delete.
- **Player and editor** on one screen: frame stepping, fullscreen, trimming on
  the timeline, compression, saving a frame as PNG. Exports queue up and can be
  cancelled; progress shows on the new clip's tile and in the status capsule.
- **Smart Folders**: recordings are sorted into folders named after the game.
- **App Audio Capture**: the active application's sound goes to its own track.
- **Notifications** that never steal focus from the game.

## Installation

Requirements:

- Windows 10/11
- OBS Studio 28+

Download `OBSPlay-Setup-<version>.exe` from
[Releases](https://github.com/FleuWhite/OBSPlay/releases/latest) and run it.
No administrator rights are needed: OBSPlay installs for the current user only.

The installer is not code-signed yet, so Windows SmartScreen may warn about an
unrecognized app. Click **More info**, then **Run anyway**.

On first launch a setup wizard:

- backs up the OBS settings it is about to touch;
- creates a separate `OBSPlay` profile and scene collection;
- enables the built-in obs-websocket server;
- saves the folder for your clips.

Your existing OBS profiles and scene collections are left alone. If setup is
interrupted, the backup is restored automatically.

OBSPlay lives in the system tray. From there you reach Settings, the recordings
folder, restarting OBS, update checks, autostart and Quit.

## Updates and your data

OBSPlay checks a signed update feed in the background. Before installing, it
verifies the manifest's Ed25519 signature and the installer's size and SHA-256,
waits for any clip export or recording to finish, closes, updates and starts
the new version.

Updates never overwrite your data:

- settings and log: `%LOCALAPPDATA%\OBSPlay`;
- OBS backups: `%LOCALAPPDATA%\OBSPlay\backups\obs`;
- OBS profile: `%APPDATA%\obs-studio\basic\profiles\OBSPlay`;
- clips: the folder you chose.

The uninstaller removes the program and its autostart entry but deliberately
keeps settings, the OBS profile, backups and clips.

## Running from source

Development needs Python 3.11:

```bash
py -3.11 -m pip install -r requirements.txt
py -3.11 obsplay.py
```

Useful flags:

```bash
py -3.11 obsplay.py --setup   # run the setup wizard again
py -3.11 obsplay.py --test    # fire every notification for a visual check
py -3.11 obsplay.py --config path/to/config.json
```

## Development

Architecture, data contracts and known pitfalls are described in
[CLAUDE.md](CLAUDE.md).

Adding a module:

1. Create a package `modules/<name>/` with a class that has `start()` and `stop()`.
2. Instantiate it in `OBSPlayApp.start()` (`obsplay.py`) and add it to `self._modules`.
3. Add a section to `_DEFAULT_CONFIG` (`core/config.py`) and, if needed, a page
   in `ui/settings_window.py`.

The core (event bus, config, hotkeys, tray) does not need to change.

Tests:

```bash
py -3.11 -m unittest discover -s tests -v
```

Full Windows build:

```powershell
.\build.ps1 -InstallBuildDependencies
```

The script syncs the version from `core/version.py` and builds the updater
helper, the application and the per-user Inno Setup installer. Output:
`installer/output/OBSPlay-Setup-<version>.exe`.

## License

OBSPlay is distributed under the GNU GPL v3 or later. The license text is in
`LICENSE`; details on PyQt6/Qt and the exact FFmpeg build are in
`THIRD_PARTY_NOTICES.md` and `vendor/FFMPEG_BUILD.txt`.
