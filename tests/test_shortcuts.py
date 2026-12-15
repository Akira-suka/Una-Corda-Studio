"""Dispatch actual Tk key events without opening an audio device."""
import tkinter as tk
from tkinter import ttk
import unittest
from unittest.mock import Mock

from mididoc import Document
from piano_ui import Studio
from test_recording_view import MidiSource


class QuietBackend:
    def defaults(self):
        return {}

    def devices(self):
        return {"asio": [], "midi": []}

    def presets(self):
        return {}

    def idle(self):
        pass


class ShortcutTest(unittest.TestCase):
    def setUp(self):
        try:
            self.root = tk.Tk()
        except tk.TclError as exc:
            self.skipTest(f"Tk display unavailable: {exc}")
        self.app = Studio(self.root, QuietBackend())
        self.app.set_doc(Document())
        self.canvas = self.app.roll.cv
        self.root.update()
        self.canvas.focus_force()
        self.root.update()

    def tearDown(self):
        for pending in self.root.tk.splitlist(self.root.tk.call("after", "info")):
            self.root.after_cancel(pending)
        self.root.destroy()

    def press(self, chord, target=None):
        (target or self.canvas).event_generate(chord)
        self.root.update()

    def select(self, kind, index):
        self.app.roll.selected = (kind, index)
        self.app.refresh()

    def test_key_count_shortcuts_across_keyboards_and_focus(self):
        app, roll = self.app, self.app.roll
        self.assertEqual(roll.layer, "pedal")
        roll.set_key_count(24)
        for chord, count in (("<Control-Shift-equal>", 29), ("<Control-minus>", 24),
                             ("<Control-plus>", 29), ("<Control-equal>", 34)):
            self.press(chord)
            self.assertEqual(roll.key_count, count, chord)
        for keycode, keysym, count in ((0x6b, "KP_Add", 39), (0x6d, "KP_Subtract", 34)):
            # Tk on Windows translates the physical keypad VKs to plus/minus.
            if self.root.tk.call("tk", "windowingsystem") == "win32":
                self.canvas.event_generate("<KeyPress>", keycode=keycode, state=4)
                self.root.update()
            else:
                self.press(f"<Control-{keysym}>")
            self.assertEqual(roll.key_count, count)
        roll.set_key_count(96)
        self.press("<Control-plus>")
        self.assertEqual(roll.key_count, 97)
        roll.set_key_count(3)
        self.press("<Control-minus>")
        self.assertEqual(roll.key_count, 1)
        doc = Document()
        doc.add_note(0., .5, 60, 72)
        app.set_layer("velocity")
        app.set_doc(doc)
        self.assertEqual(roll.layer, "pedal")
        self.select("note", 0)
        entry = app.entries[2][-1]
        entry.focus_force()
        self.root.update()
        before = roll.key_count
        self.press("<Control-equal>", entry)
        self.assertEqual(roll.key_count, before)
        app.show_workspace("practice")
        self.root.focus_force()
        self.root.update()
        self.press("<Control-plus>", self.root)
        self.assertEqual(roll.key_count, before)

    def test_pitch_editing_boundaries_match_visible_keyboard(self):
        doc = Document.from_events([(0., 0x90, 12, 95), (.5, 0x80, 12, 40),
                                    (1., 0x90, 108, 85), (2., 0x80, 108, 30)])
        self.app.set_doc(doc)
        self.select("note", 0)
        self.press("<Down>")
        self.select("note", 1)
        self.press("<Shift-Up>")
        self.assertFalse(self.app.dirty)
        self.app.entries[2][2].set("109")
        self.app.error = Mock()
        self.app.apply_fields()
        self.app.error.assert_called_once()
        self.assertEqual([note.pitch for note in doc.notes], [12, 108])

    def test_note_identity_duplicate_move_and_release_velocity(self):
        doc = Document.from_events([(0, 0x91, 60, 40), (0, 0x92, 60, 75),
                                    (.5, 0x81, 60, 22), (.5, 0x82, 60, 58)])
        self.app.set_doc(doc)
        self.select("note", 1)
        # Identical start and pitch across two channels must not steal selection.
        self.press("<Control-Up>")
        self.assertEqual((self.app.selected_event().channel, self.app.selected_event().velocity), (2, 76))
        self.press("<Control-c>")
        self.press("<Control-d>")
        note = self.app.selected_event()
        self.assertEqual((note.start, note.end, note.channel, note.velocity, note.release_velocity),
                         (.5, 1., 2, 76, 58))
        self.press("<Shift-Up>")
        self.press("<Right>")
        self.assertEqual(self.app.selected_event().pitch, 72)
        self.assertAlmostEqual(self.app.selected_event().start, .51)
        self.press("<Control-z>")
        self.assertEqual(doc.notes[-1].start, .5)
        self.press("<Control-Shift-Z>")
        self.assertAlmostEqual(doc.notes[-1].start, .51)
        self.app.seek(3.)
        self.press("<Control-v>")
        self.assertEqual((doc.notes[-1].start, doc.notes[-1].end, doc.notes[-1].release_velocity), (3., 3.5, 58))
        self.press("<Control-x>")
        self.assertEqual(len(doc.notes), 3)
        self.press("<Control-z>")
        self.assertEqual(len(doc.notes), 4)

    def test_pedal_clipboard_undo_and_nudge_at_limits(self):
        doc = Document()
        doc.add_pedal(.2, 54, channel=3)
        self.app.set_doc(doc)
        self.select("pedal", 0)
        self.press("<Control-c>")
        self.app.seek(0.)
        self.press("<Control-v>")
        self.assertEqual(self.app.roll.layer, "pedal")
        pedal = self.app.selected_event()
        self.assertEqual((pedal.time, pedal.channel, pedal.value), (0., 3, 54))
        self.press("<Left>")
        self.press("<Shift-Down>")
        self.assertEqual(doc.pedals[0].value, 44)
        self.press("<Control-d>")
        self.assertAlmostEqual(self.app.selected_event().time, .1)
        self.press("<Control-z>")
        self.assertEqual(len(doc.pedals), 2)
        self.press("<Control-z>")
        self.assertEqual(doc.pedals[0].value, 54)

    def test_editor_arrows_seek_from_audio_clock_without_editing_playing_notes(self):
        doc = Document.from_events([(0., 0x90, 60, 82), (16., 0x80, 60, 43)], end=18.)
        app = self.app
        source = app.backend = MidiSource()
        app.discover()
        app.set_doc(doc)
        self.press("<Right>")
        self.assertEqual(app.cursor, 5.)
        self.press("<Left>")
        self.press("<Left>")
        self.assertEqual(app.cursor, 0.)
        self.select("note", 0)
        app.play()
        source.position = Mock(return_value=2.5)
        self.press("<Right>")
        self.assertTrue(app.playing)
        self.assertEqual(app.cursor, 7.5)
        source.position.return_value = .25
        self.press("<Left>")
        self.assertAlmostEqual(app.cursor, 2.75)
        source.position.return_value = 13.
        self.press("<Right>")
        self.assertFalse(app.playing)
        self.assertEqual((app.cursor, app.roll.position), (18., 18.))
        self.assertEqual((doc.notes[0].start, doc.notes[0].pitch, app.dirty), (0., 60, False))
        self.assertEqual((source.starts, source.stops), (1, 0))

    def test_text_entry_transport_and_modal_do_not_edit(self):
        doc = Document()
        doc.add_note(0., .5, 61, 80)
        self.app.set_doc(doc)
        self.select("note", 0)
        entry = self.app.entries[2][-1]
        entry.focus_force()
        self.root.update()
        self.press("<Up>", entry)
        self.press("<Control-c>", entry)
        self.assertIsNone(self.app.event_clipboard)
        self.assertEqual(doc.notes[0].pitch, 61)
        dlg = self.app.modal("Test")
        self.app.show_modal(dlg)
        self.press("<Delete>", dlg)
        self.assertEqual(len(doc.notes), 1)
        dlg.destroy()
        self.canvas.focus_force()
        self.root.update()
        self.app.recording = True
        self.press("<Delete>")
        self.press("<Control-x>")
        self.assertIsNone(self.app.event_clipboard)
        self.assertEqual(len(doc.notes), 1)
        self.app.recording = False
        self.press("<F1>")
        help_window = self.app.shortcut_dialog
        self.assertTrue(help_window.winfo_viewable())
        notebook = next(child for child in help_window.winfo_children() if isinstance(child, ttk.Notebook))
        self.assertEqual([notebook.tab(tab, "text") for tab in notebook.tabs()], ["修音", "时间区间", "播放与文件", "鼠标"])
        self.assertIsNone(self.root.grab_current())

    def test_inspector_follows_selection_and_enter_applies(self):
        doc = Document()
        doc.add_note(.1, .5, 64, 48)
        doc.add_pedal(.2, 75)
        self.app.set_doc(doc)
        self.root.update_idletasks()
        self.assertFalse(any(group.winfo_viewable() for group, *_ in self.app.entries))
        canvas_height = self.canvas.winfo_height()
        self.select("note", 0)
        self.root.update_idletasks()
        self.assertTrue(all(group.winfo_viewable() for group, *_ in self.app.entries))
        self.assertEqual(self.canvas.winfo_height(), canvas_height)
        _, _, var, field = self.app.entries[3]
        field.focus_force()
        var.set("86")
        self.press("<Return>", field)
        self.assertEqual(doc.notes[0].velocity, 86)
        self.select("pedal", 0)
        self.root.update_idletasks()
        self.assertEqual([i for i, (g, *_) in enumerate(self.app.entries) if g.winfo_viewable()], [0, 3])
        self.assertEqual(self.app.entries[3][1].cget("text"), "深度")
        self.canvas.focus_force()
        self.press("<Delete>")
        self.assertFalse(doc.pedals)
        self.assertFalse(any(group.winfo_viewable() for group, *_ in self.app.entries))
        self.assertEqual(self.canvas.winfo_height(), canvas_height)

    def test_practice_keeps_selected_notes_safe_from_editor_keys(self):
        doc = Document()
        doc.add_note(0., .5, 61, 80)
        self.app.set_doc(doc)
        self.select("note", 0)
        self.app.show_workspace("practice")
        self.root.focus_force()
        self.root.update()
        self.press("<Delete>", self.root)
        self.press("<Up>", self.root)
        self.press("<Control-x>", self.root)
        self.assertEqual([note.pitch for note in doc.notes], [61])
        self.assertIsNone(self.app.event_clipboard)


if __name__ == "__main__":
    unittest.main()
