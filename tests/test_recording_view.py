"""Exercise recording transitions with the real Tk workspace and a MIDI source."""
from pathlib import Path
from tempfile import TemporaryDirectory
import tkinter as tk
import unittest
from unittest.mock import patch

from mididoc import Document
from piano_ui import Studio


class MidiSource:
    def __init__(self):
        self.pending = []
        self.previews = []
        self.on_stop = []
        self.visual = []
        self.time = 0.
        self.starts = self.stops = 0
        self.record_switches = []
        self.playback_active = False

    def presets(self):
        return {"Piano": Path("Piano.vsynpreset")}

    def devices(self):
        return {"asio": ["Test ASIO"], "midi": ["Test MIDI"]}

    def defaults(self):
        return {"asio": "Test ASIO", "midi": "Test MIDI", "preset": "Piano"}

    def start(self, asio, midi, preset):
        self.starts += 1

    def stop(self):
        self.stops += 1

    def info(self):
        return "Test ASIO"

    def idle(self):
        pass

    def preview_note(self, channel, pitch, velocity, duration, release):
        self.previews.append((channel, pitch, velocity, duration, release))

    def playback(self, events):
        self.playback_active = True

    def stop_playback(self):
        self.playback_active = False

    def playing(self):
        return self.playback_active

    def position(self):
        return 0.

    def record(self, enabled):
        self.record_switches.append(enabled)
        if not enabled:
            self.pending.extend(self.on_stop)
            self.on_stop.clear()

    def record_seconds(self):
        return self.time

    def drain(self):
        batch, self.pending = self.pending, []
        return batch

    def practice_drain(self):
        batch, self.visual = self.visual, []
        return batch

    def practice_seconds(self):
        return self.time

    def dropped(self):
        return 0


class RecordingViewTest(unittest.TestCase):
    def setUp(self):
        try:
            self.root = tk.Tk()
        except tk.TclError as error:
            self.skipTest(f"Tk display unavailable: {error}")
        self.addCleanup(self.destroy_window)
        self.backend = MidiSource()
        self.app = Studio(self.root, self.backend)
        self.root.update_idletasks()
        # The simulated recording clock is advanced explicitly, one poll at a time.
        for timer in self.root.tk.call("after", "info"):
            self.root.after_cancel(timer)
        self.errors = []
        self.app.error = self.errors.append

    def destroy_window(self):
        for timer in self.root.tk.call("after", "info"):
            self.root.after_cancel(timer)
        self.root.destroy()

    def poll(self):
        with patch.object(self.root, "after"):
            self.app.poll()
        self.root.update_idletasks()
        self.assertEqual(self.errors, [])

    def start(self):
        self.app.rec_btn.invoke()
        self.root.update_idletasks()
        self.assertTrue(self.app.recording)
        self.assertTrue(self.app.waterfall.winfo_ismapped())
        self.assertFalse(self.app.roll.winfo_ismapped())

    def test_visual_overload_and_hidden_window_preserve_full_take_and_last_messages(self):
        self.start()
        events = []
        # A large batch exceeds any reasonable display budget. All events are
        # required in the document, including separate voices on the same key.
        for i in range(4096):
            t = i * .001
            ch, key = i % 2, 40 + i % 48
            events.extend([(t, 0x90 | ch, key, 1 + i % 127),
                           (t + .0005, 0x80 | ch, key, i % 128)])
        self.backend.pending = events.copy()
        self.backend.time = 4.2
        self.poll()
        self.app.toggle_animation()
        self.assertTrue(self.app.animation_paused)
        self.root.withdraw()
        self.root.update_idletasks()
        hidden = [(8., 0xb2, 64, 85), (9., 0x92, 60, 102)]
        self.backend.pending = hidden.copy()
        self.backend.time = 9.
        self.poll()
        self.root.deiconify()
        # Win32 delivers an actual window-map/resize message when a window is
        # restored. Drive the same event loop as the desktop application here.
        self.root.update()
        self.app.toggle_animation()
        self.assertFalse(self.app.animation_paused)
        ending = [(10., 0x82, 60, 29), (11., 0xb2, 64, 0)]
        self.backend.on_stop = ending.copy()
        self.backend.time = 24.
        self.app.rec_btn.invoke()
        self.root.update_idletasks()
        self.assertEqual(self.errors, [])
        self.assertEqual(list(self.app.doc.events()), events + hidden + ending)
        self.assertEqual(len(self.app.doc.notes), 4097)
        self.assertEqual(self.app.doc.duration, 24.)
        self.assertFalse(self.app.roll.winfo_ismapped())
        self.assertTrue(self.app.waterfall.winfo_ismapped())
        self.app.take_edit.invoke()
        self.root.update_idletasks()
        self.assertTrue(self.app.roll.winfo_ismapped())
        self.assertTrue(self.app.live)
        self.assertEqual(self.backend.record_switches, [True, False])
        self.assertEqual((self.backend.starts, self.backend.stops), (1, 0))

    def test_empty_take_preserves_previous_edit(self):
        previous = Document.from_events([(0., 0x90, 69, 80), (1., 0x80, 69, 37)])
        self.app.set_doc(previous)
        self.start()
        self.app.stop_transport()
        self.root.update_idletasks()
        self.assertIs(self.app.doc, previous)
        self.assertFalse(self.app.roll.winfo_ismapped())
        self.assertTrue(self.app.waterfall.winfo_ismapped())
        self.assertTrue(self.app.live)
        self.assertEqual(self.errors, [])

    def test_drawing_failure_does_not_stop_an_active_take(self):
        self.start()
        first = [(0., 0x90, 60, 80)]
        self.backend.pending = first.copy()
        self.backend.time = .5
        with patch.object(self.app.waterfall, "draw", side_effect=tk.TclError("display unavailable")) as draw:
            self.poll()
            self.assertTrue(draw.called)
        self.assertTrue(self.app.live and self.app.recording)
        self.backend.on_stop = [(1., 0x80, 60, 22)]
        self.backend.time = 1.25
        self.app.stop_transport()
        self.assertEqual(list(self.app.doc.events()), first + [(1., 0x80, 60, 22)])
        self.assertEqual((self.backend.starts, self.backend.stops), (1, 0))

    def test_live_notes_and_pedal_survive_profile_switches(self):
        app = self.app
        with TemporaryDirectory() as folder:
            app.display_preference = Path(folder) / "display-quality"
            self.start()
            for i, tier in enumerate(("low", "medium", "high")):
                with self.subTest(tier=tier):
                    app.set_display_quality(tier)
                    batch = [(i, 0x90, 60+i, 80), (i+.1, 0xb0, 64, 90-i), (i+.2, 0x80, 60+i, 40)]
                    self.backend.pending = batch.copy()
                    self.backend.visual = batch.copy()
                    self.backend.time = i+.3
                    self.poll()
                    self.assertEqual(app.waterfall.note_count, i+1)
                    self.assertEqual(app.waterfall.model.pedals[0], 90-i)
                    self.assertTrue(app.live and app.recording)
                    self.assertFalse(app.visual_error)
        app.stop_transport()
        app.waterfall.stop_animation()
        self.assertEqual([note.pitch for note in app.doc.notes], [60, 61, 62])
        self.assertEqual((self.backend.starts, self.backend.stops), (1, 0))

    def test_unavailable_waterfall_canvas_keeps_monitor_recording_and_polling(self):
        self.start()
        self.backend.pending = [(0., 0x90, 60, 80)]
        with patch.object(self.app.waterfall, "winfo_viewable", side_effect=tk.TclError("canvas unavailable")), \
                patch.object(self.root, "after") as schedule:
            self.app.poll()
            schedule.assert_any_call(self.app.display_profile.poll_ms, self.app.poll)
        self.assertTrue(self.app.live and self.app.recording and self.app.visual_error)
        self.backend.pending = [(.5, 0x80, 60, 22)]
        self.backend.time = .5
        self.poll()
        self.app.stop_transport()
        self.assertEqual(list(self.app.doc.events()), [(0., 0x90, 60, 80), (.5, 0x80, 60, 22)])
        self.assertEqual((self.backend.starts, self.backend.stops), (1, 0))


if __name__ == "__main__":
    unittest.main()
