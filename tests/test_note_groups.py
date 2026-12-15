import tempfile
import unittest
from pathlib import Path

from mididoc import Document


class NoteGroupsTest(unittest.TestCase):
    def test_connected_strikes_can_move_together_in_either_input_order(self):
        events = [(0., 0x93, 63, 50), (.5, 0x93, 63, 0), (.5, 0x93, 63, 74),
                  (.7, 0xb3, 64, 63), (1., 0x83, 63, 36), (1., 0xb3, 64, 0),
                  (1., 0x94, 63, 80), (1.5, 0x84, 63, 18)]
        doc = Document.from_events(events)
        notes = doc.notes
        self.assertEqual(doc.update_notes([(1, 1., 1.5, 63, 74), (0, .5, 1., 63, 50)]),
                         (notes[1].event_id, notes[0].event_id))
        moved = list(doc.events())
        self.assertEqual([row for row in moved if row[0] == 1. and row[1] == 0x93],
                         [(1., 0x93, 63, 0), (1., 0x93, 63, 74)])
        self.assertEqual([n.release_velocity for n in doc.notes], [0, 36, 18])
        self.assertEqual([row for row in moved if row[1] not in (0x83, 0x93)],
                         [row for row in events if row[1] not in (0x83, 0x93)])
        self.assertTrue(doc.undo())
        self.assertFalse(doc.can_undo)
        self.assertEqual(list(doc.events()), events)
        self.assertTrue(doc.redo())
        self.assertEqual(list(doc.events()), moved)

    def test_reverse_insertion_keeps_release_before_restrike_and_round_trips(self):
        doc = Document.from_events([(2., 0x90, 60, 76), (3., 0x80, 60, 24)])
        later, earlier = doc.add_notes([(1., 2., 60, 98, 0, 42), (0., 1., 60, 55, 0, 11)])
        self.assertEqual([n.event_id for n in doc.notes[:2]], [earlier, later])
        expected = [(0., 0x90, 60, 55), (1., 0x80, 60, 11), (1., 0x90, 60, 98),
                    (2., 0x80, 60, 42), (2., 0x90, 60, 76), (3., 0x80, 60, 24)]
        self.assertEqual(list(doc.events()), expected)
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "连奏.mid"
            doc.save(path)
            self.assertEqual(list(Document.load(path).events()), expected)
        committed = doc.revision
        doc.delete_notes([2, 0])
        self.assertEqual([n.event_id for n in doc.notes], [later])
        doc.undo()
        self.assertEqual(doc.revision, committed)
        self.assertEqual(list(doc.events()), expected)
        doc.undo()
        self.assertEqual(len(doc.notes), 1)

    def test_rejected_edits_preserve_ids_undo_redo_and_every_event(self):
        doc = Document()
        doc.add_notes([(0., 1., 60, 99, 1, 7), (1., 2., 60, 66, 1, 12),
                       (2., 3., 60, 88, 1, 22)])
        doc.add_pedal(1.5, 78, 1)
        doc.undo()
        before = (list(doc.events()), doc.revision, doc._next_order)
        rejected = [
            lambda: doc.add_notes([(5., 6., 73, 70, 1, 0), (.5, 1.1, 60, 70, 1, 0)]),
            lambda: doc.add_notes([(5., 6., 73, 70, 1, 0), (6., 7., 73, 70, 16, 0)]),
            lambda: doc.add_notes([(5., 7., 73, 70, 1, 0), (6., 8., 73, 70, 1, 0)]),
            lambda: doc.update_notes([(0, 3., 4., 60, 89), (1, 2., 3., 60, 66)]),
            lambda: doc.update_notes([(0, 3., 5., 62, 89), (1, 4., 5., 62, 66)]),
            lambda: doc.update_notes([(0, 0., 1., 60, 40), (0, 0., 1., 60, 60)]),
            lambda: doc.update_notes([(0, 0., 1., 60, 40), (8, 0., 1., 60, 60)]),
            lambda: doc.delete_notes([0, 0]), lambda: doc.delete_notes([0, 4]),
        ]
        for action in rejected:
            with self.subTest(action=action), self.assertRaises((ValueError, IndexError)):
                action()
            self.assertEqual((list(doc.events()), doc.revision, doc._next_order), before)
            self.assertTrue(doc.can_redo)
        self.assertEqual(doc.update_notes([]), ())
        self.assertEqual(doc.add_notes([]), ())
        doc.delete_notes([])
        self.assertEqual(doc.revision, before[1])
        self.assertTrue(doc.redo())
        self.assertEqual(doc.pedals[0].value, 78)

    def test_imported_overlaps_keep_pairing_during_velocity_only_edits(self):
        doc = Document.from_events([(0., 0x91, 60, 60), (.3, 0x91, 60, 81),
                                    (.5, 0x81, 60, 47), (.9, 0x91, 60, 0)])
        old = doc.notes
        doc.update_notes([(1, .3, .9, 60, 101), (0, 0., .5, 60, 55)])
        self.assertEqual([(n._on, n._off, n.release_velocity) for n in doc.notes],
                         [(n._on, n._off, n.release_velocity) for n in old])
        self.assertEqual([n.velocity for n in doc.notes], [55, 101])
        revision = doc.revision
        doc.update_notes([(0, 0., .5, 60, 55), (1, .3, .9, 60, 101)])
        self.assertEqual(doc.revision, revision)
        doc.undo()
        self.assertEqual(doc.notes, old)


if __name__ == "__main__":
    unittest.main()
