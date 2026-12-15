import io
import os
from pathlib import Path
import subprocess
import tempfile
import threading
import tkinter as tk
from tkinter import ttk
import unittest
from unittest.mock import Mock, patch

import backend
from audio_preferences import load_audio_profile, load_monitor_db, load_plugin_path
from display_quality import DEFAULT_PROFILE, PROFILES, load_profile
from mididoc import Document
from paper_ui import PaperDesk
from piano_ui import Studio
from test_recording_view import MidiSource


class SoundSettingsTest(unittest.TestCase):
    def setUp(self):
        try:
            self.root = tk.Tk()
        except tk.TclError as exc:
            self.skipTest(str(exc))
        self.addCleanup(self.close_window)
        self.source = MidiSource()
        self.routes = self.source.devices()
        self.source.devices = lambda: self.routes

    def close_window(self):
        self.root.update_idletasks()
        for timer in self.root.tk.call("after", "info"):
            self.root.after_cancel(timer)
        self.root.destroy()

    def studio(self):
        app = Studio(self.root, self.source)
        self.root.update_idletasks()
        for timer in self.root.tk.call("after", "info"):
            self.root.after_cancel(timer)
        return app

    @staticmethod
    def descendants(dialog):
        children = list(dialog.winfo_children())
        for widget in children:
            children.extend(widget.winfo_children())
        return children

    @staticmethod
    def buttons(dialog):
        return {widget.cget("text"): widget for widget in SoundSettingsTest.descendants(dialog)
                if isinstance(widget, ttk.Button)}

    def test_apply_soundfont_without_devices(self):
        self.routes.update(asio=[], midi=[])
        app = self.studio()
        with tempfile.TemporaryDirectory() as folder:
            sf = Path(folder) / "钢琴.sf2"
            sf.touch()
            dlg = self.open_tray(app)
            self.assertEqual(self.tray_picker(dlg, "音频输出").get(), "仅离线导出")
            actions = self.buttons(dlg)
            with patch("piano_ui.filedialog.askopenfilename", return_value=str(sf)):
                actions["浏览预设…"].invoke()
            actions["应用"].invoke()
            self.assertFalse(dlg.winfo_exists())
            self.assertEqual(app.instrument.get(), "钢琴")
            self.assertIn("可离线导出", app.status.get())
            self.assertFalse(app.live)
            self.assertEqual(self.source.starts, 0)

    def test_reopen_after_save_as_reads_new_contents_and_keeps_edits_on_failure(self):
        app = self.studio()
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "同名.mid"
            doc = Document.from_events([(0., 144, 60, 70), (1., 128, 60, 0)])
            doc.save(path)
            doc.update_note(0, 0., 1., 60, 110)
            app.set_doc(doc, dirty=True)
            with patch("piano_ui.messagebox.askyesnocancel", return_value=True), \
                    patch("piano_ui.filedialog.asksaveasfilename", return_value=str(path)):
                with patch.object(Document, "save", side_effect=PermissionError), patch.object(app, "error"):
                    app.open_path(path)
                    self.assertTrue(app.dirty)
                    self.assertIs(app.doc, doc)
                app.open_path(path)
            self.assertEqual(app.doc.notes[0].velocity, 110)
            self.assertFalse(app.dirty)
            app.doc.add_note(1., 2., 69, 80)
            self.assertTrue(app.save())
            self.assertEqual(Document.load(path).notes[0].velocity, 110)

    def test_missing_presets_and_repeated_errors_leave_routes_and_actions_available(self):
        self.source.presets = Mock(side_effect=PermissionError("旧目录"))
        self.source.devices = Mock(return_value=self.routes)
        app = self.studio()
        self.assertEqual(app.devices, self.routes)
        app.add_preset("Piano.vsynpreset")
        self.source.start = Mock(side_effect=RuntimeError("插件加载失败\n" + "long path " * 50))
        with patch("piano_ui.monitor_work_area", return_value=(0, 0, 800, 480)):
            tray = self.open_tray(app)
            picker = next(w for w in self.descendants(tray) if isinstance(w, ttk.Combobox)
                          and "Piano" in w.cget("values"))
            picker.set("Piano")
            for _ in range(2):
                retry = self.buttons(tray)["重新连接"]
                retry.invoke()
                self.root.update()
                self.assertTrue(retry.winfo_viewable())
                self.assertLessEqual(retry.winfo_rooty() + retry.winfo_height(), 480)
                self.assertTrue(self.buttons(tray)["详情…"].winfo_viewable())
            self.assertGreaterEqual(self.source.devices.call_count, 2)

    def test_shared_output_renegotiates_only_on_return_to_default(self):
        app = self.studio()
        output = "WASAPI: device"
        actual = dict(active_asio=output, active_rate=96000, active_frames=4096,
                      buffer_limits={"preferred": 4096})
        app.active_audio_profile = (96000, 4096)
        self.assertFalse(app.output_matches(output, (-1, -1), actual))
        self.assertFalse(app.output_matches(output, (96000, 0), actual))
        app.active_audio_profile = (-1, -1)
        self.assertTrue(app.output_matches(output, (-1, -1), actual))

    def test_factory_button_opens_without_audio_and_tray_discovers_new_selections(self):
        self.routes.update(asio=[], midi=[])
        app = self.studio()
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, LOCALAPPDATA=tmp):
            state = backend.factory_browser_state()
            app.add_preset(Path(tmp) / (backend.FACTORY_BROWSER + ".vsynpreset"))
            catalog = {backend.FACTORY_BROWSER: state}
            self.source.presets = lambda: catalog
            self.source.editor = Mock()
            self.buttons(self.open_tray(app))["原厂预设…"].invoke()
            self.source.editor.assert_called_once_with(state)
            self.assertFalse(state.exists())
            self.assertFalse(app.live)
            self.assertEqual(self.source.starts, 0)
            label = "原厂 / steinway / Concert"
            catalog[label] = state.parent / "Factory" / "concert.vsynpreset"
            dlg = self.open_tray(app)
            picker = next(w for w in self.descendants(dlg)
                          if isinstance(w, ttk.Combobox) and label in w.cget("values"))
            self.assertIn(label, picker.cget("values"))
            picker.set(label)
            self.buttons(dlg)["应用"].invoke()
            self.assertEqual(app.instrument.get(), label)
            self.source.editor.assert_called_once()

    def test_connect_refreshes_hot_plugged_midi_without_restarting_unchanged_route(self):
        self.routes["midi"] = []
        app = self.studio()
        dialog = app.sound_settings()
        self.buttons(dialog)["应用"].invoke()
        self.assertFalse(dialog.winfo_exists())
        self.assertTrue(app.live)
        self.assertEqual(app.sound_btn.cget("text"), "Piano")
        self.assertEqual((self.source.starts, self.source.stops), (1, 0))
        self.routes["midi"].append("Keyboard MIDI Port")
        dialog = app.sound_settings()
        midi = next(w for w in self.descendants(dialog)
                    if isinstance(w, ttk.Combobox) and "仅屏幕琴键" in w.cget("values"))
        self.assertEqual(midi.get(), "仅屏幕琴键")
        midi.set("Keyboard MIDI Port")
        self.buttons(dialog)["应用"].invoke()
        self.assertFalse(dialog.winfo_exists())
        self.assertEqual(app.sound_btn.cget("text"), "Piano")
        self.assertEqual(app.midi.get(), "Keyboard MIDI Port")
        self.buttons(app.sound_settings())["应用"].invoke()
        self.assertEqual((self.source.starts, self.source.stops), (2, 1))

    def test_display_preference_is_immediate_and_does_not_reopen_audio(self):
        with tempfile.TemporaryDirectory() as folder, patch.dict(os.environ, LOCALAPPDATA=folder):
            app = self.studio()
            self.assertEqual(app.display_profile, DEFAULT_PROFILE)
            dialog = app.sound_settings()
            radios = {w.cget("value"): w for w in self.descendants(dialog)
                      if isinstance(w, ttk.Radiobutton)}
            self.assertEqual(set(radios), {"high", "medium", "low"})
            initial = self.source.starts, self.source.stops
            for key in ("high", "medium", "low"):
                radios[key].invoke()
                self.assertEqual(app.display_profile, PROFILES[key])
                self.assertEqual(load_profile(app.display_preference), PROFILES[key])
            self.assertEqual((self.source.starts, self.source.stops), initial)
            dialog.destroy()
            other_root = tk.Tk()
            try:
                other = Studio(other_root, MidiSource())
                self.assertEqual(other.display_profile, PROFILES["low"])
            finally:
                for timer in other_root.tk.splitlist(other_root.tk.call("after", "info")):
                    other_root.after_cancel(timer)
                other_root.destroy()

    def test_legacy_low_graphics_and_unknown_profile(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "display-quality"
            self.assertEqual(load_profile(path), DEFAULT_PROFILE)
            path.with_name("low-graphics").touch()
            self.assertEqual(load_profile(path), PROFILES["low"])
            path.write_text("high", encoding="ascii")
            self.assertEqual(load_profile(path), PROFILES["high"])
            path.write_bytes(b"\xff")
            self.assertEqual(load_profile(path), DEFAULT_PROFILE)

    def test_preparation_is_painted_inside_synchronous_setup_and_clears_on_failure(self):
        observed = []
        owner = threading.get_ident()

        def observe():
            desk = next(w for w in self.root.winfo_children()[0].winfo_children() if isinstance(w, PaperDesk))
            self.assertTrue(desk.winfo_viewable())
            self.assertEqual(threading.get_ident(), owner)
            self.assertEqual(desk.itemcget(desk.preparation_line, "state"), "normal")
            self.assertEqual(desk.itemcget(desk.status_line, "text"), desk.preparation[0])
            left, top, right, bottom = desk.bbox(desk.preparation_line)
            self.assertGreater(right - left, desk.winfo_width() * .9)
            self.assertLessEqual(desk.winfo_height() - bottom, 4)
            observed.append(desk.preparation)

        def observed_call(callback):
            def run(*args):
                observe()
                return callback(*args)
            return run
        for name in ("presets", "start", "stop"):
            setattr(self.source, name, observed_call(getattr(self.source, name)))
        app = self.studio()
        self.assertTrue(app.apply_sound("Piano", "Other ASIO", "Test MIDI"))
        def panel(_):
            observe()
            self.assertTrue(app.busy and app.sound_btn.instate(["disabled"]))
            raise RuntimeError("panel unavailable")
        self.source.editor = panel
        with patch.object(app, "error") as error:
            app.editor()
            self.assertEqual(str(error.call_args.args[0]), "panel unavailable")
        self.assertEqual([row[0] for row in observed], ["正在查找钢琴预设与设备…", "正在连接钢琴音源与设备…",
                                                    "正在释放原音色与设备…", "正在连接钢琴音源与设备…",
                                                    "正在打开 VSL 音色面板…"])
        self.assertFalse(app.busy)
        self.assertEqual(app.desk.itemcget(app.desk.preparation_line, "state"), "hidden")
        self.assertTrue(app.sound_btn.instate(["!disabled"]))

    def test_failed_change_restores_previous_device_and_preset(self):
        app = self.studio()
        self.routes["asio"].append("Busy ASIO")
        original = self.source.start
        def start(asio, midi, preset):
            if asio == "Busy ASIO":
                raise RuntimeError("device occupied")
            original(asio, midi, preset)
        with patch.object(self.source, "start", side_effect=start):
            self.assertFalse(app.apply_sound("Piano", "Busy ASIO", "Test MIDI"))
        self.assertIn("device occupied", app.status.get())
        self.assertEqual((app.asio.get(), app.active_preset, app.sound_btn.cget("text")),
                         ("Test ASIO", "Piano", "Piano"))

    def install_audio_settings(self):
        # Model the driver's accepted rate and buffer separately from the policy
        # stored for its next connection. No physical device is opened.
        starts = []
        state = {"standalone_asio": "Test ASIO", "standalone_rate": 48000, "standalone_frames": 0,
                 "stream_threads": 6, "preload_samples": 8192, "buffer_limits": {
                     "min": 32, "max": 1024, "step": -1, "preferred": 256},
                 "active_asio": "", "active_rate": 0, "active_frames": 0}
        self.source.audio_settings = lambda: state.copy()
        self.source.info = lambda: f"{state['active_rate']} Hz · {state['active_frames']} 帧 · 驱动过载 0 / 回调超时 0"

        def start(asio, midi, preset, *args):
            rate, frames = args or load_audio_profile(asio)
            starts.append((asio, rate, frames))
            if state["standalone_asio"] == asio:
                if rate == -1:
                    rate = state["standalone_rate"]
                if frames == -1:
                    frames = state["standalone_frames"]
            if frames == 77:
                raise RuntimeError("驱动不支持 77 帧")
            state.update(active_asio=asio, active_rate=rate if rate > 0 else state["active_rate"] or 48000,
                         active_frames=frames if frames > 0 else state["buffer_limits"]["preferred"])

        self.source.start = start
        return starts, state

    def open_tray(self, app):
        app.sound_btn.invoke()
        self.root.update()
        tray = self.root.grab_current()
        self.assertTrue(tray.winfo_viewable())
        return tray

    @staticmethod
    def tray_picker(tray, title):
        for frame in SoundSettingsTest.descendants(tray):
            for name in frame.grid_slaves(column=0):
                if name.cget("text") == title:
                    return frame.grid_slaves(row=name.grid_info()["row"], column=1)[0]
        raise AssertionError(f"Missing selector: {title}")

    def test_audio_tray_reads_vsl_applies_and_remembers_per_driver(self):
        with tempfile.TemporaryDirectory() as folder, patch.dict(os.environ, LOCALAPPDATA=folder):
            starts, state = self.install_audio_settings()
            state["multicore"] = True
            self.routes["asio"].append("Other ASIO")
            app = self.studio()
            tray = self.open_tray(app)
            self.assertTrue(any("多核处理：已开启" in w.cget("text") for w in self.descendants(tray)
                                if "text" in w.keys()))
            self.assertEqual(self.tray_picker(tray, "采样率").get(), "跟随 VSL（48000 Hz）")
            self.assertEqual(self.tray_picker(tray, "音频缓冲").get(), "跟随 VSL（驱动推荐）")
            self.assertIn("256 帧", app.device_text.get())
            self.buttons(tray)["应用"].invoke()
            self.assertEqual(len(starts), 1)
            tray = self.open_tray(app)
            self.tray_picker(tray, "采样率").set("44100 Hz")
            self.tray_picker(tray, "音频缓冲").set("512")
            self.buttons(tray)["应用"].invoke()
            self.assertFalse(tray.winfo_exists())
            self.assertEqual(starts[-1], ("Test ASIO", 44100, 512))
            self.assertIn("44100 Hz · 512 帧", app.device_text.get())
            self.assertEqual(load_audio_profile("Test ASIO"), (44100, 512))
            tray = self.open_tray(app)
            self.assertEqual(self.tray_picker(tray, "音频缓冲").get(), "512 帧")
            self.tray_picker(tray, "音频输出").set("Other ASIO")
            self.assertIn("此设备", self.tray_picker(tray, "音频缓冲").get())
            self.tray_picker(tray, "音频输出").set("Test ASIO")
            self.assertEqual(self.tray_picker(tray, "采样率").get(), "44100 Hz")
            self.buttons(tray)["应用"].invoke()
            self.assertEqual(len(starts), 2)

    def test_follow_rechecks_vsl_and_driver_then_pins_matching_output_without_restart(self):
        with tempfile.TemporaryDirectory() as folder, patch.dict(os.environ, LOCALAPPDATA=folder):
            starts, state = self.install_audio_settings()
            app = self.studio()
            state["standalone_rate"] = 96000
            tray = self.open_tray(app)
            self.assertIn("96000 Hz", self.tray_picker(tray, "采样率").get())
            self.assertIn("48000 Hz", app.device_text.get())
            self.buttons(tray)["应用"].invoke()
            self.assertEqual((state["active_rate"], state["active_frames"]), (96000, 256))
            self.assertEqual(len(starts), 2)
            state["buffer_limits"]["preferred"] = 512
            self.buttons(self.open_tray(app))["应用"].invoke()
            self.assertEqual(state["active_frames"], 512)
            self.assertEqual(len(starts), 3)
            state["standalone_frames"] = 77
            tray = self.open_tray(app)
            self.buttons(tray)["应用"].invoke()
            self.assertEqual(starts[-2:], [("Test ASIO", -1, -1), ("Test ASIO", 96000, 512)])
            self.assertTrue(app.live)
            self.assertEqual(app.active_audio_profile, (-1, -1))
            self.assertEqual((state["active_rate"], state["active_frames"]), (96000, 512))
            self.tray_picker(tray, "采样率").set("96000 Hz")
            self.tray_picker(tray, "音频缓冲").set("512 帧")
            self.buttons(tray)["应用"].invoke()
            self.assertFalse(tray.winfo_exists())
            self.assertEqual(len(starts), 5)
            self.assertEqual(load_audio_profile("Test ASIO"), (96000, 512))

    def test_audio_tray_keeps_unsaved_take_on_invalid_or_rejected_buffer(self):
        with tempfile.TemporaryDirectory() as folder, patch.dict(os.environ, LOCALAPPDATA=folder):
            starts, _ = self.install_audio_settings()
            app = self.studio()
            doc = Document.from_events([(0., 0x90, 62, 31), (.25, 0x80, 62, 15)])
            app.set_doc(doc, dirty=True, recorded=True)
            tray = self.open_tray(app)
            frames = self.tray_picker(tray, "音频缓冲")
            frames.set("invalid")
            self.buttons(tray)["应用"].invoke()
            self.assertEqual(len(starts), 1)
            self.assertTrue(tray.winfo_viewable())
            frames.set("77")
            self.buttons(tray)["应用"].invoke()
            self.assertEqual(starts[-2:], [("Test ASIO", -1, 77), ("Test ASIO", 48000, 256)])
            self.assertTrue(app.live and app.dirty and app.recorded_document)
            self.assertIs(app.doc, doc)
            self.assertEqual(load_audio_profile("Test ASIO"), (-1, -1))
            self.assertIn("驱动不支持 77 帧", app.status.get())
            self.buttons(tray)["取消"].invoke()
            tray = self.open_tray(app)
            self.assertEqual(self.tray_picker(tray, "音频缓冲").get(), "跟随 VSL（驱动推荐）")
            frames = self.tray_picker(tray, "音频缓冲")
            frames.set("512 帧")
            self.source.editor = Mock()
            self.buttons(tray)["VSL 音色与引擎…"].invoke()
            self.source.editor.assert_called_once()
            self.assertEqual(len(starts), 3)

    def test_monitor_gain_is_live_and_saved_only_for_selected_preset(self):
        with tempfile.TemporaryDirectory() as folder, patch.dict(os.environ, LOCALAPPDATA=folder):
            app = self.studio()
            self.source.set_monitor_db = Mock()
            tray = self.open_tray(app)
            gain = self.tray_picker(tray, "监听增益")
            gain.set("-3 dB")
            gain.event_generate("<<ComboboxSelected>>")
            self.root.update()
            self.source.set_monitor_db.assert_called_once_with(-3)
            self.assertEqual(load_monitor_db(app.presets["Piano"]), -3)
            self.assertEqual(load_monitor_db(Path(folder) / "other.vsynpreset"), 0)
            self.buttons(tray)["取消"].invoke()
            self.assertEqual(self.tray_picker(self.open_tray(app), "监听增益").get(), "-3 dB")

    def test_plugin_location_is_available_offline_and_retains_choice_on_rejection(self):
        with tempfile.TemporaryDirectory() as folder, patch.dict(os.environ, LOCALAPPDATA=folder):
            app = self.studio()
            app.end_live()
            tray = self.open_tray(app)
            self.source.presets = lambda: {backend.FACTORY_BROWSER: backend.factory_browser_state()}
            self.tray_picker(tray, "音频缓冲").set("512")
            self.buttons(tray)["VSL 插件位置…"].invoke()
            dialog = self.root.grab_current()
            valid = Path(folder) / "Vienna Synchron Pianos.dll"
            valid.touch()
            with patch("piano_ui.filedialog.askopenfilename", return_value=str(valid)), \
                    patch("vsl_plugin.verify_choice") as verify:
                self.buttons(dialog)["选择插件文件…"].invoke()
                verify.assert_called_once_with(valid)
                self.assertEqual(load_plugin_path(), valid)
                self.assertTrue(self.buttons(tray)["原厂预设…"].winfo_manager())
                self.assertEqual(self.tray_picker(tray, "音频缓冲").get(), "512")
            with patch("piano_ui.filedialog.askopenfilename", return_value=str(valid.with_suffix(".vst3"))):
                self.buttons(dialog)["选择插件文件…"].invoke()
            self.assertEqual(load_plugin_path(), valid)
            self.buttons(dialog)["恢复自动查找"].invoke()
            self.assertIsNone(load_plugin_path())
            self.buttons(dialog)["返回"].invoke()
            self.assertEqual(self.root.grab_current(), tray)

    def test_minifuse_panel_releases_tray_without_applying_a_pending_route(self):
        self.install_audio_settings()
        self.routes["asio"].append("MiniFuse ASIO Driver")
        installed = Path("MiniFuse Control Center.exe")
        with patch("piano_ui.minifuse_control_center",
                   side_effect=lambda name: installed if name == "MiniFuse ASIO Driver" else None):
            app = self.studio()
            tray = self.open_tray(app)
            panel = self.buttons(tray)["MiniFuse 面板"]
            self.assertFalse(panel.winfo_viewable())
            self.tray_picker(tray, "音频输出").set("MiniFuse ASIO Driver")
            self.root.update()
            self.assertTrue(panel.winfo_viewable())
            self.tray_picker(tray, "音频缓冲").set("512")
            with patch("piano_ui.os.startfile") as launch:
                panel.invoke()
                launch.assert_called_once_with(installed)
            self.assertIsNone(self.root.grab_current())
            self.assertFalse(tray.winfo_exists())
            self.assertTrue(app.live)
            self.assertEqual(app.asio.get(), "Test ASIO")

    def test_worker_progress_replaces_preparation_then_clears_on_success_or_error(self):
        app = self.studio()
        self.source.start_render = Mock()
        for failure in (None, "encode failed"):
            app.do_render(Path("take.wav"))
            self.assertTrue(app.desk.preparation and app.rendering and app.live)
            progress, done = self.source.start_render.call_args.args[-2:]
            with patch.object(app.root, "after"), patch.object(app, "error") as error:
                progress(.375)
                app.poll()
                self.assertEqual(app.desk.render_percent, 38)
                self.assertIn("38%", app.status.get())
                image = app.desk.preparation_image
                w = image.width()
                self.assertNotEqual(image.get(w*37//100, 2), image.get(w*39//100, 2))
                progress(.379)
                app.poll()
                self.assertIs(image, app.desk.preparation_image)
                done(failure)
                app.poll()
                self.assertIsNone(app.desk.render_percent)
                self.assertFalse(app.rendering or app.desk.preparation)
                self.assertEqual(app.desk.itemcget(app.desk.preparation_line, "state"), "hidden")
                self.assertEqual(error.call_count, int(failure is not None))

    def test_device_notifications_are_coalesced_and_keep_the_take_and_audio_route(self):
        app = self.studio()
        self.source.devices = Mock(return_value=self.routes)
        app.record()
        def notify():
            app.devices_changed()
            app.devices_changed()
            with patch.object(self.root, "after"):
                app.poll()
        notify()
        self.assertTrue(app.recording)
        self.source.devices.assert_called_once()
        self.source.on_stop = [(0., 0x90, 63, 92), (.8, 0x80, 63, 30)]
        self.routes["midi"] = []
        notify()
        self.assertTrue(app.live and app.dirty)
        self.assertFalse(app.recording)
        self.assertEqual(app.doc.notes[0].pitch, 63)
        self.assertIn("无 MIDI 输入", app.sound_btn.cget("text"))
        self.assertIn("MIDI 输入已断开", app.status.get())
        self.assertEqual((self.source.starts, self.source.stops), (1, 0))


class LiveExportTest(unittest.TestCase):
    def setUp(self):
        self.native = Mock()
        self.native.live_rate.return_value = 48000
        self.native.live_block.return_value = 256
        self.native.live_fault.return_value = 0
        with patch.object(backend, "_native", return_value=self.native):
            self.host = backend.Backend()
        self.addCleanup(self.host.close)
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.preset = Path(folder.name) / "test.vsynpreset"
        self.preset.write_bytes(b"original")
        self.output = self.preset.with_name("take.wav")
        self.doc = Document.from_events([(0., 0x90, 64, 80), (.4, 0x80, 64, 70)])
        self.synth_factory = self.enterContext(patch.object(backend, "NativeSynth"))
        self.host.start("Test ASIO", "Keyboard", self.preset)
        self.native.reset_mock()

    def test_overwrite_invalidates_only_after_successful_publish(self):
        self.native.synth_state.side_effect = lambda _, path: Path(path).write_bytes(b"edited A")
        self.host.editor()
        other = self.preset.with_name("B.vsynpreset")
        other.write_bytes(b"original B")
        self.host.start("Test ASIO", "", other)
        self.host.editor()
        self.native.synth_state.side_effect = lambda _, path: Path(path).write_bytes(b"edited B")
        with patch("backend.os.replace", side_effect=PermissionError), self.assertRaises(PermissionError):
            self.host.export_state(self.preset)
        self.assertEqual(self.host._source(self.preset).read_bytes(), b"edited A")
        self.host.export_state(self.preset)
        self.host.prepare_render_state(self.output, self.preset)
        self.assertEqual(self.output.read_bytes(), b"edited B")
        self.host.start("Test ASIO", "", self.preset)
        self.assertEqual(self.host._live_source.read_bytes(), b"edited B")

    def test_worker_receives_loaded_bytes_while_monitor_remains_running_on_success_and_failure(self):
        self.preset.write_bytes(b"later change on disk")
        progress, done = [], []
        for code in (0, 1):
            def launch(args, **kwargs):
                state = Path(args[args.index("--preset") + 1])
                self.assertEqual(state.read_bytes(), b"original")
                self.assertTrue(kwargs["creationflags"] & subprocess.BELOW_NORMAL_PRIORITY_CLASS)
                return Mock(stdout=io.StringIO("PROGRESS 0.5\nworker error\n"), wait=lambda: code)
            with patch.object(backend.subprocess, "Popen", side_effect=launch), \
                    patch.object(backend.threading, "Thread",
                                 side_effect=lambda target, **kwargs: Mock(start=target)):
                self.host.start_render(self.doc, self.preset, self.output, progress.append, done.append)
                self.host.idle()
        self.assertEqual(progress, [.5, .5])
        self.assertEqual(done, [None, "worker error"])
        self.native.synth_state.assert_not_called()
        self.native.live_suspend.assert_not_called()
        self.native.live_resume.assert_not_called()
        self.native.live_stop.assert_not_called()

    def test_setup_advances_at_driver_sampler_and_live_start_boundaries(self):
        steps, observed = [], []
        self.host.preparation_changed = lambda text, step, total: steps.append((text, step, total))
        def sample(*args):
            observed.append(steps[-1])
            return Mock(handle=1)
        self.native.live_open_config.side_effect = lambda *_: observed.append(steps[-1]) or True
        self.synth_factory.side_effect = sample
        self.native.live_start.side_effect = lambda *_: observed.append(steps[-1]) or True
        self.host.start("Test ASIO", "Keyboard", self.preset)
        self.assertEqual(observed, [("正在连接 ASIO 输出与 MIDI 输入…", 1, 3),
                                    ("正在载入 VSL 钢琴采样…", 2, 3), ("正在启动实时监听…", 3, 3)])
        self.host.stop()
        self.native.synth_editor.side_effect = lambda *_: observed.append(steps[-1])
        self.host.editor(self.preset)
        self.assertEqual(observed[-2:], [("正在载入 VSL 面板音色…", 1, 2), ("正在打开 VSL 音色面板…", 2, 2)])

    def test_panel_edits_are_saved_without_pausing_and_survive_preset_round_trip(self):
        self.native.synth_state.side_effect = lambda _, path: Path(path).write_bytes(b"panel edit")
        self.host.editor()
        saved = self.preset.with_name("saved.vsynpreset")
        saved.write_bytes(b"older preset")
        self.host.export_state(saved)
        self.assertEqual(saved.read_bytes(), b"panel edit")
        self.native.live_suspend.assert_not_called()
        self.native.live_stop.assert_not_called()
        second = self.preset.with_name("other.vsynpreset")
        second.write_bytes(b"another instrument")
        self.host.start("Test ASIO", "Keyboard", second)
        self.assertEqual(self.host._live_source.read_bytes(), b"another instrument")
        self.host.start("Test ASIO", "Keyboard", self.preset)
        self.assertEqual(self.host._live_source.read_bytes(), b"panel edit")


if __name__ == "__main__":
    unittest.main()
