import asyncio
import importlib.util
import json
import logging
import os
import secrets
import sys
import threading
import webbrowser
from typing import NamedTuple

import uvicorn
from fastapi import FastAPI, WebSocket, WebSocketDisconnect, HTTPException, Request, Response
from fastapi.staticfiles import StaticFiles
from fastapi.responses import HTMLResponse, PlainTextResponse
from pydantic import BaseModel

from config import load_settings, save_settings, validate_and_coerce
from engine_client import NativeEngineClient
import virtual_device
from presets import (
    BUILTIN_PRESETS,
    delete_user_preset,
    PresetsUnreadableError,
    find_preset,
    get_user_presets,
    sanitize_preset_name,
    save_user_preset,
    snapshot_dsp,
)

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
logger = logging.getLogger("hushcore")

APP_VERSION = "0.0.99"
PUBLIC_API_PATHS = frozenset({"/api/health"})

def _resolve_port():
    raw = os.environ.get("HUSHCORE_PORT", "").strip()
    if not raw:
        return 8000
    try:
        port = int(raw)
    except ValueError:
        port = 0
    if not 1 <= port <= 65535:
        logger.warning("Invalid HUSHCORE_PORT %r, falling back to 8000", raw)
        return 8000
    return port

PORT = _resolve_port()
DASHBOARD_URL = f"http://127.0.0.1:{PORT}"

app = FastAPI(title="Voice Enhancement App API")

# Tests extend ALLOWED_HOSTS to admit the TestClient's "testserver" host.
ALLOWED_HOSTS = {f"127.0.0.1:{PORT}", f"localhost:{PORT}"}
if PORT == 80:
    ALLOWED_HOSTS |= {"127.0.0.1", "localhost"}  # browsers leave the default port out
ALLOWED_ORIGINS = {f"http://{host}" for host in ALLOWED_HOSTS}
AUTH_TIMEOUT_S = 5.0
WS_UNAUTHENTICATED_LIMIT = 4
WS_MAX_MESSAGE_BYTES = 64 * 1024
METRICS_INTERVAL_S = 0.03  # ~33 fps
IDLE_METRICS_INTERVAL_S = 0.2
_ws_unauthenticated = 0

def _first_header(scope, name):
    for key, value in scope["headers"]:
        if key == name:
            return value.decode("latin-1").lower()
    return None

class HostOriginGuard:
    """Rejects foreign Host headers (DNS rebinding) and foreign Origins (cross-site WebSocket)."""

    def __init__(self, asgi_app):
        self.app = asgi_app

    async def __call__(self, scope, receive, send):
        if scope["type"] not in ("http", "websocket"):
            await self.app(scope, receive, send)
            return
        host = _first_header(scope, b"host")
        origin = _first_header(scope, b"origin")
        if host not in ALLOWED_HOSTS or (origin is not None and origin not in ALLOWED_ORIGINS):
            if scope["type"] == "websocket":
                await send({"type": "websocket.close", "code": 1008})
            else:
                await PlainTextResponse("Forbidden", status_code=403)(scope, receive, send)
            return
        await self.app(scope, receive, send)

# Generate secure token
API_KEY = secrets.token_hex(16)

def _api_key_matches(provided):
    if not provided:
        return False
    return secrets.compare_digest(provided.encode("utf-8"), API_KEY.encode("utf-8"))

# API Authentication Middleware
@app.middleware("http")
async def auth_middleware(request: Request, call_next):
    path = request.url.path
    if path.startswith("/api/") and path not in PUBLIC_API_PATHS:
        if not _api_key_matches(request.headers.get("X-API-Key")):
            return Response(content="Unauthorized", status_code=401)
    response = await call_next(request)
    return response

SECURITY_HEADERS = {
    "X-Content-Type-Options": "nosniff",
    "Cross-Origin-Resource-Policy": "same-origin",
    "Referrer-Policy": "no-referrer",
}

# Added after auth_middleware, so this wraps it and the 401 responses carry the headers too.
@app.middleware("http")
async def security_headers_middleware(request: Request, call_next):
    response = await call_next(request)
    for name, value in SECURITY_HEADERS.items():
        response.headers.setdefault(name, value)
    return response

# Added last, so foreign hosts and origins are turned away before anything else looks at the request.
app.add_middleware(HostOriginGuard)

def _content_security_policy(nonce):
    # Everything the dashboard loads comes from this server; the key script is its only inline code.
    return (
        "default-src 'self'; "
        f"script-src 'self' 'nonce-{nonce}'; "
        "connect-src 'self' ws://127.0.0.1:* ws://localhost:*; "
        "img-src 'self' data:; "
        "style-src 'self'; "
        "font-src 'self'; "
        "object-src 'none'; base-uri 'none'; form-action 'self'; frame-ancestors 'none'"
    )

# Global settings and the active audio engine
settings = load_settings()

# Serializes mutations of settings and engine switches: REST, WebSocket and preset calls run
# on different threads and the DSP thread reads the same dict.
settings_lock = threading.RLock()

SAVE_FAILED = "Applied, but settings could not be written to disk. They will be lost on exit."
RESTART_FAILED = "Applied, but the audio engine could not restart with it."

class _SettingsSaver:
    """Writes settings.json, either now or shortly after the last of a series of changes.

    A moving slider sends about 20 changes a second and every write ends in an fsync.
    """

    DELAY_S = 0.5

    def __init__(self):
        self._timer = None
        self.failed = False

    def save(self):
        with settings_lock:
            if self._timer is not None:
                self._timer.cancel()
                self._timer = None
            self.failed = not save_settings(settings)
            return not self.failed

    def save_soon(self):
        with settings_lock:
            if self._timer is None:
                self._timer = threading.Timer(self.DELAY_S, self.flush)
                self._timer.daemon = True
                self._timer.start()

    def flush(self):
        """Write now if a delayed write is pending or the last one failed."""
        with settings_lock:
            if self._timer is not None or self.failed:
                self.save()

settings_saver = _SettingsSaver()

ENGINE_AUTO = "auto"
ENGINE_NATIVE = "native"
ENGINE_PYTHON = "python"
ENGINE_CHOICES = (ENGINE_AUTO, ENGINE_NATIVE, ENGINE_PYTHON)

_BACKEND_DIR = os.path.dirname(os.path.abspath(__file__))

def _native_exe_name():
    return "hushcore-engine.exe" if sys.platform == "win32" else "hushcore-engine"

def _native_candidates():
    name = _native_exe_name()
    return (
        os.path.join(_BACKEND_DIR, "bin", name),
        os.path.join(_BACKEND_DIR, os.pardir, "engine", "target", "release", name),
    )

def _resolve_engine_mode():
    raw = os.environ.get("HUSHCORE_ENGINE", "").strip().lower()
    if not raw:
        return ENGINE_AUTO
    if raw not in ENGINE_CHOICES:
        logger.warning("Invalid HUSHCORE_ENGINE %r, using auto", raw)
        return ENGINE_AUTO
    return raw

# Runtime choice set by HUSHCORE_ENGINE or POST /api/engine. Never persisted.
engine_mode = _resolve_engine_mode()
# The Python engine loads DeepFilterNet when constructed, so it is built only when used.
_python_engine = None

def _native_command():
    for candidate in _native_candidates():
        path = os.path.normpath(candidate)
        if os.path.isfile(path):
            return [path]
    return None

def _engine_name(engine):
    return getattr(engine, "engine_name", ENGINE_PYTHON)

def _hq_ai_available():
    if _python_engine is not None:
        return bool(_python_engine.df_available)
    return all(importlib.util.find_spec(name) is not None for name in ("torch", "df"))

def _desired_engine():
    if engine_mode == ENGINE_PYTHON:
        return ENGINE_PYTHON
    # VST3 hosting and HQ AI exist only in the Python engine. HQ AI has a fallback in the native
    # engine (Eco DSP), so an explicit choice of the native engine wins over it.
    if settings.get("vst_enabled"):
        return ENGINE_PYTHON
    if engine_mode == ENGINE_AUTO and settings.get("ns_mode") == "high" and _hq_ai_available():
        return ENGINE_PYTHON
    if _native_command() is None:
        if engine_mode == ENGINE_NATIVE:
            logger.warning("Native engine requested but %s was not found; using the Python engine", _native_exe_name())
        return ENGINE_PYTHON
    return ENGINE_NATIVE

class EngineUnavailableError(RuntimeError):
    """The Python engine cannot be loaded, e.g. because PortAudio is not installed."""

def _create_engine(name):
    global _python_engine
    if name == ENGINE_NATIVE:
        command = _native_command()
        if command is not None:
            return NativeEngineClient(settings, command)
        logger.warning("Native engine binary not found; using the Python engine")
    if _python_engine is None:
        try:
            # Imported on use: a missing PortAudio library must not stop the native engine.
            from audio_processor import AudioProcessor
        except Exception as e:  # sounddevice raises its own error type when PortAudio finds no sound server
            raise EngineUnavailableError(f"The Python audio engine is not available: {e}") from e
        _python_engine = AudioProcessor(settings)
    return _python_engine

def _create_initial_engine():
    try:
        return _create_engine(_desired_engine())
    except EngineUnavailableError as e:
        if _native_command() is None:
            raise
        logger.error("%s Using the native engine.", e)
        return _create_engine(ENGINE_NATIVE)

processor = _create_initial_engine()

def _switch_engine(target):
    """Make `target` the active engine, restarting it if the old engine was running. Caller holds settings_lock.

    Returns False if the new engine did not start. Raises EngineUnavailableError, leaving the
    current engine untouched, if there is no such engine.
    """
    global processor
    previous = processor
    if _engine_name(previous) == target:
        return True
    replacement = _create_engine(target)
    if replacement is previous:
        return True
    was_running = previous.running.is_set()
    if was_running:
        previous.stop()
    if _engine_name(previous) == ENGINE_NATIVE:
        previous.shutdown()
    processor = replacement
    processor.update_settings(settings)
    if _engine_name(previous) == ENGINE_PYTHON:
        # Keeps the idle Python engine's VST3 state in line with the settings.
        previous.update_settings(settings)
    logger.info("Audio engine is now %s", _engine_name(processor))
    return _start_active_engine() if was_running else True

def _reconcile_engine():
    """Switch to the engine that the current mode and settings call for. Caller holds settings_lock."""
    if _desired_engine() == ENGINE_PYTHON:
        # Whether the HQ AI model loads is known only once this engine exists. If it does not, the
        # native engine may be the better choice after all.
        _create_engine(ENGINE_PYTHON)
    return _switch_engine(_desired_engine())

def _start_active_engine():
    """Start the active engine; a native engine that cannot start hands over to Python. Caller holds settings_lock."""
    if processor.start():
        return True
    if _engine_name(processor) != ENGINE_NATIVE:
        return False
    logger.warning("Native engine failed to start; falling back to the Python engine")
    try:
        _switch_engine(ENGINE_PYTHON)
    except EngineUnavailableError as e:
        logger.error("%s", e)
        return False
    return processor.start()

def _restart_active_engine():
    if _engine_name(processor) != _desired_engine():
        # Python took over from a native engine that could not start; the change may have cured that.
        return _reconcile_engine()
    processor.stop()
    processor.update_settings(settings)
    return _start_active_engine()

def _start_engine_locked():
    _reconcile_engine()
    return _start_active_engine()

def _engine_state():
    command = _native_command()
    return {
        "active": _engine_name(processor),
        "mode": engine_mode,
        "available": [ENGINE_NATIVE, ENGINE_PYTHON] if command else [ENGINE_PYTHON],
        "native_path": command[0] if command else None,
    }

# Audio pipeline will start stopped by default. User starts it from the dashboard.
logger.info("Audio engine (%s) initialized in STOPPED state. Waiting for client to start.", _engine_name(processor))

class SettingUpdate(BaseModel):
    key: str
    value: str | int | float | bool

class PresetRequest(BaseModel):
    name: str

class EngineRequest(BaseModel):
    engine: str

class SettingResult(NamedTuple):
    ok: bool
    error: str | None = None
    warning: str | None = None  # stored and applied, but something the user should know went wrong

def apply_setting(key, value, *, persist=True, defer_save=False):
    """Validate, store and push one setting to the processor."""
    with settings_lock:
        coerced_val, error = validate_and_coerce(key, value)
        if error is not None:
            return SettingResult(False, error)

        previous_val = settings[key]
        engine_before = _desired_engine()
        settings[key] = coerced_val
        if key == "input_gain":
            settings["input_gain_review"] = False  # any choice of a gain answers the question
        try:
            started = _push_setting(key, coerced_val, previous_val, _desired_engine() != engine_before)
        except EngineUnavailableError as e:
            settings[key] = previous_val
            return SettingResult(False, str(e))

        saved = True
        if persist and defer_save:
            settings_saver.save_soon()  # a failure shows up as `save_failed` in the metrics
        elif persist:
            saved = settings_saver.save()
        warnings = ([] if started else [RESTART_FAILED]) + ([] if saved else [SAVE_FAILED])
    return SettingResult(True, warning=" ".join(warnings) or None)

def _push_setting(key, value, previous_value, needs_other_engine):
    """Apply a stored setting to the engine. Returns False if the engine did not come back. Caller holds settings_lock."""
    if needs_other_engine:
        started = _reconcile_engine()
        # Python may already be active as the fallback, and has not seen this change then.
        processor.update_settings(settings)
        return started
    if key in ("input_device", "output_device", "audio_mode") and processor.running.is_set():
        # Only a running pipeline needs new streams; a stopped one picks these up on START.
        return _restart_active_engine()
    if key in ("monitor_enabled", "monitor_device"):
        processor.settings[key] = value
        if settings["monitor_enabled"]:
            processor.start_monitoring(settings["monitor_device"])
        elif key == "monitor_enabled":
            processor.stop_monitoring()
        return True
    if key == "vst_path" and value == previous_value and hasattr(processor, "reload_vst"):
        processor.reload_vst()  # LOAD pressed again, e.g. after the file was repaired
        return True
    processor.update_settings(settings)
    return True

def _settings_snapshot():
    with settings_lock:
        return dict(settings)

@app.get("/api/health")
def health():
    return {"status": "ok", "version": APP_VERSION}

def _devices_and_virtual_device():
    """Device lists and the status of HushCore's virtual microphone, from as few enumerations as possible."""
    current = processor
    try:
        devices = dict(current.get_devices())
        if "virtual_device" in devices:
            report = devices.pop("virtual_device")  # came with the native engine's device list
        elif _engine_name(current) == ENGINE_NATIVE:
            report = current.virtual_device()
        else:
            report = None
    except Exception as e:
        logger.exception("Could not list audio devices")
        raise HTTPException(status_code=500, detail=str(e))
    if report is not None:
        return devices, virtual_device.status_from_engine(report)
    return devices, virtual_device.status_from_devices(devices)

@app.get("/api/devices")
def get_devices():
    devices, status = _devices_and_virtual_device()
    return {**devices, "virtual_device": status}

@app.get("/api/virtual-device")
def get_virtual_device():
    return _devices_and_virtual_device()[1]

@app.get("/api/settings")
def get_settings():
    return _settings_snapshot()

@app.post("/api/settings")
def update_setting(update: SettingUpdate):
    result = apply_setting(update.key, update.value)
    if not result.ok:
        raise HTTPException(status_code=400, detail=result.error)
    return {
        "status": "success",
        "settings": _settings_snapshot(),
        "warning": result.warning,
        "vst": {"loaded": processor.vst_plugin is not None, "failed": bool(processor.vst_failed)},
    }

@app.get("/api/presets")
def list_presets():
    return {"builtin": BUILTIN_PRESETS, "user": get_user_presets()}

@app.post("/api/presets/apply")
def apply_preset(body: PresetRequest):
    values = find_preset(body.name)
    if values is None:
        raise HTTPException(status_code=404, detail="Preset not found")

    warnings = []
    with settings_lock:
        for key, value in values.items():
            result = apply_setting(key, value, persist=False)
            if not result.ok:
                logger.warning("Preset value rejected: %s", result.error)
            if result.warning:
                warnings.append(result.warning)
        if not settings_saver.save():
            warnings.append(SAVE_FAILED)
    return {"status": "success", "settings": _settings_snapshot(), "warning": " ".join(warnings) or None}

def _presets_error(e):
    logger.error("Could not update user presets: %s", e)
    if isinstance(e, PresetsUnreadableError):
        detail = "user_presets.json is damaged. It was left unchanged; repair or move it, then try again."
    else:
        detail = "Could not write presets file"
    return HTTPException(status_code=500, detail=detail)

@app.post("/api/presets")
def save_preset(body: PresetRequest):
    try:
        name = sanitize_preset_name(body.name)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))

    with settings_lock:
        current = snapshot_dsp(settings)
    try:
        saved = save_user_preset(name, current)
    except OSError as e:
        raise _presets_error(e)
    return {"status": "success", "name": name, "preset": saved}

@app.delete("/api/presets/{name}")
def remove_preset(name: str):
    try:
        deleted = delete_user_preset(name)
    except OSError as e:
        raise _presets_error(e)
    if not deleted:
        raise HTTPException(status_code=404, detail="Preset not found")
    return {"status": "success"}

@app.post("/api/vst/show-editor")
def show_vst_editor():
    current = processor
    if current.vst_plugin is None:
        raise HTTPException(status_code=400, detail="No VST3 plugin loaded")
    try:
        current.show_vst_editor()
    except Exception as e:
        logger.exception("Could not open the VST3 editor")
        raise HTTPException(status_code=500, detail=f"Failed to open VST editor: {e}")
    return {"status": "success", "message": "VST editor opened"}

@app.post("/api/start")
def start_pipeline():
    with settings_lock:
        try:
            success = _start_engine_locked()
        except EngineUnavailableError as e:
            raise HTTPException(status_code=503, detail=str(e))
    if not success:
        raise HTTPException(status_code=500, detail="Failed to start audio pipeline")
    return {"status": "started"}

@app.post("/api/stop")
def stop_pipeline():
    # Without the lock this could stop an engine that is just being replaced while the new one starts.
    with settings_lock:
        processor.stop()
    return {"status": "stopped"}

@app.get("/api/engine")
def get_engine():
    return _engine_state()

@app.post("/api/engine")
def set_engine(body: EngineRequest):
    global engine_mode
    choice = body.engine.strip().lower()
    if choice not in ENGINE_CHOICES:
        raise HTTPException(status_code=400, detail="Engine must be one of: auto, native, python")
    with settings_lock:
        if choice == ENGINE_NATIVE and _native_command() is None:
            raise HTTPException(status_code=400, detail=f"Native engine binary ({_native_exe_name()}) was not found")
        previous_mode = engine_mode
        engine_mode = choice
        try:
            started = _reconcile_engine()
        except EngineUnavailableError as e:
            engine_mode = previous_mode
            raise HTTPException(status_code=503, detail=str(e))
    return {"status": "success", "warning": None if started else RESTART_FAILED, **_engine_state()}

def _json_default(obj):
    # numpy scalars and arrays from the DSP side
    if hasattr(obj, "tolist"):
        return obj.tolist()
    raise TypeError(f"Object of type {type(obj).__name__} is not JSON serializable")

def build_metrics():
    current = processor
    get_status = getattr(current, "get_status", None)
    if callable(get_status):
        status = dict(get_status())
    else:
        status = {
            "input_rms": current.input_rms,
            "output_rms": current.output_rms,
            "gate_state": current.gate_state,
            "fft_data": current.fft_data,
            "is_running": current.running.is_set(),
            "df_available": current.df_available,
            "vst_loaded": current.vst_plugin is not None,
            "vst_failed": current.vst_failed
        }
    status.setdefault("engine", _engine_name(current))
    # The Python engine has no xrun counter, ignores audio_mode and never has a notice.
    status.setdefault("xruns", getattr(current, "xruns", 0))
    status.setdefault("engine_mode", "shared")
    status.setdefault("engine_notice", None)
    status.setdefault("reconnecting", False)
    status.setdefault("reconnect_reason", None)
    status["save_failed"] = settings_saver.failed
    return status

async def _handle_ws_message(raw):
    """Apply one client message. Returns the reply for a message that carries an `id`, else None."""
    try:
        msg = json.loads(raw)
    except (TypeError, ValueError):
        logger.warning("Ignoring malformed WebSocket message")
        return None
    if not isinstance(msg, dict) or msg.get("action") != "update_setting":
        return None

    key = msg.get("key")
    try:
        result = await asyncio.to_thread(apply_setting, key, msg.get("value"), defer_save=True)
    except Exception:
        logger.exception("Failed to apply WebSocket setting %r", key)
        result = SettingResult(False, "Internal error")
    if not result.ok:
        logger.warning("Rejected WebSocket setting: %s", result.error)
    if not isinstance(msg.get("id"), int):
        return None
    return {"action": "setting_result", "id": msg["id"], "key": key, **result._asdict()}

async def _ws_authenticated(websocket: WebSocket) -> bool:
    try:
        message = await asyncio.wait_for(websocket.receive(), timeout=AUTH_TIMEOUT_S)
    except asyncio.TimeoutError:
        return False
    if message["type"] == "websocket.disconnect":
        raise WebSocketDisconnect(message.get("code") or 1005)
    text = message.get("text")
    if text is None:
        return False
    try:
        msg = json.loads(text)
    except ValueError:
        return False
    if not isinstance(msg, dict) or msg.get("action") != "auth":
        return False
    token = msg.get("token")
    return isinstance(token, str) and _api_key_matches(token)

@app.websocket("/ws")
async def websocket_endpoint(websocket: WebSocket):
    global _ws_unauthenticated
    # Accept first: browsers only expose an application close code such as 4001 or 1013 once the
    # handshake has completed. Refusing before accept surfaces as a bare HTTP 403.
    await websocket.accept()
    # Only the window before auth_ok is capped; a dashboard with several tabs open stays unaffected.
    # The check and the increment run without an await in between, so the event loop cannot interleave them.
    if _ws_unauthenticated >= WS_UNAUTHENTICATED_LIMIT:
        await websocket.close(code=1013)
        return
    _ws_unauthenticated += 1
    try:
        authenticated = await _ws_authenticated(websocket)
    except WebSocketDisconnect:
        return
    finally:
        _ws_unauthenticated -= 1
    if not authenticated:
        await websocket.close(code=4001)
        return
    await websocket.send_text(json.dumps({"action": "auth_ok"}))

    async def send_metrics():
        while True:
            metrics = build_metrics()
            try:
                await websocket.send_text(json.dumps(metrics, default=_json_default))
            except Exception:
                break
            await asyncio.sleep(METRICS_INTERVAL_S if metrics["is_running"] else IDLE_METRICS_INTERVAL_S)

    sender_task = asyncio.create_task(send_metrics())

    try:
        while True:
            message = await websocket.receive()
            if message["type"] == "websocket.disconnect":
                break
            text = message.get("text")
            if text is not None:
                reply = await _handle_ws_message(text)
                if reply is not None:
                    await websocket.send_text(json.dumps(reply))
    except (WebSocketDisconnect, RuntimeError):
        pass  # the client went away, possibly while a reply was on its way
    finally:
        sender_task.cancel()

# Serve frontend static assets (CSS, JS) if compiled
static_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "static")
assets_path = os.path.join(static_path, "assets")
if os.path.exists(assets_path):
    app.mount("/assets", StaticFiles(directory=assets_path), name="assets")
else:
    logger.warning("Frontend static assets directory not found. Please compile frontend with Vite.")

def get_injected_index(nonce):
    index_file = os.path.join(static_path, "index.html")
    if not os.path.exists(index_file):
        return "<h1>HushCore Frontend not compiled. Please run npm run build.</h1>"
    with open(index_file, "r", encoding="utf-8") as f:
        content = f.read()
    # json.dumps keeps the value a valid JS string; escaping "<" stops the
    # value from closing the script tag early.
    key_literal = json.dumps(API_KEY).replace("<", "\\u003c")
    injection = f'<script nonce="{nonce}">window.HUSHCORE_API_KEY = {key_literal};</script>'
    content = content.replace("<head>", f"<head>{injection}")
    return content

NO_STORE_HEADERS = {"Cache-Control": "no-store"}

def _html_page():
    # A fresh nonce per response: the injected key script is the only inline script the page runs.
    nonce = secrets.token_urlsafe(16)
    headers = {**NO_STORE_HEADERS, "Content-Security-Policy": _content_security_policy(nonce)}
    return HTMLResponse(content=get_injected_index(nonce), headers=headers)

@app.get("/")
def serve_home():
    return _html_page()

@app.get("/{fallback_path:path}")
def serve_spa_fallback(fallback_path: str):
    if fallback_path.startswith("assets/") or fallback_path.startswith("api/"):
        raise HTTPException(status_code=404, detail="Not Found")
    return _html_page()

EXIT_TIMEOUT_S = 6.0

def _start_server():
    """Serve in a daemon thread. Returns the thread once requests are accepted, or None if the server failed."""
    server = uvicorn.Server(uvicorn.Config(
        app, host="127.0.0.1", port=PORT, log_level="warning", ws_max_size=WS_MAX_MESSAGE_BYTES,
    ))
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    while thread.is_alive() and not server.started:
        thread.join(0.05)
    return thread if server.started else None

def _shut_down_audio():
    """Save the settings and stop the engine. Returns False if that takes longer than EXIT_TIMEOUT_S.

    A start that hangs in an audio driver, or a model that is still loading, holds the locks this
    needs. Neither may keep the app from exiting.
    """
    def clean_up():
        with settings_lock:
            settings_saver.flush()
            processor.stop()
            if _engine_name(processor) == ENGINE_NATIVE:
                processor.shutdown()

    worker = threading.Thread(target=clean_up, name="hushcore-exit", daemon=True)
    worker.start()
    worker.join(EXIT_TIMEOUT_S)
    if not worker.is_alive():
        return True
    logger.warning("The audio engine did not stop within %.0f s; exiting without waiting for it", EXIT_TIMEOUT_S)
    save_settings(dict(settings))
    return False

def create_tray_icon():
    import pystray
    from PIL import Image, ImageDraw

    def create_icon_image():
        img = Image.new("RGBA", (64, 64), (8, 8, 12, 255))
        draw = ImageDraw.Draw(img)
        # Draw outer neon cyan circle
        draw.ellipse([8, 8, 56, 56], outline=(0, 242, 254, 255), width=4)
        # Draw neon pink 'H'
        draw.rectangle([22, 18, 26, 46], fill=(255, 0, 127, 255))
        draw.rectangle([38, 18, 42, 46], fill=(255, 0, 127, 255))
        draw.rectangle([22, 30, 42, 34], fill=(255, 0, 127, 255))
        return img

    def on_open_dashboard(icon, item):
        webbrowser.open(DASHBOARD_URL)

    def on_toggle_engine(icon, item):
        with settings_lock:
            if processor.running.is_set():
                processor.stop()
            else:
                try:
                    _start_engine_locked()
                except EngineUnavailableError as e:
                    logger.error("%s", e)

    def get_engine_label(item):
        return "🛑 Stop Audio Engine" if processor.running.is_set() else "⚡ Start Audio Engine"

    def on_exit(icon, item):
        logger.info("Stopping HushCore server and exiting")
        # os._exit below skips atexit, so the engine process is shut down here.
        _shut_down_audio()
        icon.stop()
        os._exit(0)

    menu = pystray.Menu(
        pystray.MenuItem("🌐 Open Dashboard", on_open_dashboard),
        pystray.MenuItem(get_engine_label, on_toggle_engine),
        pystray.MenuItem("Exit", on_exit)
    )

    icon = pystray.Icon("HushCore", create_icon_image(), "HushCore Voice Processor", menu)
    return icon

if __name__ == "__main__":
    # Ensure static directory exists
    os.makedirs(static_path, exist_ok=True)

    logger.info("HushCore backend - system tray initializer")
    logger.info("Dashboard address: %s", DASHBOARD_URL)

    server_thread = _start_server()
    if server_thread is None:
        logger.error(
            "Could not listen on port %d. If HushCore is already running, open %s; "
            "otherwise set HUSHCORE_PORT to a free port.", PORT, DASHBOARD_URL,
        )
        sys.exit(1)

    if os.environ.get("HUSHCORE_NO_BROWSER") != "1":
        # In a thread: a console browser would block until it is closed.
        threading.Thread(target=webbrowser.open, args=(DASHBOARD_URL,), daemon=True).start()

    # The tray is a convenience: without pystray or a desktop the dashboard keeps working headless.
    try:
        tray_icon = create_tray_icon()
    except Exception as exc:
        logger.warning("System tray unavailable (%s); running without it. Press Ctrl+C to exit.", exc)
        tray_icon = None

    try:
        if tray_icon is not None:
            tray_icon.run()  # blocks the main thread until Exit is chosen
        else:
            server_thread.join()
    except KeyboardInterrupt:
        pass
    finally:
        if not _shut_down_audio():
            os._exit(0)  # a normal exit would wait for the thread that hangs
