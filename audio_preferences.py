"""Per-device ASIO preferences and per-preset monitor levels."""
import hashlib
import json
import os
from pathlib import Path
from tempfile import NamedTemporaryFile


def _config_dir():
    base = os.environ.get("LOCALAPPDATA") or os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config"
    return Path(base) / "Una Corda Studio"


def _preference_path(folder, name):
    key = hashlib.sha256(name.casefold().encode("utf-8")).hexdigest()
    return _config_dir() / folder / (key + ".json")


def factory_browser_state():
    return _config_dir() / "vsl" / "current-factory.vsynpreset"


def remember_external_preset(path):
    path = Path(path).resolve(strict=True)
    _save(_preference_path("preset-links", str(path)), {"path": str(path)})


def external_presets():
    for entry in sorted((_config_dir() / "preset-links").glob("*.json")):
        try:
            path = Path(json.loads(entry.read_text("utf-8"))["path"])
            if path.is_absolute() and path.suffix.lower() == ".vsynpreset" and path.is_file():
                yield path
        except (OSError, ValueError, KeyError, TypeError):
            continue


def load_plugin_path():
    try:
        value = json.loads((_config_dir() / "vsl-plugin.json").read_text("utf-8"))["path"]
        if isinstance(value, str) and Path(value).is_absolute():
            return Path(value)
    except (OSError, ValueError, KeyError, TypeError):
        pass
    return None


def save_plugin_path(path):
    settings = _config_dir() / "vsl-plugin.json"
    if path is None:
        settings.unlink(missing_ok=True)
    else:
        _save(settings, {"path": str(path.resolve(strict=True))})


MIN_EXPORT_RATE, MAX_EXPORT_RATE = 22050, 192000


def export_sample_rate(value):
    try:
        hz = float(value)
    except (TypeError, ValueError, OverflowError):
        return 48000
    return int(hz) if hz.is_integer() and MIN_EXPORT_RATE <= hz <= MAX_EXPORT_RATE else 48000


def validate_profile(rate, frames):
    if type(rate) is not int or (rate not in (-1, 0) and not 8000 <= rate <= 384000):
        raise ValueError("采样率应在 8000–384000 Hz 之间。")
    if type(frames) is not int or not -1 <= frames <= 32768:
        raise ValueError("缓冲大小应在 1–32768 帧之间。")
    return rate, frames


def resolve_audio_profile(asio, rate, frames, standalone):
    validate_profile(rate, frames)
    match = bool(asio) and asio.casefold() == standalone.get("standalone_asio", "").casefold()
    if rate == -1:
        rate = (standalone.get("standalone_rate") or 0) if match else 0
    if frames == -1:
        frames = (standalone.get("standalone_frames") or 0) if match else 0
    return rate, frames


def load_audio_profile(asio):
    try:
        data = json.loads(_preference_path("audio", asio).read_text(encoding="utf-8"))
        return validate_profile(data["rate"], data["frames"])
    except (OSError, ValueError, UnicodeError, KeyError, TypeError):
        return -1, -1


def save_audio_profile(asio, rate, frames):
    validate_profile(rate, frames)
    _save(_preference_path("audio", asio), {"asio": asio, "rate": rate, "frames": frames})


MONITOR_LEVELS = (0, -3, -6, -9, -12)


def load_monitor_db(preset):
    path = _preference_path("monitor", str(Path(preset).resolve()))
    try:
        value = json.loads(path.read_text(encoding="utf-8"))["db"]
        return value if type(value) is int and value in MONITOR_LEVELS else 0
    except (OSError, ValueError, UnicodeError, KeyError, TypeError):
        return 0


def save_monitor_db(preset, db):
    if type(db) is not int or db not in MONITOR_LEVELS:
        raise ValueError("无效的监听增益")
    _save(_preference_path("monitor", str(Path(preset).resolve())), {"db": db})


def _save(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False)
    try:
        with temp:
            json.dump(data, temp, ensure_ascii=False)
        os.replace(temp.name, path)
    finally:
        Path(temp.name).unlink(missing_ok=True)


def buffer_choices(limits):
    common = (32, 64, 128, 256, 512, 1024, 2048)
    if not limits:
        return common
    lo, hi = limits["min"], min(limits["max"], 32768)
    step, preferred = limits["step"], limits["preferred"]
    if not 0 < lo <= hi:
        return ()
    choices = {preferred} if lo <= preferred <= hi else set()
    if lo == hi:
        choices.add(lo)
    elif step == -1:
        value = lo
        while value <= hi:
            choices.add(value)
            value *= 2
    elif step > 0:
        sizes = range(lo, hi + 1, step)
        if len(sizes) <= 32:
            choices.update(sizes)
        else:
            choices.update(v for v in common if v in sizes)
            choices.update((lo, sizes[-1]))
    return tuple(sorted(choices))


def minifuse_control_center(asio):
    if os.name != "nt" or asio.casefold() != "minifuse asio driver":
        return None
    import winreg
    key = r"SOFTWARE\Microsoft\Windows\CurrentVersion\Uninstall\MiniFuse Control Center_is1"
    folders = []
    for view in (winreg.KEY_WOW64_64KEY, winreg.KEY_WOW64_32KEY):
        try:
            with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, key, 0, winreg.KEY_READ | view) as app:
                install, _ = winreg.QueryValueEx(app, "InstallLocation")
            if install and Path(install).is_absolute():
                folders.append(Path(install))
        except OSError:
            pass
    for var in ("ProgramFiles(x86)", "ProgramFiles"):
        if base := os.environ.get(var):
            folders.append(Path(base) / "Arturia" / "MiniFuse Control Center")
    for folder in folders:
        exe = folder / "MiniFuse Control Center.exe"
        if exe.is_file():
            return exe
    return None
