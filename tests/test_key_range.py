import tkinter as tk
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from ink_ribbons import note_material
from display_quality import DEFAULT_PROFILE
from mididoc import Document
from paper_ui import setup_theme
from piano_range import HIGH_PITCH, LOW_PITCH, PIANO_KEYS
from piano_ui import Roll, Studio


class KeyRangeTest(unittest.TestCase):
    def setUp(self):
        try:
            self.root = tk.Tk()
        except tk.TclError as exc:
            self.skipTest(f"Tk display unavailable: {exc}")
        self.addCleanup(self.root.destroy)
        self.root.geometry("700x420")
        setup_theme(self.root)
        self.doc = Document.from_events(
            [(0., 0x90, key, 80) for key in range(21, 109)] +
            [(1., 0x80, key, 40) for key in range(21, 109)])
        self.app = SimpleNamespace(doc=self.doc, saved_revision=self.doc.revision, recording=False, editable=True,
                                   workspace="edit", playing=False, cursor=0., display_profile=DEFAULT_PROFILE,
                                   refresh=Mock(), preview_note=Mock(), selection_changed=Mock(), schedule_draft_edit=Mock())
        self.roll = self.app.roll = Roll(self.root, self.app)
        self.app.set_layer = lambda layer: Studio.set_layer(self.app, layer)
        self.app.history = lambda redo: Studio.history(self.app, redo)
        self.app.change = lambda fn, kind=None: Studio.change(self.app, fn, kind)
        self.app.remove = lambda: Studio.remove(self.app)
        self.roll.pack(fill="both", expand=True)
        self.root.update()

    def test_full_keyboard_row_edges_and_note_hits_after_resize(self):
        roll = self.roll
        roll.view_button.invoke()
        roll.key_count_picker.set("88")
        roll.key_count_picker.event_generate("<<ComboboxSelected>>")
        self.assertEqual(roll.key_caption.get(), "88 键 ▾")
        roll.close_view_options()
        for height in (463, 351):
            self.root.geometry(f"700x{height}")
            self.root.update()
            self.assertEqual((roll.high, roll.key_count, len(roll.hits)), (108, 88, 88))
            for pitch in range(21, 109):
                for y in (roll.y(pitch), roll.y(pitch - 1) - 1):
                    self.assertEqual(roll.pitch(y), pitch)
                    hit = roll.target(SimpleNamespace(x=roll.left + 12, y=y))
                    self.assertEqual(self.doc.notes[hit[1]].pitch, pitch)
            self.assertEqual(roll.y(20), roll.bottom)

    def test_custom_count_scroll_limits_and_independent_zoom_axes(self):
        roll = self.roll
        roll.view_button.invoke()
        roll.key_count_picker.set("37")
        roll.key_count_picker.event_generate("<FocusOut>")
        self.assertEqual(roll.key_count, 37)
        roll.key_count_picker.set("abc")
        roll.key_count_picker.event_generate("<FocusOut>")
        self.assertEqual(roll.key_count_picker.get(), "37")
        roll.close_view_options()
        roll.scroll_y("moveto", 1.)
        self.assertEqual(roll.pitch(roll.bottom - 1), LOW_PITCH)
        roll.scroll_y("moveto", 0.)
        self.assertEqual(roll.pitch(roll.ruler), HIGH_PITCH)
        roll.set_key_count(48)
        roll.scroll_y("moveto", .2)
        event = SimpleNamespace(x=roll.left + 80, y=roll.ruler + 100, delta=120, state=5)
        pitch, scale = roll.pitch(event.y), roll.px
        roll.wheel(event)
        self.assertEqual((roll.key_count, roll.pitch(event.y), roll.px), (36, pitch, scale))
        event.state = 4
        roll.wheel(event)
        self.assertEqual(roll.key_count, 36)
        self.assertGreater(roll.px, scale)

    def test_keyboard_caption_popup_boundaries_and_time_zoom(self):
        roll = self.roll
        self.assertEqual(roll.key_caption.get(), "24 键 ▾")
        self.assertIs(roll.view_button.master, roll.cv)
        self.assertLessEqual(roll.view_button.winfo_x() + roll.view_button.winfo_width(), roll.left)
        for typed, count in ((0, 1), (1, 1), (PIANO_KEYS, PIANO_KEYS), (128, PIANO_KEYS)):
            roll.view_button.invoke()
            picker = roll.key_count_picker
            self.assertEqual(int(picker.cget("values")[-1]), PIANO_KEYS)
            picker.set(str(typed))
            picker.focus_force()
            self.root.update()
            picker.event_generate("<Return>")
            self.root.update()
            self.assertIsNone(roll.view_popup)
            self.assertEqual((roll.key_count, roll.key_caption.get()), (count, f"{count} 键 ▾"))
        self.assertEqual((roll.high, roll.pitch(roll.bottom - 1)), (HIGH_PITCH, LOW_PITCH))
        self.assertEqual(roll.vbar.get(), (0., 1.))
        roll.view_button.invoke()
        panel = roll.key_count_picker.master
        for button, percent in (("＋", "125%"), ("−", "100%")):
            step = next(child for child in panel.winfo_children()
                        if child.winfo_class() == "TButton" and child.cget("text") == button)
            step.invoke()
            self.assertEqual((roll.zoom_caption.get(), roll.key_count), (percent, PIANO_KEYS))
        roll.close_view_options()

    def test_lane_title_and_context_history_on_notes_and_pedal(self):
        roll = self.roll
        menu = roll.context_menu

        def post(x, y):
            with patch.object(menu, "tk_popup"):
                roll.menu(SimpleNamespace(x=x, y=y, x_root=0, y_root=0))

        self.assertEqual(roll.layer, "pedal")
        self.assertEqual(roll.layer_choice.get(), "pedal")
        self.assertEqual(roll.layer_caption.get().replace("\n", " "), "延音踏板 CC64 ▾")
        self.assertGreaterEqual(roll.layer_button.winfo_y(), roll.bottom)
        idx, a, b, y, _ = roll.hits[2]
        post((a+b)/2, y)
        self.assertEqual(roll.selected, ("note", idx))
        self.assertEqual(menu.entrycget("撤销", "state"), "disabled")
        menu.invoke("删除音符")
        self.assertEqual(len(self.doc.notes), 87)
        post(roll.left-1, 0)
        menu.invoke("撤销")
        self.assertEqual(len(self.doc.notes), 88)
        post(roll.left-1, 0)
        menu.invoke("重做")
        self.assertEqual(len(self.doc.notes), 87)
        self.doc.add_pedal(.5, 120)
        roll.layer_menu.invoke("延音踏板 CC64")
        self.assertEqual(roll.layer_caption.get().replace("\n", " "), "延音踏板 CC64 ▾")
        idx, x, y = roll.points[0]
        post(x, y)
        self.assertEqual(roll.selected, ("pedal", idx))
        menu.invoke("删除踏板点")
        self.assertEqual(len(self.doc.pedals), 0)
        roll.layer_menu.invoke("力度")
        self.assertEqual(roll.layer_caption.get(), "力度 ▾")

    def test_context_insert_keeps_clicked_pitch_when_inspector_resizes_roll(self):
        roll = self.roll
        x, y = roll.x(2.), roll.bottom - 8
        pitch = roll.pitch(y)
        with patch.object(roll.context_menu, "tk_popup"):
            roll.menu(SimpleNamespace(x=x, y=y, x_root=0, y_root=0))
        self.root.geometry("700x335")
        self.root.update()
        self.assertGreater(y, roll.bottom)
        roll.context_menu.invoke("添加音符")
        kind, idx = roll.selected
        self.assertEqual((kind, self.doc.notes[idx].pitch, self.doc.notes[idx].start), ("note", pitch, 2.))

    def test_repainting_and_hover_leave_keep_a_single_keyboard_surface(self):
        roll = self.roll
        first_surface = roll.surface.image
        item_count = len(roll.cv.find_all())
        for _ in range(4):
            roll.draw()
        self.assertIs(roll.surface.image, first_surface)
        self.assertEqual(len(roll.cv.find_all()), item_count)
        self.assertEqual(len(roll.cv.find_withtag("printed_note")), len(roll.hits))
        idx, x, end, y, _ = roll.hits[2]
        roll.hover(SimpleNamespace(x=(x + end) / 2, y=y))
        self.assertEqual(roll.hovered[:2], ("note", idx))
        self.assertEqual(roll.cv.itemcget("roll_hover", "outline"), roll.hover_ink)
        roll.leave()
        self.assertFalse(roll.cv.find_withtag("roll_hover"))
        roll.hover(SimpleNamespace(x=20, y=y))
        self.assertTrue(roll.cv.find_withtag("roll_hover"))
        roll.leave()
        self.assertFalse(roll.cv.find_withtag("roll_hover"))

    def test_pitch_pigment_velocity_grain_and_selection_on_rendered_notes(self):
        roll = self.roll
        self.root.geometry("850x670")
        self.root.update()
        self.app.doc = Document.from_events([
            (0, 0x90, 61, 36), (.75, 0x80, 61, 0),
            (1, 0x90, 61, 116), (1.75, 0x80, 61, 0),
            (2, 0x90, 81, 36), (2.75, 0x80, 81, 0),
        ])
        roll.layer_menu.invoke("力度")
        body = [roll.cv.itemcget(f"point-{idx}", "fill") for idx in range(3)]
        self.assertEqual(body, [note_material(n.pitch, n.velocity)[0] for n in self.app.doc.notes])
        self.assertEqual(len(set(body)), 3)
        self.assertGreater(sum(roll.winfo_rgb(body[0])), sum(roll.winfo_rgb(body[1])))
        image = roll.note_images[0]
        tiles = tuple(roll.surface.note_tiles.values())
        _, left, right, y, _ = roll.hits[0]
        x, yy, _, bottom = roll.note_box(left, right, y, roll.y(60))
        colors = {image.get(xx-x, row-yy)
                  for xx in range(x+3, x+42) for row in range(yy+2, bottom-2)}
        self.assertGreater(len(colors), 6)
        pointer = SimpleNamespace(x=x+20, y=yy+2)
        with patch.object(roll.surface, "note_image", wraps=roll.surface.note_image) as stamp:
            roll.press(pointer)
            roll.release(pointer)
            stamp.assert_not_called()
        overlays = roll.cv.find_withtag("selected_note")
        self.assertEqual(len(overlays), 1)
        wash = roll.selection_washes[image.width(), image.height()]
        self.assertEqual(roll.cv.itemcget(overlays[0], "image"), str(wash))
        self.assertEqual(roll.cv.coords(overlays[0]), [x, yy])
        composite = image.copy()
        self.root.tk.call(composite, "copy", wash)
        self.assertEqual(composite.get(1, 0), image.get(1, 0))
        for actual, base, tint in zip(composite.get(8, 3), image.get(8, 3), (255, 248, 232)):
            self.assertAlmostEqual(actual, base * .44 + tint * .56, delta=2)
        self.assertLess(roll.cv.find_all().index(overlays[0]),
                        roll.cv.find_all().index(roll.cv.find_withtag("note_label")[0]))
        roll.draw()
        self.assertIs(wash, roll.selection_washes[image.width(), image.height()])
        roll.hover(pointer)
        roll.leave()
        self.assertTrue(roll.cv.find_withtag("selected_note"))
        self.assertIs(image, roll.note_images[0])
        self.assertEqual(set(tiles), set(roll.surface.note_tiles.values()))
        pos = (8, 3)
        before = image.get(*pos)
        self.app.doc.update_note(0, 0., .75, 61, 126)
        roll.draw()
        self.assertNotEqual(roll.note_images[0].get(*pos), before)
        self.app.doc.undo()
        roll.draw()
        self.assertEqual(roll.note_images[0].get(*pos), before)

    def test_two_pixel_keys_retain_a_visible_velocity_specific_pigment(self):
        roll = self.roll
        self.root.geometry("700x350")
        self.root.update()
        roll.set_key_count(PIANO_KEYS)
        idx, a, b, y, _ = next(hit for hit in roll.hits
                               if roll.y(self.doc.notes[hit[0]].pitch-1)-hit[3] == 2)
        note = self.doc.notes[idx]
        expected = tuple(channel//256 for channel in roll.winfo_rgb(note_material(note.pitch, note.velocity)[2]))
        self.assertEqual(roll.note_images[idx].get(1, 0), expected)
        pointer = SimpleNamespace(x=int((a+b)/2), y=y)
        roll.hover(pointer)
        self.assertEqual(roll.cv.itemcget("roll_hover", "fill"), roll.hover_ink)
        self.assertEqual(roll.target(pointer)[:2], ("note", idx))
        roll.selected = ("note", idx)
        roll.draw_selection()
        wash, = roll.selection_washes.values()
        self.assertFalse(wash.transparency_get(1, 0))
        roll.selected = None
        roll.draw_selection()
        self.assertFalse(roll.cv.find_withtag("selected_note"))
        self.assertFalse(roll.selection_washes)

    def test_dense_pedal_handles_remain_individually_editable(self):
        roll = self.roll
        self.doc.add_pedal(.5, 65)
        self.doc.add_pedal(.54, 64)
        roll.layer = "pedal"
        roll.draw()
        self.assertEqual(len(roll.points), 2)
        self.assertFalse(roll.cv.find_withtag("point-1"))
        idx, x, y = roll.points[1]
        roll.hover(SimpleNamespace(x=x, y=y))
        self.assertEqual(roll.hovered, ("pedal", idx, "pedal"))
        self.assertTrue(roll.cv.find_withtag("roll_hover"))

    def test_alternate_zoom_steps_and_scrollbars_stay_inside_the_keyboard(self):
        roll = self.roll
        roll.set_key_count(93)
        roll.step_key_count(5)
        self.assertEqual(roll.key_count, PIANO_KEYS)
        x, y = roll.left + 40, roll.ruler + 5
        wheel = SimpleNamespace(x=x, y=y, state=5, delta=120)
        roll.wheel(wheel)
        self.assertEqual((roll.key_count, roll.high, roll.pitch(roll.bottom-1)), (88, HIGH_PITCH, 21))
        wheel.delta = -120
        roll.wheel(wheel)
        self.assertEqual((roll.key_count, roll.high, roll.pitch(roll.bottom-1)), (PIANO_KEYS, HIGH_PITCH, LOW_PITCH))
        roll.set_key_count(3)
        roll.step_key_count(-5)
        self.assertEqual(roll.key_count, 1)
        for amount, expected in ((0., HIGH_PITCH), (1., LOW_PITCH)):
            roll.scroll_y("moveto", amount)
            self.assertEqual((roll.pitch(roll.ruler), roll.pitch(roll.bottom-1)), (expected, expected))
            top, bottom = roll.vbar.get()
            self.assertAlmostEqual(bottom - top, 1 / PIANO_KEYS, places=5)

    def test_imported_outside_pitches_survive_edits_without_becoming_boundary_handles(self):
        roll = self.roll
        pitches = (0, 2, 4, 7, 11, LOW_PITCH, 72, HIGH_PITCH, 109, 125, 127)
        events = [(i*.25, 0x90, pitch, 80) for i, pitch in enumerate(pitches)]
        events += [(i*.25+.125, 0x80, pitch, 40) for i, pitch in enumerate(pitches)]
        with TemporaryDirectory() as folder:
            midi = Path(folder) / "range.mid"
            Document.from_events(events).save(midi)
            self.app.doc = doc = Document.load(midi)
            outside_events = [event for event in doc.events() if not LOW_PITCH <= event[2] <= HIGH_PITCH]
            roll.focus_document()
            self.assertEqual(roll.high, 72 + roll.key_count//2)
            roll.set_key_count(PIANO_KEYS)
            roll.layer_menu.invoke("力度")
            visible = {LOW_PITCH, 72, HIGH_PITCH}
            self.assertEqual({doc.notes[idx].pitch for idx, *_ in roll.hits}, visible)
            self.assertEqual({doc.notes[idx].pitch for idx, *_ in roll.points}, visible)
            for i, pitch in enumerate(pitches):
                if pitch not in visible:
                    y = roll.ruler if pitch > HIGH_PITCH else roll.bottom-1
                    self.assertIsNone(roll.target(SimpleNamespace(x=roll.x(i*.25)+1, y=y)))
            idx, a, b, y, _ = next(hit for hit in roll.hits if doc.notes[hit[0]].pitch == 72)
            x = (a+b)/2
            roll.press(SimpleNamespace(x=x, y=y))
            roll.release(SimpleNamespace(x=x, y=roll.bottom+900))
            self.assertEqual(doc.notes[idx].pitch, LOW_PITCH)
            roll.press(SimpleNamespace(x=x, y=roll.y(LOW_PITCH)))
            roll.release(SimpleNamespace(x=x, y=roll.ruler-900))
            self.assertEqual(doc.notes[idx].pitch, HIGH_PITCH)
            doc.save(midi)
            saved = Document.load(midi)
            expected = tuple(HIGH_PITCH if pitch == 72 else pitch for pitch in pitches)
            self.assertEqual(tuple(n.pitch for n in saved.notes), expected)
            self.assertEqual([event for event in saved.events() if not LOW_PITCH <= event[2] <= HIGH_PITCH],
                             outside_events)
