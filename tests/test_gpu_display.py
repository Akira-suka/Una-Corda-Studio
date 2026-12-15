"""Exercise real tray, clock, and recording paths, including GPU loss without a GPU."""
import os
from pathlib import Path
import tempfile
import time
import tkinter as tk
from tkinter import ttk
import unittest
from unittest.mock import Mock, patch

from display_quality import AnimationTimer, PROFILES, load_display, preference_path, save_profile
from piano_ui import Studio
from test_recording_view import MidiSource


class DisplayPreferenceTest(unittest.TestCase):
    def test_only_an_explicit_valid_gpu_preference_can_start_hardware(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "display-quality"
            for value in ("ultra", "gpu:", "gpu:unknown", "gpu:gpu:high"):
                path.write_text(value, encoding="ascii")
                self.assertEqual(load_display(path), (PROFILES["medium"], False))
            for profile in PROFILES.values():
                save_profile(path, profile, True)
                self.assertEqual(load_display(path), (profile, True))

    def test_timer_requests_balance_and_do_not_retry_failed_requests_each_frame(self):
        with patch("display_quality.ctypes.windll", create=True) as dll:
            api = dll.winmm
            api.timeBeginPeriod.side_effect = [0, 1]
            timer = AnimationTimer()
            for active in (True, True, False, False, True, True, False):
                timer.set_active(active)
            self.assertEqual(api.timeBeginPeriod.call_count, 2)
            api.timeEndPeriod.assert_called_once_with(1)


class DisplayTrayTest(unittest.TestCase):
    def setUp(self):
        tmp = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(patch.dict(os.environ, LOCALAPPDATA=tmp))
        self.renderer = self.enterContext(patch("ink_ribbons.GpuRenderer"))
        self.source = MidiSource()
        try:
            self.root = tk.Tk()
        except tk.TclError as exc:
            self.skipTest(str(exc))
        self.addCleanup(self.teardown_window)
        self.root.report_callback_exception = Mock()

    def teardown_window(self):
        self.root.update_idletasks()
        for timer in self.root.tk.call("after", "info"):
            self.root.after_cancel(timer)
        self.root.destroy()
        self.root.report_callback_exception.assert_not_called()

    def start(self):
        self.app = Studio(self.root, self.source)
        self.root.update_idletasks()
        for timer in self.root.tk.call("after", "info"):
            self.root.after_cancel(timer)
        self.plane = self.app.waterfall._plane
        return self.app

    def buttons(self, dialog):
        self.root.update_idletasks()
        widgets = [dialog]
        for widget in widgets:
            widgets.extend(widget.winfo_children())
        return {w.cget("text"): w for w in widgets
                if isinstance(w, (ttk.Radiobutton, ttk.Checkbutton))}

    def test_tray_retries_and_removes_120_on_disconnect_or_device_loss(self):
        app = self.start()
        self.renderer.assert_not_called()
        tray = app.sound_settings()
        choices = self.buttons(tray)
        self.assertNotIn("120 帧", choices)
        self.assertTrue({"60 帧", "中", "低"}.issubset(choices))
        toggle = choices["使用 GPU 加速"]
        self.renderer.side_effect = OSError("missing DLL")
        toggle.invoke()
        self.assertFalse(toggle.instate(["selected"]))
        self.assertNotIn("120 帧", self.buttons(tray))
        self.assertEqual(app.display_profile.key, "medium")
        self.renderer.side_effect = None
        toggle.invoke()
        self.buttons(tray)["120 帧"].invoke()
        self.assertEqual(load_display(app.display_preference), (PROFILES["ultra"], True))
        toggle.invoke()
        self.assertNotIn("120 帧", self.buttons(tray))
        self.assertEqual(load_display(app.display_preference), (PROFILES["high"], False))
        app.set_display_quality("ultra")
        self.assertEqual(app.display_profile.key, "high")
        toggle.invoke()
        self.buttons(tray)["120 帧"].invoke()
        self.renderer.return_value.check.side_effect = OSError("device removed")
        app.poll()
        self.assertFalse(toggle.instate(["selected"]))
        self.assertNotIn("120 帧", self.buttons(tray))
        self.assertTrue(choices["60 帧"].instate(["selected"]))
        self.assertEqual((self.source.starts, self.source.stops), (1, 0))
        tray.destroy()
        self.assertIsNone(app._refresh_display)

    def test_startup_on_another_computer_recovers_once_and_keeps_audio(self):
        save_profile(preference_path(), PROFILES["ultra"], True)
        self.renderer.side_effect = OSError("no hardware")
        app = self.start()
        self.assertFalse(self.plane.gpu_active)
        self.assertEqual(load_display(app.display_preference), (PROFILES["high"], False))
        app.poll()
        self.renderer.assert_called_once()
        self.assertTrue(app.live)

    def test_draw_loss_mid_recording_repaints_current_notes_and_keeps_take(self):
        save_profile(preference_path(), PROFILES["ultra"], True)
        app = self.start()
        self.assertTrue(self.plane.gpu_active)
        app.rec_btn.invoke()
        self.root.update_idletasks()
        events = [(0., 0x90, 60, 80), (.2, 0xb0, 64, 93)]
        self.source.pending = events.copy()
        self.source.visual = events.copy()
        self.source.time = .4
        self.renderer.return_value.paint.side_effect = OSError("target lost")
        app.poll()
        self.assertNotEqual(self.plane.frame, self.plane.base)
        self.assertTrue(app.live and app.recording)
        self.assertFalse(app.visual_error or self.plane.gpu_active)
        self.assertEqual(app.display_profile.key, "high")
        self.assertEqual(app.waterfall.model.pedals[0], 93)
        end = [(.6, 0x80, 60, 20), (.7, 0xb0, 64, 0)]
        self.source.on_stop = end.copy()
        self.source.time = .8
        app.stop_transport()
        self.assertEqual(list(app.doc.events()), events + end)
        self.assertEqual((self.source.starts, self.source.stops), (1, 0))
        self.renderer.return_value.close.assert_called_once()

    def test_paused_scene_and_resize_fallback_keep_low_profile(self):
        app = self.start()
        app.set_display_quality("low")
        view = app.waterfall
        view.feed([(0., 0x90, 61, 99)])
        view.draw(.3)
        app.set_gpu(True)
        self.renderer.return_value.paint.assert_called_with(tuple(view._stamps))
        view.draw(.5)
        app.set_gpu(False)
        expected = bytes(self.plane.frame)
        self.plane.paint(())
        self.plane.paint(view._stamps)
        self.assertEqual(self.plane.frame, expected)
        app.set_gpu(True)
        self.renderer.return_value.resize.side_effect = OSError("out of memory")
        view._size = None
        view.draw(.7)
        self.assertFalse(self.plane.gpu_active)
        self.assertNotEqual(self.plane.frame, self.plane.base)
        self.assertEqual(load_display(app.display_preference), (PROFILES["low"], False))

    def test_animated_clock_releases_timer_when_idle_and_hidden(self):
        app = self.start()
        app.set_gpu(True)
        app.set_display_quality("ultra")
        view = app.waterfall
        with patch("display_quality.ctypes.windll", create=True) as dll:
            dll.winmm.timeBeginPeriod.return_value = 0
            view.sync_clock(.1, time.perf_counter(), .35)
            dll.winmm.timeBeginPeriod.assert_not_called()
            view.feed([(.2, 0x90, 60, 80)])
            view.sync_clock(.3, time.perf_counter(), .55)
            dll.winmm.timeBeginPeriod.assert_called_once_with(1)
            self.root.withdraw()
            self.root.update()
            dll.winmm.timeEndPeriod.assert_called_once_with(1)

    def test_120_moves_between_pixels_and_stops_for_a_stationary_ribbon(self):
        app = self.start()
        app.set_gpu(True)
        app.set_display_quality("ultra")
        view = app.waterfall
        view.feed([(0., 0x90, 60, 99)])
        scale = (view._stage[1] - view._stage[0]) / 6
        view.draw(35.25 / scale)
        first = self.renderer.return_value.paint.call_args.args
        view.draw(35.75 / scale)
        second = self.renderer.return_value.paint.call_args.args
        self.assertEqual(first[0], second[0])
        self.assertAlmostEqual(first[1], .25)
        self.assertAlmostEqual(second[1], .75)
        view.draw(7.)
        self.renderer.return_value.paint.reset_mock()
        view.draw(7.109)
        self.renderer.return_value.paint.assert_not_called()
