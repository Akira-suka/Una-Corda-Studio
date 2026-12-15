"""Exercise CC64 drag previews and release through the real MIDI editor."""
from pathlib import Path
from tempfile import TemporaryDirectory
import tkinter as tk
import unittest
from unittest.mock import patch

from mididoc import Document
from piano_ui import Studio
from test_recording_view import MidiSource


class PedalDragTest(unittest.TestCase):
    def setUp(self):
        self.root = tk.Tk()
        self.addCleanup(self.close)
        self.app = Studio(self.root, MidiSource())
        self.root.update()
        with TemporaryDirectory() as folder:
            path = Path(folder) / "pedal.mid"
            Document.from_events([
                (0., 0x90, 60, 90), (4., 0x80, 60, 0),
                (.5, 0xb1, 64, 38), (1., 0xb0, 64, 96), (2., 0xb0, 64, 0), (3., 0xb1, 64, 0),
            ]).save(path)
            with patch("piano_ui.filedialog.askopenfilename", return_value=str(path)):
                self.app.file_menu.invoke("打开 MIDI…")
        self.assertEqual(self.app.workspace, "edit")
        self.roll = self.app.roll
        self.cv = self.roll.cv
        self.root.update()
        self.cv.focus_force()
        self.root.update()
        self.doc = self.app.doc
        self.original = list(self.doc.events())
        self.original_revision = self.doc.revision
        self.press_x, self.press_y = self.xy(.5, 38)
        self.clock = 1000

    def close(self):
        for timer in self.root.tk.splitlist(self.root.tk.call("after", "info")):
            self.root.after_cancel(timer)
        self.root.destroy()

    def xy(self, when, value):
        return round(self.roll.x(when)), round(self.roll.cc_y(value))

    def pointer(self, event, x, y):
        self.clock += 600  # Separate successive gestures from Tk double-clicks.
        self.cv.event_generate(event, x=x, y=y, state=256 if event == "<B1-Motion>" else 0, time=self.clock)

    def frame(self):
        painted = tk.BooleanVar(self.root)
        self.root.after(self.roll.frame_ms + 5, lambda: painted.set(True))
        self.root.wait_variable(painted)

    def assert_pristine(self):
        self.assertEqual(list(self.doc.events()), self.original)
        self.assertEqual(self.doc.revision, self.original_revision)
        self.assertFalse(self.app.dirty or self.doc.can_undo)

    def assert_step(self, when, before, value):
        x = self.roll.x(when)
        corner = ((x, self.roll.cc_y(before)), (x, self.roll.cc_y(value)))
        for tag in ("pedal_curve", "pedal_fill"):
            coords = self.cv.coords(tag)
            vertices = list(zip(coords[::2], coords[1::2]))
            self.assertIn(corner, list(zip(vertices, vertices[1:])), tag)

    def assert_selected_point(self, when, value):
        x1, y1, x2, y2 = self.cv.coords("selected_point")
        self.assertAlmostEqual((x1 + x2) / 2, self.roll.x(when))
        self.assertAlmostEqual((y1 + y2) / 2, self.roll.cc_y(value))
        self.assertAlmostEqual(float(self.app.entries[0][2].get()), when, places=5)
        self.assertEqual(int(self.app.entries[-1][2].get()), value)

    def test_drag_across_neighbor_previews_each_frame_and_commits_exact_release_once(self):
        self.pointer("<ButtonPress-1>", self.press_x, self.press_y)
        grid = self.cv.find_withtag("printed_note")
        self.assertTrue(grid)
        with patch.object(self.doc, "update_pedal", wraps=self.doc.update_pedal) as commit:
            for when, depth, preceding in ((.75, 75, 0), (1.5, 52, 96)):
                x, y = self.xy(when, depth)
                self.pointer("<B1-Motion>", x, y)
                self.frame()
                value = self.roll.cc_value(y)
                self.assert_step(when, preceding, value)
                self.assert_step(1., 0 if when > 1. else value, 96)
                self.assert_selected_point(when, value)
                self.assertEqual(self.cv.find_withtag("printed_note"), grid)
                self.assert_pristine()
                commit.assert_not_called()

            # Release can precede the next coalesced paint and have its own coordinates.
            self.pointer("<B1-Motion>", *self.xy(1.75, 30))
            x, y = self.xy(1.625, 110)
            value = self.roll.cc_value(y)
            self.pointer("<ButtonRelease-1>", x, y)
            self.frame()
            commit.assert_called_once()
        self.assertEqual([(p.time, p.value, p.channel) for p in self.doc.pedals],
                         [(1., 96, 0), (1.625, value, 1), (2., 0, 0), (3., 0, 1)])
        self.assert_step(1.625, 96, value)
        self.assert_selected_point(1.625, value)
        self.assertTrue(self.app.dirty)
        self.cv.event_generate("<Control-z>")
        self.root.update()
        self.assert_pristine()
        self.assert_step(.5, 0, 38)

    def test_escape_and_release_near_origin_restore_curve_and_fields(self):
        for cancel in (True, False):
            with self.subTest(escape=cancel):
                self.pointer("<ButtonPress-1>", self.press_x, self.press_y)
                self.pointer("<B1-Motion>", *self.xy(1.5, 77))
                self.frame()
                self.assert_step(1.5, 96, self.roll.cc_value(self.xy(1.5, 77)[1]))
                if cancel:
                    self.cv.event_generate("<Escape>")
                    self.pointer("<ButtonRelease-1>", *self.xy(1.5, 77))
                else:
                    self.pointer("<ButtonRelease-1>", self.press_x + 1, self.press_y)
                self.frame()
                self.assert_pristine()
                self.assert_step(.5, 0, 38)
                self.assert_selected_point(.5, 38)

    def test_drag_past_left_edge_and_onto_a_simultaneous_event(self):
        self.root.geometry("960x640")
        self.root.update()
        for _ in range(2):
            self.cv.event_generate("<MouseWheel>", delta=-120, state=1, x=400, y=150)
        self.frame()
        self.assertEqual(self.roll.x0, 1.)
        self.pointer("<ButtonPress-1>", *self.xy(2., 0))
        for when in (.75, .25, 1.):
            x, y = self.xy(when, 70)
            value = self.roll.cc_value(y)
            self.pointer("<B1-Motion>", x, y)
            self.frame()
            # At .75 the dragged point supplies the left edge; at .25 the .5s point does.
            carry = value if when == .75 else 38
            self.assert_step(1., carry, 96)
            self.assert_pristine()
        # The older event at 1s precedes the moved event at the same timestamp.
        self.assert_step(1., 96, value)
        before = self.cv.coords("pedal_curve"), self.cv.coords("pedal_fill")
        self.pointer("<ButtonRelease-1>", x, y)
        self.assertEqual(before, (self.cv.coords("pedal_curve"), self.cv.coords("pedal_fill")))

    def test_overlapping_handle_stays_visible_and_leaving_editor_cancels_drag(self):
        self.doc.add_pedal(.5, 38, channel=3)
        self.roll.draw()
        revision = self.doc.revision
        self.pointer("<ButtonPress-1>", self.press_x, self.press_y)
        self.pointer("<B1-Motion>", *self.xy(1.5, 75))
        self.frame()
        self.assert_step(.5, 0, 38)
        self.assertTrue(self.cv.find_withtag("point-1"))
        self.app.edit_back.invoke()
        self.root.update()
        self.app.take_edit.invoke()
        self.root.update()
        self.assertIsNone(self.roll.drag)
        self.assertEqual(self.doc.revision, revision)
        self.assert_selected_point(.5, 38)
