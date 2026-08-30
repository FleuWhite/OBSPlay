# Third-party notices

OBSPlay is distributed under the GNU General Public License version 3 or later.
The complete license text is included in `LICENSE`.

## PyQt6 and Qt

OBSPlay uses PyQt6, distributed under GNU GPL v3, and the corresponding Qt
libraries included by the PyQt6 wheels. License information:

- <https://www.riverbankcomputing.com/software/pyqt/>
- <https://doc.qt.io/qt-6/licensing.html>

## FFmpeg

OBSPlay invokes separately distributed FFmpeg and ffprobe executables. The
bundled build was configured with `--enable-gpl --enable-version3` and is
therefore distributed under GNU GPL v3 or later.

- FFmpeg project: <https://ffmpeg.org/>
- License information: <https://ffmpeg.org/legal.html>
- Corresponding FFmpeg revision: <https://github.com/FFmpeg/FFmpeg/tree/1b1f602699>

The build configuration can be reproduced from the complete `ffmpeg -version`
output recorded in `vendor/FFMPEG_BUILD.txt`.
