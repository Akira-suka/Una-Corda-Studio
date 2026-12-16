"""Paper coordinates and transport ink at the screenshot sizes and native DPI."""
import tkinter as tk
import unittest

from desk_paper import centered_mark
from ink_ribbons import paper_crop
from piano_ui import Studio
from test_recording_view import MidiSource


class DeskScalingTest(unittest.TestCase):
    def setUp(self):
        try:
            self.root = tk.Tk()
        except tk.TclError as exc:
            self.skipTest(str(exc))
        self.addCleanup(self.close)

    def close(self):
        for timer in self.root.tk.splitlist(self.root.tk.call("after", "info")):
            self.root.after_cancel(timer)
        self.root.destroy()

    def test_paper_edges_reflect_in_both_directions(self):
        paper = tk.PhotoImage(master=self.root, width=4, height=3)
        for y in range(3):
            for x in range(4):
                paper.put(f"#{x * 32:02x}{y * 64:02x}aa", to=(x, y))
        crop = paper_crop(self.root, paper, 2, 1, 8, 7)
        for y, row in enumerate((1, 2, 2, 1, 0, 0, 1)):
            for x, col in enumerate((2, 3, 3, 2, 1, 0, 0, 1)):
                self.assertEqual(crop.get(x, y), paper.get(col, row))

    def test_scaled_transport_and_exposed_paper_after_resize(self):
        self.root.tk.call("tk", "scaling", 2.0)  # 144 DPI, 150% on Windows
        app = Studio(self.root, MidiSource())
        app.set_doc(app.doc)
        desk = app.desk
        for w, h in ((840, 560), (1477, 1015), (2048, 1104)):
            self.root.geometry(f"{w}x{h}+0+0")
            self.root.update()
            rendered = tk.BooleanVar(self.root)
            self.root.after(85, rendered.set, True)
            self.root.wait_variable(rendered)
            self.assertEqual(desk._size, (w, h))
            # Static decoration should allocate only visible margins and borders.
            self.assertLess(sum(i.width() * i.height() for _, i in desk._pieces.values()), w*h//2)
            for widget in (app.edit_play, app.edit_back, app.file_btn):
                image, (x, y, width, height) = desk.header_patches[widget]
                reference = paper_crop(desk, desk.paper, x, y, width, height)
                self.assertEqual(image.get(0, 0), reference.get(0, 0))
                self.assertEqual(image.get(width-1, height-1), reference.get(width-1, height-1))
            self.assertLessEqual(app.edit_transport.winfo_rootx() + app.edit_transport.winfo_width(),
                                 app.file_header.winfo_rootx())
        glyph = app.play_icons["play"][0]
        # Tk measures DPI via the physical monitor width. Driver rounding makes
        # either authored neighbor a valid match for the nominal 30-pixel glyph.
        self.assertIn(glyph.width(), (28, 32))
        self.assertTrue(glyph.transparency_get(0, 0))
        self.assertFalse(glyph.transparency_get(14, 14))
        self.assertNotEqual(str(app.play_icons["pause"][0]), str(glyph))

    def test_single_watermark_stays_at_window_center_across_views_and_scroll(self):
        app = Studio(self.root, MidiSource())
        for w, h in ((1477, 1015), (2048, 1104)):
            self.root.geometry(f"{w}x{h}+0+0")
            app.show_workspace("practice")
            self.root.update()
            app.waterfall._finish_resize()
            view = app.waterfall
            mark, x, y = centered_mark(view)
            self.assertEqual(mark.height(), round(h * .30))
            pad = round(mark.height() / 13)
            body_width = mark.width() - 2 * pad
            self.assertAlmostEqual(body_width / mark.height(), 105 / 130, places=2)
            self.assertEqual(body_width, round(mark.height() * 105 / 130))
            self.assertTrue(any(not mark.transparency_get(mx, my)
                                for mx in range(pad + body_width, mark.width())
                                for my in range(mark.height() * 44 // 100, mark.height() * 56 // 100)))
            self.assertTrue(all(mark.transparency_get(mark.width() - 1, my)
                                for my in range(mark.height())))
            left, top = view._plane_x, view._stage[0]
            # The mark's left spine must be visible on the real cached ink sheet.
            # Skip dotted grid pixels while comparing against undecorated paper.
            sx = x + pad + round(body_width * .055)
            sy = y + mark.height() // 2
            sx += (sx-left) % 5 == 0
            sy += (sy-top) % 5 == 0
            for dx, has_ink in ((0, True), (mark.width()+10, False)):
                pixel = view._plane.photo.get(sx+dx-left, sy-top)
                paper = paper_crop(view, view._paper, sx+dx, sy, 1, 1).get(0, 0)
                if has_ink:
                    self.assertGreater(paper[0]-pixel[0], 12)
                else:
                    self.assertEqual(pixel, paper)
            app.set_doc(app.doc)
            self.root.update()
            roll, canvas = app.roll, app.roll.cv
            for _ in range(2):
                roll.draw()
                self.assertEqual(len(canvas.find_withtag("paper-mark")), 1)
                x0, y0, x1, y1 = canvas.bbox("paper-mark")
                self.assertEqual(x1-x0, mark.width())
                self.assertEqual(y1-y0, mark.height())
                self.assertAlmostEqual((x0+x1)/2 + canvas.winfo_rootx()-self.root.winfo_rootx(), w/2, delta=1)
                self.assertAlmostEqual((y0+y1)/2 + canvas.winfo_rooty()-self.root.winfo_rooty(), h/2, delta=1)
                roll.scroll_x("scroll", 2, "units")
                roll.scroll_y("scroll", 2, "units")

    def test_large_watermark_curve_uses_independent_antialiased_rows(self):
        self.root.maxsize(5000, 3000)
        for screen_w, screen_h in ((1920, 1080), (3840, 2160)):
            self.root.geometry(f"{screen_w}x{screen_h}+0+0")
            self.root.update_idletasks()
            mark, _, _ = centered_mark(self.root)
            self.assertIs(mark, centered_mark(self.root)[0])
            width, height = mark.width(), mark.height()
            self.assertEqual(height, round(screen_h * .30))
            flat = tk.PhotoImage(master=self.root, width=width, height=height)
            flat.put("#ffffff", to=(0, 0, width, height))
            self.root.tk.call(flat, "copy", mark)
            rgb = self.root.tk.call(flat, "data", "-format", "ppm")[-width*height*3:]
            # On the upper left arc consecutive horizontal cuts should differ.
            # Enlarging the old toolbar logo repeated rows in blocks of 2–5.
            rows = [rgb[y*width*3:(y*width+width*3//10)*3]
                    for y in range(height*8//100, height*22//100)]
            self.assertGreater(sum(a != b for a, b in zip(rows, rows[1:])), .7 * (len(rows)-1))


if __name__ == "__main__":
    unittest.main()
