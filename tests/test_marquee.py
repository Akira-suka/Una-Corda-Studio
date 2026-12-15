"""Exercise note-group selection and atomic edits through the Tk workspace."""
import tkinter as tk
import unittest
from unittest.mock import Mock

from mididoc import Document
from piano_ui import Studio
from test_recording_view import MidiSource


class MarqueeTest(unittest.TestCase):
    def setUp(self):
        try:
            self.root = tk.Tk()
        except tk.TclError as exc:
            self.skipTest(f"Tk display unavailable: {exc}")
        self.addCleanup(self.close)
        self.app = Studio(self.root, MidiSource())
        self.doc = Document.from_events([
            (1., 0x90, 60, 66), (2., 0x80, 60, 21),
            (1.25, 0x91, 64, 90), (1.75, 0x81, 64, 42),
            (2.25, 0x90, 69, 80), (2.75, 0x80, 69, 0),
            (.5, 0xb0, 64, 127), (2., 0xb0, 64, 0),
        ])
        self.app.set_doc(self.doc)
        self.app.error = Mock()
        self.roll = self.app.roll
        self.cv = self.roll.cv
        self.root.update()
        self.cv.focus_force()
        self.root.update()
        self.clock = 1000

    def close(self):
        for pending in self.root.tk.splitlist(self.root.tk.call("after", "info")):
            self.root.after_cancel(pending)
        self.root.destroy()

    def pointer(self, sequence, point, state=0):
        self.clock += 600   # Each test gesture is a distinct click.
        self.cv.event_generate(sequence, x=round(point[0]), y=round(point[1]), state=state, time=self.clock)
        self.root.update_idletasks()

    def key(self, sequence):
        self.cv.event_generate(sequence)
        self.root.update()

    def xy(self, time, pitch):
        return self.roll.x(time), (self.roll.y(pitch) + self.roll.y(pitch-1)) / 2

    def box(self, reverse=False):
        a, b = self.xy(.75, 66), self.xy(1.5, 59)
        if reverse:
            a, b = b, a
        self.pointer("<ButtonPress-1>", a)
        self.pointer("<B1-Motion>", b, 256)
        self.assertTrue(self.cv.find_withtag("marquee"))
        self.pointer("<ButtonRelease-1>", b)
        self.assertFalse(self.cv.find_withtag("marquee"))

    def test_box_intersection_in_both_directions_additive_click_escape_and_blank_click(self):
        for reverse in (False, True):
            self.box(reverse)
            self.assertEqual(self.roll.note_indices, {0, 1})
            self.assertEqual(len(self.cv.find_withtag("selected_note")), 2)
        a, b = self.xy(3., 71), self.xy(2.5, 68)
        self.pointer("<ButtonPress-1>", a, 4)
        self.pointer("<B1-Motion>", b, 260)
        self.key("<Escape>")
        self.pointer("<ButtonRelease-1>", b)
        self.assertEqual(self.roll.note_indices, {0, 1})
        self.pointer("<ButtonPress-1>", a, 4)
        self.pointer("<B1-Motion>", b, 260)
        self.pointer("<ButtonRelease-1>", b)
        self.assertEqual(self.roll.note_indices, {0, 1, 2})
        c = self.xy(1.4, 64)
        self.pointer("<ButtonPress-1>", c, 1)
        self.pointer("<ButtonRelease-1>", c)
        self.assertEqual(self.roll.note_indices, {0, 2})
        self.pointer("<ButtonPress-1>", a)
        self.pointer("<ButtonRelease-1>", (a[0]+1, a[1]))
        self.assertIsNone(self.roll.selected)
        self.assertFalse(self.roll.note_indices)

    def test_single_click_auditions_edited_note_without_moving_transport(self):
        self.app.live = True
        self.doc.update_note(1, 1.25, 1.625, 65, 103)
        self.roll.draw()
        point = self.xy(1.4, 65)
        cursor, revision = self.app.cursor, self.doc.revision
        self.pointer("<ButtonPress-1>", point)
        self.pointer("<ButtonRelease-1>", point)
        self.assertEqual(self.app.backend.previews, [(1, 65, 103, .375, 42)])
        self.assertEqual((self.app.cursor, self.doc.revision), (cursor, revision))
        self.pointer("<ButtonPress-1>", point, 4)
        self.pointer("<ButtonRelease-1>", point)
        self.box()
        self.assertEqual(len(self.app.backend.previews), 1)

    def test_keyboard_nudge_delete_and_undo_affect_the_entire_group(self):
        original = list(self.doc.events())
        self.box()
        self.key("<Up>")
        self.assertEqual([n.pitch for n in self.doc.notes], [61, 65, 69])
        self.assertEqual(self.roll.note_indices, {0, 1})
        self.key("<Right>")
        for note, start in zip(self.doc.notes, (1.01, 1.26, 2.25)):
            self.assertAlmostEqual(note.start, start)
        self.key("<Delete>")
        self.assertEqual([n.pitch for n in self.doc.notes], [69])
        for _ in range(3):
            self.key("<Control-z>")
        self.assertEqual(list(self.doc.events()), original)
        self.assertFalse(self.doc.can_undo)

    def test_cut_paste_duplicate_and_rejected_overlaps_preserve_timing_and_selection(self):
        self.box()
        self.key("<Control-c>")
        self.app.cursor = 1.
        self.key("<Control-v>")
        self.app.error.assert_called_once()
        self.assertFalse(self.doc.can_undo)
        self.assertEqual(self.roll.note_indices, {0, 1})
        self.key("<Control-x>")
        self.assertEqual([n.pitch for n in self.doc.notes], [69])
        self.app.cursor = 4.
        self.key("<Control-v>")
        pasted = [self.doc.notes[i] for i in sorted(self.roll.note_indices)]
        self.assertEqual([(n.start,n.end,n.pitch,n.channel,n.velocity,n.release_velocity) for n in pasted],
                         [(4.,5.,60,0,66,21), (4.25,4.75,64,1,90,42)])
        self.key("<Control-d>")
        group = [self.doc.notes[i] for i in sorted(self.roll.note_indices)]
        self.assertEqual([(n.start,n.end) for n in group], [(5.,6.), (5.25,5.75)])
        self.key("<Control-z>")
        self.assertEqual(len(self.doc.notes), 3)
        self.assertEqual([point.value for point in self.doc.pedals], [127, 0])

    def test_body_edge_and_velocity_handle_drag_the_group(self):
        self.box()
        a, b = self.xy(1.25, 60), self.xy(1.5, 62)
        self.pointer("<ButtonPress-1>", a)
        self.pointer("<B1-Motion>", b, 256)
        self.assertEqual(len(self.cv.find_withtag("ghost")), 2)
        self.pointer("<ButtonRelease-1>", b)
        self.assertEqual([(n.start, n.pitch) for n in self.doc.notes], [(1.25, 62), (1.5, 66), (2.25, 69)])
        a, b = self.xy(2.25,62), self.xy(2.5,62)
        self.pointer("<ButtonPress-1>", a)
        self.pointer("<B1-Motion>", b, 256)
        self.pointer("<ButtonRelease-1>", b)
        self.assertEqual([n.end for n in self.doc.notes], [2.5, 2.25, 2.75])
        self.app.set_layer("velocity")
        x = self.roll.x(1.25)
        a, b = (x, self.roll.cc_y(66)), (x, self.roll.cc_y(80))
        self.pointer("<ButtonPress-1>", a)
        self.pointer("<B1-Motion>", b, 256)
        preview = float(self.app.entries[-1][2].get())
        self.assertGreater(preview, 78)
        self.assertEqual([n.velocity for n in self.doc.notes], [66, 90, 80])
        self.key("<Escape>")
        self.assertEqual(self.app.entries[-1][2].get(), "78")
        self.pointer("<ButtonPress-1>", a)
        self.pointer("<B1-Motion>", b, 256)
        self.pointer("<ButtonRelease-1>", b)
        levels = [n.velocity for n in self.doc.notes]
        self.assertGreater(levels[0], 66)
        self.assertEqual((levels[1]-levels[0], levels[2]), (24, 80))
        self.assertEqual(float(self.app.entries[-1][2].get()), preview)
        self.key("<Control-Up>")
        self.assertEqual(float(self.app.entries[-1][2].get()), preview + 1)
        self.app.error.assert_not_called()

    def test_playing_and_document_replacement_do_not_apply_an_unfinished_gesture(self):
        self.box()
        a, b = self.xy(3., 71), self.xy(2.5, 68)
        self.pointer("<ButtonPress-1>", a)
        self.pointer("<B1-Motion>", b, 256)
        self.app.playing = True
        self.pointer("<ButtonRelease-1>", b)
        self.key("<Delete>")
        self.app.playing = False
        self.assertEqual((self.roll.note_indices, len(self.doc.notes)), ({0, 1}, 3))
        self.pointer("<ButtonPress-1>", a)
        self.app.set_doc(Document())
        self.pointer("<ButtonRelease-1>", b)
        self.assertFalse(self.roll.note_indices)
        self.assertIsNone(self.roll.marquee)
