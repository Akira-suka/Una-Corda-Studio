import time
import tkinter as tk
import unittest
from unittest.mock import patch

from display_quality import PROFILES
from waterfall import RecordingWaterfall


class WaterfallClockTest(unittest.TestCase):
    def setUp(self):
        self.root = tk.Tk()
        self.addCleanup(self.root.destroy)
        self.root.geometry("840x450")
        self.view = RecordingWaterfall(self.root)
        self.view.pack(fill="both", expand=True)
        self.root.update()

    def wait(self, milliseconds):
        done = tk.BooleanVar(self.root)
        self.root.after(milliseconds, done.set, True)
        self.root.wait_variable(done)

    def test_high_and_medium_move_between_samples_and_freeze_when_clock_is_stale(self):
        view = self.view
        for tier in ("high", "medium"):
            with self.subTest(tier=tier):
                view.reset()
                view.set_animation_profile(PROFILES[tier])
                view.feed([(.1, 0x90, 60, 80), (.3, 0x80, 60, 0)])
                view.sync_clock(.5, time.perf_counter(), .68)
                y = view._stamps[0][1]
                self.wait(240)
                self.assertLess(view._stamps[0][1], y)
                self.assertAlmostEqual(view._clock, .68)
                self.assertIsNone(view._frame_job)

    def test_low_uses_only_received_samples_and_idle_never_paints(self):
        view = self.view
        view.set_animation_profile(PROFILES["low"])
        view.feed([(.1, 0x90, 64, 76), (.3, 0x80, 64, 0)])
        view.sync_clock(.5, time.perf_counter(), .75)
        y = view._stamps[0][1]
        self.wait(95)
        self.assertIsNone(view._frame_job)
        self.assertEqual(view._stamps[0][1], y)
        view.sync_clock(.85, time.perf_counter(), 1.1)
        self.assertLess(view._stamps[0][1], y)
        view.set_animation_profile(PROFILES["high"])
        view.sync_clock(7., time.perf_counter(), 7.25)
        self.assertEqual(view._shown, 0)
        with patch.object(view, "draw", wraps=view.draw) as paint:
            for i in range(10):
                view.sync_clock(8.+i/10, time.perf_counter(), 8.25+i/10)
            paint.assert_not_called()
        self.assertIsNone(view._frame_job)

    def test_interpolated_playback_event_and_superseded_or_hidden_view(self):
        view = self.view
        view.show_take([(.07, 0x90, 76, 67), (.09, 0xb0, 64, 93)], 0.)
        view.sync_clock(0., time.perf_counter(), .25)
        self.assertFalse(view.model.held)
        self.wait(160)
        self.assertEqual((view._key_velocity, view._pedal_value), ({76: 67}, 93))
        view.show_live(2.)
        self.assertIsNone(view._frame_job)
        self.assertEqual((view._key_velocity, view._pedal_value), ({}, 0))
        view.feed([(2., 0x90, 58, 90)])
        view.sync_clock(2., time.perf_counter(), 2.25)
        self.assertIsNotNone(view._frame_job)
        self.root.withdraw()
        self.root.update()
        self.assertIsNone(view._frame_job)
        self.assertIsNone(view._anchor)


if __name__ == "__main__":
    unittest.main()
