"""Exercise a hard process exit, draft ownership, and the real Tk recording workflow."""
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import time
import tkinter as tk
import unittest
from unittest.mock import patch

from mididoc import Document
from piano_ui import Studio
from take_recovery import TakeRecovery
from test_recording_view import MidiSource


class TakeRecoveryTest(unittest.TestCase):
    def test_abrupt_exit_mid_take_preserves_held_chord_and_pedal(self):
        with TemporaryDirectory() as folder:
            child = """
import os, sys, time
from take_recovery import TakeRecovery
r = TakeRecovery(sys.argv[1])
k = r.new_key()
r.append(k, [(0., 0xb0, 64, 95), (.1, 0x90, 60, 80), (.2, 0x90, 64, 90)], .2)
r.append(k, [], 3.)  # The clock advances while both keys are still held.
# Wait past the periodic commit, then terminate without stopping the take or worker.
time.sleep(1.6)
os._exit(23)
"""
            result = subprocess.run([sys.executable, "-c", child, folder],
                                    cwd=Path(__file__).resolve().parents[1], timeout=15)
            self.assertEqual(result.returncode, 23)
            broken = Path(folder) / "corrupt.take"
            broken.write_bytes(b"Damaged recovery data")
            recovery = TakeRecovery(folder)
            try:
                op, detail = recovery.results.get(timeout=5)
                self.assertEqual(op, "warning")
                self.assertIn(broken.name, detail)
                op, keys = recovery.results.get(timeout=5)
                self.assertEqual((op, len(keys)), ("available", 1))
                broken.unlink()
                recovery.restore(keys[0])
                op, (_, doc) = recovery.results.get(timeout=5)
                self.assertEqual(op, "restored")
                self.assertEqual([(n.pitch, n.end) for n in doc.notes], [(60, 3.), (64, 3.)])
                self.assertEqual([(p.time, p.value) for p in doc.pedals], [(0., 95), (3., 0)])
                other = TakeRecovery(folder)
                try:
                    self.assertEqual(other.results.get(timeout=5), ("available", []))
                finally:
                    other.close()
                recovery.release(keys[0], discard=True)
            finally:
                recovery.close()
            self.assertEqual(list(Path(folder).glob("*.take")), [])

    def test_tk_stop_replace_edit_restart_save_and_discard(self):
        with TemporaryDirectory() as folder:
            root = tk.Tk()
            source = MidiSource()
            recovery = TakeRecovery(folder)
            try:
                app = Studio(root, source, recovery=recovery)
                root.update()

                def record(pitch):
                    app.record()
                    source.pending = [(0., 0x90, pitch, 90)]
                    source.on_stop = [(.5, 0x80, pitch, 20)]
                    source.time = 1.5
                    app.poll()
                    app.finish_take()

                record(60)
                first = app.draft
                with patch.object(app, "choose_take", return_value=False):
                    record(62)
                self.assertEqual(app.draft, first)
                with patch.object(app, "choose_take", return_value=True):
                    record(64)
                self.assertNotEqual(app.draft, first)
                app.change(lambda: app.doc.update_note(0, 0., .75, 67, 92), "note")
                # Run exactly the delayed editing checkpoint, without asking for a MIDI save.
                root.after_cancel(app.snapshot_job)
                app.write_draft_edit()
                app.roll.timeline.trim(1., 1.5)
                self.assertIsNotNone(app.snapshot_job)
                root.after_cancel(app.snapshot_job)
                app.write_draft_edit()
            finally:
                for timer in root.tk.splitlist(root.tk.call("after", "info")):
                    root.after_cancel(timer)
                root.destroy()
                recovery.close()
            self.assertEqual(len(list(Path(folder).glob("*.take"))), 1)

            root = tk.Tk()
            recovery = TakeRecovery(folder)
            try:
                app = Studio(root, MidiSource(), recovery=recovery)
                end = time.monotonic() + 5.
                while not app.recovered_document and time.monotonic() < end:
                    root.update()
                    time.sleep(.01)
                self.assertTrue(app.dirty and app.recovered_document and app.recorded_document)
                self.assertEqual((app.doc.notes[0].pitch, app.doc.notes[0].end, app.doc.duration), (67, .75, 1.))
                path = Path(folder) / "recovered.mid"
                with patch("piano_ui.filedialog.asksaveasfilename", return_value=""):
                    self.assertFalse(app.save())
                self.assertTrue(app.draft)
                with patch("piano_ui.filedialog.asksaveasfilename", return_value=str(path)):
                    self.assertTrue(app.save())
                self.assertEqual(Document.load(path).notes[0].pitch, 67)
                self.assertIsNone(app.draft)
                app.change(lambda: app.doc.update_note(0, 0., .75, 70, 92), "note")
                app.history(False)
                self.assertIsNone(app.draft)
                app.record()
                app.backend.on_stop = [(0., 0x90, 72, 90), (.5, 0x80, 72, 0)]
                app.finish_take()
                with patch("piano_ui.messagebox.askyesnocancel", return_value=None):
                    app.close()
                self.assertTrue(app.dirty and app.draft and not app.shutdown)
                for timer in root.tk.splitlist(root.tk.call("after", "info")):
                    root.after_cancel(timer)
                with patch("piano_ui.messagebox.askyesnocancel", return_value=False), patch.object(app.backend, "close", create=True):
                    app.close()
                self.assertTrue(app.shutdown)
            finally:
                recovery.close()
            self.assertEqual(list(Path(folder).glob("*.take")), [])


if __name__ == "__main__":
    unittest.main()
