import tkinter as tk
from tkinter import ttk
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from desk_paper import centered_mark
from display_quality import PROFILES
from ink_ribbons import InkPlane, _paper_lch, note_color, progress_color, ribbon_color_key, roll_texture
from mididoc import Document
from paper_ui import button, setup_theme
from waterfall import RecordingWaterfall


def lch(color):
    return _paper_lch(bytes.fromhex(color[1:]))


class NoteMaterialTest(unittest.TestCase):
    def test_transport_gradient_states_contrast_and_stable_geometry(self):
        def luminance(rgb):
            values = (v / 255. for v in rgb)
            return sum(weight * (v / 12.92 if v <= .04045 else ((v + .055) / 1.055) ** 2.4)
                       for weight, v in zip((.2126, .7152, .0722), values))

        try:
            root = tk.Tk()
        except tk.TclError as exc:
            self.skipTest(str(exc))
        try:
            setup_theme(root)
            style = ttk.Style(root)
            action = button(root, "●  录制", lambda: None, look="Record", width=10)
            action.pack()
            sizes = []
            for name in ("Record", "Recording"):
                style_name = name + ".TButton"
                action.configure(style=style_name)
                root.update_idletasks()
                sizes.append((action.winfo_reqwidth(), action.winfo_reqheight()))
                samples = []
                for state in ("normal", "active", "pressed", "disabled"):
                    face = root._paper_skins[name, state, False]
                    samples.append(face.get(face.width() // 2, 16))
                    flags = () if state == "normal" else (state,)
                    text = style.lookup(style_name, "foreground", flags)
                    ink = luminance(bytes.fromhex(text[1:]))
                    for x in range(10, face.width() - 10, 5):
                        for y in (8, 16, 25):
                            fill = luminance(face.get(x, y))
                            self.assertGreaterEqual((max(fill, ink) + .05) / (min(fill, ink) + .05), 4.5)
                    if state != "disabled":
                        ring = root._paper_skins[name, state, True]
                        self.assertNotEqual(face.get(4, 15), ring.get(4, 15))
                        self.assertEqual(face.get(16, 15), ring.get(16, 15))
                self.assertEqual(len(set(samples)), 4)
            self.assertEqual(sizes[0], sizes[1])
            ready = root._paper_skins["Record", "normal", False]
            warm, cool = ready.get(9, 16), ready.get(ready.width() - 10, 16)
            self.assertGreater(warm[0], warm[1])
            self.assertLess(cool[0], cool[1])
            for rgb, pitch in ((warm, 18), (cool, 105)):
                self.assertLess(_paper_lch(rgb)[1], .65 * lch(note_color(pitch, 72))[1])
        finally:
            root.destroy()

    def test_progress_uses_the_key_hues_with_stronger_chroma(self):
        from math import cos
        for pitch in (12, 36, 60, 84, 108):
            _, note_chroma, note_hue = lch(note_color(pitch, 72))
            _, progress_chroma, progress_hue = lch(progress_color((pitch - 12) / 96))
            self.assertGreater(progress_chroma, note_chroma * 1.8)
            self.assertGreater(cos(progress_hue - note_hue), .995)

    def test_take_bar_tracks_the_colored_strip_without_rasterizing_per_tick(self):
        from piano_ui import TakeProgress
        try:
            root = tk.Tk()
        except tk.TclError as exc:
            self.skipTest(str(exc))
        try:
            bar = TakeProgress(root, lambda _: None)
            bar.pack(fill="x")
            root.geometry("680x60")
            root.update()
            bar.set(75., 100.)
            strip = bar.ink
            self.assertEqual(str(strip), bar.itemcget(bar.fill, "image"))
            self.assertEqual(strip.get(0, 1), tuple(bytes.fromhex(progress_color(0)[1:])))
            self.assertEqual(strip.get(strip.width() - 1, 1), tuple(bytes.fromhex(progress_color(1)[1:])))
            self.assertEqual(bar.itemcget(bar.thumb, "fill"), progress_color(.75))
            a, b = bar.bounds()
            self.assertEqual(bar.coords(bar.track)[0], round(a + (b - a) * .75))
            bar.set(78., 100.)
            self.assertIs(strip, bar.ink)
        finally:
            root.destroy()

    def test_pitch_sets_hue_and_velocity_sets_lightness(self):
        bass, middle, treble = (lch(note_color(p, 80)) for p in (21, 60, 108))
        light = lch(note_color(60, 1))
        dark = lch(note_color(60, 127))
        self.assertLess(abs(middle[2] - lch("#f4efe5")[2]), .04)
        self.assertLess(bass[2], middle[2] - .9)
        # atan2 wraps the grey jade at +/- pi.
        self.assertGreater((treble[2] - middle[2]) % 6.28319, 1.6)
        self.assertLess(max(v[0] for v in (bass, middle, treble)) -
                        min(v[0] for v in (bass, middle, treble)), .005)
        self.assertGreater(light[0] - dark[0], .18)
        self.assertLess(abs(light[2] - dark[2]), .05)

    def test_actual_tiles_and_key_travel(self):
        try:
            root = tk.Tk()
        except tk.TclError as exc:
            self.skipTest(str(exc))
        try:
            root.geometry("820x360")
            roll = RecordingWaterfall(root)
            roll.pack(fill="both", expand=True)
            root.update()
            skin = roll._keyboard
            keys = (12, 13, 60, 107, 108)
            positions = {p: skin.canvas.coords(skin.keys[p]) for p in keys}
            idle = {p: skin.canvas.itemcget(skin.keys[p], "image") for p in keys}
            roll.feed([(0., 0x90, p, 96) for p in keys])
            roll.draw(.5)
            for stamp, p in zip(roll._stamps, keys):
                self.assertEqual(stamp[-1], ribbon_color_key(p, 96))
                self.assertEqual(skin.canvas.coords(skin.keys[p])[1], positions[p][1] + 2)
                image = skin.canvas.itemcget(skin.keys[p], "image")
                face = next(i for i in skin.faces[p] if str(i) == image)
                r, g, b = face.get(face.width() // 2, face.height() // 2)
                self.assertGreater(r, g)
                self.assertGreater(g, b)
            roll.feed([(.6, 0x80, p, 0) for p in keys])
            roll.draw(.7)
            for p in keys:
                self.assertEqual(skin.canvas.coords(skin.keys[p]), positions[p])
                self.assertEqual(skin.canvas.itemcget(skin.keys[p], "image"), idle[p])
            tile = roll_texture(root, 150, 11, 60, 96)
            self.assertEqual((tile.width(), tile.height()), (48, 11))
            self.assertEqual(tile.get(7, 5), tile.get(31, 5))
            self.assertGreater(len({tile.get(x, 5) for x in range(24)}), 2)
        finally:
            root.destroy()

    def test_live_and_saved_midi_draw_the_same_velocity_on_all_profiles(self):
        root = tk.Tk()
        self.addCleanup(root.destroy)
        root.geometry("820x360")
        view = RecordingWaterfall(root)
        view.pack(fill="both", expand=True)
        root.update()
        photo = view._plane.photo

        def pixels():
            return root.tk.call(photo, "data", "-format", "ppm")

        plain = pixels()
        with TemporaryDirectory() as folder:
            for profile in PROFILES.values():
                view.set_animation_profile(profile)
                middle = []
                for velocity in (1, 65, 78, 127):
                    with self.subTest(profile=profile.key, velocity=velocity):
                        events = [(0., 0x90, 60, velocity), (1., 0x80, 60, 0)]
                        view.reset()
                        view.feed(events)
                        view.draw(1.5)
                        (x, y, w, h, stamp_velocity, _), = view._stamps
                        self.assertEqual(stamp_velocity, velocity)
                        middle.append(sum(photo.get(x+w//2, y+h//2)))
                        live = pixels()
                        view.reset()
                        self.assertTrue(pixels() == plain)

                        path = Path(folder) / "performance.mid"
                        Document.from_events(events).save(path)
                        view.show_take(Document.load(path).events(), 1.5)
                        self.assertTrue(pixels() == live)
                        view.reset()
                self.assertGreater(middle[0], middle[1])
                self.assertGreater(middle[1], middle[2])
                self.assertGreater(middle[2], middle[3])

    def test_velocity_controls_visibility_of_paper_grid_watermark_and_lower_notes(self):
        root = tk.Tk()
        self.addCleanup(root.destroy)
        root.geometry("360x240")
        root.update_idletasks()
        plane = InkPlane(root)
        paper = tk.PhotoImage(master=root, width=360, height=240)
        paper.put("#f4efe5", to=(0, 0, 360, 240))
        paper.put("#baafa1", to=(42, 12, 58, 28))
        plane.layout(0, 0, 360, 240, paper, (75,), ())
        mark, x, y = centered_mark(root)
        pad = round(mark.height() / 13)
        body_width = mark.width() - 2 * pad
        spine = x + pad + round(body_width * .055), y + mark.height() // 2
        probes = ((20, 20), (50, 20), (75, 20), spine)

        def contrast():
            # Identical ribbon pixels on four different backing pixels isolate
            # background transmission from changes in the pigment itself.
            plain, *features = [sum(plane.photo.get(*point)) for point in probes]
            return [plain - value for value in features]

        before = root.tk.call(plane.photo, "data", "-format", "ppm")
        levels = [contrast()]
        for velocity in (1, 64, 127):
            stamps = [(x-4, y-4, 9, 9, velocity, ribbon_color_key(60, velocity)) for x, y in probes]
            plane.paint(stamps)
            levels.append(contrast())
        for feature, values in zip(("paper", "grid", "watermark"), zip(*levels)):
            with self.subTest(feature=feature):
                bare, soft, medium, loud = values
                self.assertGreater(bare, soft)
                self.assertGreater(soft, medium)
                self.assertGreater(medium, loud)
                self.assertGreater(loud, 0)

        soft = (16, 16, 9, 9, 1, ribbon_color_key(60, 1))
        loud = (16, 16, 9, 9, 127, ribbon_color_key(60, 127))
        plane.paint([soft])
        top_only = plane.photo.get(*probes[0])
        plane.paint([loud, soft])
        self.assertNotEqual(plane.photo.get(*probes[0]), top_only)
        plane.paint([])
        self.assertTrue(root.tk.call(plane.photo, "data", "-format", "ppm") == before)


if __name__ == "__main__":
    unittest.main()
