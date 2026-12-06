# PyInstaller spec: one-folder build of JARVIS.  Build with:  powershell -File packaging\build.ps1
# Output: dist\JARVIS\JARVIS.exe (+ _internal\).  User data goes to %LOCALAPPDATA%\JARVIS at runtime.
from pathlib import Path

from PyInstaller.utils.hooks import collect_data_files, collect_dynamic_libs, collect_submodules

ROOT = Path(SPECPATH).parent  # noqa: F821 - defined by PyInstaller
MODELS = ROOT / "data" / "models"

datas = []
datas += collect_data_files("piper", excludes=["train/**", "**/__pycache__/**"])   # espeak-ng-data
datas += collect_data_files("faster_whisper")                                       # Silero VAD asset
datas += collect_data_files("openwakeword", excludes=["resources/models/**"])        # models ship below
datas += collect_data_files("ddgs")
datas += collect_data_files("docx")                                           # Word templates

# Voice models shipped with the app; copied to the user's models folder on first run.
for sub in ("openwakeword", "piper"):
    if (MODELS / sub).is_dir():
        datas.append((str(MODELS / sub), f"models/{sub}"))
base_en = MODELS / "whisper" / "models--Systran--faster-whisper-base.en"
if base_en.is_dir():
    datas.append((str(base_en), "models/whisper/models--Systran--faster-whisper-base.en"))

binaries = collect_dynamic_libs("ctranslate2") + collect_dynamic_libs("onnxruntime") + collect_dynamic_libs("winrt")

hiddenimports = (
    collect_submodules("pywinauto") + collect_submodules("ddgs") + collect_submodules("youtube_transcript_api", filter=lambda m: ".test" not in m) + collect_submodules("pypdf")
    + collect_submodules("jarvis.learning") + collect_submodules("jarvis.research") + collect_submodules("jarvis.selfimprove") + collect_submodules("jarvis.business") + collect_submodules("jarvis.trading") + collect_submodules("jarvis.proactive") + collect_submodules("piper", filter=lambda m: ".train" not in m)
    + collect_submodules("jarvis.integrations") + collect_submodules("jarvis.objectives") + collect_submodules("jarvis.voice") + collect_submodules("openpyxl") + collect_submodules("markdown_it") + collect_submodules("winrt")
    + ["win32cred", "win32timezone", "pywintypes",   # Credential Manager (CredRead's timestamps need win32timezone)
       "win32job", "win32api", "win32con", "win32gui", "win32process", "pynvml", "send2trash",
       "comtypes.stream", "comtypes.client", "sounddevice", "PySide6.QtSvg", "PySide6.QtCharts",
       "zoneinfo", "tzdata", "qrcode", "qrcode.image.pil", "PIL.ImageOps", "colorama"]   # 2.20 utilities
)

excludes = ["tkinter", "matplotlib", "IPython", "pytest", "pytest_qt", "pytest_cov", "pip_audit", "PyInstaller",
            "torch", "tensorflow", "notebook", "jupyter"]  # (sklearn stays: openwakeword imports it)

a = Analysis(  # noqa: F821
    [str(ROOT / "main.py")],
    pathex=[str(ROOT)],
    binaries=binaries,
    datas=datas,
    hiddenimports=hiddenimports,
    excludes=excludes,
    noarchive=False,
)
# Other packages ship their own (different) OpenSSL builds; if one of those lands next to Python's _ssl.pyd,
# "import ssl" fails with "DLL load failed ... procedure could not be found". Pin Python's own copies.
import sys  # noqa: E402

_PY_DLLS = Path(sys.base_prefix) / "DLLs"
_OPENSSL = ("libssl-3-x64.dll", "libcrypto-3-x64.dll")
a.binaries = [b for b in a.binaries if Path(b[0]).name.lower() not in _OPENSSL]
a.binaries += [(name, str(_PY_DLLS / name), "BINARY") for name in _OPENSSL]

pyz = PYZ(a.pure)  # noqa: F821
exe = EXE(  # noqa: F821
    pyz, a.scripts, [],
    exclude_binaries=True,
    name="JARVIS",
    icon=str(Path(SPECPATH) / "jarvis.ico"),  # noqa: F821
    console=False,          # windowed app; --check/--cli/--selftest attach to the calling terminal
    uac_admin=False,        # least privilege: never requests elevation
    upx=False,
    version=str(Path(SPECPATH) / "version_info.txt"),  # noqa: F821
)
coll = COLLECT(exe, a.binaries, a.datas, name="JARVIS", upx=False)  # noqa: F821
