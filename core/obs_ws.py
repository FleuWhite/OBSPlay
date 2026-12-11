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

Events are re-emitted on the EventBus under ``obs.*`` names so overlay modules
stay decoupled from the obs-websocket wire format.
"""
from __future__ import annotations

import base64
import hashlib
import json
import socket
import threading
import time
import uuid
from typing import Any, Callable

import websocket

from core import track_names, winapi
from core.event_bus import EventBus

# ---------------------------------------------------------------------------
# Protocol constants
# ---------------------------------------------------------------------------

OP_HELLO = 0
OP_IDENTIFY = 1
OP_IDENTIFIED = 2
OP_REIDENTIFY = 3
OP_EVENT = 5
OP_REQUEST = 6
OP_REQUEST_RESPONSE = 7

RPC_VERSION = 1

# EventSubscription bit flags — General|Config|Scenes|Inputs|Outputs.
# InputVolumeMeters (high-volume, ~20 Hz) is toggled dynamically via Reidentify
# only while the quick menu is visible.
_SUB_GENERAL = 1 << 0
_SUB_CONFIG = 1 << 1
_SUB_SCENES = 1 << 2
_SUB_INPUTS = 1 << 3
_SUB_OUTPUTS = 1 << 6
_SUB_INPUT_VOLUME_METERS = 1 << 16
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

# Pure visual sources — skipping them avoids noisy GetInputVolume rejections.
_VISUAL_ONLY_KINDS = {
    "monitor_capture", "image_source", "color_source",
    "text_gdiplus", "text_ft2_source", "slideshow",
}

_CAPTURE_AUDIO_SETTING = track_names.CAPTURE_AUDIO_SETTING
_SHORT_INPUT_LABELS = track_names.SHORT_INPUT_LABELS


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
        self._meters_enabled = False

        self._send_lock = threading.Lock()
        self._pending: dict[str, _PendingRequest] = {}
        self._pending_lock = threading.Lock()
        self._last_connect_err = ""

        # Called after each successful connect, on a worker thread — blocking
        # requests are fine here.
        self._on_ready: Callable[[], None] | None = None

    # ------------------------------------------------------------------ lifecycle

    @property
    def connected(self) -> bool:
        return self._identified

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

    # ------------------------------------------------------------------ supervisor thread

    def _supervise(self) -> None:
        while self._running:
            try:
                self._connect_and_identify()
            except Exception as exc:
                err_text = str(exc)
                if err_text != self._last_connect_err:
                    self._last_connect_err = err_text
                    self._log(f"connect failed: {err_text}")
                self._close_socket()
                self._sleep_interruptible(_RECONNECT_DELAY)
                continue

            self._last_connect_err = ""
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
            http_no_proxy=["127.0.0.1", "localhost"],
        )
        self._ws = ws

        hello = self._recv_json(ws, deadline=10.0)
        if hello is None or hello.get("op") != OP_HELLO:
            raise ConnectionError("no Hello frame from OBS")

        payload: dict[str, Any] = {
            "rpcVersion": RPC_VERSION,
            "eventSubscriptions": self._current_subscriptions(),
        }
        auth = (hello.get("d") or {}).get("authentication")
        if auth:
            if not self._password:
                raise ConnectionError("OBS requires a password but none is configured")
            payload["authentication"] = _auth_response(
                self._password, auth["salt"], auth["challenge"]
            )
        elif self._password:
            raise ConnectionError(
                "OBS server did not request authentication despite configured password"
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
        elif etype == "InputMuteStateChanged":
            self._bus.emit(
                "obs.input_mute_changed",
                input_name=data.get("inputName", ""),
                muted=bool(data.get("inputMuted", False)),
            )
        elif etype == "InputVolumeChanged":
            self._bus.emit(
                "obs.input_volume_changed",
                input_name=data.get("inputName", ""),
                volume_mul=float(data.get("inputVolumeMul", 1.0)),
                volume_db=float(data.get("inputVolumeDb", 0.0)),
            )
        elif etype == "InputSettingsChanged":
            self._bus.emit(
                "obs.input_settings_changed",
                input_name=data.get("inputName", ""),
                settings=data.get("inputSettings") or {},
            )
        elif etype in ("InputCreated", "InputRemoved", "InputNameChanged"):
            self._bus.emit("obs.inputs_changed")
        elif etype == "InputVolumeMeters":
            levels: dict[str, float] = {}
            for entry in data.get("inputs") or ():
                name = entry.get("inputName", "")
                if not name:
                    continue
                peak = 0.0
                for ch in entry.get("inputLevelsMul") or ():
                    if isinstance(ch, (list, tuple)) and ch:
                        # obs-websocket v5 channel tuple: [magnitude, peak, inputPeak]
                        # Use max of magnitude and instantaneous inputPeak (fallback peak)
                        v = float(ch[2]) if len(ch) > 2 else float(ch[0])
                        m = float(ch[0])
                        if v > peak:
                            peak = v
                        if m > peak:
                            peak = m
                levels[name] = peak
            self._bus.emit("obs.volume_meters", levels=levels)

    def _current_subscriptions(self) -> int:
        mask = _EVENT_SUBSCRIPTIONS
        if self._meters_enabled:
            mask |= _SUB_INPUT_VOLUME_METERS
        return mask

    def set_volume_meters_enabled(self, enabled: bool) -> None:
        """Turn OBS InputVolumeMeters streaming on/off via Reidentify (op 3).
        Non-blocking: safe to call from the Qt thread."""
        enabled = bool(enabled)
        if enabled == self._meters_enabled:
            return
        self._meters_enabled = enabled
        if not self._identified:
            return
        frame = json.dumps({
            "op": OP_REIDENTIFY,
            "d": {"eventSubscriptions": self._current_subscriptions()},
        })
        try:
            with self._send_lock:
                ws = self._ws
                if ws is not None:
                    ws.send(frame)
        except Exception as exc:
            self._log(f"Reidentify failed: {exc}")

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
        if path:
            winapi.open_directory_in_explorer(path)

    def record_directory(self) -> str:
        resp = self.request("GetRecordDirectory")
        return (resp or {}).get("recordDirectory", "")

    def set_input_mute(self, input_name: str, muted: bool) -> None:
        if input_name:
            self.request(
                "SetInputMute",
                {"inputName": input_name, "inputMuted": bool(muted)},
                wait=False,
            )

    def set_input_volume(self, input_name: str, volume_mul: float) -> None:
        if input_name:
            self.request(
                "SetInputVolume",
                {"inputName": input_name, "inputVolumeMul": max(0.0, float(volume_mul))},
                wait=False,
            )

    def set_input_device(self, input_name: str, device_id: str) -> None:
        if input_name:
            self.request(
                "SetInputSettings",
                {
                    "inputName": input_name,
                    "inputSettings": {"device_id": device_id},
                    "overlay": True,
                },
                wait=False,
            )

    def audio_inputs(self) -> list[dict]:
        """Snapshot every active audio input with mute, volume, and (for mics)
        the selected + available WASAPI devices. Blocking: call off the Qt thread."""
        if not self.connected:
            return []
        resp = self.request("GetInputList")
        if resp is None:
            return []

        entries: dict[str, str] = {}
        for item in resp.get("inputs", []):
            name = item.get("inputName", "")
            kind = item.get("unversionedInputKind") or item.get("inputKind", "")
            if not name or kind in _VISUAL_ONLY_KINDS:
                continue
            if kind in _CAPTURE_AUDIO_SETTING:
                s = (self.request("GetInputSettings", {"inputName": name}) or {}).get("inputSettings") or {}
                if not s.get(_CAPTURE_AUDIO_SETTING[kind]):
                    continue
            entries[name] = kind

        special = self.request("GetSpecialInputs") or {}
        mic_specials = {special.get(k) for k in ("mic1", "mic2", "mic3", "mic4") if special.get(k)}
        desk_specials = {special.get(k) for k in ("desktop1", "desktop2") if special.get(k)}
        for name in (*mic_specials, *desk_specials):
            if name and name not in entries:
                entries[name] = (
                    "wasapi_input_capture" if name in mic_specials else "wasapi_output_capture"
                )

        result: list[dict] = []
        for name, kind in entries.items():
            vol = self.request("GetInputVolume", {"inputName": name})
            if vol is None:
                continue
            mute_resp = self.request("GetInputMute", {"inputName": name}) or {}
            is_mic = (kind == "wasapi_input_capture") or (name in mic_specials)
            is_desktop = (kind == "wasapi_output_capture") or (name in desk_specials)

            device_id = ""
            device_name = ""
            devices: list[dict] = []
            if is_mic:
                settings_resp = self.request("GetInputSettings", {"inputName": name}) or {}
                settings = settings_resp.get("inputSettings") or {}
                device_id = str(settings.get("device_id") or "default")
                props = self.request(
                    "GetInputPropertiesListPropertyItems",
                    {"inputName": name, "propertyName": "device_id"},
                ) or {}
                for d in props.get("propertyItems", []):
                    val = str(d.get("itemValue") or "")
                    dname = str(d.get("itemName") or val)
                    enabled = bool(d.get("itemEnabled", True))
                    devices.append({"id": val, "name": dname, "enabled": enabled})
                    if val == device_id:
                        device_name = dname
                if not device_name:
                    device_name = "Default" if device_id in ("", "default") else "Unavailable device"

            result.append({
                "name": name,
                "label": _SHORT_INPUT_LABELS.get(name, name),
                "kind": kind,
                "is_mic": is_mic,
                "is_desktop": is_desktop,
                "muted": bool(mute_resp.get("inputMuted", False)),
                "volume_mul": float(vol.get("inputVolumeMul", 1.0)),
                "volume_db": float(vol.get("inputVolumeDb", 0.0)),
                "device_id": device_id,
                "device_name": device_name,
                "devices": devices,
            })

        def _order(it: dict) -> tuple[int, str]:
            if it["is_mic"]:
                return (0, it["name"].lower())
            if it["is_desktop"]:
                return (1, it["name"].lower())
            return (2, it["name"].lower())

        result.sort(key=_order)
        return result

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
