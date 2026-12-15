"""Exercise native-process loss and the Tk event loop without using an audio device."""
import os
from concurrent.futures import Future
from pathlib import Path
from tempfile import TemporaryDirectory
import time
import tkinter as tk
import unittest
from unittest.mock import patch

from audio_service import AudioService
from mididoc import Document
from piano_ui import Studio


def crashing_engine(pipe, folder):
    preset = Path(folder) / "piano.vsynpreset"
    marker = Path(folder) / "attempts"
    while True:
        method, args = pipe.recv()
        if method == "start":
            pipe.send(("stage", ("正在载入 VSL 钢琴采样…", 2, 3)))
            time.sleep(.22)
            if not marker.exists():
                marker.touch()
                os._exit(23)  # An uncatchable exit from the isolated native host.
        result = {"presets": {"Piano": preset}, "defaults": {"preset": "Piano"},
                  "devices": {"asio": ["Test ASIO"], "midi": ["Keyboard"]},
                  "info": "48 kHz", "practice_drain": [], "practice_seconds": 0., "snapshot": {}}.get(method)
        pipe.send(("result", result))
        if method == "close":
            return


class AudioServiceTest(unittest.TestCase):
    def test_record_boundaries_retain_releases_but_reconnect_discards_old_clock(self):
        service = AudioService(lambda: True, worker=crashing_engine)
        self.addCleanup(service.close)
        service.devices()

        def pending(pitch):
            service._snapshot = Future()
            service._snapshot_seq = service._sequence
            service._snapshot.set_result({"practice": [(7., 0x80, pitch, 0)], "practice_seconds": 7.,
                                          "recorded": [(.1, 0x90, pitch, 80)], "record_seconds": 4.})

        pending(62)
        service.record(True)
        self.assertEqual(service.take_recorded(), [])
        self.assertEqual(service.last_record_seconds, 0.)
        self.assertEqual(service.poll_frame(False, False, False, False)["practice"][0][2], 62)
        pending(63)
        with patch.object(service, "_request", return_value=[]):
            self.assertEqual(service.drain(), [(.1, 0x90, 63, 80)])
        self.assertEqual(service.poll_frame(False, False, False, False)["practice"][0][2], 63)
        self.assertFalse(service.poll_frame(False, False, False, False))
        pending(64)
        service.stop()
        self.assertFalse(service.poll_frame(False, False, False, False))
        self.assertEqual(service.take_recorded(), [(.1, 0x90, 64, 80)])
        self.assertEqual(service.last_record_seconds, 4.)

    def test_native_exit_leaves_document_saveable_and_reconnects_on_request(self):
        root = tk.Tk()
        self.addCleanup(root.destroy)
        service = AudioService(lambda: root.update() or True, worker=crashing_engine)
        self.addCleanup(service.close)
        app = Studio(root, backend=service)
        doc = Document.from_events([(0., 0x90, 60, 70), (.35, 0x80, 60, 0)])
        app.set_doc(doc, edit=False, dirty=True, recorded=True)
        beats = []
        def probe():
            if app.busy and app.desk.preparation and app.desk.preparation[1:] == (2, 3):
                beats.append(app.desk.itemcget(app.desk.preparation_line, "state"))
            if not app.monitor_checked or app.busy:
                root.after(20, probe)
        root.after(0, probe)
        root.update()
        self.assertFalse(app.live)
        self.assertIn("0x00000017", app.device_text.get())
        self.assertIn("载入 VSL", app.device_text.get())
        self.assertGreaterEqual(len(beats), 2)
        self.assertEqual(set(beats), {"normal"})
        self.assertEqual(app.desk.itemcget(app.desk.preparation_line, "state"), "hidden")
        self.assertIs(app.doc, doc)
        for _ in range(3):
            service.idle()
        self.assertIsNone(service._process)
        with TemporaryDirectory() as folder:
            path = Path(folder) / "recovered.mid"
            with patch("piano_ui.filedialog.asksaveasfilename", return_value=str(path)):
                self.assertTrue(app.save())
            self.assertEqual(Document.load(path).notes[0].pitch, 60)
        self.assertTrue(app.begin_live())
        self.assertTrue(app.live)
        app.record()
        app.capture_events([(0., 0x90, 67, 92)], .45)
        app.capture_events([], 4.)
        service._process.terminate()
        service._process.join(2)
        with patch.object(app, "error") as error:
            app.poll()
        self.assertFalse(app.live or app.recording)
        self.assertEqual([n.pitch for n in app.doc.notes], [67])
        self.assertEqual(app.doc.notes[0].end, 4.)
        self.assertTrue(app.dirty and app.recorded_document)
        error.assert_called_once()
        for timer in root.tk.splitlist(root.tk.call("after", "info")):
            root.after_cancel(timer)


if __name__ == "__main__":
    unittest.main()
