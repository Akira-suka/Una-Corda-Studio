"""Regressions for editor input coalescing and partial note-layer updates."""
import tkinter as tk
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

from mididoc import Document
from display_quality import PROFILES
from piano_ui import Roll
from paper_ui import setup_theme


class RollPerformanceTest(unittest.TestCase):
    def setUp(self):
        self.root = tk.Tk()
        self.addCleanup(self.root.destroy)
        setup_theme(self.root)
        doc = Document.from_events([(0., 0x90, 60, 75), (20., 0x80, 60, 0),
                                    (1., 0x90, 65, 86), (1.5, 0x80, 65, 0),
                                    (.1, 0xb0, 64, 90)])
        self.app = SimpleNamespace(doc=doc, editable=True, playing=False, recording=False,
                                   workspace="edit", display_profile=PROFILES["medium"], preview_note=Mock(), selection_changed=Mock())
        self.app.change = lambda apply, _: apply()
        self.roll = Roll(self.root, self.app)
        self.app.roll = self.roll
        self.roll.pack(fill="both", expand=True)
        self.root.geometry("800x520")
        self.root.update()
        self.cv = self.roll.cv

    def test_wheel_accumulates_and_hit_test_flushes_the_latest_view(self):
        r = self.roll
        with patch.object(r.surface, "render", wraps=r.surface.render) as render:
            for _ in range(10):
                self.cv.event_generate("<MouseWheel>", delta=-120, x=400, y=120, state=1)
            self.assertEqual(r.x0, 5.)
            render.assert_not_called()
            # A click can arrive before the frame timer; it must see the held
            # C4 that started before the viewport; the shorter F4 is offscreen.
            r.press(SimpleNamespace(x=r.left+8, y=r.y(60)+2))
            self.assertEqual(r.selected, ("note", 0))
            render.assert_called_once()
            r.release(SimpleNamespace(x=r.left+8, y=r.y(60)+2))
            self.assertEqual(r.points, [])  # earlier CC64 is carried by the lane

    def test_note_drag_keeps_grid_and_commits_once_at_exact_release(self):
        r, doc = self.roll, self.app.doc
        baseline = self.cv.find_withtag("printed_note")
        x, y = int(r.x(1.1)), int(r.y(65)+3)
        self.cv.event_generate("<ButtonPress-1>", x=x, y=y)
        with patch.object(r, "motion", wraps=r.motion) as previews:
            for dx in range(48):
                self.cv.event_generate("<B1-Motion>", x=x+dx, y=y, state=256)
            self.assertLess(previews.call_count, 48)
            self.assertEqual(doc.notes[1].start, 1.)
            self.assertEqual(baseline, self.cv.find_withtag("printed_note"))
            self.cv.event_generate("<ButtonRelease-1>", x=x+60, y=y)
        self.assertAlmostEqual(doc.notes[1].start, 1.+60/r.px)
        self.assertTrue(doc.undo())
        self.assertEqual(doc.notes[1].start, 1.)
        self.assertFalse(doc.can_undo)
        self.assertIsNone(r._pointer_job)

    def test_vacated_ink_clears_on_scroll_in_each_quality_mode(self):
        r = self.roll
        pos = (round(r.x(1.2)), round((r.y(65)+r.y(64))/2))

        def has_ink():
            return any("printed_note" in self.cv.gettags(item) for item in self.cv.find_overlapping(*pos, *pos))

        for profile in PROFILES.values():
            self.app.display_profile = profile
            self.assertEqual(r.frame_ms, profile.frame_ms)
            r.x0 = 0.
            r.draw()
            self.assertTrue(has_ink())
            r.scroll_x("scroll", 6, "units")
            self.assertFalse(has_ink())

    def test_keyboard_strips_fit_at_both_sizes_and_reuse_textures_when_panned(self):
        r = self.roll
        for size, count in (("1478x900", 12), ("720x355", 97)):
            self.root.geometry(size)
            self.root.update()
            r.set_key_count(count)
            ids = tuple(r.board_ids)
            self.assertEqual(len(ids), count)
            for row, (y, strip) in enumerate(r.surface.image):
                self.assertEqual(self.cv.bbox(ids[row]), (0, r.ruler+y, self.cv.winfo_width(), r.ruler+y+strip.height()))
                self.assertEqual(self.cv.itemcget(ids[row], "image"), str(strip))
            if count == 12:
                before = set(strip for _, strip in r.surface.image)
                r.scroll_y("scroll", 1, "units")
                self.assertEqual(ids, tuple(r.board_ids))
                self.assertTrue(before & {strip for _, strip in r.surface.image})


if __name__ == "__main__":
    unittest.main()
