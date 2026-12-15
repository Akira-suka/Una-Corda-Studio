"""Piano roll panning must produce the same canvas and hit boxes as a fresh paint."""
import tkinter as tk
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

from display_quality import PROFILES
from ink_ribbons import note_material
from mididoc import Document
from paper_ui import setup_theme
from piano_ui import Roll


class RollOptimizationTest(unittest.TestCase):
    def setUp(self):
        self.root = tk.Tk()
        self.addCleanup(self.root.destroy)
        setup_theme(self.root)
        doc = Document.from_events([
            (0., 0x90, 60, 50), (.16, 0x91, 60, 95), (.51, 0x92, 60, 75),
            (.8, 0x80, 60, 0), (.9, 0x81, 60, 0), (1.2, 0x82, 60, 0),
            (.4, 0xb0, 64, 90), (2., 0xb0, 64, 0),
            (1., 0x90, 66, 90), (2., 0x80, 66, 0),
            (3., 0x90, 63, 70), (3., 0x80, 63, 0),
            (5., 0x90, 62, 110), (9., 0x80, 62, 0),
        ], end=30.)
        self.app = SimpleNamespace(doc=doc, display_profile=PROFILES["ultra"], workspace="edit",
                                   editable=True, playing=False, recording=False, selection_changed=Mock(),
                                   change=lambda fn, kind: fn())
        self.roll = Roll(self.root, self.app)
        self.roll.high = 71
        self.roll.pack(fill="both", expand=True)
        self.root.geometry("800x520")
        self.root.update()

    def snapshot(self):
        roll, cv = self.roll, self.roll.cv
        items = []
        for item in cv.find_all():
            tags = tuple(tag for tag in cv.gettags(item) if tag != "current")
            kind = cv.type(item)
            paint = cv.itemcget(item, "image" if kind == "image" else "fill")
            items.append((kind, tags, cv.coords(item), paint))
        return items, list(roll.hits), list(roll.points)

    def test_fractional_pan_clipping_and_stacking_match_full_paint(self):
        roll = self.roll
        for layer in ("pedal", "velocity"):
            roll.layer = layer
            roll.select_notes([2, 5])
            roll.set_position(1.5, False)
            for start in (1.08, .33, .013, .55, 2.93, 3.02):
                with self.subTest(layer=layer, start=start):
                    roll.x0 = start
                    roll.draw()
                    actual = self.snapshot()
                    self.assertEqual(set(roll.note_images), {hit[0] for hit in roll.hits})
                    roll._viewport = None
                    roll.draw()
                    self.assertEqual(actual, self.snapshot())

    def test_pan_reuses_items_then_drag_and_follow_rebuild_correctly(self):
        roll = self.roll
        cv = roll.cv
        before = cv.find_withtag("printed_note")
        with patch.object(roll.surface, "note_image", wraps=roll.surface.note_image) as stamp:
            roll.scroll_x("scroll", 1, "units")
            self.assertLess(stamp.call_count, len(roll.hits))
        self.assertEqual(cv.find_withtag("printed_note"), before)
        x, y = round(roll.x(1.25)), roll.y(66) + 3
        press = SimpleNamespace(x=x, y=y)
        self.assertEqual(roll.target(press), ("note", 3, "move"))
        roll.press(press)
        roll.release(SimpleNamespace(x=x+48, y=y))
        roll.draw()
        self.assertAlmostEqual(self.app.doc.notes[3].start, 1.5)
        self.assertTrue(set(before).isdisjoint(cv.find_withtag("printed_note")))
        self.assertIsNone(roll.target(press))
        roll.set_position(20., True)
        self.assertFalse(roll.hits or roll.note_images or cv.find_withtag("printed_note"))
        self.assertEqual(cv.coords(roll.cursor_id)[0], round(roll.x(20.)))

    def test_dense_sprite_cache_stays_bounded_by_count_and_pixels(self):
        surface = self.roll.surface
        material = note_material(60, 90)
        for width in range(3, 1030):
            surface.note_image(width, 3, 60, 90, material, True)
        self.assertEqual(len(surface.note_faces), 1024)
        surface.note_image(1200, 1000, 60, 90, material, True)
        self.assertLess(len(surface.note_faces), 1024)
        self.assertLessEqual(surface.face_pixels, 2_000_000)
        self.assertEqual(surface.face_pixels, sum(w*h for w, h, _, _ in surface.note_faces))
