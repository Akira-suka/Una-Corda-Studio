import math
from pathlib import Path
import struct
import tempfile
import unittest

from mididoc import Document


def smf(division, *tracks, fmt=None):
    fmt = int(len(tracks) > 1) if fmt is None else fmt
    return (struct.pack(">4sIHHH", b"MThd", 6, fmt, len(tracks), division)
            + b"".join(struct.pack(">4sI", b"MTrk", len(t)) + t for t in tracks))


class MidiDocumentTest(unittest.TestCase):
    def test_edit_across_channel_release_cannot_leave_a_stray_note_off(self):
        events = [(0., 0x90, 60, 80), (0., 0x90, 65, 90), (1., 0xb0, 123, 0)]
        doc = Document.from_events(events, end=4.)
        with self.assertRaisesRegex(ValueError, "全部松键"):
            doc.update_note(0, 0., 2., 60, 80)
        self.assertEqual(list(doc.events()), events)
        doc.update_note(0, 1., 2., 60, 80)
        self.assertEqual([(n.start, n.end, n.pitch) for n in doc.notes], [(0., 1., 65), (1., 2., 60)])
        doc.undo()
        self.assertEqual(list(doc.events()), events)

    def test_channel_release_ends_chord_without_stealing_a_restrike(self):
        for cc in (120, 123, 124, 127):
            with self.subTest(cc=cc):
                events = [(0., 0x90, 60, 80), (0., 0x90, 65, 90), (0., 0x91, 60, 85),
                          (1., 0xb0, cc, 0), (2., 0x90, 60, 90), (3., 0x80, 60, 42),
                          (4., 0x81, 60, 0)]
                doc = Document.from_events(events, end=5.)
                self.assertEqual(list(doc.events()), events)
                self.assertEqual([n.end for n in doc.notes], [1., 1., 4., 3.])
                clip = doc.copy_range(1.25, 1.75)
                self.assertEqual([msg[0] for _, msg in clip.events], [0x91, 0x81])
                self.assertEqual(len(doc.copy_range(.25, .75).events), 6)
                doc.update_note(0, 0., .5, 61, 82)
                self.assertEqual([n.end for n in doc.notes], [.5, 1., 4., 3.])
                doc.delete_note(1)
                self.assertIn((1., 0xb0, cc, 0), list(doc.events()))
                doc.undo()
                doc.undo()
                self.assertEqual(list(doc.events()), events)
                doc.delete_range(.5, 1.5)
                self.assertEqual([n.end for n in doc.notes], [.5, .5, 3., 2.])

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.path = Path(temp.name) / "piano.mid"

    def test_tempo_running_status_two_tracks_and_round_trip(self):
        # PPQ 96, tempo 120 -> 60 at tick 96, one performance track on channel 2.
        conductor = bytes.fromhex("00 ff 51 03 07 a1 20 60 ff 51 03 0f 42 40 60 ff 2f 00")
        performance = bytes.fromhex(
            "00 91 3c 64 30 40 42 30 b1 40 4f 00 81 3c 37 60 40 22 "
            "00 b1 40 00 00 c1 09 00 ff 01 03 61 62 63 00 ff 2f 00")
        self.path.write_bytes(smf(96, conductor, performance))
        doc = Document.load(self.path)
        self.assertEqual([(n.start, n.end, n.velocity, n.release_velocity) for n in doc.notes],
                         [(0, .5, 100, 55), (.25, 1.5, 66, 34)])
        self.assertEqual([(p.time, p.value, p.channel) for p in doc.pedals],
                         [(.5, 79, 1), (1.5, 0, 1)])
        events = list(doc.events())
        self.assertEqual(events[-1], (1.5, 0xc1, 9, 0))
        at_change = [msg for t, *msg in events if t == .5]
        self.assertEqual(at_change, [[0xb1, 64, 79], [0x81, 60, 55]])
        doc.save(self.path)
        data = self.path.read_bytes()
        self.assertEqual(data[8:14], bytes.fromhex("00 00 00 01 00 60"))
        self.assertIn(b"abc", data)
        self.assertEqual(list(Document.load(self.path).events()), events)

    def test_capture_stop_closes_held_note_and_partial_pedals_at_stop(self):
        events = [(0, 0x99, 60, 43), (.1, 0xb9, 64, 37), (.2, 0xb9, 66, 120)]
        doc = Document.from_events(events, end=1.0)
        self.assertEqual(list(doc.events()), events + [(1, 0x89, 60, 0), (1, 0xb9, 64, 0),
                                                      (1, 0xb9, 66, 0)])
        self.assertEqual(doc.notes[0].end, 1)
        self.assertEqual(doc.duration, 1)
        self.assertFalse(doc.can_undo)

    def test_edit_undo_redo_and_no_change(self):
        doc = Document.from_events([(0, 0x92, 60, 71), (.5, 0x82, 60, 19)])
        original = doc.revision
        doc.update_note(0, 0, .5, 60, 71)
        self.assertFalse(doc.can_undo)
        self.assertEqual(doc.revision, original)
        doc.update_note(0, 1, 2, 62, 100)
        first = doc.revision
        doc.add_note(0, .25, 44, 64)
        second = doc.revision
        doc.add_pedal(.12, 71, channel=2)
        doc.update_pedal(0, .18, 111)
        doc.delete_note(1)
        doc.delete_pedal(0)
        self.assertEqual(len(doc.notes), 1)
        self.assertEqual(doc.pedals, [])
        for _ in range(6):
            self.assertTrue(doc.undo())
        self.assertFalse(doc.can_undo)
        self.assertEqual(doc.revision, original)
        self.assertEqual(list(doc.events()), [(0, 0x92, 60, 71), (.5, 0x82, 60, 19)])
        self.assertTrue(doc.redo())
        self.assertEqual(doc.revision, first)
        self.assertEqual(list(doc.events()), [(1, 0x92, 62, 100), (2, 0x82, 62, 19)])
        doc.add_pedal(1, 30)
        self.assertFalse(doc.can_redo)
        self.assertNotEqual(doc.revision, second)

    def test_same_pitch_restrike_and_recorded_zero_velocity_off(self):
        events = [(0, 0x90, 60, 80), (.25, 0x90, 60, 0), (.25, 0x90, 60, 94),
                  (.75, 0x80, 60, 44), (1, 0xb0, 1, 10)]
        doc = Document.from_events(events)
        doc.update_note(0, 0, .25, 60, 90)
        self.assertEqual(list(doc.events())[1:], events[1:])
        doc.save(self.path)
        self.assertEqual(list(Document.load(self.path).events()), list(doc.events()))

    def test_smpte_and_opaque_sysex(self):
        # -25 frames/second, 40 ticks/frame, note lasts 100 ticks = 100 ms.
        track = bytes.fromhex("00 f0 02 7e f7 00 90 21 7f 64 80 21 37 00 ff 2f 00")
        self.path.write_bytes(smf(0xe728, track))
        doc = Document.load(self.path)
        self.assertAlmostEqual(doc.duration, .1)
        doc.save(self.path)
        self.assertIn(bytes.fromhex("f0 02 7e f7"), self.path.read_bytes())
        self.assertEqual(list(doc.events()), list(Document.load(self.path).events()))

    def test_cursor_restores_settings_without_restriking_tails_or_keys_ending_at_cursor(self):
        events = [(0, 0xb2, 0, 3), (0, 0xc2, 10, 0), (.1, 0xb2, 0, 8),
                  (.2, 0x92, 60, 80), (.25, 0xb2, 64, 120), (.3, 0x82, 60, 17),
                  (.4, 0x92, 60, 74), (.45, 0xb2, 64, 77),
                  (.5, 0xb2, 64, 0), (.5, 0x82, 60, 41), (.5, 0x92, 64, 100),
                  (1, 0x82, 64, 9)]
        doc = Document.from_events(events)
        self.assertEqual(list(doc.events_from(0)), events)
        result = list(doc.events_from(.5))
        expected_prefix = [(0, 0xb2, 0, 3), (0, 0xc2, 10, 0), (0, 0xb2, 0, 8), (0, 0xb2, 64, 77)]
        self.assertEqual(result, expected_prefix + [(0, 0xb2, 64, 0), (0, 0x92, 64, 100),
                                                     (.5, 0x82, 64, 9)])
        self.assertEqual(list(doc.events()), events)
        self.assertEqual(list(doc.events_from(2)), [])

    def test_cursor_separates_channels_and_recovers_sostenuto_latch(self):
        doc = Document.from_events([
            (0, 0x90, 60, 45), (0, 0x91, 60, 78), (0, 0x90, 62, 27), (.1, 0xb0, 66, 101),
            (.2, 0x80, 60, 42), (.2, 0x81, 60, 30), (.2, 0x90, 64, 81),
            (.3, 0xb1, 64, 48), (.6, 0xb0, 66, 0), (.8, 0x80, 64, 19), (.8, 0x80, 62, 13)])
        resume = list(doc.events_from(.5))
        self.assertEqual([row for row in resume if row[0] == 0],
                         [(0, 0x90, 62, 27), (0, 0xb0, 66, 101), (0, 0x90, 64, 81), (0, 0xb1, 64, 48)])
        self.assertNotIn((0, 0x91, 60, 78), resume)
        late = list(doc.events_from(.7))
        self.assertNotIn((0, 0x90, 60, 45), late)
        self.assertIn((0, 0x90, 64, 81), late)

    def test_boundary_release_does_not_cut_same_key_restrike(self):
        doc = Document.from_events([(0., 0x90, 60, 24), (.5, 0x90, 60, 39), (1., 0x90, 60, 67),
                                    (1., 0x80, 60, 127), (1.5, 0x90, 60, 0), (2., 0x80, 60, 23)])
        self.assertEqual(list(doc.events_from(1.)), [(0., 0x90, 60, 39), (0., 0x90, 60, 67),
                                                     (.5, 0x90, 60, 0), (1., 0x80, 60, 23)])

    def test_cursor_released_notes_stay_silent_after_pedal_up_or_panic(self):
        doc = Document.from_events([
            (0, 0xb0, 64, 111), (0, 0x90, 60, 80), (.1, 0x80, 60, 0),
            (.2, 0xb0, 64, 37), (.2, 0x91, 71, 64), (.3, 0xb1, 120, 0),
            (1, 0xb0, 64, 0), (1, 0x81, 71, 0)])
        resume = list(doc.events_from(.5))
        self.assertFalse(any(s >> 4 == 9 and v for _, s, _, v in resume))
        self.assertEqual(resume[0], (0, 0xb0, 64, 37))

    def test_inserting_before_same_key_releases_before_its_next_strike(self):
        doc = Document.from_events([(1, 0x90, 60, 88), (2, 0x80, 60, 20)])
        doc.add_note(0, 1, 60, 70)
        expected = [(0, 0x90, 60, 70), (1, 0x80, 60, 0),
                    (1, 0x90, 60, 88), (2, 0x80, 60, 20)]
        self.assertEqual(list(doc.events()), expected)
        doc.save(self.path)
        self.assertEqual(list(Document.load(self.path).events()), expected)
        with self.assertRaises(ValueError):
            doc.update_note(0, 0, 1.5, 60, 70)
        self.assertEqual(list(doc.events()), expected)

    def test_reject_bad_files_and_inputs(self):
        for data in (b"", smf(960, b"\x00\x30"), smf(960, b"\x81" * 5),
                     smf(960, b"", fmt=2), smf(960, b"\x00\x90\x90\x00"),
                     smf(0, bytes.fromhex("00 ff 2f 00"))):
            with self.subTest(data=data):
                self.path.write_bytes(data)
                with self.assertRaises(ValueError):
                    Document.load(self.path)
        doc = Document()
        for start in (-1, math.inf, math.nan):
            with self.assertRaises(ValueError):
                doc.add_note(start, 2, 60, 100)
        with self.assertRaises(ValueError):
            doc.add_note(0, 1, 60, 0)
        self.assertFalse(doc.can_undo)


if __name__ == "__main__":
    unittest.main()
