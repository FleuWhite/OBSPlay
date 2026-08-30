# -*- mode: python ; coding: utf-8 -*-

from pathlib import Path

root = Path(SPECPATH)
vendor_bin = root / "vendor" / "bin"
updater_exe = root / "build" / "updater-dist" / "OBSPlayUpdater.exe"

if not updater_exe.is_file():
    raise FileNotFoundError(
        "Build the updater helper first: pyinstaller updater.spec"
    )

datas = [
    (str(root / "assets"), "assets"),
    (str(root / "LICENSE"), "."),
    (str(root / "THIRD_PARTY_NOTICES.md"), "."),
    (str(root / "vendor" / "FFMPEG_BUILD.txt"), "."),
]

# Keep the external FFmpeg build in its own DLL search directory. Placing its
# shared libraries at the PyInstaller root lets similarly named MinGW DLLs win
# while QtCore loads, which makes the packaged application fail at import time.
# ffmpeg.exe and ffprobe.exe resolve their adjacent DLLs correctly here. These
# are intentionally collected as data: asking PyInstaller to analyze them as
# application binaries copies their DLL dependencies to _internal as well,
# reintroducing the Qt collision we are isolating.
datas.extend((str(path), "vendor/bin") for path in vendor_bin.iterdir() if path.is_file())
datas.append((str(updater_exe), "."))

a = Analysis(
    [str(root / "obsplay.py")],
    pathex=[str(root)],
    binaries=[],
    datas=datas,
    hiddenimports=[],
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=[],
    noarchive=False,
    optimize=1,
)

# PyInstaller 6 reclassifies executable-looking data and analyzes it anyway.
# Keep the requested vendor/bin entries but drop only the duplicate root-level
# copies it inferred from those same source files. Qt must never see FFmpeg 8's
# avcodec DLL while importing its own FFmpeg 7-backed multimedia plugin.
vendor_sources = {str(path.resolve()).lower() for path in vendor_bin.iterdir() if path.is_file()}
a.binaries = [
    entry
    for entry in a.binaries
    if not (
        (
            str(Path(entry[1]).resolve()).lower() in vendor_sources
            and not entry[0].replace("/", "\\").lower().startswith("vendor\\bin\\")
        )
        # Qt 6.11 intentionally uses the Windows 10+ system ICU ABI. A local
        # build PATH can make PyInstaller capture an unrelated Poppler ICU,
        # whose exports are incompatible and break QtCore at startup.
        or entry[0].replace("/", "\\").lower() == "icuuc.dll"
        or entry[0].replace("/", "\\").lower().startswith("icudt")
    )
]
pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name="OBSPlay",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    console=False,
    icon=str(root / "assets" / "obsplay.ico"),
    version=str(root / "tools" / "version_info.txt"),
    disable_windowed_traceback=False,
)

coll = COLLECT(
    exe,
    a.binaries,
    a.datas,
    strip=False,
    upx=False,
    upx_exclude=[],
    name="OBSPlay",
)
