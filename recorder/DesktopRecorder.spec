# -*- mode: python ; coding: utf-8 -*-
#
# Build with:  pyinstaller --noconfirm DesktopRecorder.spec
#
# This is a WINDOWED build (console=False): the app is a tkinter GUI, so
# there's no console to print to. Errors go to recorder_debug.log next to
# the exe instead (see debug_log()/install_excepthook() in recorder.py).
#
# Notes:
# - uiautomation ships its UIA client DLLs as package data
#   (uiautomation/bin/UIAutomationClient_VC140_*.dll) that modulegraph's
#   static analysis can't discover, so it needs an explicit collect_all().
# - mss picks its backend submodule (mss.windows) dynamically at import
#   time based on platform.system(), so it also needs collect_all() to make
#   sure mss.windows ends up bundled.
# - pynput and comtypes.client already have hooks in
#   pyinstaller-hooks-contrib that pull in their platform-specific
#   submodules automatically (do NOT collect_all() comtypes here -- it
#   drags in comtypes' entire test suite and bloats the exe for nothing).
# - pywin32 (win32gui/win32api/win32process/pywintypes/pythoncom) is listed
#   explicitly as hidden imports as a safety net; pyinstaller-hooks-contrib's
#   pywintypes/pythoncom runtime hooks handle locating the pywin32_system32
#   DLLs inside the frozen bundle.
# - tkinter is stdlib and PyInstaller has a built-in hook for it, so no
#   extra flags are needed to bundle the GUI toolkit itself.
# - assets/sai_logo.png (header logo) and assets/sai_logo.ico (window/exe
#   icon) are bundled as datas under the same "assets" relative path so
#   recorder.py's resource_path() finds them both from source and frozen
#   (PyInstaller onefile unpacks datas to sys._MEIPASS at runtime).

from PyInstaller.utils.hooks import collect_all

datas = [
    ("assets/sai_logo.png", "assets"),
    ("assets/sai_logo.ico", "assets"),
]
binaries = []
hiddenimports = [
    "win32timezone",
    "win32com",
    "win32com.client",
    "win32gui",
    "win32api",
    "win32process",
    "pywintypes",
    "pythoncom",
]

for pkg in ("uiautomation", "mss"):
    pkg_datas, pkg_binaries, pkg_hiddenimports = collect_all(pkg)
    datas += pkg_datas
    binaries += pkg_binaries
    hiddenimports += pkg_hiddenimports

a = Analysis(
    ["recorder.py"],
    pathex=[],
    binaries=binaries,
    datas=datas,
    hiddenimports=hiddenimports,
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=[],
    noarchive=False,
    optimize=0,
)

pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    a.binaries,
    a.datas,
    [],
    name="DesktopRecorder",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    upx_exclude=[],
    runtime_tmpdir=None,
    console=False,
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
    icon="assets/sai_logo.ico",
)
