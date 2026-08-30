"""
obs-websocket v5 client — the single link between OBSPlay and OBS.

obs-websocket ships inside OBS 28+, so a stock OBS install is the only
prerequisite — nothing has to be loaded into OBS as a script.

Protocol (https://github.com/obsproject/obs-websocket):

    op 0  Hello            server -> client, carries the auth challenge
    op 1  Identify         client -> server, answers the challenge
    op 2  Identified       server -> client, handshake complete
    op 5  Event            server -> client
    op 6  Request          client -> server
    op 7  RequestResponse  server -> client

A single supervisor thread owns the socket: it connects, identifies, then
pumps incoming frames.  Requests from other threads are serialised through
``_send_lock`` and correlated by requestId.  Loss of connection drops back into
the retry loop; the caller never has to think about reconnecting.

Events are re-emitted on the EventBus under the same ``obs.*`` names the UDP
bridge used, so the overlay modules are unaffected by this transport swap.
"""
from __future__ import annotations

import base64
import hashlib
import json
import os
import socket
import subprocess
import threading
import time
import uuid
from typing import Any, Callable

import websocket

from core.event_bus import EventBus

# ---------------------------------------------------------------------------
# Protocol constants
# ---------------------------------------------------------------------------

OP_HELLO = 0
OP_IDENTIFY = 1
OP_IDENTIFIED = 2
OP_EVENT = 5
OP_REQUEST = 6
OP_REQUEST_RESPONSE = 7

RPC_VERSION = 1

# EventSubscription bit flags — General|Config|Scenes|Inputs|Outputs.
# Deliberately excludes the high-volume categories (volume meters, transform
# changes) that we have no use for.
_SUB_GENERAL = 1 << 0
_SUB_CONFIG = 1 << 1
_SUB_SCENES = 1 << 2
_SUB_INPUTS = 1 << 3
_SUB_OUTPUTS = 1 << 6
_EVENT_SUBSCRIPTIONS = _SUB_GENERAL | _SUB_CONFIG | _SUB_SCENES | _SUB_INPUTS | _SUB_OUTPUTS

_RECONNECT_DELAY = 2.0   # seconds between connection attempts
_RECV_TIMEOUT = 1.0      # so the loop can notice stop() promptly
_REQUEST_TIMEOUT = 5.0

# obs-websocket output state -> internal event name
_RECORD_STATES = {
    "OBS_WEBSOCKET_OUTPUT_STARTED": "obs.recording_started",
    "OBS_WEBSOCKET_OUTPUT_STOPPED": "obs.recording_stopped",
    "OBS_WEBSOCKET_OUTPUT_PAUSED":  "obs.recording_paused",
    "OBS_WEBSOCKET_OUTPUT_RESUMED": "obs.recording_unpaused",
}

_REPLAY_STATES = {
    "OBS_WEBSOCKET_OUTPUT_STARTED": "obs.replay_buffer_started",
    "OBS_WEBSOCKET_OUTPUT_STOPPED": "obs.replay_buffer_stopped",
}

_NO_WIN = getattr(subprocess, "CREATE_NO_WINDOW", 0)


def _auth_response(password: str, salt: str, challenge: str) -> str:
    secret = base64.b64encode(hashlib.sha256((password + salt).encode()).digest())
    return base64.b64encode(hashlib.sha256(secret + challenge.encode()).digest()).decode()


class _PendingRequest:
    __slots__ = ("event", "response")

    def __init__(self) -> None:
        self.event = threading.Event()
        self.response: dict | None = None


class OBSWebSocket:
    """Connects to OBS, mirrors its events onto the bus, and issues requests."""

    def __init__(
        self,
        bus: EventBus,
        host: str = "127.0.0.1",
        port: int = 4455,
        password: str = "",
    ) -> None:
        self._bus = bus
        self._host = host
        self._port = port
        self._password = password

        self._ws: websocket.WebSocket | None = None
        self._thread: threading.Thread | None = None
        self._running = False
        self._identified = False

        self._send_lock = threading.Lock()
        self._pending: dict[str, _PendingRequest] = {}
        self._pending_lock = threading.Lock()

        # Called with (connected: bool) whenever the link state flips. Runs on
        # the supervisor thread, so it must not issue blocking requests.
        self._on_state: Callable[[bool], None] | None = None
        # Called after each successful connect, on a worker thread — blocking
        # requests are fine here.
        self._on_ready: Callable[[], None] | None = None

    # ------------------------------------------------------------------ lifecycle

    @property
    def connected(self) -> bool:
        return self._identified

    def set_state_callback(self, fn: Callable[[bool], None]) -> None:
        self._on_state = fn

    def set_ready_callback(self, fn: Callable[[], None]) -> None:
        """Run *fn* after every successful connect, on a thread that may block."""
        self._on_ready = fn

    def start(self) -> None:
        if self._running:
            return
        self._running = True
        self._thread = threading.Thread(target=self._supervise, daemon=True, name="OBSWebSocket")
        self._thread.start()

    def stop(self) -> None:
        self._running = False
        self._close_socket()

    def update_connection(self, port: int, password: str) -> None:
        """Point at a different server; reconnects if anything actually changed."""
        if port == self._port and password == self._password:
            return
        self._port = port
        self._password = password
        self._close_socket()   # supervisor picks up the new values on retry

    # ------------------------------------------------------------------ supervisor thread

    def _supervise(self) -> None:
        while self._running:
            try:
                self._connect_and_identify()
            except Exception as exc:
                self._log(f"connect failed: {exc}")
                self._close_socket()
                self._sleep_interruptible(_RECONNECT_DELAY)
                continue

            self._set_connected(True)
            # Blocking requests are resolved by _recv_loop below, so the initial
            # state sync has to run off this thread or it would deadlock itself.
            threading.Thread(
                target=self._emit_current_state_safe, daemon=True, name="OBSStateSync"
            ).start()
            try:
                self._recv_loop()
            except Exception as exc:
                self._log(f"receive loop ended: {exc}")
            finally:
                self._set_connected(False)
                self._fail_pending()
                self._close_socket()

            if self._running:
                self._sleep_interruptible(_RECONNECT_DELAY)

    def _sleep_interruptible(self, seconds: float) -> None:
        deadline = time.monotonic() + seconds
        while self._running and time.monotonic() < deadline:
            time.sleep(0.1)

    def _connect_and_identify(self) -> None:
        ws = websocket.create_connection(
            f"ws://{self._host}:{self._port}",
            timeout=_RECV_TIMEOUT,
        )
        self._ws = ws

        hello = self._recv_json(ws, deadline=10.0)
        if hello is None or hello.get("op") != OP_HELLO:
            raise ConnectionError("no Hello frame from OBS")

        payload: dict[str, Any] = {
            "rpcVersion": RPC_VERSION,
            "eventSubscriptions": _EVENT_SUBSCRIPTIONS,
        }
        auth = (hello.get("d") or {}).get("authentication")
        if auth:
            if not self._password:
                raise ConnectionError("OBS requires a password but none is configured")
            payload["authentication"] = _auth_response(
                self._password, auth["salt"], auth["challenge"]
            )

        ws.send(json.dumps({"op": OP_IDENTIFY, "d": payload}))

        identified = self._recv_json(ws, deadline=10.0)
        if identified is None or identified.get("op") != OP_IDENTIFIED:
            raise ConnectionError("OBS rejected the Identify handshake (wrong password?)")

        self._identified = True
        self._log(f"connected to OBS on {self._host}:{self._port}")

    def _recv_json(self, ws: websocket.WebSocket, deadline: float) -> dict | None:
        """Read one JSON frame, tolerating the per-recv socket timeout."""
        end = time.monotonic() + deadline
        while self._running and time.monotonic() < end:
            try:
                raw = ws.recv()
            except websocket.WebSocketTimeoutException:
                continue
            except socket.timeout:
                continue
            if not raw:
                return None
            if isinstance(raw, bytes):
                raw = raw.decode("utf-8", errors="replace")
            try:
                return json.loads(raw)
            except json.JSONDecodeError:
                continue
        return None

    def _recv_loop(self) -> None:
        ws = self._ws
        while self._running and ws is not None:
            try:
                raw = ws.recv()
            except (websocket.WebSocketTimeoutException, socket.timeout):
                continue
            if not raw:
                break
            if isinstance(raw, bytes):
                raw = raw.decode("utf-8", errors="replace")
            try:
                msg = json.loads(raw)
            except json.JSONDecodeError:
                continue

            op = msg.get("op")
            if op == OP_EVENT:
                self._dispatch_event(msg.get("d") or {})
            elif op == OP_REQUEST_RESPONSE:
                self._resolve_request(msg.get("d") or {})

    def _close_socket(self) -> None:
        self._identified = False
        ws, self._ws = self._ws, None
        if ws is not None:
            try:
                ws.close()
            except Exception:
                pass

    def _set_connected(self, up: bool) -> None:
        self._bus.emit("obs.connected" if up else "obs.disconnected")
        if self._on_state is not None:
            try:
                self._on_state(up)
            except Exception:
                pass

    # ------------------------------------------------------------------ events

    def _dispatch_event(self, d: dict) -> None:
        etype = d.get("eventType", "")
        data = d.get("eventData") or {}

        if etype == "RecordStateChanged":
            name = _RECORD_STATES.get(data.get("outputState", ""))
            if name:
                # outputPath is populated on STOPPED and is what Smart Folders moves.
                self._bus.emit(name, path=data.get("outputPath") or "")
        elif etype == "ReplayBufferStateChanged":
            name = _REPLAY_STATES.get(data.get("outputState", ""))
            if name:
                self._bus.emit(name)
        elif etype == "ReplayBufferSaved":
            self._bus.emit("obs.replay_buffer_saved", path=data.get("savedReplayPath") or "")
        elif etype == "ExitStarted":
            self._bus.emit("obs.exiting")
        elif etype == "CurrentProfileChanged":
            self._bus.emit("obs.profile_changed", profile=data.get("profileName", ""))

    # ------------------------------------------------------------------ requests

    def request(
        self,
        request_type: str,
        data: dict | None = None,
        wait: bool = True,
        timeout: float = _REQUEST_TIMEOUT,
    ) -> dict | None:
        """Issue a request.

        With ``wait=True`` blocks until OBS answers and returns responseData
        (``None`` on failure).  With ``wait=False`` it is fire-and-forget —
        use that from the Qt thread so the UI never stalls on a dead socket.
        """
        if not self._identified:
            return None

        request_id = uuid.uuid4().hex
        frame = json.dumps({
            "op": OP_REQUEST,
            "d": {
                "requestType": request_type,
                "requestId": request_id,
                "requestData": data or {},
            },
        })

        pending: _PendingRequest | None = None
        if wait:
            pending = _PendingRequest()
            with self._pending_lock:
                self._pending[request_id] = pending

        try:
            with self._send_lock:
                ws = self._ws
                if ws is None:
                    raise ConnectionError("not connected")
                ws.send(frame)
        except Exception as exc:
            self._log(f"request '{request_type}' failed to send: {exc}")
            if pending is not None:
                with self._pending_lock:
                    self._pending.pop(request_id, None)
            return None

        if pending is None:
            return None

        if not pending.event.wait(timeout):
            with self._pending_lock:
                self._pending.pop(request_id, None)
            self._log(f"request '{request_type}' timed out")
            return None
        return pending.response

    def _resolve_request(self, d: dict) -> None:
        request_id = d.get("requestId", "")
        with self._pending_lock:
            pending = self._pending.pop(request_id, None)
        if pending is None:
            return
        status = d.get("requestStatus") or {}
        if status.get("result"):
            pending.response = d.get("responseData") or {}
        else:
            pending.response = None
            comment = status.get("comment") or status.get("code")
            self._log(f"request '{d.get('requestType')}' rejected: {comment}")
        pending.event.set()

    def _fail_pending(self) -> None:
        with self._pending_lock:
            pending, self._pending = self._pending, {}
        for p in pending.values():
            p.response = None
            p.event.set()

    # ------------------------------------------------------------------ high-level helpers

    def send_command(self, cmd: str) -> None:
        """Handle a quick-menu command. Non-blocking: safe to call from the Qt thread."""
        if cmd == "toggle_recording":
            self.request("ToggleRecord", wait=False)
        elif cmd == "toggle_replay_buffer":
            self.request("ToggleReplayBuffer", wait=False)
        elif cmd == "save_replay":
            self.request("SaveReplayBuffer", wait=False)
        elif cmd == "open_recordings":
            threading.Thread(target=self._open_recordings, daemon=True).start()

    def _open_recordings(self) -> None:
        path = self.record_directory()
        if not path or not os.path.isdir(path):
            return
        # ShellExecuteW honours the AllowSetForegroundWindow granted by the quick
        # menu, so Explorer opens on top instead of behind the game.
        try:
            os.startfile(os.path.normpath(path))
        except OSError:
            subprocess.Popen(["explorer", os.path.normpath(path)], creationflags=_NO_WIN)

    def record_directory(self) -> str:
        resp = self.request("GetRecordDirectory")
        return (resp or {}).get("recordDirectory", "")

    def current_state(self) -> dict:
        """Poll the live recording/replay state, for use right after connecting."""
        rec = self.request("GetRecordStatus") or {}
        rpl = self.request("GetReplayBufferStatus") or {}
        return {
            "recording": bool(rec.get("outputActive")),
            "paused": bool(rec.get("outputPaused")),
            "replay_buffer": bool(rpl.get("outputActive")),
        }

    def _emit_current_state_safe(self) -> None:
        try:
            self.emit_current_state()
        except Exception as exc:
            self._log(f"state sync failed: {exc}")
        if self._on_ready is not None:
            try:
                self._on_ready()
            except Exception as exc:
                self._log(f"ready callback failed: {exc}")

    def emit_current_state(self) -> None:
        """Re-emit live OBS state as events so modules can sync after a reconnect."""
        state = self.current_state()
        if state["replay_buffer"]:
            self._bus.emit("obs.replay_buffer_started")
        if state["recording"]:
            self._bus.emit("obs.recording_started", path="")
            if state["paused"]:
                self._bus.emit("obs.recording_paused", path="")

    # ------------------------------------------------------------------ misc

    def _log(self, message: str) -> None:
        print(f"[OBSWebSocket] {message}")
