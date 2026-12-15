import math
from pathlib import Path
import tempfile
import unittest

from mididoc import Document
from test_midi import smf


class TimeRangeTest(unittest.TestCase):
    def test_splice_keeps_both_sides_and_repairs_edges(self):
        doc = Document.from_events([
            (0, 0x91, 65, 87), (.1, 0xb1, 64, 36), (.5, 0x92, 64, 90),
            (1, 0x90, 62, 50), (1.1, 0x91, 69, 71), (1.2, 0xb1, 64, 105),
            (1.6, 0x82, 64, 24), (2, 0x80, 62, 9), (2, 0x92, 64, 66),
            (3, 0x81, 69, 32), (3, 0x82, 64, 11), (4, 0x81, 65, 92),
            (4.5, 0xb1, 64, 0)], end=6)
        before = list(doc.events())
        doc.delete_range(1, 2)
        self.assertEqual(doc.duration, 5)
        self.assertEqual([(n.start, n.end, n.channel, n.pitch, n.release_velocity) for n in doc.notes],
                         [(0, 3, 1, 65, 92), (.5, 1, 2, 64, 24), (1, 2, 1, 69, 32), (1, 2, 2, 64, 11)])
        self.assertEqual([v for v in doc.events() if v[0] == 1], [
            (1, 0x82, 64, 24), (1, 0xb1, 64, 105), (1, 0x91, 69, 71), (1, 0x92, 64, 66)])
        after = list(doc.events())
        self.assertTrue(doc.undo())
        self.assertEqual((list(doc.events()), doc.duration), (before, 6))
        self.assertTrue(doc.redo())
        self.assertEqual((list(doc.events()), doc.duration), (after, 5))

    def test_copy_clips_note_bodies_and_retains_controller_state(self):
        source = Document.from_events([
            (0, 0xb1, 64, 40), (.1, 0x91, 51, 72), (1, 0x91, 55, 99),
            (1.5, 0xb1, 64, 23), (2, 0x81, 55, 2), (3, 0x81, 51, 9),
            (4, 0xb1, 64, 0)], end=5.)
        clip = source.copy_range(1, 2)
        self.assertEqual(clip.duration, 1)
        self.assertFalse(source.can_undo)
        destination = Document.from_events([(0, 0x91, 51, 88), (.5, 0xb1, 64, 31),
                                            (2, 0x81, 51, 33), (2, 0xb1, 64, 0)], end=3)
        self.assertEqual(destination.paste_range(1, clip), 2)
        self.assertEqual([(n.start, n.end, n.pitch, n.velocity) for n in destination.notes], [
            (0, 1, 51, 88), (1, 2, 51, 72), (1, 2, 55, 99), (2, 3, 51, 88)])
        self.assertEqual([(p.time, p.value) for p in destination.pedals], [
            (.5, 31), (1, 0), (1, 40), (1.5, 23), (2, 0), (2, 31), (3, 0)])
        self.assertEqual(destination.duration, 4)
        self.assertTrue(destination.undo())
        self.assertEqual((destination.duration, len(destination.notes)), (3, 1))
        self.assertTrue(destination.redo())
        self.assertEqual(destination.duration, 4)

    def test_ripple_pedal_retake_at_the_join_clears_an_old_resonance(self):
        for depth in (39, 127):
            with self.subTest(depth=depth):
                doc = Document.from_events([(0., 0x90, 60, 90), (.2, 0xb0, 64, depth), (.4, 0x80, 60, 0),
                                            (1.2, 0xb0, 64, 0), (1.3, 0xb0, 64, depth), (4., 0xb0, 64, 0)])
                doc.delete_range(1., 2.)
                self.assertEqual([(p.time, p.value) for p in doc.pedals],
                                 [(.2, depth), (1., 0), (1., depth), (3., 0)])
                self.assertFalse(any(t == 0 and s >> 4 == 9 for t, s, _, _ in doc.events_from(1.01)))

    def test_silent_regions_and_whole_take_survive_history_and_disk(self):
        doc = Document.from_events([(1, 0x90, 60, 80), (2, 0x80, 60, 44)], end=9)
        silent = doc.copy_range(4, 8)
        self.assertEqual(silent.events, ())
        doc.paste_range(12, silent)
        self.assertEqual(doc.duration, 16)
        doc.delete_range(4, 15)
        self.assertEqual(doc.duration, 5)
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'song.mid'
            doc.save(path)
            self.assertAlmostEqual(Document.load(path).duration, 5)
        doc.delete_range(0, 5)
        self.assertEqual((doc.duration, list(doc.events())), (0, []))
        self.assertTrue(doc.undo())
        self.assertEqual((doc.duration, len(doc.notes)), (5, 1))
        doc.undo()
        doc.undo()
        self.assertEqual(doc.duration, 9)

    def test_tempo_markers_meta_and_restrikes_roundtrip_after_edits(self):
        # 100 PPQ. Quarter note is 0.5s, then 1s at 0.5s, then 0.25s at 1.5s.
        track = bytes.fromhex('00 ff 51 03 07 a1 20 00 90 3c 53 '
                              '64 ff 51 03 0f 42 40 00 ff 06 03 61 62 63 '
                              '64 ff 51 03 03 d0 90 00 80 3c 16 00 90 3c 28 '
                              '64 80 3c 19 64 ff 2f 00')
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'tempo.mid'
            path.write_bytes(smf(100, track))
            doc = Document.load(path)
            original = list(doc.events())
            self.assertEqual(doc.duration, 2.)
            self.assertEqual(doc.scale_range(.25, 1.75, 2), 1.)
            self.assertEqual([e[0] for e in doc.events()], [0., .875, .875, 1.])
            doc.save(path)
            reread = Document.load(path)
            self.assertEqual((list(reread.events()), reread.duration), (list(doc.events()), 1.25))
            self.assertIn(b'abc', path.read_bytes())
            self.assertTrue(doc.undo())
            self.assertEqual(list(doc.events()), original)
            clip = doc.copy_range(.25, 1.25)
            doc.delete_range(.25, 1.25)
            doc.save(path)
            reread = Document.load(path)
            self.assertEqual((list(reread.events()), reread.duration), (list(doc.events()), 1.))
            self.assertNotIn(b'abc', path.read_bytes())
            doc.paste_range(.25, clip)
            doc.save(path)
            reread = Document.load(path)
            self.assertEqual((list(reread.events()), reread.duration), (list(doc.events()), 2.))
            self.assertIn(b'abc', path.read_bytes())

    def test_invalid_requests_and_identity_speed_preserve_history(self):
        doc = Document.from_events([], end=3)
        for lo, hi in ((1, 1), (2, 1), (-1, 2), (0, 4), (math.nan, 1)):
            with self.assertRaises(ValueError):
                doc.delete_range(lo, hi)
        for factor in (0, -1, math.inf, math.nan, 1e10):
            with self.assertRaises(ValueError):
                doc.scale_range(1, 2, factor)
        self.assertEqual(doc.scale_range(1, 2, 1), 2)
        self.assertFalse(doc.can_undo)
        self.assertEqual(doc.duration, 3)


if __name__ == '__main__':
    unittest.main()
