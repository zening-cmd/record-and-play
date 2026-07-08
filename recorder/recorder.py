"""
Desktop-wide action recorder (Component 1 of a demonstration-learning system).

Start recording with F9 (or Ctrl+Alt+R), perform a task anywhere on the
desktop, then stop with F10 (or Ctrl+Alt+S). A structured recording folder is
written under recordings/demo_<timestamp>/ containing meta.json, steps.jsonl
and a screenshots/ directory (one PNG per recorded step).

Architecture: pynput's mouse/keyboard listeners are Windows low-level hooks
(WH_MOUSE_LL / WH_KEYBOARD_LL) that the OS calls SYNCHRONOUSLY on the hook
thread -- a slow callback stalls ALL system input, not just this app. So the
callbacks in this file (_on_click/_on_scroll/_on_press/_on_release) do only a
recording-state check plus a queue.put() of raw primitives and return in
microseconds. All heavy work (screenshot, UIA lookup, window/app lookup,
type-buffer aggregation, double-click collapsing, file I/O) happens on a
single persistent consumer thread (Recorder._worker_loop) that drains the
queue in order. See the "Recorder" section below for details.

Run:  python recorder.py
Or:   DesktopRecorder.exe (PyInstaller-frozen build)
"""

import json
import os
import platform
import queue
import sys
import threading
import time
import traceback
import tkinter as tk
import tkinter.font as tkfont
from datetime import datetime
from pathlib import Path

import psutil
import win32api
import win32gui
import win32process
from PIL import Image, ImageTk
from pynput import keyboard, mouse

import mss

# The default Windows console codepage (e.g. cp1252) can't encode the
# banner glyphs ("●"/"■") below and would raise UnicodeEncodeError on
# print(). Force UTF-8 console I/O up front so this works in cmd.exe,
# PowerShell, and the frozen .exe alike.
if sys.platform == "win32":
    try:
        import ctypes
        ctypes.windll.kernel32.SetConsoleOutputCP(65001)
    except Exception:
        pass
    for _stream_name in ("stdout", "stderr"):
        _stream = getattr(sys, _stream_name, None)
        if _stream is not None and hasattr(_stream, "reconfigure"):
            try:
                _stream.reconfigure(encoding="utf-8", errors="replace")
            except Exception:
                pass

try:
    import comtypes.client
    # uiautomation lazily calls comtypes.client.GetModule(), which by default
    # generates and caches a wrapper .py file on disk under comtypes/gen.
    # That directory isn't writable inside a PyInstaller onefile bundle, so
    # keep the generated wrapper in memory instead.
    comtypes.client.gen_dir = None
except Exception:
    pass

try:
    import uiautomation as auto
except Exception:
    auto = None

if auto is not None:
    try:
        # Keep UIA's own internal search timeout short so a bad lookup can't
        # stall the calling thread for long even before our own timeout kicks in.
        auto.SetGlobalSearchTimeout(0.3)
    except Exception:
        pass


# --------------------------------------------------------------------------
# Config
# --------------------------------------------------------------------------

# F9 / F10 are the primary, documented hotkeys (single-key, no modifiers to
# get flaky). Ctrl+Alt+R / Ctrl+Alt+S are kept as a secondary combo.
START_HOTKEYS = ("<f9>", "<ctrl>+<alt>+r")
STOP_HOTKEYS = ("<f10>", "<ctrl>+<alt>+s")
DOUBLE_CLICK_SECONDS = 0.4
DOUBLE_CLICK_PIXELS = 5
TYPE_IDLE_FLUSH_SECONDS = 1.0
UIA_LOOKUP_TIMEOUT = 0.3
MAX_SCREENSHOT_EDGE = 1600
STOP_DRAIN_TIMEOUT_SECONDS = 5.0


def get_base_dir():
    """Directory recordings are saved under. When frozen by PyInstaller,
    sys.executable is the .exe path and __file__ is unreliable, so recordings
    should be anchored next to the .exe instead."""
    if getattr(sys, "frozen", False):
        return Path(os.path.dirname(sys.executable))
    return Path(os.path.dirname(os.path.abspath(__file__)))


BASE_DIR = get_base_dir()


def resource_path(*parts):
    """Locate a bundled asset (e.g. under assets/) both when run from source
    and when frozen by PyInstaller. Frozen onefile builds unpack data files
    to a temp dir at sys._MEIPASS, not next to the exe."""
    if getattr(sys, "frozen", False):
        base = Path(getattr(sys, "_MEIPASS", os.path.dirname(sys.executable)))
    else:
        base = Path(os.path.dirname(os.path.abspath(__file__)))
    return base.joinpath(*parts)

MOD_KEYS = {
    keyboard.Key.ctrl_l: "ctrl",
    keyboard.Key.ctrl_r: "ctrl",
    keyboard.Key.alt_l: "alt",
    keyboard.Key.alt_r: "alt",
    keyboard.Key.alt_gr: "alt",
    keyboard.Key.shift: "shift",
    keyboard.Key.shift_r: "shift",
    keyboard.Key.cmd: "win",
    keyboard.Key.cmd_r: "win",
}

SPECIAL_KEY_NAMES = {
    keyboard.Key.enter: "Enter",
    keyboard.Key.tab: "Tab",
    keyboard.Key.esc: "Escape",
    keyboard.Key.backspace: "Backspace",
    keyboard.Key.delete: "Delete",
    keyboard.Key.up: "Up",
    keyboard.Key.down: "Down",
    keyboard.Key.left: "Left",
    keyboard.Key.right: "Right",
    keyboard.Key.home: "Home",
    keyboard.Key.end: "End",
    keyboard.Key.page_up: "PageUp",
    keyboard.Key.page_down: "PageDown",
    keyboard.Key.caps_lock: "CapsLock",
    keyboard.Key.space: "Space",
    keyboard.Key.insert: "Insert",
    keyboard.Key.menu: "Menu",
    keyboard.Key.num_lock: "NumLock",
    keyboard.Key.scroll_lock: "ScrollLock",
    keyboard.Key.pause: "Pause",
    keyboard.Key.print_screen: "PrintScreen",
}

# Hotkey combos handled by pynput's GlobalHotKeys; never write them into
# steps.jsonl even if our own keyboard hook also observes the keystrokes.
IGNORED_COMBOS = {"Ctrl+Alt+R", "Ctrl+Alt+S", "F9", "F10"}

DEBUG_LOG_PATH = BASE_DIR / "recorder_debug.log"


def log(msg):
    # The --windowed build has no console (sys.stdout may be None or a
    # devnull-like stream), so this is best-effort only; recorder_debug.log
    # is the reliable channel for anything that matters (see debug_log()).
    try:
        if sys.stdout is not None:
            print(msg, flush=True)
    except Exception:
        pass


def debug_log(msg):
    """Append a timestamped line to recorder_debug.log next to the exe. This
    is the primary error-visibility channel for the windowed (console-less)
    build."""
    try:
        with open(DEBUG_LOG_PATH, "a", encoding="utf-8") as f:
            f.write(f"[{datetime.now().isoformat()}] {msg}\n")
    except Exception:
        pass


def warn(msg):
    log(f"[warn] {msg}")
    debug_log(f"[warn] {msg}")


def install_excepthook():
    def _hook(exc_type, exc_value, exc_tb):
        debug_log("UNCAUGHT EXCEPTION:\n" + "".join(traceback.format_exception(exc_type, exc_value, exc_tb)))
    sys.excepthook = _hook


def banner(text):
    bar = "=" * 16
    log(f"{bar} {text} {bar}")


def format_step_line(step):
    """One readable console line per captured step, e.g.:
    [  1] click    "Submit" (Button)  @ 812,344        [chrome.exe]
    [  2] type     "hello world"                        [Notepad]
    [  3] key      Enter
    [  4] scroll   dy=-3  @ 812,344                      [chrome.exe]
    """
    seq = step["seq"]
    label = step["type"].ljust(8)
    parts = []

    if step["type"] in ("click", "double_click"):
        elem = step.get("element")
        if elem and (elem.get("name") or elem.get("control")):
            parts.append(f'"{elem.get("name") or ""}" ({elem.get("control") or "?"})')
        parts.append(f'@ {step["x"]},{step["y"]}')
        if step.get("button") and step["button"] != "left":
            parts.append(f'[{step["button"]}]')
    elif step["type"] == "scroll":
        dx, dy = step.get("dx") or 0, step.get("dy") or 0
        if dx:
            parts.append(f"dx={dx}")
        if dy:
            parts.append(f"dy={dy}")
        parts.append(f'@ {step["x"]},{step["y"]}')
    elif step["type"] == "type":
        text = step.get("text") or ""
        if len(text) > 60:
            text = text[:57] + "..."
        parts.append(f'"{text}"')
    elif step["type"] == "key":
        parts.append(step.get("key") or "")

    detail = "  ".join(p for p in parts if p)
    line = f"[{seq:3d}] {label} {detail}"
    app = step.get("app")
    if app:
        line = f"{line:<58} [{app}]"
    return line


# --------------------------------------------------------------------------
# Helpers: active window / process, UIA element lookup
# --------------------------------------------------------------------------

def get_window_info():
    """Return (exe_name, window_title) for the foreground window, best-effort."""
    try:
        hwnd = win32gui.GetForegroundWindow()
        if not hwnd:
            return None, None
        title = win32gui.GetWindowText(hwnd) or None
        _, pid = win32process.GetWindowThreadProcessId(hwnd)
        exe = None
        try:
            exe = psutil.Process(pid).name()
        except Exception:
            exe = None
        return exe, title
    except Exception:
        return None, None


def key_display_name(key):
    """Human readable name for a pynput key (used for special keys / combos)."""
    if isinstance(key, keyboard.KeyCode):
        if key.char:
            code = ord(key.char)
            if 1 <= code <= 26:
                # Ctrl+<letter> yields control codes 0x01-0x1A.
                return chr(code + 96).upper()
            if key.char.isprintable():
                return key.char.upper()
        if key.vk:
            try:
                c = win32api.MapVirtualKey(key.vk, 2)  # MAPVK_VK_TO_CHAR
                if c:
                    ch = chr(c & 0xFFFF)
                    if ch.isprintable() and ch.strip():
                        return ch.upper()
            except Exception:
                pass
            return f"VK{key.vk}"
        return "Unknown"

    if key in SPECIAL_KEY_NAMES:
        return SPECIAL_KEY_NAMES[key]
    name = getattr(key, "name", None)
    if name:
        return "".join(part.capitalize() for part in name.split("_"))
    return str(key)


def normalize_button(button):
    name = getattr(button, "name", str(button))
    return {"left": "left", "right": "right", "middle": "middle"}.get(name, name)


# --------------------------------------------------------------------------
# Recorder
# --------------------------------------------------------------------------
#
# Producer/consumer split:
#   - Producers: _on_click/_on_scroll/_on_press/_on_release, called
#     synchronously by pynput on the OS's low-level hook thread. Each does a
#     recording-state check and, if recording, pushes a small dict of raw
#     primitives (coordinates, button/key objects, a monotonic timestamp)
#     onto self._raw_queue, then returns. No screenshot, no UIA, no file
#     I/O, no aggregation logic -- those would all stall system-wide input.
#   - Consumer: a single persistent worker thread (_worker_loop) drains
#     self._raw_queue in FIFO order (so ordering/seq numbering is
#     unaffected by the async handoff) and does everything else: double-
#     click collapsing, type-buffer aggregation, window/app + UIA lookups,
#     screenshots, and steps.jsonl writes. Because only this one thread ever
#     touches _pending_click/_type_buffer/_mods/_seq/_steps_file, none of
#     that state needs its own lock any more (single-writer).
#   - stop() stops the OS listeners (so no new raw events can appear), then
#     enqueues a "stop" sentinel and blocks (on the caller's thread -- the
#     GUI or a hotkey-dispatch thread, never a low-level hook thread) until
#     the worker has drained everything queued ahead of it, flushed the
#     pending click/type buffer, and written meta.json.


class Recorder:
    def __init__(self):
        self._state_lock = threading.Lock()
        self._recording = False

        self._session_dir = None
        self._screenshots_dir = None
        self._steps_file = None
        self._seq = 0
        self._start_monotonic = 0.0
        self._started_at = None

        # Owned exclusively by the worker thread from here down -- no lock
        # needed since there is only ever one writer/reader.
        self._type_buffer = ""
        self._last_key_time = 0.0
        self._mods = set()
        self._pending_click = None

        self._mouse_listener = None
        self._keyboard_listener = None

        self._raw_queue = queue.Queue()
        self._stop_done_event = threading.Event()
        self._worker_thread = threading.Thread(target=self._worker_loop, daemon=True)
        self._worker_thread.start()

        # UIA lookups get their own single, persistent, dedicated thread
        # rather than a fresh thread per lookup. auto.ControlFromPoint() has
        # no built-in timeout and can hang on a slow/broken UIA provider, so
        # timeboxing is still needed -- but here it's done by having the
        # *caller* (the main worker thread) wait on a per-request
        # threading.Event with a timeout, rather than by spawning-and-
        # abandoning a new OS thread per lookup. This also means COM only
        # ever needs to be initialized ONCE, on this one thread, instead of
        # once per lookup: uiautomation's IUIAutomation COM object is an STA
        # object bound to whichever thread creates it, and calling into it
        # from OTHER threads without a message pump on the owning thread was
        # empirically unreliable (intermittent "CoInitialize has not been
        # called" failures under load) -- routing every lookup through the
        # single thread that owns the apartment avoids that entirely.
        self._uia_request_queue = queue.Queue()
        self._uia_thread = threading.Thread(target=self._uia_loop, daemon=True)
        self._uia_thread.start()

        # Optional callback: on_event(event_type, payload_dict). Invoked from
        # the worker thread (for "started"/"step"/"stopped") -- callers that
        # touch a GUI toolkit from here MUST hop back to the GUI thread
        # themselves (e.g. by only doing a thread-safe queue.put() in here).
        self.on_event = None

    def _notify(self, event_type, payload=None):
        if self.on_event is None:
            return
        try:
            self.on_event(event_type, payload or {})
        except Exception as e:
            debug_log(f"on_event callback failed: {e}")

    # -- lifecycle ---------------------------------------------------------

    def is_recording(self):
        return self._recording

    def start(self):
        with self._state_lock:
            if self._recording:
                log("Already recording.")
                return
            self._recording = True

        now = datetime.now()
        self._session_dir = BASE_DIR / "recordings" / f"demo_{now.strftime('%Y-%m-%d_%H%M%S')}"
        self._screenshots_dir = self._session_dir / "screenshots"
        self._screenshots_dir.mkdir(parents=True, exist_ok=True)

        self._seq = 0
        self._start_monotonic = time.monotonic()
        self._started_at = now.isoformat()

        # Safe to reset directly (not through the queue): the worker is
        # guaranteed idle here because stop() only returns once it has
        # fully drained and finalized the previous session, if any.
        self._type_buffer = ""
        self._last_key_time = time.monotonic()
        self._mods = set()
        self._pending_click = None

        self._steps_file = open(self._session_dir / "steps.jsonl", "a", encoding="utf-8")

        self._mouse_listener = mouse.Listener(on_click=self._on_click, on_scroll=self._on_scroll)
        self._mouse_listener.start()
        self._keyboard_listener = keyboard.Listener(on_press=self._on_press, on_release=self._on_release)
        self._keyboard_listener.start()

        banner("● RECORDING STARTED")
        log(f"Saving to: {self._session_dir}")
        log("Perform your task now. Every captured action is echoed below.")
        log("Press F10 (or Ctrl+Alt+S) to stop.\n")
        self._notify("started", {"session_dir": str(self._session_dir)})

    def stop(self):
        with self._state_lock:
            if not self._recording:
                log("Not recording.")
                return
            self._recording = False

        # Stop the OS hooks first so no new raw events can be produced, then
        # hand off to the worker for the actual flush/finalize -- this
        # method runs on the GUI thread or a hotkey-dispatch thread, never a
        # low-level input hook, so blocking here briefly is fine.
        for listener in (self._mouse_listener, self._keyboard_listener):
            try:
                if listener:
                    listener.stop()
            except Exception as e:
                warn(f"error stopping listener: {e}")

        self._stop_done_event.clear()
        self._raw_queue.put({"kind": "stop"})
        if not self._stop_done_event.wait(timeout=STOP_DRAIN_TIMEOUT_SECONDS):
            warn("timed out waiting for the worker thread to finish finalizing the recording")

    def shutdown(self, timeout=2.0):
        """Full app-exit cleanup: stop an active recording, then tear down
        the persistent worker and UIA threads (so
        UninitializeUIAutomationInCurrentThread actually runs instead of the
        threads just dying with the process)."""
        if self.is_recording():
            self.stop()
        self._raw_queue.put({"kind": "shutdown"})
        if self._worker_thread.is_alive():
            self._worker_thread.join(timeout)
        self._uia_request_queue.put(None)
        if self._uia_thread.is_alive():
            self._uia_thread.join(timeout)

    def _write_meta(self, started_at, stopped_at, step_count):
        screen_width = screen_height = None
        monitor_count = None
        try:
            with mss.mss() as sct:
                mon = sct.monitors[0]
                screen_width, screen_height = mon["width"], mon["height"]
                monitor_count = len(sct.monitors) - 1
        except Exception as e:
            warn(f"could not read monitor geometry: {e}")

        meta = {
            "os": platform.platform(),
            "screen_width": screen_width,
            "screen_height": screen_height,
            "monitor_count": monitor_count,
            "started_at": started_at,
            "stopped_at": stopped_at,
            "step_count": step_count,
            "python_version": platform.python_version(),
        }
        try:
            with open(self._session_dir / "meta.json", "w", encoding="utf-8") as f:
                json.dump(meta, f, indent=2)
        except Exception as e:
            warn(f"failed to write meta.json: {e}")

    # -- worker thread (consumer) --------------------------------------

    def _worker_loop(self):
        while True:
            timeout = self._next_wake_timeout()
            try:
                raw = self._raw_queue.get(timeout=timeout) if timeout is not None else self._raw_queue.get()
            except queue.Empty:
                self._check_timeouts()
                continue

            kind = raw.get("kind")
            try:
                if kind == "shutdown":
                    break
                elif kind == "stop":
                    self._finalize_stop()
                elif kind == "click":
                    self._process_click(raw)
                elif kind == "scroll":
                    self._process_scroll(raw)
                elif kind == "key_press":
                    self._process_key_press(raw)
                elif kind == "key_release":
                    self._process_key_release(raw)
            except Exception as e:
                warn(f"worker failed processing '{kind}' event: {e}")

    def _uia_loop(self):
        """Dedicated thread that owns the UIA/COM apartment for the whole
        process lifetime. Initializes COM exactly once, then serves lookup
        requests one at a time from _uia_request_queue -- see the comment
        in __init__ for why lookups are routed through a single persistent
        thread instead of spawned per-call."""
        uia_initialized = False
        if auto is not None:
            try:
                auto.InitializeUIAutomationInCurrentThread()
                uia_initialized = True
            except Exception as e:
                debug_log(f"UIA thread: CoInitialize failed: {e}")

        while True:
            req = self._uia_request_queue.get()
            if req is None:
                break
            x, y, response_event, response_box = req
            try:
                ctrl = auto.ControlFromPoint(x, y) if auto is not None else None
                if ctrl is not None:
                    response_box["value"] = {
                        "name": (ctrl.Name or None),
                        "control": (ctrl.ControlTypeName or None),
                    }
            except Exception as e:
                debug_log(f"UIA lookup failed at ({x},{y}): {e}")
            finally:
                response_event.set()

        if uia_initialized:
            try:
                auto.UninitializeUIAutomationInCurrentThread()
            except Exception:
                pass

    def _get_element_info(self, x, y, timeout=UIA_LOOKUP_TIMEOUT):
        """Best-effort UIA lookup of the control under (x, y), called from
        the main worker thread. Time-boxed: if the dedicated UIA thread
        doesn't answer within `timeout` (e.g. it's stuck on a slow/broken
        provider from a previous request), this gives up and returns None
        rather than blocking step processing -- the UIA thread keeps running
        the stuck call in the background and will pick up the next request
        whenever it's free."""
        if auto is None:
            return None
        response_event = threading.Event()
        response_box = {}
        self._uia_request_queue.put((x, y, response_event, response_box))
        if response_event.wait(timeout):
            return response_box.get("value")
        return None

    def _next_wake_timeout(self):
        """How long the worker should block on the queue before it needs to
        wake up on its own to check a pending double-click / type-idle
        deadline. None means block indefinitely (nothing pending)."""
        now = time.monotonic()
        deadlines = []
        if self._pending_click is not None:
            deadlines.append(max(0.0, DOUBLE_CLICK_SECONDS - (now - self._pending_click["time"])))
        if self._type_buffer:
            deadlines.append(max(0.0, TYPE_IDLE_FLUSH_SECONDS - (now - self._last_key_time)))
        return min(deadlines) if deadlines else None

    def _check_timeouts(self):
        now = time.monotonic()
        if self._pending_click is not None and (now - self._pending_click["time"]) >= DOUBLE_CLICK_SECONDS:
            p = self._pending_click
            self._pending_click = None
            self._emit("click", x=p["x"], y=p["y"], button=p["button"], capture_element=True)
        if self._type_buffer and (now - self._last_key_time) >= TYPE_IDLE_FLUSH_SECONDS:
            self._flush_type_buffer()

    def _finalize_stop(self):
        # Flush anything still pending so we don't lose the last action.
        if self._pending_click is not None:
            p = self._pending_click
            self._pending_click = None
            self._emit("click", x=p["x"], y=p["y"], button=p["button"], capture_element=True)
        self._flush_type_buffer()

        stopped_at = datetime.now().isoformat()
        step_count = self._seq

        try:
            self._steps_file.close()
        except Exception:
            pass

        self._write_meta(self._started_at, stopped_at, step_count)

        log("")
        saved_path = str(self._session_dir.resolve())
        banner(f"■ RECORDING STOPPED — {step_count} steps saved to {saved_path}")
        log("Press F9 (or Ctrl+Alt+R) to start a new recording, or Ctrl+C here to exit.\n")
        self._notify("stopped", {"step_count": step_count, "path": saved_path})

        self._stop_done_event.set()

    # -- step emission (worker thread only) ---------------------------------

    def _take_screenshot(self, path):
        try:
            with mss.mss() as sct:
                mon = sct.monitors[0]
                shot = sct.grab(mon)
                img = Image.frombytes("RGB", (shot.width, shot.height), shot.rgb)
            img.thumbnail((MAX_SCREENSHOT_EDGE, MAX_SCREENSHOT_EDGE), Image.LANCZOS)
            img.save(str(path), "PNG")
            return True
        except Exception as e:
            warn(f"screenshot failed: {e}")
            return False

    def _emit(self, step_type, x=None, y=None, button=None, dx=None, dy=None,
              text=None, key=None, capture_element=False):
        self._seq += 1
        seq = self._seq
        ts = round(time.monotonic() - self._start_monotonic, 3)

        screenshot_name = f"{seq:04d}.png"
        screenshot_rel = f"screenshots/{screenshot_name}"
        screenshot_path = self._screenshots_dir / screenshot_name

        # Screenshot first so the image is faithful to the action moment;
        # slower lookups happen afterwards. This now runs a few ms after the
        # real action (queue latency), which is fine -- what must never
        # happen is blocking the input hook itself.
        ok = self._take_screenshot(screenshot_path)

        app, window = get_window_info()
        element = None
        if capture_element and x is not None and y is not None:
            element = self._get_element_info(x, y)

        step = {
            "seq": seq,
            "ts": ts,
            "type": step_type,
            "x": x,
            "y": y,
            "button": button,
            "dx": dx,
            "dy": dy,
            "text": text,
            "key": key,
            "app": app,
            "window": window,
            "element": element,
            "screenshot": screenshot_rel if ok else None,
        }
        try:
            self._steps_file.write(json.dumps(step, ensure_ascii=False) + "\n")
            self._steps_file.flush()
            os.fsync(self._steps_file.fileno())
        except Exception as e:
            warn(f"failed to write step: {e}")

        log(format_step_line(step))
        self._notify("step", {"seq": seq, "type": step_type})

    # -- type buffer (worker thread only) --------------------------------

    def _flush_type_buffer(self):
        text = self._type_buffer
        self._type_buffer = ""
        if text:
            self._emit("type", text=text)

    # -- raw-event processing (worker thread only) -----------------------

    def _process_click(self, raw):
        if not raw["pressed"]:
            return
        x, y, t = raw["x"], raw["y"], raw["t"]
        btn = normalize_button(raw["button"])

        self._flush_type_buffer()

        p = self._pending_click
        if (p and p["button"] == btn
                and abs(x - p["x"]) <= DOUBLE_CLICK_PIXELS
                and abs(y - p["y"]) <= DOUBLE_CLICK_PIXELS
                and (t - p["time"]) <= DOUBLE_CLICK_SECONDS):
            self._pending_click = None
            self._emit("double_click", x=x, y=y, button=btn, capture_element=True)
        else:
            if p:
                self._pending_click = None
                self._emit("click", x=p["x"], y=p["y"], button=p["button"], capture_element=True)
            self._pending_click = {"button": btn, "x": x, "y": y, "time": t}

    def _process_scroll(self, raw):
        self._flush_type_buffer()
        self._emit("scroll", x=raw["x"], y=raw["y"], dx=raw["dx"], dy=raw["dy"])

    def _process_key_press(self, raw):
        key, t = raw["key"], raw["t"]

        if key in MOD_KEYS:
            self._mods.add(MOD_KEYS[key])
            return

        blocking_mods = self._mods & {"ctrl", "alt", "win"}

        if not blocking_mods and isinstance(key, keyboard.KeyCode) and key.char and key.char.isprintable():
            self._type_buffer += key.char
            self._last_key_time = t
            return

        if not blocking_mods and key == keyboard.Key.space:
            self._type_buffer += " "
            self._last_key_time = t
            return

        # Special key or modifier combo -> flush pending text, emit "key" step.
        name = key_display_name(key)
        parts = []
        if "ctrl" in self._mods:
            parts.append("Ctrl")
        if "alt" in self._mods:
            parts.append("Alt")
        if "win" in self._mods:
            parts.append("Win")
        if "shift" in self._mods:
            parts.append("Shift")
        parts.append(name)
        combo = "+".join(parts)

        if combo in IGNORED_COMBOS:
            return

        self._flush_type_buffer()
        self._emit("key", key=combo)

    def _process_key_release(self, raw):
        key = raw["key"]
        if key in MOD_KEYS:
            self._mods.discard(MOD_KEYS[key])

    # -- mouse/keyboard callbacks (producers -- pynput hook thread) --------
    #
    # These run SYNCHRONOUSLY on the OS's low-level hook thread. Each does a
    # cheap state check plus one dict + one queue.put(); nothing else.

    def _on_click(self, x, y, button, pressed):
        if not self._recording:
            return
        self._raw_queue.put({"kind": "click", "x": x, "y": y, "button": button,
                              "pressed": pressed, "t": time.monotonic()})

    def _on_scroll(self, x, y, dx, dy):
        if not self._recording:
            return
        self._raw_queue.put({"kind": "scroll", "x": x, "y": y, "dx": dx, "dy": dy,
                              "t": time.monotonic()})

    def _on_press(self, key):
        if not self._recording:
            return
        self._raw_queue.put({"kind": "key_press", "key": key, "t": time.monotonic()})

    def _on_release(self, key):
        if not self._recording:
            return
        self._raw_queue.put({"kind": "key_release", "key": key, "t": time.monotonic()})


# --------------------------------------------------------------------------
# GUI
# --------------------------------------------------------------------------

WINDOW_WIDTH = 400
WINDOW_HEIGHT = 380

# Design system extracted from https://www.sai.work/ -- see the styling
# notes on PillButton/RecorderGUI below. None of this affects recording
# behavior; it only controls widget colors/fonts/layout.
COLOR_BG = "#F9FAF5"           # window background (warm cream)
COLOR_CARD_BG = "#F5F6F1"      # panel background
COLOR_SURFACE = "#FFFFFF"      # inner surfaces (e.g. the path field)
COLOR_BORDER = "#E6E7E1"       # subtle 1px borders
COLOR_TEXT_PRIMARY = "#1A1A1E"
COLOR_TEXT_SECONDARY = "#6B6B70"
COLOR_BRAND_GREEN = "#16D342"
COLOR_BRAND_GREEN_HOVER = "#12B538"
COLOR_STOP_DARK = "#0C0C0C"
COLOR_STOP_DARK_HOVER = "#2A2A2A"
COLOR_DOT_IDLE = "#B8B9B4"
COLOR_DOT_RECORDING = "#16D342"

FONT_FALLBACKS = ("Manrope", "Segoe UI", "Helvetica")


def pick_font_family():
    """Return the first available font from FONT_FALLBACKS. Requires a Tk
    root to already exist (tkinter.font needs one), so this is called from
    RecorderGUI.__init__, not at import time."""
    try:
        available = set(tkfont.families())
    except Exception:
        return "Segoe UI"
    for candidate in FONT_FALLBACKS:
        if candidate in available:
            return candidate
    return "Segoe UI"


class PillButton(tk.Canvas):
    """A fully rounded ("pill") button, since native tk.Button can't render
    rounded corners. Exposes the same .config(state="normal"/"disabled")
    surface a tk.Button would, so callers don't need to know it's a Canvas
    underneath -- click handling and enable/disable behavior work the same
    way; only the rendering is custom."""

    def __init__(self, parent, text, command, bg, hover_bg, fg,
                 width=180, height=42, font=None, disabled_bg="#D9DAD4",
                 disabled_fg="#9A9B95"):
        super().__init__(parent, width=width, height=height,
                          highlightthickness=0, bg=parent["bg"])
        self._command = command
        self._text = text
        self._bg = bg
        self._hover_bg = hover_bg
        self._fg = fg
        self._disabled_bg = disabled_bg
        self._disabled_fg = disabled_fg
        self._font = font
        self._width = width
        self._height = height
        self._state = "normal"
        self._hovering = False

        self.bind("<Button-1>", self._on_click)
        self.bind("<Enter>", self._on_enter)
        self.bind("<Leave>", self._on_leave)

        self._redraw()

    def _round_rect_points(self, x1, y1, x2, y2, r):
        return [
            x1 + r, y1, x2 - r, y1, x2, y1, x2, y1 + r,
            x2, y2 - r, x2, y2, x2 - r, y2, x1 + r, y2,
            x1, y2, x1, y2 - r, x1, y1 + r, x1, y1,
        ]

    def _redraw(self):
        self.delete("all")
        if self._state == "disabled":
            fill, text_fill = self._disabled_bg, self._disabled_fg
        elif self._hovering:
            fill, text_fill = self._hover_bg, self._fg
        else:
            fill, text_fill = self._bg, self._fg
        r = self._height / 2
        pts = self._round_rect_points(1, 1, self._width - 1, self._height - 1, r)
        self.create_polygon(pts, smooth=True, fill=fill, outline=fill)
        self.create_text(self._width / 2, self._height / 2, text=self._text,
                          fill=text_fill, font=self._font)

    def _on_click(self, _event):
        if self._state == "normal" and self._command:
            self._command()

    def _on_enter(self, _event):
        self._hovering = True
        self._redraw()

    def _on_leave(self, _event):
        self._hovering = False
        self._redraw()

    def config(self, **kwargs):
        changed = False
        if "state" in kwargs:
            self._state = kwargs.pop("state")
            changed = True
        if "text" in kwargs:
            self._text = kwargs.pop("text")
            changed = True
        if changed:
            self._redraw()
        if kwargs:
            super().config(**kwargs)

    configure = config


class RecorderGUI:
    """Always-on-top control window. recorder.on_event() is invoked from
    the Recorder's worker thread; it only ever does a thread-safe
    queue.put() here. All actual widget updates happen in _poll_queue(),
    which runs on the Tk main thread via root.after() -- this is the only
    thread allowed to touch widgets."""

    def __init__(self, recorder, hotkeys):
        self.recorder = recorder
        self.hotkeys = hotkeys
        self._queue = queue.Queue()
        recorder.on_event = self._on_event

        self.root = tk.Tk()
        self.root.title("Sai Recorder")
        self.root.configure(bg=COLOR_BG)
        self.root.attributes("-topmost", True)
        self.root.resizable(False, False)

        self.font_family = pick_font_family()

        try:
            icon_path = resource_path("assets", "sai_logo.ico")
            if icon_path.exists():
                self.root.iconbitmap(str(icon_path))
        except Exception as e:
            debug_log(f"failed to set window icon: {e}")

        self._logo_image = None
        try:
            logo_path = resource_path("assets", "sai_logo.png")
            img = Image.open(logo_path).convert("RGBA")
            img.thumbnail((56, 56), Image.LANCZOS)
            self._logo_image = ImageTk.PhotoImage(img)
        except Exception as e:
            debug_log(f"failed to load logo image: {e}")

        screen_w = self.root.winfo_screenwidth()
        x = max(0, screen_w - WINDOW_WIDTH - 20)
        y = 20
        self.root.geometry(f"{WINDOW_WIDTH}x{WINDOW_HEIGHT}+{x}+{y}")
        self.root.protocol("WM_DELETE_WINDOW", self._on_close)
        self.root.report_callback_exception = self._report_callback_exception

        self._build_widgets()
        self._set_state_idle()

        self.root.after(100, self._poll_queue)

    # -- widget construction ------------------------------------------------

    def _build_widgets(self):
        outer = tk.Frame(self.root, bg=COLOR_BG)
        outer.pack(fill="both", expand=True, padx=22, pady=20)

        # Header: logo + title
        header = tk.Frame(outer, bg=COLOR_BG)
        header.pack(fill="x", pady=(0, 16))
        header_inner = tk.Frame(header, bg=COLOR_BG)
        header_inner.pack(anchor="center")
        if self._logo_image is not None:
            tk.Label(header_inner, image=self._logo_image, bg=COLOR_BG).pack(side="left", padx=(0, 10))
        tk.Label(
            header_inner, text="Sai Recorder", font=(self.font_family, 17, "bold"),
            fg=COLOR_TEXT_PRIMARY, bg=COLOR_BG,
        ).pack(side="left")

        # Status row: dot + status text
        status_row = tk.Frame(outer, bg=COLOR_BG)
        status_row.pack(pady=(0, 4))
        self._status_dot_canvas = tk.Canvas(status_row, width=14, height=14, bg=COLOR_BG, highlightthickness=0)
        self._status_dot_canvas.pack(side="left", padx=(0, 8))
        self._status_dot_id = self._status_dot_canvas.create_oval(2, 2, 12, 12, fill=COLOR_DOT_IDLE, outline="")

        self.status_var = tk.StringVar()
        self.status_label = tk.Label(
            status_row, textvariable=self.status_var, font=(self.font_family, 13, "bold"),
            bg=COLOR_BG, fg=COLOR_TEXT_PRIMARY,
        )
        self.status_label.pack(side="left")

        self.count_var = tk.StringVar(value="Steps captured: 0")
        tk.Label(
            outer, textvariable=self.count_var, font=(self.font_family, 11),
            fg=COLOR_TEXT_SECONDARY, bg=COLOR_BG,
        ).pack(pady=(0, 16))

        # Start/Stop pill buttons
        btn_frame = tk.Frame(outer, bg=COLOR_BG)
        btn_frame.pack(pady=(0, 18))

        self.start_btn = PillButton(
            btn_frame, text="▶  Start Recording", command=self._on_start_clicked,
            bg=COLOR_BRAND_GREEN, hover_bg=COLOR_BRAND_GREEN_HOVER, fg="#FFFFFF",
            width=175, height=42, font=(self.font_family, 10, "bold"),
        )
        self.start_btn.grid(row=0, column=0, padx=6)

        self.stop_btn = PillButton(
            btn_frame, text="■  Stop Recording", command=self._on_stop_clicked,
            bg=COLOR_STOP_DARK, hover_bg=COLOR_STOP_DARK_HOVER, fg="#FFFFFF",
            width=175, height=42, font=(self.font_family, 10, "bold"),
        )
        self.stop_btn.grid(row=0, column=1, padx=6)

        # "Last saved to" card
        tk.Label(
            outer, text="Last saved to", font=(self.font_family, 9, "bold"),
            fg=COLOR_TEXT_SECONDARY, bg=COLOR_BG, anchor="w",
        ).pack(fill="x")

        path_card = tk.Frame(outer, bg=COLOR_SURFACE, highlightthickness=1, highlightbackground=COLOR_BORDER)
        path_card.pack(fill="x", pady=(4, 16))
        self.path_var = tk.StringVar(value="(nothing saved yet)")
        self.path_entry = tk.Entry(
            path_card, textvariable=self.path_var, font=(self.font_family, 8),
            bg=COLOR_SURFACE, fg=COLOR_TEXT_PRIMARY, relief="flat",
            readonlybackground=COLOR_SURFACE, highlightthickness=0, borderwidth=0,
        )
        self.path_entry.configure(state="readonly")
        self.path_entry.pack(fill="x", padx=10, pady=8)

        tk.Label(
            outer, text="Hotkeys:  F9 = Start Recording    F10 = Stop Recording",
            font=(self.font_family, 9), fg=COLOR_TEXT_SECONDARY, bg=COLOR_BG,
        ).pack()

    # -- state transitions ----------------------------------------------

    def _set_state_idle(self):
        self.status_var.set("● IDLE — ready to record")
        self._status_dot_canvas.itemconfig(self._status_dot_id, fill=COLOR_DOT_IDLE)
        self.start_btn.config(state="normal")
        self.stop_btn.config(state="disabled")

    def _set_state_recording(self):
        self.status_var.set("● RECORDING")
        self._status_dot_canvas.itemconfig(self._status_dot_id, fill=COLOR_DOT_RECORDING)
        self.start_btn.config(state="disabled")
        self.stop_btn.config(state="normal")

    def _set_state_stopped(self, step_count):
        self.status_var.set(f"■ STOPPED — {step_count} steps saved")
        self._status_dot_canvas.itemconfig(self._status_dot_id, fill=COLOR_DOT_IDLE)
        self.start_btn.config(state="normal")
        self.stop_btn.config(state="disabled")

    # -- button handlers (run on the Tk thread -- not a low-level input
    #    hook, so blocking briefly here is fine, unlike in the pynput
    #    callbacks above) --------------------------------------------------

    def _on_start_clicked(self):
        self.recorder.start()

    def _on_stop_clicked(self):
        self.recorder.stop()

    # -- cross-thread event plumbing ----------------------------------------

    def _on_event(self, event_type, payload):
        # Called from the Recorder's worker thread. queue.Queue is
        # thread-safe, so this is the only cross-thread operation allowed
        # here.
        self._queue.put((event_type, payload))

    def _poll_queue(self):
        try:
            while True:
                event_type, payload = self._queue.get_nowait()
                self._handle_event(event_type, payload)
        except queue.Empty:
            pass
        self.root.after(100, self._poll_queue)

    def _handle_event(self, event_type, payload):
        if event_type == "started":
            self._set_state_recording()
            self.count_var.set("Steps captured: 0")
            self.path_var.set(payload.get("session_dir", ""))
        elif event_type == "step":
            self.count_var.set(f"Steps captured: {payload.get('seq', 0)}")
        elif event_type == "stopped":
            self._set_state_stopped(payload.get("step_count", 0))
            self.path_var.set(payload.get("path", ""))

    # -- shutdown ------------------------------------------------------

    def _report_callback_exception(self, exc, val, tb):
        debug_log("Tkinter callback exception:\n" + "".join(traceback.format_exception(exc, val, tb)))

    def _on_close(self):
        try:
            self.recorder.shutdown()
        except Exception as e:
            debug_log(f"error during recorder shutdown on window close: {e}")
        try:
            self.hotkeys.stop()
        except Exception as e:
            debug_log(f"error stopping hotkeys on window close: {e}")
        self.root.destroy()

    def run(self):
        self.root.mainloop()


# --------------------------------------------------------------------------
# Main
# --------------------------------------------------------------------------

def _dispatch_async(fn):
    """Wrap fn so it runs on a fresh background thread. Used for the global
    hotkey callbacks: pynput's GlobalHotKeys is itself a low-level keyboard
    hook (same WH_KEYBOARD_LL mechanism described at the top of this file),
    so its callback must also return immediately -- recorder.start()/stop()
    do real I/O and stop() blocks briefly waiting on the worker, neither of
    which should ever run directly on that hook thread."""
    def _wrapped():
        threading.Thread(target=fn, daemon=True).start()
    return _wrapped


def main():
    install_excepthook()

    recorder = Recorder()

    hotkey_map = {}
    for combo in START_HOTKEYS:
        hotkey_map[combo] = _dispatch_async(recorder.start)
    for combo in STOP_HOTKEYS:
        hotkey_map[combo] = _dispatch_async(recorder.stop)
    hotkeys = keyboard.GlobalHotKeys(hotkey_map)

    banner("DESKTOP ACTION RECORDER")
    log("  Start recording:  F9   (or Ctrl+Alt+R) / Start button")
    log("  Stop recording:   F10  (or Ctrl+Alt+S) / Stop button")
    log(f"  Recordings save to: {BASE_DIR / 'recordings'}")
    log(f"  Errors logged to:   {DEBUG_LOG_PATH}")
    log("")

    hotkeys.start()
    gui = RecorderGUI(recorder, hotkeys)
    try:
        gui.run()
    finally:
        try:
            recorder.shutdown()
        except Exception:
            pass
        try:
            hotkeys.stop()
        except Exception:
            pass


if __name__ == "__main__":
    main()
