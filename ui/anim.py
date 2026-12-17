"""Animation clock locked to the monitor's refresh rate.

Qt's own animation framework (QPropertyAnimation & co.) steps from an
internal 16 ms timer — 60 Hz no matter what the display does — and PyQt6
does not expose QAnimationDriver to replace it.  On a 100–240 Hz monitor
that reads as judder next to everything else on screen, so OBSPlay animates
through this module instead:

- ``frame_ms()`` — one display frame, for QTimer-driven loops;
- ``tween()`` — a time-based eased transition (the QPropertyAnimation
  replacement), all of them stepped by one shared precise timer;
- ``precise_timer()`` — a QTimer already set to PreciseTimer + frame_ms.

Everything is time-based: a dropped frame shortens nothing, it just skips.
"""
from __future__ import annotations

import time
from typing import Callable

from PyQt6.QtCore import QEasingCurve, QObject, QPoint, QPointF, QRect, Qt, QTimer
from PyQt6.QtWidgets import QApplication, QGraphicsEffect

_MIN_MS, _MAX_MS = 4, 17          # 240 Hz … 60 Hz
_frame_ms: int | None = None
_screen_hooked = False


def _on_screen_added(*_args) -> None:
    _reset()


def frame_ms() -> int:
    """Duration of one frame on the fastest connected screen."""
    global _frame_ms, _screen_hooked
    if _frame_ms is None:
        hz = 60.0
        app = QApplication.instance()
        if app is not None:
            rates = [s.refreshRate() for s in QApplication.screens() if s.refreshRate() > 1]
            if rates:
                hz = max(rates)
            # Connect at most once; reconnecting inside _reset() would grow
            # listeners exponentially across display hotplug/wake cycles.
            if not _screen_hooked:
                try:
                    app.screenAdded.connect(_on_screen_added)
                    _screen_hooked = True
                except Exception:
                    pass
        _frame_ms = max(_MIN_MS, min(_MAX_MS, int(1000.0 / hz)))
    return _frame_ms


def _reset() -> None:
    global _frame_ms
    _frame_ms = None
    if _clock is not None:
        _clock.timer.setInterval(frame_ms())


def later(ms: int, owner: QObject, fn: Callable[[], None]) -> None:
    """``QTimer.singleShot`` that is skipped if ``owner`` is deleted first.

    PyQt6 has no ``singleShot(msec, context, slot)`` overload, so a delayed
    call into a widget that may be torn down meanwhile goes through here.
    GUI thread only, like ``QTimer.singleShot`` itself.
    """
    from PyQt6 import sip

    def _run() -> None:
        if not sip.isdeleted(owner):
            fn()
    QTimer.singleShot(ms, _run)


def precise_timer(parent: QObject | None = None) -> QTimer:
    t = QTimer(parent)
    t.setTimerType(Qt.TimerType.PreciseTimer)
    t.setInterval(frame_ms())
    return t


class Tween:
    """Handle for a running transition.  ``stop()`` freezes it where it is."""

    def __init__(self, ms: int, fn: Callable[[float], None], curve: QEasingCurve,
                 on_done: Callable[[], None] | None) -> None:
        self.start_t = time.perf_counter()
        self.ms = max(1, ms)
        self.fn = fn
        self.curve = curve
        self.on_done = on_done
        self.alive = True

    def stop(self) -> None:
        self.alive = False

    def is_running(self) -> bool:
        return self.alive

    def _step(self, now: float) -> bool:
        if not self.alive:
            return False
        k = min(1.0, (now - self.start_t) * 1000.0 / self.ms)
        try:
            self.fn(self.curve.valueForProgress(k))
        except RuntimeError:          # target widget was deleted mid-flight
            self.alive = False
            return False
        if k >= 1.0:
            self.alive = False
            if self.on_done:
                try:
                    self.on_done()
                except RuntimeError:
                    pass              # target widget was deleted before completion
            return False
        return True


class _Clock(QObject):
    def __init__(self) -> None:
        super().__init__()
        self.timer = precise_timer(self)
        self.timer.timeout.connect(self._tick)
        self.tweens: list[Tween] = []

    def add(self, tw: Tween) -> None:
        self.tweens.append(tw)
        if not self.timer.isActive():
            self.timer.start()
        tw._step(time.perf_counter())       # first frame now, not one tick late

    def _tick(self) -> None:
        now = time.perf_counter()
        self.tweens = [t for t in self.tweens if t._step(now)]
        if not self.tweens:
            self.timer.stop()


_clock: _Clock | None = None


def tween(ms: int, fn: Callable[[float], None],
          easing: QEasingCurve.Type = QEasingCurve.Type.OutCubic,
          on_done: Callable[[], None] | None = None) -> Tween:
    """Call ``fn(p)`` every display frame for ``ms`` with eased p in 0..1,
    ending exactly on ``fn(1.0)``, then ``on_done()``."""
    global _clock
    if _clock is None:
        _clock = _Clock()
    tw = Tween(ms, fn, QEasingCurve(easing), on_done)
    _clock.add(tw)
    return tw


class Hover:
    """An eased 0..1 value for painted widgets — hover, press, check.

    ``to(1.0)`` on enter, ``to(0.0)`` on leave; read ``.v`` in paintEvent.
    Re-targeting mid-flight continues from where it is, so quick in-out
    movements never jump.
    """

    def __init__(self, widget, ms: int = 160,
                 easing: QEasingCurve.Type = QEasingCurve.Type.OutCubic) -> None:
        self.w = widget
        self.v = 0.0
        self.ms = ms
        self.easing = easing
        self._tw: Tween | None = None
        self._target = 0.0

    def to(self, target: float, ms: int | None = None) -> None:
        running = self._tw is not None and self._tw.is_running()
        if target == self._target and (running or self.v == target):
            return
        self._target = target
        if self._tw is not None:
            self._tw.stop()
        start = self.v
        dur = int((ms or self.ms) * max(0.25, abs(target - start)))

        def step(p: float) -> None:
            self.v = lerp(start, target, p)
            self.w.update()
        self._tw = tween(dur, step, self.easing)

    def set(self, value: float) -> None:
        if self._tw is not None:
            self._tw.stop()
        self.v = self._target = value
        self.w.update()


class _RiseEffect(QGraphicsEffect):
    """Translate the painted subtree without moving its layout-owned widget."""

    def __init__(self, owner, dx: int, dy: int) -> None:
        super().__init__(owner)
        self.dx, self.dy = dx, dy
        self.progress = 0.0

    def boundingRectFor(self, rect):
        return rect.united(rect.translated(self.dx, self.dy))

    def draw(self, painter) -> None:
        if self.progress <= 0.0:
            return
        pixmap, offset = self.sourcePixmap(
            Qt.CoordinateSystem.LogicalCoordinates,
            QGraphicsEffect.PixmapPadMode.NoPad)
        if pixmap.isNull():
            return
        shift = QPointF(self.dx * (1.0 - self.progress),
                        self.dy * (1.0 - self.progress))
        painter.save()
        painter.setOpacity(painter.opacity() * self.progress)
        painter.drawPixmap(QPointF(offset) + shift, pixmap)
        painter.restore()

    def set_progress(self, progress: float) -> None:
        self.progress = progress
        self.update()


def rise(widgets: list, dy: int = 14, ms: int = 480, stagger: int = 60,
         delay: int = 60, dx: int = 0,
         easing: QEasingCurve.Type = QEasingCurve.Type.OutCubic) -> Tween | None:
    """Staggered entrance: each widget fades in while its painted content slides
    ``dy`` (or ``dx``) px into its place.

    A temporary graphics effect owns the visual offset. Widget geometry stays
    entirely with the layout, including when asynchronous content arrives or
    the window resizes mid-flight. The effect is removed at the end because
    rendering the subtree offscreen must not linger. Returns one handle;
    ``stop()`` on it settles the appearance without changing geometry.
    """
    from PyQt6 import sip

    items = []
    for w in widgets:
        if w is None or sip.isdeleted(w) or not w.isVisible():
            continue
        eff = _RiseEffect(w, dx, dy)
        w.setGraphicsEffect(eff)
        items.append((w, eff))
    if not items:
        return None
    total = delay + stagger * (len(items) - 1) + ms
    curve = QEasingCurve(easing)
    done_flags = [False] * len(items)

    def finish(i: int) -> None:
        if done_flags[i]:
            return
        done_flags[i] = True
        w, eff = items[i]
        if not sip.isdeleted(w):
            try:
                if w.graphicsEffect() is eff:
                    w.setGraphicsEffect(None)
            except RuntimeError:
                pass

    def step(p: float) -> None:
        t = p * total
        for i, (w, eff) in enumerate(items):
            if done_flags[i]:
                continue
            if sip.isdeleted(w):
                done_flags[i] = True
                continue
            k = (t - delay - stagger * i) / ms
            if k <= 0:
                continue
            if k >= 1:
                finish(i)
                continue
            e = curve.valueForProgress(k)
            if not sip.isdeleted(eff):
                try:
                    eff.set_progress(e)
                except RuntimeError:
                    pass

    def all_done() -> None:
        for i in range(len(items)):
            finish(i)

    handle = tween(total, step, QEasingCurve.Type.Linear, all_done)
    _stop = handle.stop

    def stop_and_settle() -> None:
        _stop()
        all_done()
    handle.stop = stop_and_settle      # type: ignore[method-assign]
    return handle


def lerp(a: float, b: float, p: float) -> float:
    return a + (b - a) * p


def lerp_point(a: QPoint, b: QPoint, p: float) -> QPoint:
    return QPoint(round(lerp(a.x(), b.x(), p)), round(lerp(a.y(), b.y(), p)))


def lerp_rect(a: QRect, b: QRect, p: float) -> QRect:
    return QRect(round(lerp(a.x(), b.x(), p)), round(lerp(a.y(), b.y(), p)),
                 max(1, round(lerp(a.width(), b.width(), p))),
                 max(1, round(lerp(a.height(), b.height(), p))))
