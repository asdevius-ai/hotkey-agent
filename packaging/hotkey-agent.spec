# -*- mode: python ; coding: utf-8 -*-
# PyInstaller spec (one-folder): TWO executables in ONE dist folder, dist/hotkey-agent/
#   hotkey-agent.exe  - windowed GUI (entry src/hotkey_agent/__main__.py)
#   hk-mcp-proxy.exe  - CONSOLE subsystem MCP proxy (reliable stdin/stdout for claude). claude itself is
#                       started with CREATE_NO_WINDOW, so the proxy inherits a windowless console.
# claude_session.proxy_command() (frozen) = Path(sys.executable).parent / "hk-mcp-proxy.exe", i.e. the
# sibling exe in this folder. Both exes share one _internal/ (single COLLECT, exclude_binaries=True).
#
# Build:  uv run pyinstaller packaging/hotkey-agent.spec --noconfirm --clean   (from the repo root)
# Build steps run from here (no manual preparation needed):
#   * packaging/make_icon.py   -> build/app.ico (rendered by ui.tray_icon.render_icon, not committed)
#   * packaging/gen_comtypes.py -> build/comtypes_gen/comtypes/gen/*.py (UIAutomationCore wrappers),
#     resolved through packaging/hooks/pre_find_module_path/hook-comtypes.gen.py and frozen into the PYZ;
#     packaging/rthook_comtypes.py keeps the frozen app from ever writing comtypes.gen (in-memory mode).
# UPX is off on purpose (packed binaries are a classic antivirus false-positive trigger).

import os
import re
import subprocess
import sys
from pathlib import Path

from PyInstaller.utils.win32 import versioninfo as vi

ROOT = Path(SPECPATH).resolve().parent  # noqa: F821 (SPECPATH is provided by PyInstaller)
PKG = ROOT / "src" / "hotkey_agent"
PACKAGING = ROOT / "packaging"
WORK = ROOT / "build"
GEN_ROOT = WORK / "comtypes_gen"
ICON = WORK / "app.ico"


def _version() -> str:
    text = (PKG / "__init__.py").read_text(encoding="utf-8")
    m = re.search(r'^__version__\s*=\s*"([^"]+)"', text, re.M)
    if not m:
        raise SystemExit("cannot read __version__ from src/hotkey_agent/__init__.py")
    return m.group(1)


def _run_step(script: str, *args: str) -> None:
    env = dict(os.environ)
    env["PYTHONPATH"] = str(ROOT / "src") + os.pathsep + env.get("PYTHONPATH", "")
    subprocess.run([sys.executable, str(PACKAGING / script), *args], check=True, cwd=str(ROOT), env=env)


VERSION = _version()
_nums = tuple(int(x) for x in re.findall(r"\d+", VERSION)[:3])
VERSION_TUPLE = (*_nums, *(0,) * (4 - len(_nums)))

WORK.mkdir(exist_ok=True)
_run_step("make_icon.py", str(ICON))
_run_step("gen_comtypes.py", str(GEN_ROOT))
os.environ["HK_COMTYPES_GEN_ROOT"] = str(GEN_ROOT)  # read by the pre_find_module_path hook
COMTYPES_GEN_MODULES = (GEN_ROOT / "modules.txt").read_text(encoding="utf-8").split()


def _version_resource(internal_name: str, description: str) -> vi.VSVersionInfo:
    return vi.VSVersionInfo(
        ffi=vi.FixedFileInfo(filevers=VERSION_TUPLE, prodvers=VERSION_TUPLE),
        kids=[
            vi.StringFileInfo([
                vi.StringTable("040904B0", [
                    vi.StringStruct("CompanyName", "hotkey-agent"),
                    vi.StringStruct("FileDescription", description),
                    vi.StringStruct("FileVersion", VERSION),
                    vi.StringStruct("InternalName", internal_name),
                    vi.StringStruct("OriginalFilename", internal_name + ".exe"),
                    vi.StringStruct("ProductName", "Hotkey Agent"),
                    vi.StringStruct("ProductVersion", VERSION),
                ]),
            ]),
            vi.VarFileInfo([vi.VarStruct("Translation", [0x0409, 1200])]),
        ],
    )


# Only QtCore/QtGui/QtWidgets/QtNetwork are used. PyInstaller collects only what is imported; these
# excludes make sure nothing pulls the heavy modules in transitively.
QT_EXCLUDES = [
    "PySide6." + m
    for m in (
        "Qt3DAnimation", "Qt3DCore", "Qt3DExtras", "Qt3DInput", "Qt3DLogic", "Qt3DRender",
        "QtBluetooth", "QtCharts", "QtConcurrent", "QtDataVisualization", "QtDBus", "QtDesigner",
        "QtGraphs", "QtGraphsWidgets", "QtHelp", "QtHttpServer", "QtLocation", "QtMultimedia",
        "QtMultimediaWidgets", "QtNetworkAuth", "QtNfc", "QtOpenGL", "QtOpenGLWidgets", "QtPdf",
        "QtPdfWidgets", "QtPositioning", "QtPrintSupport", "QtQml", "QtQuick", "QtQuick3D",
        "QtQuickControls2", "QtQuickTest", "QtQuickWidgets", "QtRemoteObjects", "QtScxml", "QtSensors",
        "QtSerialBus", "QtSerialPort", "QtSpatialAudio", "QtSql", "QtStateMachine", "QtSvg",
        "QtSvgWidgets", "QtTest", "QtTextToSpeech", "QtUiTools", "QtWebChannel", "QtWebEngineCore",
        "QtWebEngineQuick", "QtWebEngineWidgets", "QtWebSockets", "QtWebView", "QtXml",
    )
]
COMMON_EXCLUDES = ["tkinter", "_tkinter", "pytest", "ruff", "IPython", "matplotlib", "numpy"]

HIDDEN_COMMON = ["hotkey_agent.i18n.uk"]  # i18n loads the language module with importlib
RTHOOKS = [str(PACKAGING / "rthook_comtypes.py")]
HOOKSPATH = [str(PACKAGING / "hooks")]
DATAS = [(str(PKG / "resources" / "*.toml"), "hotkey_agent/resources")]

gui_a = Analysis(  # noqa: F821
    [str(PKG / "__main__.py")],
    pathex=[str(ROOT / "src")],
    binaries=[],
    datas=DATAS,
    hiddenimports=HIDDEN_COMMON + COMTYPES_GEN_MODULES,
    hookspath=HOOKSPATH,
    hooksconfig={},
    runtime_hooks=RTHOOKS,
    excludes=QT_EXCLUDES + COMMON_EXCLUDES,
    noarchive=False,
    optimize=0,
)

proxy_a = Analysis(  # noqa: F821
    [str(PACKAGING / "proxy_entry.py")],
    pathex=[str(ROOT / "src")],
    binaries=[],
    datas=DATAS,
    hiddenimports=HIDDEN_COMMON,
    hookspath=HOOKSPATH,
    hooksconfig={},
    runtime_hooks=RTHOOKS,
    # The proxy is a stdio process: no Qt at all.
    excludes=["PySide6", "shiboken6"] + COMMON_EXCLUDES,
    noarchive=False,
    optimize=0,
)


# Dead weight the Qt hooks pull in through plugins (checked with pefile imports of the collected DLLs):
# the virtual-keyboard input-context plugin drags Qt6VirtualKeyboard -> Qt6Quick -> Qt6Qml* + Qt6OpenGL,
# the qpdf image-format plugin drags Qt6Pdf. The app is QtWidgets only (raster rendering, no QML, no
# on-screen keyboard plugin, no PDF images), so ~19 MB of DLLs go. Qt translations are unused (no
# QTranslator is installed; UI strings come from hotkey_agent.i18n), opengl32sw.dll is a software GL
# fallback that QtWidgets never loads.
DROP_BINARIES = {
    "qt6quick.dll", "qt6qml.dll", "qt6qmlmeta.dll", "qt6qmlmodels.dll", "qt6qmlworkerscript.dll",
    "qt6virtualkeyboard.dll", "qt6pdf.dll", "qt6opengl.dll", "qtvirtualkeyboardplugin.dll", "qpdf.dll",
    "opengl32sw.dll",
}


def _drop_unneeded(toc):
    kept = []
    for entry in toc:
        dest = entry[0].replace("\\", "/").lower()
        if "/translations/" in dest and dest.endswith(".qm"):
            continue
        if dest.rsplit("/", 1)[-1] in DROP_BINARIES:
            continue
        kept.append(entry)
    return kept


gui_a.datas = _drop_unneeded(gui_a.datas)
gui_a.binaries = _drop_unneeded(gui_a.binaries)

gui_pyz = PYZ(gui_a.pure)  # noqa: F821
proxy_pyz = PYZ(proxy_a.pure)  # noqa: F821

gui_exe = EXE(  # noqa: F821
    gui_pyz,
    gui_a.scripts,
    [],
    exclude_binaries=True,
    name="hotkey-agent",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    console=False,
    disable_windowed_traceback=False,
    icon=str(ICON),
    version=_version_resource("hotkey-agent", "Hotkey Agent"),
)

proxy_exe = EXE(  # noqa: F821
    proxy_pyz,
    proxy_a.scripts,
    [],
    exclude_binaries=True,
    name="hk-mcp-proxy",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    console=True,
    icon=str(ICON),
    version=_version_resource("hk-mcp-proxy", "Hotkey Agent MCP proxy"),
)

coll = COLLECT(  # noqa: F821
    gui_exe,
    gui_a.binaries,
    gui_a.datas,
    proxy_exe,
    proxy_a.binaries,
    proxy_a.datas,
    strip=False,
    upx=False,
    name="hotkey-agent",
)
