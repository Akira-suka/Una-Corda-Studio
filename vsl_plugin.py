"""Locate the Windows x64 stereo Synchron Pianos instrument without opening it."""
import os
from pathlib import Path
import struct
import subprocess
import sys

from audio_preferences import load_plugin_path


DLL_NAME = "Vienna Synchron Pianos.dll"
VST3_NAME = "Vienna Synchron Pianos.vst3"
MISSING = "未找到 Synchron Pianos。请在左下角「VSL 插件位置…」选择 x64 立体声 .dll 或 .vst3 插件。"


def module_binary(path):
    if path.suffix.lower() == ".vst3" and path.is_dir():
        return path / "Contents" / "x86_64-win" / path.name
    return path


def check_dll(path, *, allow_renamed=False):
    if (path.suffix.lower() not in (".dll", ".vst3") or
            (not allow_renamed and path.name.casefold() not in (DLL_NAME.casefold(), VST3_NAME.casefold()))):
        raise ValueError(f"请选择立体声 {DLL_NAME} 或 {VST3_NAME}。")
    path = module_binary(path)
    with path.open("rb") as f:
        dos = f.read(64)
        if len(dos) == 64 and dos[:2] == b"MZ":
            f.seek(int.from_bytes(dos[60:64], "little"))
            header = f.read(26)
            # PE signature, AMD64 machine, executable DLL, PE32+ optional header.
            if (len(header) == 26 and header[:6] == b"PE\0\0\x64\x86"
                    and struct.unpack_from("<H", header, 22)[0] & 0x2002 == 0x2002
                    and header[24:26] == b"\x0b\x02"):
                return
    raise ValueError(f"文件不是有效的 Windows x64 DLL：{path}")


def verify_choice(path):
    check_dll(path)
    # Let Windows resolve the plugin's dependencies in an expendable process.
    # A failing DLL initializer must not take the editor or an unsaved take with it.
    try:
        probe = subprocess.run([sys.executable, "-B", str(Path(__file__).resolve()), str(path)],
                               timeout=12, creationflags=subprocess.CREATE_NO_WINDOW,
                               stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except subprocess.TimeoutExpired:
        raise ValueError("插件加载检查超时，请检查 VSL 安装或选择其他副本。") from None
    if probe.returncode == 2:
        entry = "GetPluginFactory" if path.suffix.lower() == ".vst3" else "VSTPluginMain"
        raise ValueError(f"插件缺少 {entry} 入口，请选择 Synchron Pianos 立体声插件。")
    if probe.returncode:
        raise ValueError("Windows 未能加载该插件，请检查插件及其依赖是否完整安装。")


def _registry_roots():
    if os.name != "nt":
        return
    import winreg
    for hive in (winreg.HKEY_CURRENT_USER, winreg.HKEY_LOCAL_MACHINE):
        try:
            with winreg.OpenKey(hive, r"SOFTWARE\VST", 0, winreg.KEY_READ | winreg.KEY_WOW64_64KEY) as key:
                value, kind = winreg.QueryValueEx(key, "VSTPluginsPath")
            if kind in (winreg.REG_SZ, winreg.REG_EXPAND_SZ) and value:
                yield Path(os.path.expandvars(value))
        except OSError:
            pass


def _roots():
    common = os.environ.get("CommonProgramFiles")
    if common:
        yield Path(common) / "VST2"
    yield from _registry_roots()
    program = os.environ.get("ProgramFiles")
    if program:
        for sub in ("VstPlugins", "Steinberg/VstPlugins", "Common Files/VST2", "Common Files/Steinberg/VST2"):
            yield Path(program) / sub


def _locations():
    saved = load_plugin_path()
    if saved:
        yield saved, "手动指定"
    override = os.environ.get("UNACORDA_VSL_DLL", "").strip().strip('"')
    if override:
        # The offline renderer has a temporary working directory.
        yield Path(__file__).resolve().parent / os.path.expandvars(override), "环境变量"
    for root in dict.fromkeys(_roots()):
        if root.is_absolute():
            for sub in ("", "VSL", "Vienna Symphonic Library", "Vienna Synchron Pianos"):
                yield root / sub / DLL_NAME, "自动发现"
    for key, rel in (("CommonProgramFiles", "VST3"), ("ProgramFiles", "Common Files/VST3"),
                     ("LOCALAPPDATA", "Programs/Common/VST3")):
        base = os.environ.get(key)
        if base and Path(base).is_absolute():
            for sub in ("", "VSL", "Vienna Symphonic Library", "Vienna Synchron Pianos"):
                yield Path(base) / rel / sub / VST3_NAME, "自动发现"


def candidates():
    seen = set()
    for path, source in _locations():
        try:
            binary = module_binary(path)
            if binary in seen:
                continue
            check_dll(binary, allow_renamed=source == "环境变量" and binary.suffix.lower() == ".dll")
            resolved = binary.resolve(strict=True)
        except (OSError, ValueError, RuntimeError):
            continue
        if resolved not in seen:
            seen.add(resolved)
            yield resolved, source


if __name__ == "__main__":
    import ctypes
    ctypes.windll.kernel32.SetErrorMode(0x0001 | 0x0002 | 0x8000)
    try:
        path = module_binary(Path(sys.argv[1]))
        dll = ctypes.WinDLL(str(path), winmode=0x8)
    except OSError:
        sys.exit(1)
    entry = "GetPluginFactory" if path.suffix.lower() == ".vst3" else "VSTPluginMain"
    sys.exit(0 if hasattr(dll, entry) else 2)
