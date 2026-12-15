"""Selection details must not move notes or pedal points under the pointer."""
from contextlib import contextmanager
import tkinter as tk
import unittest
from unittest.mock import patch

from mididoc import Document
from piano_ui import Studio
from test_recording_view import MidiSource


class InspectorTest(unittest.TestCase):
    @contextmanager
    def editor(self, geometry, scale):
        try:
            root = tk.Tk()
        except tk.TclError as error:
            self.skipTest(str(error))
        try:
            root.tk.call("tk", "scaling", scale)
            app = Studio(root, MidiSource())
            root.geometry(geometry)
            doc = Document()
            doc.add_note(.2, 1.5, 60, 70)
            doc.add_note(.3, 2., 72, 80)
            doc.add_pedal(.5, 93)
            app.set_doc(doc)
            root.update()
            yield app
        finally:
            for timer in root.tk.splitlist(root.tk.call("after", "info")):
                root.after_cancel(timer)
            root.destroy()

    def test_roll_and_pedal_positions_stay_fixed_for_every_selection(self):
        for geometry, scale in (("1180x760", 4 / 3), ("840x560", 2)):
            with self.subTest(geometry=geometry), self.editor(geometry, scale) as app:
                roll = app.roll

                def coordinates():
                    return (app.root.winfo_geometry(), roll.cv.winfo_geometry(), roll.y(60),
                            roll.cc_y(93), roll.layer_button.winfo_geometry(), app.inspector_slot.winfo_geometry())

                empty = coordinates()
                self.assertTrue(app.inspector_slot.winfo_viewable())
                self.assertFalse(app.inspector.winfo_viewable())
                self.assertTrue(app.summary.winfo_viewable())
                self.assertIn("2 个音符", app.summary.cget("text"))
                self.assertIn("1 个踏板点", app.summary.cget("text"))
                for selection, fields in ((("note", 0), [0, 1, 2, 3]), (("pedal", 0), [0, 3]),
                                          ("multiple", [3]), (None, [])):
                    if selection == "multiple":
                        roll.select_notes({0, 1})
                    else:
                        roll.selected = selection
                    app.selection_changed()
                    app.root.update_idletasks()
                    self.assertEqual(coordinates(), empty)
                    self.assertEqual([i for i, (g, *_) in enumerate(app.entries) if g.winfo_viewable()], fields)
                    self.assertEqual(bool(app.delete_btn.winfo_viewable()), bool(selection))
                    self.assertEqual(bool(app.summary.winfo_viewable()), selection is None)
                    if selection == "multiple":
                        self.assertIn("2", app.item_type.cget("text"))
                        self.assertEqual(app.entries[-1][1].cget("text"), "平均力度")
                        self.assertEqual(app.entries[-1][2].get(), "75")
                    for i in fields:
                        entry = app.entries[i][-1]
                        self.assertGreaterEqual(entry.winfo_width(), entry.winfo_reqwidth())
                        self.assertLessEqual(entry.winfo_rootx() + entry.winfo_width(), app.delete_btn.winfo_rootx())

                # A note held across the left edge counts. CC64 exactly at the
                # right edge belongs to the following interval.
                roll.timeline.selection = (.25, .5)
                app.selection_changed()
                app.root.update_idletasks()
                self.assertEqual(coordinates(), empty)
                self.assertIn("2 个音符", app.summary.cget("text"))
                self.assertIn("0 个踏板点", app.summary.cget("text"))
                self.assertIn("时长 00:00.25", app.summary.cget("text"))
                roll.timeline.selection = (1.5, 2.)
                app.selection_changed()
                self.assertIn("1 个音符", app.summary.cget("text"))

    def test_group_mean_enter_reaches_target_at_saturation_and_undoes_once(self):
        with self.editor("840x560", 2) as app:
            events = [(0., 0x90, 60, 20), (.5, 0x80, 60, 42),
                      (.1, 0x91, 64, 100), (.8, 0x81, 64, 55),
                      (1., 0x90, 69, 93), (1.5, 0x80, 69, 0)]
            app.set_doc(Document.from_events(events))
            app.roll.select_notes({0, 1})
            app.selection_changed()
            _, _, var, entry = app.entries[-1]
            self.assertEqual(var.get(), "60")
            entry.focus_force()
            app.root.update()
            var.set("120")
            entry.event_generate("<Return>")
            app.root.update()
            self.assertEqual([n.velocity for n in app.doc.notes], [113, 127, 93])
            self.assertEqual(app.roll.note_indices, {0, 1})
            self.assertEqual(var.get(), "120")
            entry.focus_force()
            app.root.update()
            var.set("120.25")
            entry.event_generate("<Return>")
            self.assertEqual(var.get(), "120")  # A tied nearest mean keeps the existing take.
            with patch.object(app, "error") as error:
                entry.focus_force()
                app.root.update()
                var.set("NaN")
                entry.event_generate("<Return>")
                error.assert_called_once()
            app.history(False)
            self.assertFalse(app.doc.can_undo)
            self.assertEqual(list(app.doc.events()), list(Document.from_events(events).events()))

    def test_time_selection_mean_handles_left_sustains_and_instant_notes_at_both_edges(self):
        with self.editor("840x560", 2) as app:
            doc = Document.from_events([
                (0., 0x90, 55, 70), (1., 0x80, 55, 40),      # Ends at left: excluded.
                (.5, 0x90, 60, 20), (1.5, 0x80, 60, 10),    # Held across left.
                (1., 0x90, 62, 100), (1., 0x80, 62, 20),    # Instant at left.
                (2., 0x90, 64, 120), (2., 0x80, 64, 30),    # Instant at right: excluded.
                (2., 0x90, 67, 90), (3., 0x80, 67, 0),
                (1., 0xb0, 64, 100), (2., 0xb0, 64, 0)])
            app.set_doc(doc)
            app.roll.timeline.selection = (1., 2.)
            app.selection_changed()
            app.root.update()
            self.assertTrue(app.range_entry.winfo_viewable())
            self.assertEqual(app.range_level_text.get(), "60")
            original = list(doc.events())
            app.range_entry.focus_force()
            app.root.update()
            app.range_level_text.set("8")
            app.range_entry.event_generate("<Return>")
            app.root.update()
            self.assertEqual([n.velocity for n in doc.notes], [70, 1, 15, 120, 90])
            self.assertEqual(app.range_level_text.get(), "8")
            self.assertEqual(app.roll.timeline.selection, (1., 2.))
            self.assertEqual([p.value for p in doc.pedals], [100, 0])
            app.history(False)
            self.assertEqual(list(doc.events()), original)

    def test_delete_icon_hint_and_enter_delete_the_group_in_one_undo_step(self):
        with self.editor("840x560", 2) as app:
            app.roll.select_notes({0, 1})
            app.selection_changed()
            app.root.update()
            button = app.delete_btn
            self.assertEqual(app.delete_icon.width(), 24)
            button.event_generate("<Enter>")
            app.root.update_idletasks()
            self.assertTrue(app.hint.winfo_viewable())
            self.assertIn("Delete", app.hint.cget("text"))
            button.focus_force()
            app.root.update()
            button.event_generate("<Return>")
            app.root.update()
            self.assertEqual(len(app.doc.notes), 0)
            self.assertEqual(len(app.doc.pedals), 1)
            self.assertIs(app.root.focus_get(), app.roll.cv)
            self.assertFalse(app.hint.winfo_viewable())
            app.history(False)
            self.assertEqual([note.pitch for note in app.doc.notes], [60, 72])
