"""Real Tk keybed gestures routed to a controllable single-track MIDI source."""
import tkinter as tk
import unittest
from unittest.mock import patch

from piano_ui import Studio
from test_recording_view import MidiSource


class ScreenMidi(MidiSource):
    def __init__(self):
        super().__init__()
        self.sent = []

    def devices(self):
        return {"asio": ["Test ASIO"], "midi": []}

    def virtual_key(self, pitch, velocity):
        event = (self.time, 0x90 if velocity else 0x80, pitch, velocity)
        self.sent.append(event)
        self.visual.append(event)
        if self.record_switches and self.record_switches[-1]:
            self.pending.append(event)


class ScreenKeyboardTest(unittest.TestCase):
    def setUp(self):
        self.root = tk.Tk()
        self.addCleanup(self.close)
        self.source = ScreenMidi()
        self.app = Studio(self.root, self.source)
        self.root.update()
        self.keys = self.app.waterfall._key_canvas
        self.assertTrue(self.app.live and self.keys.winfo_viewable())
        self.assertEqual(self.app.midi.get(), "")

    def close(self):
        for timer in self.root.tk.splitlist(self.root.tk.call("after", "info")):
            self.root.tk.call("after", "cancel", timer)
        self.root.destroy()

    def point(self, pitch):
        x1, y1, x2, y2 = self.keys.bbox(self.app.waterfall._key_items[pitch])
        return {"x": (x1+x2)//2, "y": y2-8}

    def test_black_white_and_extremes_record_on_the_normal_input_clock(self):
        app, src = self.app, self.source
        app.rec_btn.invoke()
        self.assertTrue(app.recording)
        for index, pitch in enumerate([12, 60, 61, 108]):
            src.time = .25 + index
            self.keys.event_generate("<ButtonPress-1>", **self.point(pitch))
            self.assertEqual(app.waterfall._key_velocity[pitch], 80)
            self.assertEqual(src.sent[-1], (src.time, 0x90, pitch, 80))
            src.time += .125
            self.keys.event_generate("<ButtonRelease-1>", **self.point(pitch))
            self.assertEqual(src.sent[-1], (src.time, 0x80, pitch, 0))
        app.next_draw = 0.
        with patch.object(self.root, "after"):
            app.poll()
        app.rec_btn.invoke()
        self.assertEqual(app.waterfall.note_count, 4)
        self.assertEqual(list(app.doc.events()), src.sent)
        self.assertEqual([n.end-n.start for n in app.doc.notes], [.125]*4)
        self.assertEqual((src.starts, src.stops), (1, 0))

    def test_glissando_and_interrupted_gestures_send_one_release(self):
        wf, src, keys = self.app.waterfall, self.source, self.keys
        keys.event_generate("<ButtonPress-1>", **self.point(60))
        for _ in range(10):
            keys.event_generate("<B1-Motion>", **self.point(64))
        ready = tk.BooleanVar(self.root)
        self.root.after(50, ready.set, True)
        self.root.wait_variable(ready)
        keys.event_generate("<Leave>")
        keys.event_generate("<ButtonRelease-1>", **self.point(64))
        self.assertEqual([(r[2], r[3]) for r in src.sent], [(60,80),(60,0),(64,80),(64,0)])
        for interrupt in (lambda: keys.event_generate("<FocusOut>"),
                          lambda: self.app.show_workspace("edit")):
            keys.event_generate("<ButtonPress-1>", **self.point(65))
            interrupt()
            self.assertEqual([r[2:] for r in src.sent[-2:]], [(65, 80), (65, 0)])
            self.assertIsNone(wf._mouse_pitch)
        self.assertFalse(self.app.doc.notes)


if __name__ == "__main__":
    unittest.main()
