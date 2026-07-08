# Desktop Action Recorder

Component 1 of a demonstration-learning system. Records everything a user
does across the Windows desktop (any app, any browser) — clicks, scrolls,
typed text, and key shortcuts — each paired with a full-desktop screenshot,
so an AI can later infer intent and reproduce the task.

Windows only, Python 3.10+.

## Run — option A: standalone .exe (no Python required)

Double-click `dist\DesktopRecorder.exe`. A small always-on-top control
window opens (no console — this is a windowed build); leave it open while
you work. See "Build the .exe" below for how it's produced.

## Run — option B: from source

```
pip install -r requirements.txt
python recorder.py
```

This opens the same GUI window as the .exe (plus console log lines, useful
for development — see "Live feedback" below).

## Using it

A small always-on-top window ("Desktop Action Recorder") opens near the
top-right of the screen, so it stays visible while you work in other apps:

```
┌─────────────────────────────────────┐
│         ● IDLE — ready to record     │
│                                       │
│   [▶ Start Recording] [■ Stop Recording]
│                                       │
│         Steps captured: 0            │
│                                       │
│  Last saved to:                      │
│  ┌─────────────────────────────────┐ │
│  │ (nothing saved yet)             │ │
│  └─────────────────────────────────┘ │
│                                       │
│  Hotkeys:  F9 = Start   F10 = Stop    │
└─────────────────────────────────────┘
```

- **▶ Start Recording** button, or **F9** — start a new recording session
  (enabled only while idle/stopped)
- **■ Stop Recording** button, or **F10** — stop the current recording
  session (enabled only while recording)
- **Ctrl+Alt+R** / **Ctrl+Alt+S** — secondary start/stop hotkey combo, kept
  in case F9/F10 are already bound to something else on your system
- The hotkeys work globally (no need to focus the window) and keep the
  buttons and status in sync, whichever way you trigger start/stop
- Closing the window (X button) stops any active recording first (flushing
  pending typed text and writing `meta.json`), then exits cleanly

### Status indicator

The big label at the top of the window reflects recorder state in real time:

| State | Text | Color |
|---|---|---|
| Idle | `● IDLE — ready to record` | gray |
| Recording | `● RECORDING` | red |
| Stopped | `■ STOPPED — N steps saved` | green |

The **Steps captured: N** counter increments live as each action is
recorded, and **Last saved to** shows the full session folder path once you
stop — the path is in a read-only text field so you can select/copy it.

### Live feedback (source / console only)

When run via `python recorder.py`, console log lines still print alongside
the GUI (handy during development). On start:

```
================ ● RECORDING STARTED ================
Saving to: C:\...\recordings\demo_2026-07-04_142033
Perform your task now. Every captured action is echoed below.
Press F10 (or Ctrl+Alt+S) to stop.
```

...followed by one line per captured action:

```
[  1] click    "Submit" (Button)  @ 812,344               [chrome.exe]
[  2] type     "hello world"                               [Notepad]
[  3] key      Enter
[  4] scroll   dy=-3  @ 812,344                            [chrome.exe]
```

The `.exe` is a **windowed** build with no console, so these lines aren't
visible there — the GUI's status/counter is the live-feedback mechanism for
the standalone build.

## What gets captured

Every discrete action becomes one JSON line in `steps.jsonl` plus one
screenshot. Action types:

- `click` — single left/right/middle click (`x`, `y`, `button`)
- `double_click` — two rapid same-button clicks in the same spot are
  collapsed into a single `double_click` step instead of two `click` steps
- `scroll` — mouse wheel movement (`x`, `y`, `dx`, `dy`)
- `type` — consecutive character keystrokes (letters, digits, symbols,
  spaces) are buffered into **one** step containing the full typed `text`.
  The buffer flushes (emits the step) as soon as a non-character event
  happens: a click, a special key (Enter/Tab/Esc/arrows/Backspace/...), a
  modifier combo (Ctrl+C, Alt+Tab, ...), a scroll, or ~1 second of
  keyboard idle.
- `key` — special keys and shortcuts, recorded as a readable name/combo
  string, e.g. `"Enter"`, `"Tab"`, `"Escape"`, `"Up"`, `"Ctrl+C"`,
  `"Ctrl+Alt+Delete"`. The recorder's own control hotkeys (F9, F10,
  Ctrl+Alt+R, Ctrl+Alt+S) are never written to the log.

## Output format

Recordings are always saved next to wherever the recorder is running from:
next to `DesktopRecorder.exe` when using the standalone build, or next to
`recorder.py` when run from source (this also holds when the source is
launched from a different working directory). Each session is written to
`recordings/demo_<YYYY-MM-DD_HHMMSS>/`:

```
recordings/demo_2026-07-04_142033/
  meta.json
  steps.jsonl
  screenshots/
    0001.png
    0002.png
    ...
```

`meta.json`:

```json
{
  "os": "Windows-10-...",
  "screen_width": 3840,
  "screen_height": 1080,
  "monitor_count": 2,
  "started_at": "2026-07-04T14:20:33.123456",
  "stopped_at": "2026-07-04T14:22:10.654321",
  "step_count": 42,
  "python_version": "3.11.9"
}
```

`steps.jsonl` — one JSON object per line, newest action last:

```json
{
  "seq": 1,
  "ts": 2.481,
  "type": "click",
  "x": 512, "y": 340,
  "button": "left",
  "dx": null, "dy": null,
  "text": null, "key": null,
  "app": "chrome.exe",
  "window": "New Tab - Google Chrome",
  "element": { "name": "Address and search bar", "control": "EditControl" },
  "screenshot": "screenshots/0001.png"
}
```

Field notes:

- `ts` — seconds since the recording started.
- `element` — the UI Automation control under the cursor at click time
  (`name` + `control` type). Best-effort: the lookup is time-boxed to
  ~300ms and set to `null` on failure or timeout so a slow/hanging UIA
  call never blocks recording. Only computed for `click`/`double_click`.
  Each lookup runs on its own short-lived thread and initializes its own COM
  apartment (`uiautomation.InitializeUIAutomationInCurrentThread()`) before
  calling into UI Automation — every thread that uses COM must do this, and
  skipping it is what previously made `element` come back `null` on every
  single step (`WinError -2147221008: CoInitialize has not been called`).
- `screenshot` — path relative to the session folder, taken *before* the
  window/app/UIA lookups so the image is faithful to the exact action
  moment; full virtual screen (all monitors), downscaled so the long edge
  is at most 1600px, saved as PNG.
- `steps.jsonl` is flushed (and fsync'd) after every write, so a crash
  mid-session still leaves a usable, truncation-safe file.

## Build the .exe

Produces a single double-clickable `DesktopRecorder.exe` with no Python
install required on the target machine. It's a **windowed** build (no
console — the tkinter GUI is the whole UI):

```
pip install pyinstaller
pyinstaller --noconfirm DesktopRecorder.spec
```

Output: `dist/DesktopRecorder.exe`.

`DesktopRecorder.spec` (checked in) exists because a plain
`pyinstaller --onefile --windowed --name DesktopRecorder recorder.py` isn't
enough — a few dependencies need help finding their non-Python files:

- `uiautomation` ships prebuilt UIA client DLLs as package data
  (`uiautomation/bin/UIAutomationClient_VC140_*.dll`) that PyInstaller's
  static import analysis can't see, so it needs `collect_all("uiautomation")`.
- `mss` picks its backend submodule (`mss.windows`) dynamically based on
  `platform.system()`, so it needs `collect_all("mss")` too.
- `pywin32` (`win32gui`/`win32api`/`win32process`/`pywintypes`/`pythoncom`)
  needs to be listed as hidden imports; `pyinstaller-hooks-contrib`'s
  runtime hooks then take care of locating the `pywintypes3x.dll` /
  `pythoncom3x.dll` files inside the frozen bundle.
- `pynput` and `comtypes.client` already have hooks in
  `pyinstaller-hooks-contrib` that pull in what they need automatically —
  deliberately **not** using `collect_all("comtypes")`, since that also
  drags in comtypes' entire test suite and bloats the exe for no benefit.
- `tkinter` is stdlib; PyInstaller's built-in `hook-_tkinter.py` bundles it
  automatically, no extra flags needed.

`recorder.py` also sets `comtypes.client.gen_dir = None` before importing
`uiautomation`. Without this, `uiautomation`'s first UI Automation lookup
triggers `comtypes.client.GetModule()`, which by default writes a generated
wrapper `.py` file to disk under `comtypes/gen/` — a directory that doesn't
exist as a writable path once frozen into a onefile exe. Setting `gen_dir =
None` keeps that generated wrapper in memory instead.

To confirm the exe starts cleanly (no missing-DLL / import errors), launch
it and check that the GUI window appears and stays open, and that no
`recorder_debug.log` gets created next to the exe (that file only appears
once something actually goes wrong — see below).

## Error visibility (`recorder_debug.log`)

Because the standalone build is windowed (no console), uncaught exceptions,
Tkinter callback errors, and background warnings (failed screenshot, failed
step write, listener errors, UIA lookup failures, ...) are appended,
timestamped, to `recorder_debug.log` next to the exe (or next to
`recorder.py` when run from source). It's created on first write and grows
by appending — if the app is behaving correctly you won't see one at all.

## Notes / limitations

- No system tray icon — GUI window + global hotkeys only (kept out to keep
  the implementation small and robust; can be added later with `pystray`
  if wanted).
- Single-click steps are emitted after a short delay (~0.4s) so the
  recorder can tell them apart from the first half of a double-click.
- The UIA and window/process lookups require running on a normal
  interactive desktop session (not a locked screen / restricted service
  session).
- The exe is a PyInstaller onefile build: on first launch each run it
  self-extracts to a temp directory, which can make the very first startup
  take a second or two longer than `python recorder.py`.
- GUI updates are only ever performed on the Tk main thread. The mouse/
  keyboard listeners and the F9/F10 global hotkeys run on their own
  background threads and never touch widgets directly — they push events
  onto a thread-safe `queue.Queue` that the GUI drains via
  `root.after(100, ...)` polling.
