import tkinter as tk
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from keyboard_skin import WHITE
from mididoc import Document
from piano_range import PIANO_KEYS
from waterfall import HISTORY, MAX_BARS, MAX_VISUAL_BATCH, RecordingWaterfall, WaterfallNotes


class WaterfallStateTest(unittest.TestCase):
    def test_visible_range_does_not_trim_recorded_midi(self):
        pitches = (0, 11, 12, 13, 107, 108, 109, 127)
        events = [(0., 0x90, p, 74) for p in pitches] + [(1., 0x80, p, 12) for p in pitches]
        notes = WaterfallNotes()
        notes.feed(events)
        self.assertEqual([bar.pitch for bar in notes.bars], [12, 13, 107, 108])
        self.assertEqual(notes.note_count, len(pitches))
        with TemporaryDirectory() as folder:
            path = Path(folder) / "extended.mid"
            Document.from_events(events).save(path)
            self.assertEqual(list(Document.load(path).events()), events)

    def test_retrigger_channels_and_half_pedal(self):
        notes = WaterfallNotes()
        events = [(0, 0x90, 60, 45), (.1, 0x90, 60, 106), (.2, 0x91, 60, 68),
                  (.3, 0xb0, 64, 92), (.4, 0x80, 60, 9), (.5, 0x91, 60, 0)]
        notes.feed(events)
        self.assertEqual([bar.end for bar in notes.bars], [.4, None, .5])
        self.assertEqual(list(notes.held), [(0, 60)])
        self.assertEqual(notes.pedals[0], 92)
        self.assertEqual(notes.note_count, 3)
        notes.feed([(.6, 0xb0, 123, 0), (.7, 0xb0, 121, 0)])
        self.assertFalse(notes.held)
        self.assertFalse(max(notes.pedals))
        self.assertEqual(notes.bars[1].end, .6)

    def test_old_held_releases_do_not_cut_a_later_retrigger(self):
        notes = WaterfallNotes()
        events = [(i / 1000, 0x90, 60, 66) for i in range(MAX_BARS + 2)]
        notes.feed(events)
        held = notes.held[0, 60]
        self.assertEqual((len(notes.bars), len(held.visible), held.earlier),
                         (MAX_BARS, MAX_BARS, 2))
        notes.feed([(1., 0x80, 60, 0)] * 2)
        self.assertEqual(held.earlier, 0)
        self.assertTrue(all(bar.end is None for bar in notes.bars))
        notes.feed([(1.1, 0x80, 60, 0)])
        self.assertEqual(notes.bars[0].end, 1.1)

    def test_large_drain_keeps_original_events_and_bounds_graphics(self):
        notes = WaterfallNotes()
        n = MAX_VISUAL_BATCH * 5
        batch = [(i / 1000, 0x90, 40 + i % 60, 80) for i in range(n)]
        batch.extend([(6., 0xb0, 123, 0), (6.1, 0xb0, 64, 36)])
        before = batch.copy()
        notes.feed(batch)
        self.assertEqual(batch, before)
        self.assertEqual(notes.note_count, n)
        self.assertEqual(len(notes.bars), MAX_BARS)
        self.assertFalse(notes.held)
        self.assertEqual(notes.pedals[0], 36)

    def test_pedal_and_held_bass_survive_a_large_cc_drain(self):
        notes = WaterfallNotes()
        notes.feed([(0., 0x90, 28, 92), (0., 0xb0, 64, 81), (0., 0x91, 28, 35)])
        # Channel 0's pedal is unchanged throughout the burst. Channel 1
        # changes its pedal and releases its key inside the compacted prefix.
        notes.feed([(.2, 0xb1, 64, 53), (.2, 0x81, 28, 0), (.2, 0x90, 28, 72)]
                   + [(.4, 0xb0, 11, 13)] * (MAX_VISUAL_BATCH + 40)
                   + [(.5, 0x90, 28, 104)])
        self.assertEqual(notes.pedals[:2], [81, 53])
        self.assertEqual(set(notes.held), {(0, 28)})
        held = notes.held[0, 28]
        self.assertEqual((held.earlier, len(held.visible), held.velocity), (2, 1, 104))
        notes.feed([(.8, 0x80, 28, 0)] * 2)
        self.assertIsNone(held.visible[0].end)
        notes.feed([(.9, 0x80, 28, 0)])
        self.assertFalse(notes.held)
        self.assertEqual(notes.bars[-1].end, .9)


class WaterfallWindowTest(unittest.TestCase):
    def test_extended_keybed_bounds_hover_and_ribbon_centres(self):
        try:
            root = tk.Tk()
        except tk.TclError as exc:
            self.skipTest(str(exc))
        try:
            roll = RecordingWaterfall(root)
            roll.pack(fill="both", expand=True)
            pitches = (12, 13, 107, 108)
            for width, height, gutter, key_height in (
                    (798, 331, 38, 76), (1180, 515, 47, 114), (1440, 625, 48, 141),
                    (2048, 950, 48, 205), (2048, 400, 48, 96)):
                with self.subTest(size=(width, height)):
                    root.geometry(f"{width}x{height}")
                    root.update()
                    if roll._resize_job is not None:
                        done = tk.BooleanVar(root)
                        root.after(75, done.set, True)
                        root.wait_variable(done)
                        root.update_idletasks()
                    roll.reset()
                    keybed = roll._key_canvas
                    key_width = width - 2 * gutter
                    self.assertEqual((keybed.winfo_x(), keybed.winfo_width()), (gutter, key_width))
                    self.assertEqual((keybed.winfo_y(), keybed.winfo_height()),
                                     (height - 14 - key_height, key_height + 1))
                    self.assertEqual(len(WHITE), 57)
                    self.assertEqual(set(roll._key_items), set(range(12, 109)))
                    self.assertEqual(roll._keyboard.case_images[0].width(), gutter - 2)
                    roll.feed([(0., 0x90, p, 96) for p in pitches])
                    roll.draw(.5)
                    self.assertEqual(set(roll._key_velocity), set(pitches))
                    labels = [item for item in keybed.find_all() if keybed.type(item) == "text"]
                    self.assertEqual(len(labels), 9)
                    for item in labels:
                        pitch = (int(keybed.itemcget(item, "text")[1:]) + 1) * 12
                        px = -int(root.tk.splitlist(keybed.itemcget(item, "font"))[1])
                        self.assertGreaterEqual(px, min(key_width / len(WHITE) * .42, key_height * .12))
                        x, y = map(round, keybed.coords(item))
                        x1, y1, x2, y2 = keybed.bbox(item)
                        left, _, right, _ = keybed.bbox(roll._key_items[pitch])
                        self.assertTrue(left <= x1 < x2 <= right and roll._black_bottom + 2 <= y1 < y2 < key_height)
                        self.assertEqual(keybed.find_overlapping(x, y, x, y)[-1], item)
                        self.assertEqual(roll._pitch_at(x, y), pitch)
                    for stamp, pitch in zip(roll._stamps, pitches):
                        x1, y1, x2, y2 = keybed.bbox(roll._key_items[pitch])
                        x = (x1 + x2) // 2
                        y = y2 - 7 if pitch in WHITE else y1 + 6
                        keybed.event_generate("<Motion>", x=x, y=y)
                        # Flush the coalesced motion before Windows can deliver a
                        # Leave for the real mouse after the test window resizes.
                        self.assertIsNotNone(roll._hover_job)
                        roll._cancel_hover(None)
                        roll._refresh_hover()
                        self.assertEqual(roll._hover_pitch, pitch)
                        self.assertLessEqual(abs(stamp[0] + stamp[2] / 2 + gutter - roll._center[pitch]), .5)
                        self.assertLess(abs((x1 + x2) / 2 + gutter - roll._center[pitch]), 1.)
                    roll.feed([(.6, 0x80, p, 0) for p in pitches])
                    roll.draw(.7)
                    self.assertFalse(roll._key_velocity)
        finally:
            root.destroy()

    def test_pending_resizes_rebuild_only_the_latest_keybed(self):
        try:
            root = tk.Tk()
        except tk.TclError as exc:
            self.skipTest(str(exc))
        try:
            root.geometry("920x400")
            roll = RecordingWaterfall(root)
            roll.place(width=800, height=360)
            root.update()
            self.assertEqual(roll._size, (800, 360))
            with patch.object(roll, "_layout", wraps=roll._layout) as layout:
                for width in range(801, 881):
                    roll.place_configure(width=width)
                    root.update_idletasks()
                    roll.draw(.4)
                self.assertEqual(layout.call_count, 0)
                done = tk.BooleanVar(root)
                root.after(75, done.set, True)
                root.wait_variable(done)
                layout.assert_called_once_with(880, 360)
        finally:
            root.destroy()

    def test_native_and_portable_ink_surfaces_clear_identically(self):
        try:
            root = tk.Tk()
        except tk.TclError as exc:
            self.skipTest(str(exc))
        try:
            root.geometry("700x340")
            roll = RecordingWaterfall(root)
            roll.pack(fill="both", expand=True)
            root.update()
            plane = roll._plane
            photo = plane.photo
            def pixels():
                return root.tk.call(photo, "data", "-format", "ppm")
            blank = pixels()
            stamps = [(8, 10, 7, 38, 35, 2), (70, 30, 12, 15, 124, 7)]
            plane.paint(stamps)
            ink = pixels()
            self.assertNotEqual(ink, blank)
            plane.paint([])
            self.assertEqual(pixels(), blank)
            plane._blend = None
            plane._writer = None
            plane.paint(stamps)
            self.assertEqual(pixels(), ink)
            plane.paint(stamps[1:])
            self.assertEqual(photo.get(10, 20), tuple(plane.base[20*plane.stride+30:20*plane.stride+33]))
        finally:
            root.destroy()

    def test_resize_unmap_and_resume_without_replaying_old_frames(self):
        try:
            root = tk.Tk()
        except tk.TclError as exc:
            self.skipTest(str(exc))
        try:
            root.withdraw()
            roll = RecordingWaterfall(root)
            roll.pack(fill="both", expand=True)
            roll.reset()
            roll.feed([(0., 0x90, 48, 88), (.3, 0x80, 48, 40), (.4, 0x90, 69, 99)])
            roll.draw(.5)
            self.assertFalse(roll.find_all())
            root.geometry("840x360")
            root.deiconify()
            root.update()
            roll.draw(.6)
            self.assertEqual((len(roll._key_items), roll._shown), (PIANO_KEYS, 2))
            self.assertEqual(roll._key_velocity, {69: 99})
            self.assertEqual(roll._key_canvas.type(roll._key_items[108]), "image")
            old_x, old_y, key_width, old_height, _, tone = roll._stamps[0]
            photo = str(roll._plane.photo)
            roll.draw(.65)
            x, y, width, height, _, color = roll._stamps[0]
            self.assertEqual((x, width, height, color), (old_x, key_width, old_height, tone))
            self.assertLess(y, old_y)
            self.assertEqual(str(roll._plane.photo), photo)
            self.assertGreater(roll._stamps[1][3], 4)
            root.geometry("960x480")
            root.update()
            done = tk.BooleanVar(root)
            root.after(75, done.set, True)
            root.wait_variable(done)
            roll.draw(.7)
            self.assertEqual(roll._size, (960, 480))
            self.assertEqual(roll._shown, 2)
            # The visual can be paused for a minute; the full input still feeds it.
            roll.feed([(20., 0x80, 69, 12), (60., 0x90, 88, 74), (60., 0xb0, 64, 85)])
            roll.draw(60.1)
            self.assertEqual(roll._shown, 1)
            self.assertEqual(roll._key_velocity, {88: 74})
            self.assertEqual(roll._pedal_value, 85)
            roll.feed([(60.2, 0x80, 88, 30)])
            roll.draw(61. + HISTORY)
            self.assertFalse(roll._shown)
            self.assertFalse(roll._key_velocity)
            roll.feed([(70., 0x90, 40, 92)])
            roll.draw(70.2)
            root.withdraw()
            root.update()
            roll.reset()
            self.assertEqual((roll._pedal_value, roll.note_count), (0, 0))
            self.assertEqual(roll._shown, 0)
            self.assertFalse(roll._key_velocity)
            self.assertFalse(roll._stamps)
        finally:
            root.destroy()


if __name__ == "__main__":
    unittest.main()
