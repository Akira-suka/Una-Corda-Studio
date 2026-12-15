"""Ruler selection, editing, and previewing a seek on a live Tk canvas."""
import tkinter as tk
from tkinter import ttk
import unittest
import time
from unittest.mock import patch

from mididoc import Document
from display_quality import PROFILES
from piano_ui import Studio
from test_recording_view import MidiSource
from time_range_ui import parse_timestamp


class RulerRangeTest(unittest.TestCase):
    def setUp(self):
        self.root = tk.Tk()
        self.addCleanup(self.close)
        self.app = Studio(self.root, MidiSource())
        self.doc = Document.from_events([
            (.1, 0x90, 60, 71), (2., 0x80, 60, 45),
            (1.5, 0xb0, 64, 109), (3.5, 0xb0, 64, 0),
            (3., 0x90, 64, 88), (4., 0x80, 64, 20)], end=8.)
        self.app.set_doc(self.doc)
        self.roll = self.app.roll
        self.line = self.roll.timeline
        self.root.update()
        self.roll.cv.focus_force()
        self.root.update()
        self.tick = 3000

    def close(self):
        for timer in self.root.tk.splitlist(self.root.tk.call("after", "info")):
            self.root.after_cancel(timer)
        self.root.destroy()

    def mouse(self, event, t, *, shift=False, scrub=False, y=None):
        y = 8 if y is None else y
        self.tick += 700
        num_lock = 0x8 if self.root.tk.call("tk", "windowingsystem") == "win32" else 0
        state = num_lock | int(shift) | (self.line.alt_mask if scrub else 0) | (0x100 if event == "<B1-Motion>" else 0)
        self.roll.cv.event_generate(event, x=round(self.roll.x(t)), y=y, time=self.tick, state=state)
        self.root.update_idletasks()

    def select(self, a, b, shift=True):
        self.mouse("<ButtonPress-1>", a, shift=shift)
        self.mouse("<B1-Motion>", b)
        self.mouse("<ButtonRelease-1>", b)

    def test_range_both_directions_handles_cancel_and_single_click(self):
        self.select(4., 1.)
        self.assertEqual(self.line.selection, (1., 4.))
        self.assertTrue(self.roll.cv.find_withtag("time_range"))
        self.select(1., 2., shift=False)
        self.assertEqual(self.line.selection, (2., 4.))
        self.mouse("<ButtonPress-1>", 4.)
        self.mouse("<B1-Motion>", 5.)
        self.assertEqual(self.line.selection, (2., 5.))
        self.roll.cv.event_generate("<Escape>")
        self.mouse("<ButtonRelease-1>", 5.)
        self.assertEqual(self.line.selection, (2., 4.))
        self.select(3., 3., shift=False)
        self.assertIsNone(self.line.selection)
        self.assertEqual(self.app.cursor, 3.)

    def test_shift_drag_opens_editable_average_then_enter_commits_once(self):
        self.select(1., 3.5)
        self.assertTrue(self.app.range_entry.winfo_viewable())
        self.assertEqual(self.app.range_level_text.get(), "79.5")
        self.app.range_entry.focus_force()
        self.root.update()
        self.app.range_level_text.set("99.5")
        self.app.range_entry.event_generate("<Return>")
        self.root.update()
        self.assertEqual([n.velocity for n in self.doc.notes], [91, 108])
        self.assertEqual(self.line.selection, (1., 3.5))
        self.assertEqual(self.app.range_level_text.get(), "99.5")
        self.assertIs(self.root.focus_get(), self.roll.cv)
        self.roll.cv.event_generate("<Control-z>")
        self.root.update()
        self.assertEqual([n.velocity for n in self.doc.notes], [71, 88])

    def test_preview_and_range_while_playing_schedule_audio_only_on_seek_release(self):
        self.app.play()
        self.assertTrue(self.app.playing)
        source = self.app.backend
        with patch.object(source, "playback", wraps=source.playback) as start, \
             patch.object(source, "stop_playback", wraps=source.stop_playback) as stop:
            self.select(1., 3.)
            self.assertEqual(self.line.selection, (1., 3.))
            self.assertTrue(self.app.playing)
            self.app.copy_selected()
            self.assertEqual(self.app.event_clipboard.duration, 2.)
            self.assertEqual(self.app.status.get(), "按space暂停")
            self.app.copy_selected(cut=True)
            self.assertEqual(self.doc.duration, 8.)
            self.mouse("<ButtonPress-1>", .5, scrub=True)
            self.mouse("<B1-Motion>", 4.5, scrub=True)
            self.assertTrue(self.roll.cv.find_withtag("seek_preview"))
            self.roll.set_position(25., follow=True)
            self.assertEqual(self.roll.x0, 0.)
            stop.assert_not_called()
            start.assert_not_called()
            self.mouse("<ButtonRelease-1>", 4.5, scrub=True)
            stop.assert_called_once()
            start.assert_called_once()
            self.assertTrue(self.app.playing)
            self.assertIsNone(self.line.selection)
            self.assertEqual(self.app.cursor, 4.5)
            self.assertFalse(self.roll.cv.find_withtag("seek_preview"))

    def test_context_actions_clipboard_undo_and_input_dialog(self):
        self.select(1., 3.)
        menu = self.roll.context_menu
        with patch.object(menu, "tk_popup"):
            self.mouse("<Button-3>", 2.)
        labels = [menu.entrycget(i, "label") for i in range(menu.index("end")+1) if menu.type(i) == "command"]
        self.assertEqual(labels, ["复制区间", "区间变速…", "移除区间并前移", "按时间戳裁剪…"])
        menu.invoke("复制区间")
        self.select(4., 4.)
        self.app.paste_event()
        self.assertEqual((self.line.selection, self.doc.duration), ((4., 6.), 10.))
        self.app.history(False)
        self.assertEqual(self.doc.duration, 8.)
        self.select(1., 3.)
        self.line.speed_dialog()
        dlg = self.root.grab_current()
        entry = next(w for w in dlg.winfo_children() if isinstance(w, ttk.Entry))
        entry.delete(0, "end")
        entry.insert(0, "2")
        entry.event_generate("<Return>")
        self.root.update()
        self.assertEqual((self.line.selection, self.doc.duration), ((1., 2.), 7.))
        self.app.history(False)
        self.line.trim_dialog()
        dlg = self.root.grab_current()
        rows = [w for w in dlg.winfo_children() if isinstance(w, ttk.Entry)]
        for row, value in zip(rows, ("00:01.250", "3.75")):
            row.delete(0, "end")
            row.insert(0, value)
        rows[0].event_generate("<Return>")
        self.root.update()
        self.assertIsNone(self.line.selection)
        self.assertEqual((self.doc.duration, self.app.cursor), (5.5, 1.25))
        self.app.history(False)
        self.assertEqual(self.doc.duration, 8.)

    def test_context_menu_without_range_and_mutation_gates(self):
        menu = self.roll.context_menu
        with patch.object(menu, "tk_popup"):
            self.mouse("<Button-3>", 5.)
        self.assertEqual(menu.entrycget(0, "label"), "按时间戳裁剪…")
        self.select(1., 3.)
        with patch.object(menu, "tk_popup"):
            self.roll.cv.event_generate("<Button-3>", x=round(self.roll.x(2.)), y=self.roll.ruler+1)
            self.assertIsNotNone(menu.index("移除区间并前移"))
            self.roll.cv.event_generate("<Button-3>", x=round(self.roll.x(1.5)), y=round(self.roll.cc_y(109)))
            self.assertEqual(self.roll.selected, ("pedal", 0))
            self.assertIsNone(self.line.selection)
        self.select(1., 3.)
        self.app.playing = True
        self.app.remove()
        self.line.trim(1., 3.)
        self.assertEqual(self.doc.duration, 8.)
        self.app.playing = False
        self.mouse("<ButtonPress-1>", 3., shift=True)
        self.mouse("<B1-Motion>", 4.)
        self.app.set_doc(Document())
        self.mouse("<ButtonRelease-1>", 4.)
        self.assertIsNone(self.line.selection)

    def test_timestamp_formats_validate_minutes_seconds_and_nonfinite(self):
        self.assertEqual(parse_timestamp("1:02:03.125"), 3723.125)
        self.assertEqual(parse_timestamp("00：03.250"), 3.25)
        for text in ("", "2:61", "1:62:02", "NaN", "∞", "-1", "1::20"):
            with self.assertRaises(ValueError, msg=text):
                parse_timestamp(text)

    def test_twelve_keys_full_ruler_height_selects_at_both_window_sizes(self):
        self.roll.set_key_count(12)
        self.roll.px = 360
        for width, height in ((1477, 975), (2048, 1070)):
            self.root.geometry(f"{width}x{height}")
            self.root.update()
            for y in (3, self.roll.ruler // 2, self.roll.ruler - 2):
                with self.subTest(width=width, y=y):
                    self.line.selection = None
                    self.mouse("<ButtonPress-1>", .5, y=y, shift=True)
                    self.mouse("<B1-Motion>", 1.5, y=y)
                    self.mouse("<ButtonRelease-1>", 1.5, y=y)
                    self.assertEqual(self.line.selection, (.5, 1.5))
                    self.assertEqual(self.app.cursor, 0.)
        self.line.selection = None
        self.app.seek(1.)
        self.mouse("<ButtonPress-1>", 1., y=self.roll.ruler - 4)
        self.mouse("<B1-Motion>", 2., y=self.roll.ruler - 4)
        self.mouse("<ButtonRelease-1>", 2., y=self.roll.ruler - 4)
        self.assertIsNone(self.line.selection)
        self.assertEqual(self.app.cursor, 2.)

    def test_shift_drag_from_grid_note_or_playhead_never_moves_notes_or_transport(self):
        self.root.geometry("1477x1015")
        self.roll.set_key_count(24)
        self.root.update()
        self.app.seek(1.)
        y = (self.roll.y(60) + self.roll.y(59)) // 2
        self.assertTrue(self.roll.ruler < y < self.roll.bottom)
        original = list(self.doc.events())
        for start_y in (y, self.roll.ruler-2):
            self.mouse("<ButtonPress-1>", 1., y=start_y, shift=True)
            # Modifier is latched at button-down; releasing Shift first is safe.
            self.mouse("<B1-Motion>", 3., y=self.roll.ruler+2)
            self.mouse("<ButtonRelease-1>", 3., y=self.roll.ruler+2)
            self.assertEqual(self.line.selection, (1., 3.))
            self.assertFalse(self.roll.note_indices)
            self.assertFalse(self.roll.cv.find_withtag("marquee"))
            self.assertIn("区间", self.app.summary.cget("text"))
            self.assertEqual(self.app.cursor, 1.)
        self.select(4., 2., shift=False)
        self.assertIsNone(self.line.selection)
        self.assertEqual(self.app.cursor, 2.)
        self.assertEqual(list(self.doc.events()), original)

    def test_clicking_visible_keyboard_faces_inserts_at_cursor_and_undo_restores_score(self):
        self.app.seek(6.125)
        roll = self.roll
        def click(x, y):
            self.tick += 700
            for event in ("<ButtonPress-1>", "<ButtonRelease-1>"):
                roll.cv.event_generate(event, x=x, y=y, time=self.tick)
                self.root.update_idletasks()
        top, h = roll.y(61), roll.y(60)-roll.y(61)
        original = list(self.doc.events())
        for x, y, pitch in ((8, top+h//2, 61), (roll.left-2, top+h//4, 62),
                            (roll.left-2, top+3*h//4, 60)):
            click(x, y)
            note = self.app.selected_event()
            self.assertEqual((note.start, note.end, note.pitch, note.velocity), (6.125, 6.625, pitch, 80))
        self.assertTrue(self.app.dirty)
        for _ in range(3):
            self.app.history(False)
        self.assertEqual(list(self.doc.events()), original)
        self.app.play()
        click(8, top+h//2)
        self.assertEqual(list(self.doc.events()), original)
        self.app.stop_transport()
        roll.set_key_count(97)
        for y, pitch in ((roll.ruler, 108), (roll.bottom-1, 12)):
            click(8, y)
            self.assertEqual(self.app.selected_event().pitch, pitch)

    def test_editor_playhead_interpolates_without_clock_reads_or_grid_rebuilds(self):
        app = self.app
        app.play()
        for job in self.root.tk.splitlist(self.root.tk.call("after", "info")):
            self.root.after_cancel(job)
        app._playhead_job = None
        app._transport_pending = False
        app.display_profile = PROFILES["high"]
        now = time.monotonic()
        app._play_clock_sampled, app.play_clock_origin = now, now
        with patch.object(app.backend, "position", side_effect=AssertionError("read in animation")), \
             patch.object(self.roll, "draw", side_effect=AssertionError("full grid repaint")), \
             patch.object(self.root, "after", return_value=None) as after, \
             patch("piano_ui.time.perf_counter", side_effect=[now+.016, now+.032, now+.070, now+2.]):
            points = []
            for _ in range(3):
                app._paint_playhead()
                points.append(self.roll.position)
            self.assertLess(points[0], points[1])
            self.assertLess(points[1], points[2])
            self.assertEqual(after.call_args.args[0], 15)
            app.display_profile = PROFILES["low"]
            app._paint_playhead()
            self.assertAlmostEqual(self.roll.position, .25)
            self.assertEqual(after.call_args.args[0], 50)
