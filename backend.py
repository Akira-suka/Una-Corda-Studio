"""Windows audio control. Python never runs in the ASIO or WinMM callbacks."""
from __future__ import annotations

import configparser
import ctypes as ct
import json
import os
from pathlib import Path
import queue
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from audio_preferences import export_sample_rate, load_audio_profile, load_monitor_db, resolve_audio_profile
from mididoc import Document
from audio_preferences import external_presets, factory_browser_state
from vsl_presets import factory_selections, remember_factory
import vsl_plugin


ROOT = Path(__file__).resolve().parent
FACTORY_BROWSER = "VSL 原厂预设"
D274_PLAYER = "D-274 Full · Player"
# The status returned by Synchron Pianos for the saved factory patch is
# "02 Surround to Stereo Downmix Presets/03 Player Sur to Stereo".
D274_PLAYER_STATE = ROOT / "presets" / "D-274-Full-Player.vsynpreset"
FloatPtr = ct.POINTER(ct.c_float)
BytePtr = ct.POINTER(ct.c_ubyte)
TimePtr = ct.POINTER(ct.c_double)


class Packet(ct.Structure):
    _fields_ = [("offset", ct.c_int), ("status", ct.c_ubyte),
                ("a", ct.c_ubyte), ("b", ct.c_ubyte)]


_library = None


def _native():
    global _library
    if _library:
        return _library
    if os.name != "nt" or ct.sizeof(ct.c_void_p) != 8:
        raise RuntimeError("请使用 Windows x64 和 64 位 Python。")
    lib = ct.CDLL(str(ROOT / "native" / "unacorda.dll"))
    handle, integer = ct.c_void_p, ct.c_int
    signatures = {
        "synth_create": (handle, [ct.c_wchar_p, ct.c_wchar_p, integer, integer]),
        "synth_create_browser": (handle, [ct.c_wchar_p, ct.c_wchar_p, integer, integer]),
        "synth_editor_visible": (integer, [handle]),
        "synth_error": (ct.c_char_p, []), "synth_load_error_kind": (integer, []),
        "synth_destroy": (None, [handle]),
        "synth_outputs": (integer, [handle]),
        "synth_process": (integer, [handle, ct.POINTER(FloatPtr), integer,
                                    ct.POINTER(Packet), integer]),
        "synth_idle": (None, [handle]), "synth_offline": (integer, [handle, integer]),
        "synth_editor": (None, [handle, integer]),
        "synth_state": (integer, [handle, ct.c_wchar_p]),
        "live_devices": (ct.c_char_p, []), "live_error": (ct.c_char_p, []),
        "live_open": (integer, [ct.c_char_p, ct.c_char_p]),
        "live_open_config": (integer, [ct.c_char_p, ct.c_char_p, integer, integer]),
        "live_monitor_db": (integer, [integer]),
        "live_set_window": (None, [ct.c_size_t]),
        "live_start": (integer, [handle]), "live_stop": (None, []),
        "live_record": (integer, [integer]),
        "live_virtual_key": (integer, [integer, integer, ct.c_double]),
        "live_read": (integer, [TimePtr, BytePtr, integer]),
        "live_read_practice": (integer, [TimePtr, BytePtr, integer]),
        "live_practice_seconds": (ct.c_double, []),
        "live_play": (integer, [TimePtr, BytePtr, integer]),
        "live_cancel_play": (None, []),
        "live_record_seconds": (ct.c_double, []), "live_position": (ct.c_double, []),
    }
    for name in ("rate", "block", "latency", "fault", "playing", "overloads",
                 "overruns", "dropped", "suspend", "resume",
                 "buffer_min", "buffer_max", "buffer_step", "buffer_preferred", "clipped_blocks"):
        signatures["live_" + name] = (integer, [])
    for name, (result, args) in signatures.items():
        fn = getattr(lib, name)
        fn.argtypes, fn.restype = args, result
    _library = lib
    return lib


def _message(raw):
    return (raw or b"Audio operation failed").decode("utf-8", errors="replace")


def native_exception(exc):
    return isinstance(exc, OSError) and str(exc).startswith("exception:")


def _settings(name):
    ini = configparser.ConfigParser(interpolation=None, strict=False)
    path = Path(os.environ.get("APPDATA", "")) / "VSL" / (name + ".ini")
    try:
        ini.read(path, encoding="utf-8-sig")
    except (OSError, UnicodeError, configparser.Error):
        return {}
    return dict(ini["General"]) if ini.has_section("General") else {}


def _positive_setting(cfg, key, maximum, minimum=1):
    try:
        value = int(cfg[key])
    except (KeyError, ValueError, TypeError):
        return None
    return value if minimum <= value <= maximum else None


def _standalone_audio():
    cfg = _settings("Vienna Synchron Pianos Standalone")
    return {
        "standalone_asio": cfg.get("audiodevice", "").removeprefix("ASIO:").strip(),
        "standalone_rate": _positive_setting(cfg, "samplerate", 384000, 8000) or 0,
        "standalone_frames": _positive_setting(cfg, "latency", 32768) or 0,
    }


def _vsl_dll():
    found = next(vsl_plugin.candidates(), None)
    if found is None:
        raise FileNotFoundError(vsl_plugin.MISSING)
    return found[0]


def _has_full_d274(scan_paths):
    """Check installed volumes, including mic positions exclusive to the Full library."""
    try:
        locations = json.loads(scan_paths)
    except (ValueError, TypeError):
        return False
    if not isinstance(locations, list):
        return False
    # The factory Player state enables mixer channels 1, 2, 3 and 9.
    missing = {"patches", "01_close1-mkh8040", "02_close2-sf24", "03_close3-m149", "09_high"}
    for entry in locations:
        dirname = entry.get("path") if isinstance(entry, dict) else None
        if not isinstance(dirname, str) or not dirname.strip():
            continue
        folder = Path(dirname)
        # A VSL scan location can be the piano folder or its parent. Check
        # names only: opening or hashing these multi-GB sample files on startup
        # would delay loading the instrument.
        for pattern in ("SY-Concert-D_*.syvolume", "*/SY-Concert-D_*.syvolume"):
            try:
                missing.difference_update(p.stem.lower().removeprefix("sy-concert-d_")
                                          for p in folder.glob(pattern) if p.is_file())
            except OSError:
                continue
            if not missing:
                return True
    return False


class NativeSynth:
    def __init__(self, preset, rate, block, *, browser=False):
        path = Path(preset).resolve(strict=True) if preset is not None else None
        self.lib = _native()
        self.rate, self.block = rate, block
        failures = []
        soundfont = path is not None and path.suffix.lower() == ".sf2"
        sources = [(path, None)] if soundfont else vsl_plugin.candidates()
        create = self.lib.synth_create_browser if browser else self.lib.synth_create
        for dll, _ in sources:
            self.handle = create(str(dll), str(path) if path else None, rate, block)
            if self.handle:
                self.dll = None if soundfont else dll
                break
            error = _message(self.lib.synth_error())
            failures.append(f"{dll} — {error}")
            if self.lib.synth_load_error_kind() != 1:  # IncompatiblePlugin alone permits fallback.
                raise RuntimeError(f"请检查所选音色文件及采样库：{path}\n" + "\n".join(failures))
        else:
            if failures:
                raise RuntimeError("发现插件文件，但未能载入。可在左下角「VSL 插件位置…」重新选择。\n" + "\n".join(failures))
            raise FileNotFoundError(vsl_plugin.MISSING)
        self.channel_count = self.lib.synth_outputs(self.handle)
        self.buffers = None

    def render(self, frames, events):
        # Only the offline worker uses NumPy. The live instrument renders directly
        # into native buffers in the ASIO callback.
        import numpy as np
        if self.buffers is None:
            if not self.lib.synth_offline(self.handle, 1):
                raise RuntimeError(_message(self.lib.synth_error()))
            self.buffers = np.empty((self.channel_count, self.block), dtype=np.float32)
            self.pointers = (FloatPtr * self.channel_count)(
                *(row.ctypes.data_as(FloatPtr) for row in self.buffers))
        if not 0 < frames <= self.block:
            raise ValueError("无效的渲染块长度")
        packets = (Packet * len(events))(*(Packet(*event) for event in events))
        if not self.lib.synth_process(self.handle, self.pointers, frames, packets, len(packets)):
            raise RuntimeError(_message(self.lib.synth_error()))
        return self.buffers[:2, :frames].T

    def idle(self):
        self.lib.synth_idle(self.handle)

    def close(self):
        if self.handle:
            handle, self.handle = self.handle, None
            self.lib.synth_destroy(handle)


class OfflineExports:
    """Own the export subprocess in the application that receives its result."""
    def __init__(self):
        self._render = None
        self._notices = queue.SimpleQueue()
        self._busy = False

    def start_render(self, doc, preset_path, output_path, progressCallback, doneCallback):
        if self._render or self._busy:
            raise RuntimeError("正在处理上一项操作。")
        work = tempfile.TemporaryDirectory(prefix="UnaCorda-")
        folder = Path(work.name)
        cancel = folder / "cancel"
        try:
            selected = Path(preset_path).resolve()
            state = selected if selected.suffix.lower() == ".sf2" else folder / "current.vsynpreset"
            rate = self.prepare_render_state(state, selected)
            payload = folder / "take.json"
            with payload.open("w", encoding="utf-8") as f:
                json.dump({"duration": doc.duration, "events": list(doc.events())}, f, allow_nan=False)
            proc = subprocess.Popen([sys.executable, "-X", "utf8", "-u", str(ROOT / "offline.py"),
                                     "--events", str(payload), "--preset", str(state),
                                     "--output", str(Path(output_path).resolve()), "--rate", str(rate),
                                     "--cancel-file", str(cancel)],
                                    stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
                                    encoding="utf-8", errors="replace", cwd=folder,
                                    creationflags=(subprocess.CREATE_NO_WINDOW |
                                                   subprocess.BELOW_NORMAL_PRIORITY_CLASS))
        except BaseException:
            work.cleanup()
            raise
        self._render = (cancel, progressCallback, doneCallback)

        def collect():
            diagnostics = []
            try:
                with proc.stdout:
                    for line in proc.stdout:
                        if line.startswith("PROGRESS "):
                            self._notices.put(("progress", float(line.split()[1])))
                        elif line.strip():
                            diagnostics = (diagnostics + [line.strip()])[-8:]
                code = proc.wait()
                error = None if code == 0 else ("导出已取消" if cancel.exists()
                        else "\n".join(diagnostics) or f"导出进程退出码 {code}")
            except Exception as exc:
                error = str(exc)
            finally:
                work.cleanup()
            self._notices.put(("done", error))

        threading.Thread(target=collect, name="audio-export", daemon=False).start()

    def cancel_render(self):
        if self._render:
            try:
                self._render[0].touch()
            except FileNotFoundError:
                pass  # worker has already committed and cleaned its temporary folder

    def poll_exports(self):
        while not self._notices.empty():
            kind, value = self._notices.get_nowait()
            if not self._render:
                continue
            _, progress, done = self._render
            if kind == "progress":
                progress(value)
            else:
                self._render = None
                done(value)


class Backend(OfflineExports):
    def __init__(self, session_dir=None):
        super().__init__()
        self.lib = _native()
        self.synth = None
        self.active_asio = ""
        self.preset_path = None
        self._panel = self._panel_path = None
        self._session = tempfile.TemporaryDirectory(prefix="UnaCorda-session-", dir=session_dir)
        self._live_source = Path(self._session.name) / "loaded.vsynpreset"
        self._live_panel_opened = False
        self._watch_factory = False
        self._remembered = {}
        self._snapshot_number = 0
        self._idle_entered = False
        self.preparation_changed = None
        self._times = (ct.c_double * 1024)()
        self._bytes = (ct.c_ubyte * 3072)()
        # Enough for a full display ring or a complete 16-channel key snapshot.
        # Limit each GUI poll to one native read even if more input is arriving.
        self._view_times = (ct.c_double * 2304)()
        self._view_bytes = (ct.c_ubyte * (3 * 2304))()

    def _checked(self, ok):
        if not ok:
            raise RuntimeError(_message(self.lib.live_error()))

    def devices(self):
        raw = self.lib.live_devices()
        self._checked(raw)
        return json.loads(raw.decode("utf-8"))

    def set_window(self, hwnd):
        get_root = ct.windll.user32.GetAncestor
        get_root.argtypes, get_root.restype = [ct.c_void_p, ct.c_uint], ct.c_void_p
        self.lib.live_set_window(get_root(hwnd, 2) or hwnd)

    def presets(self):
        self.preset_warning = ""
        if getattr(self, "_watch_factory", False):
            self._remember(self.synth or self._panel, factory_browser_state())
        settings = _settings("Vienna Synchron Pianos")
        folders = [Path.home() / "Documents"]
        custom = None
        if settings.get("userdatafolder"):
            try:
                custom = Path(os.path.expandvars(settings["userdatafolder"])).expanduser()
                if custom.is_absolute() and custom != Path(custom.anchor) and custom.is_dir():
                    folders.insert(0, custom)
                else:
                    custom = None
            except (OSError, RuntimeError, ValueError):
                self.preset_warning = f"无法读取预设目录，已跳过：{settings['userdatafolder']}"
                custom = None
        shell_folder = ct.create_unicode_buffer(32768)
        if ct.windll.shell32.SHGetFolderPathW(None, 5, None, 0, shell_folder) == 0:
            folders.append(Path(shell_folder.value))
        found = {}
        scan_paths = _settings("Vienna Synchron").get("volumescanpaths", "")
        if D274_PLAYER_STATE.is_file() and _has_full_d274(scan_paths):
            found[D274_PLAYER] = D274_PLAYER_STATE
        try:
            if next(vsl_plugin.candidates(), None):
                found[FACTORY_BROWSER] = factory_browser_state()
        except (OSError, RuntimeError, ValueError) as exc:
            self.preset_warning = f"无法查找 VSL 插件：{exc}"
        seen = set(found.values())

        def include(path, label):
            try:
                path = path.resolve(strict=True)
                if path in seen or not path.is_file():
                    return
            except (OSError, RuntimeError, ValueError):
                return
            seen.add(path)
            name = label
            i = 2
            while name in found:
                name = f"{label} ({i})"
                i += 1
            found[name] = path

        roots = []
        for docs in dict.fromkeys(folders):
            roots.extend([docs / "VSL/Vienna Synchron Pianos/Presets", docs / "Presets"])
        if custom is not None:
            try:
                if custom.name.lower() == "presets" or (custom not in folders[1:]
                        and custom != Path.home() and not any(root.is_dir() for root in roots[:2])):
                    roots.append(custom)
                else:
                    for path in sorted(custom.glob("*.vsynpreset")):
                        include(path, path.stem)
            except (OSError, ValueError):
                self.preset_warning = f"无法读取预设目录，已跳过：{custom}"
        def scan_error(exc):
            # The optional legacy and modern locations need not both exist.
            if not isinstance(exc, (FileNotFoundError, NotADirectoryError)):
                self.preset_warning = f"无法读取预设目录，已跳过：{exc.filename}"

        for root in dict.fromkeys(roots):
            for folder, subdirs, files in os.walk(root, onerror=scan_error):
                subdirs.sort(key=str.casefold)
                for name in sorted(files, key=str.casefold):
                    if name.lower().endswith(".vsynpreset"):
                        path = Path(folder) / name
                        include(path, path.relative_to(root).with_suffix("").as_posix())
        for label, path in factory_selections():
            include(path, label)
        for path in external_presets():
            include(path, path.stem)
        # Keep existing playable presets ahead of an unopened factory browser.
        if found.get(FACTORY_BROWSER) == factory_browser_state():
            found[FACTORY_BROWSER] = found.pop(FACTORY_BROWSER)
        return found

    def defaults(self):
        cfg = _settings("Vienna Synchron Pianos Standalone")
        return {"asio": cfg.get("audiodevice", "").removeprefix("ASIO:").strip(),
                "midi": cfg.get("mididevices", ""),
                "preset": D274_PLAYER}

    def _prepare_stage(self, message, step, total):
        if self.preparation_changed:
            self.preparation_changed(message, step, total)

    def audio_settings(self):
        info = _standalone_audio()
        engine = _settings("Vienna Synchron Pianos")
        # The native Engine panel saves this separately from disk streaming threads.
        multicore = engine.get("multithreadingprocessing", "").strip().casefold()
        info.update(
            preset_warning=getattr(self, "preset_warning", ""),
            multicore={"true": True, "false": False, "1": True, "0": False}.get(multicore),
            stream_threads=_positive_setting(engine, "streamthreadscount", 1024),
            preload_samples=_positive_setting(engine, "globalprecache", 2**31-1),
            active_asio=self.active_asio, active_rate=0, active_frames=0, buffer_limits=None,
        )
        instrument = self.synth or self._panel
        info["loaded_plugin"] = str(instrument.dll) if instrument and instrument.dll else ""
        if self.synth:
            info.update(active_rate=self.lib.live_rate(), active_frames=self.lib.live_block(),
                        buffer_limits={name: getattr(self.lib, "live_buffer_" + name)()
                                       for name in ("min", "max", "step", "preferred")})
        return info

    def start(self, asio, midi, preset_path, rate=None, frames=None):
        if self._render or self._busy:
            raise RuntimeError("请先等当前操作完成。")
        if rate is None and frames is None:
            rate, frames = load_audio_profile(asio)
        source = _standalone_audio() if -1 in (rate, frames) else {}
        rate, frames = resolve_audio_profile(asio, rate, frames, source)
        path = Path(preset_path).resolve()
        self.stop()
        self.close_panel()
        self._busy = True
        try:
            route = "WASAPI" if asio.startswith("WASAPI: ") else "ASIO"
            self._prepare_stage(f"正在连接 {route} 输出与 MIDI 输入…", 1, 3)
            self._checked(self.lib.live_open_config(asio.encode(), midi.encode(), rate, frames))
            rate, block = self.lib.live_rate(), self.lib.live_block()
            soundfont = path.suffix.lower() == ".sf2"
            self._prepare_stage("正在载入 SF2 钢琴采样…" if soundfont else "正在载入 VSL 钢琴采样…", 2, 3)
            # Keep the loaded program bytes for exports independent of the live VST.
            source = path
            if path == factory_browser_state() and not self._source(path).is_file():
                source = None
            elif not soundfont:
                shutil.copyfile(self._source(path), self._live_source)
                source = self._live_source
            self.synth = self._open_synth(path, source, rate, block)
            self._prepare_stage("正在启动实时监听…", 3, 3)
            self.set_monitor_db(load_monitor_db(path))
            self._checked(self.lib.live_start(self.synth.handle))
            self.preset_path = path
            self.active_asio = asio
        except BaseException as exc:
            # A translated Win32 exception invalidates the engine. Its owner
            # will retire this process without re-entering the driver or VST.
            if not native_exception(exc):
                self.stop(remember=False)
            raise
        finally:
            self._busy = False

    def _open_synth(self, path, source, rate, block):
        if path != factory_browser_state():
            return NativeSynth(source, rate, block)
        try:
            return NativeSynth(source, rate, block, browser=True)
        except RuntimeError:
            if source is None:
                raise
            # Let the user pick a new piano when a previous selection is no longer loadable.
            return NativeSynth(None, rate, block, browser=True)

    def _source(self, path):
        return self._remembered.get(path, path)

    def _remember(self, synth, source):
        if source == factory_browser_state():
            source.parent.mkdir(parents=True, exist_ok=True)
            with tempfile.TemporaryDirectory(dir=source.parent) as work:
                path = Path(work) / "current.vsynpreset"
                self._write_state(path, synth)
                os.replace(path, source)
                remember_factory(source)
            return
        self._snapshot_number += 1
        path = Path(self._session.name) / f"sound-{self._snapshot_number}.vsynpreset"
        self._write_state(path, synth)
        previous = self._remembered.get(source)
        self._remembered[source] = path
        if previous:
            previous.unlink(missing_ok=True)

    def close_panel(self):
        panel, path = self._panel, self._panel_path
        self._panel = self._panel_path = None
        if panel:
            self._watch_factory = False
            try:
                self._remember(panel, path)
            finally:
                panel.close()

    def stop(self, remember=True):
        self._preview = False
        self.lib.live_stop()
        self.active_asio = ""
        synth, self.synth = self.synth, None
        path, self.preset_path = self.preset_path, None
        if synth:
            self._watch_factory = False
            try:
                if remember and path and self._live_panel_opened:
                    self._remember(synth, path)
            finally:
                self._live_panel_opened = False
                synth.close()

    def close(self):
        self.cancel_render()
        try:
            self.stop(remember=self.preset_path == factory_browser_state())
            if self._panel_path == factory_browser_state():
                self.close_panel()
            elif self._panel:
                self._panel.close()
                self._panel = None
        finally:
            self._session.cleanup()

    def record(self, enabled):
        if enabled:
            self._stop_preview()
        self._checked(self.lib.live_record(int(enabled)))

    def set_monitor_db(self, db):
        self._checked(self.lib.live_monitor_db(db))

    def virtual_key(self, pitch, velocity, pressed_at=None):
        age = 0. if pressed_at is None else max(0., time.perf_counter() - pressed_at)
        self._checked(self.lib.live_virtual_key(pitch, velocity, age))

    def drain(self):
        result = []
        while True:
            n = self.lib.live_read(self._times, self._bytes, len(self._times))
            if n < 0:
                raise RuntimeError(_message(self.lib.live_error()))
            result.extend((self._times[i], *self._bytes[3*i:3*i+3]) for i in range(n))
            if n < len(self._times):
                return result

    def dropped(self):
        return self.lib.live_dropped()

    def practice_drain(self):
        n = self.lib.live_read_practice(self._view_times, self._view_bytes, len(self._view_times))
        return [(self._view_times[i], *self._view_bytes[3*i:3*i+3]) for i in range(n)]

    def practice_seconds(self):
        return self.lib.live_practice_seconds()

    def record_seconds(self):
        return self.lib.live_record_seconds()

    def info(self):
        if not self.synth:
            return "监听已关闭"
        rate, block, latency = self.lib.live_rate(), self.lib.live_block(), self.lib.live_latency()
        text = f"{rate / 1000:g} kHz   ·   {block} 帧"
        if latency >= 0 and rate:
            text += f"   ·   驱动输出 {latency * 1000 / rate:.2f} ms"
        return (text + f"   ·   驱动过载 {self.lib.live_overloads()} / 回调超时 {self.lib.live_overruns()}"
                + f" / 削波块 {self.lib.live_clipped_blocks()}")

    def has_instrument(self):
        return self.synth is not None or self._panel is not None

    def editor(self, preset=None):
        if Path(self.preset_path or preset or "").suffix.lower() == ".sf2":
            raise ValueError("SF2 使用内置音源。")
        if self.synth:
            self.lib.synth_editor(self.synth.handle, 1)
            self._live_panel_opened = True
            self._watch_factory = self.preset_path == factory_browser_state()
            return
        if self._render or self._busy:
            raise RuntimeError("请先等当前操作完成。")
        path = Path(preset).resolve()
        if self._panel_path != path:
            self._prepare_stage("正在载入 VSL 面板音色…", 1, 2)
            self.close_panel()
            self._busy = True
            try:
                rate = self._offline_rate()
                source = self._source(path)
                if path == factory_browser_state() and not source.is_file():
                    source = None
                self._panel = self._open_synth(path, source, rate, 256)
                self._panel_path = path
            finally:
                self._busy = False
            self._prepare_stage("正在打开 VSL 音色面板…", 2, 2)
        self.lib.synth_editor(self._panel.handle, 1)
        self._watch_factory = path == factory_browser_state()

    def _write_state(self, path, synth):
        if not self.lib.synth_state(synth.handle, str(Path(path).resolve())):
            raise RuntimeError(_message(self.lib.synth_error()))

    def _snapshot(self, path, selected):
        if self.synth and self.preset_path == selected and (self._live_panel_opened or selected == factory_browser_state()):
            # Read the edited VST program on the host UI thread.
            self._write_state(path, self.synth)
        elif self.synth and self.preset_path == selected:
            shutil.copyfile(self._live_source, path)
        elif self._panel and self._panel_path == selected:
            self._write_state(path, self._panel)
        else:
            shutil.copyfile(self._source(selected), path)

    def export_state(self, path):
        if not self.has_instrument() or self._render:
            raise RuntimeError("请在加载钢琴时保存音色。")
        if self.preset_path and self.preset_path.suffix.lower() == ".sf2":
            raise ValueError("SF2 使用原始音色库文件。")
        target = Path(path).resolve()
        with tempfile.TemporaryDirectory(dir=target.parent) as work:
            state = Path(work) / "current.vsynpreset"
            self._snapshot(state, self.preset_path or self._panel_path)
            os.replace(state, target)
            # The old snapshot belongs to the overwritten program. Other
            # programs may still have unsaved edits in this session.
            self._remembered.pop(target, None)

    def _stop_preview(self):
        if getattr(self, "_preview", False):
            self.stop_playback()

    def preview_note(self, channel, pitch, velocity, duration, release):
        self.playback([(0., 0x90 | channel, pitch, velocity),
                       (duration, 0x80 | channel, pitch, release)])
        self._preview = True

    def playback(self, events):
        self._stop_preview()
        rows = events if isinstance(events, list) else list(events)
        times = (ct.c_double * len(rows))(*(row[0] for row in rows))
        data = (ct.c_ubyte * (3 * len(rows)))(*(v for row in rows for v in row[1:]))
        self._checked(self.lib.live_play(times, data, len(rows)))

    def stop_playback(self):
        self._preview = False
        self.lib.live_cancel_play()

    def set_playhead(self, source, seconds):
        """Send a document revision once; later requests contain only a new time."""
        if seconds is None:
            # Capture the audio clock before cancellation clears its position.
            position = self.position() if self.playing() else None
            sampled = time.perf_counter()
            self.stop_playback()
            return False, sampled, position
        self.stop_playback()
        if source is not None:
            duration, events = source
            # The editor already paired/closed the original recording. Preserve
            # imported pedal state and the exact end-of-track while chasing.
            self._timeline = Document.from_events(events, duration, close_gates=False)
        rows = list(self._timeline.events_from(seconds))
        if rows:
            self.playback(rows)
        return bool(rows), time.perf_counter()

    def snapshot(self, record, visual, transport, meter):
        frame = {}
        if record:
            frame["recorded"] = self.drain()
            frame["record_seconds"] = self.record_seconds()
        if visual:
            frame["practice"] = self.practice_drain()
            frame["practice_seconds"] = self.practice_seconds()
            frame["practice_sampled"] = time.perf_counter()
        if transport:
            frame["position"] = self.position()
            frame["sampled"] = time.perf_counter()
            frame["playing"] = self.playing()
        if meter:
            frame["info"] = self.info()
        return frame

    def playing(self):
        return bool(self.lib.live_playing())

    def position(self):
        return self.lib.live_position()

    def prepare_render_state(self, state, selected):
        if Path(selected).suffix.lower() != ".sf2":
            self._snapshot(state, selected)
        return export_sample_rate(self.lib.live_rate()) if self.synth else self._offline_rate()

    def _offline_rate(self):
        return export_sample_rate(_settings("Vienna Synchron Pianos Standalone").get("samplerate"))

    def idle(self):
        # The VSL editor itself can dispatch a window message. Never enter it twice.
        if self._busy or self._idle_entered:
            return
        self._idle_entered = True
        try:
            if self.synth:
                self.synth.idle()
            elif self._panel:
                self._panel.idle()
            if self._watch_factory:
                synth = self.synth or self._panel
                if synth and not self.lib.synth_editor_visible(synth.handle):
                    self._watch_factory = False
                    self._remember(synth, factory_browser_state())
            self.poll_exports()
            if self.synth and self.lib.live_fault():
                raise RuntimeError(_message(self.lib.live_error()))
        finally:
            self._idle_entered = False
