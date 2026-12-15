"""Use an actual child process with a deliberately slow control loop."""
import ctypes
import threading
import time
import unittest
from unittest.mock import Mock, patch

from audio_service import AudioEngineLost, AudioService
from backend import Backend
from mididoc import Document
from piano_ui import Studio


def current_priority():
    return ctypes.windll.kernel32.GetThreadPriority(ctypes.c_void_p(-2))


def delayed_control(pipe, folder):
    records = []
    seen = []
    while True:
        name, args = pipe.recv()
        if name == "snapshot":
            time.sleep(.08)
            recording, visual, playing, meter = args
            seen.append((name, args))
            frame = {}
            if recording:
                frame["recorded"], records = records, []
                frame["record_seconds"] = .75
            if playing:
                frame.update(position=.12, playing=True, sampled=time.perf_counter())
            result = frame
        elif name == "set_playhead":
            time.sleep(.06)
            seen.append((name, args))
            result = args[1] is not None, time.perf_counter()
        elif name == "virtual_key":
            seen.append((name,args))
            result = None
        elif name == "record":
            if args[0]:
                records.append((0., 0x90, 60, 80))
            else:
                records.append((1., 0x80, 60, 0))
            result = None
        elif name == "drain":
            result, records = records, []
        elif name == "info":
            result = list(seen)
        elif name == "defaults":
            result = current_priority()
        else:
            result = None
        pipe.send(("result", result))
        if name == "close":
            return


class AsyncAudioControlTest(unittest.TestCase):
    def test_screen_keys_queue_without_waiting_and_keep_gesture_time_and_order(self):
        service = self.engine()
        gate = threading.Event()
        blocked = service._io.submit(gate.wait, 3.)
        try:
            before = time.perf_counter()
            service.virtual_key(64, 82)
            service.virtual_key(64, 0)
            after = time.perf_counter()
            self.assertFalse(blocked.done())
            service.idle()
        finally:
            gate.set()
        rows = [args for name, args in service.info() if name == "virtual_key"]
        self.assertEqual([args[:2] for args in rows], [(64, 82), (64, 0)])
        self.assertTrue(before <= rows[0][2] <= rows[1][2] <= after)
        service.idle()
        self.assertFalse(service._screen_keys)

    def test_manual_stop_recovers_a_completed_snapshot_after_engine_exit(self):
        service = self.engine()
        service.record(True)
        service.poll_frame(True, False, False, False)
        # The child delivered this note, but Tk has not polled a second time.
        service._snapshot.result(timeout=3)
        service._process.terminate()
        service._process.join(2)
        app = Mock(recording=True, backend=service, take=[], take_draft=None, dirty=False, cursor=0.,
                   confirmed_seconds=0.)
        app.capture_events = Studio.capture_events.__get__(app)
        Studio.finish_take(app)

        app.set_doc.assert_called_once()
        self.assertEqual([note.pitch for note in app.set_doc.call_args.args[0].notes], [60])
        self.assertEqual(app.set_doc.call_args.args[0].notes[0].end, .75)
        self.assertFalse(app.recording)
        self.assertEqual(service.take_recorded(), [])

    def engine(self):
        service = AudioService(lambda: True, worker=delayed_control)
        self.addCleanup(service.close)
        self.assertEqual(service.defaults(), 0)  # New audio process retains normal base priority.
        self.assertEqual(service._io.submit(current_priority).result(), -1)
        return service

    def test_polling_is_bounded_and_stop_keeps_pending_recording_prefix(self):
        service = self.engine()
        service.record(True)
        gate = threading.Event()
        waiting = service._io.submit(gate.wait, 5.)
        for _ in range(100):
            service.poll_frame(True, False, False, False)
        self.assertFalse(waiting.done())
        gate.set()
        service.record(False)
        self.assertEqual(service.drain(), [(0., 0x90, 60, 80), (1., 0x80, 60, 0)])
        self.assertEqual(service.info(), [("snapshot", (True, False, False, False))])

    def test_seeks_coalesce_and_do_not_apply_a_clock_from_before_the_seek(self):
        service = self.engine()
        doc = Document.from_events([(0., 0x90, 60, 75), (1., 0x80, 60, 3)], end=2.)
        gate = threading.Event()
        waiting = service._io.submit(gate.wait, 5.)
        service.poll_frame(False, False, True, False)
        for index in range(50):
            service.queue_transport(doc, index / 100)
        self.assertFalse(waiting.done())
        gate.set()
        seen = service.info()  # Barrier after the producer thread prepared the final schedule.
        self.assertEqual([name for name, _ in seen], ["snapshot", "set_playhead"])
        self.assertEqual(seen[-1][1], ((doc.duration, list(doc.events())), .49))
        self.assertTrue(service.transport_reply()[0])
        self.assertNotIn("position", service.poll_frame(False, False, False, False))
        service.queue_transport(doc, 1.)
        self.assertEqual(service.info()[-1], ("set_playhead", (None, 1.)))
        doc.add_note(1.1, 1.25, 67, 72)
        service.queue_transport(doc, 1.)
        self.assertEqual(service.info()[-1][1][0], (doc.duration, list(doc.events())))

    def test_an_edit_during_a_queued_upload_cannot_mix_revisions(self):
        service = self.engine()
        doc = Document.from_events([(0., 0x90, 60, 75), (1., 0x80, 60, 3)])
        before = doc.duration, list(doc.events())
        gate = threading.Event()
        waiting = service._io.submit(gate.wait, 5.)
        service.queue_transport(doc, 0.)
        doc.add_note(2., 3., 68, 100)
        self.assertFalse(waiting.done())
        gate.set()
        self.assertEqual(service.info()[-1][1][0], before)
        service.queue_transport(doc, 1.)
        self.assertEqual(service.info()[-1][1][0], (doc.duration, list(doc.events())))
        doc.undo()
        service.queue_transport(doc, 0.)
        self.assertEqual(service.info()[-1][1][0], before)

    def test_child_exit_while_last_recording_reply_is_being_unpacked(self):
        service = self.engine()
        service.record(True)
        received, release = threading.Event(), threading.Event()
        exchange = service._exchange
        def delayed_reply(*args):
            frame = exchange(*args)
            received.set()
            release.wait(3.)
            return frame
        with patch.object(service, "_exchange", side_effect=delayed_reply):
            service.poll_frame(True, False, False, False)
            self.assertTrue(received.wait(3.))
            service._process.terminate()
            service._process.join(2.)
            try:
                service.idle()
            finally:
                release.set()
            service._snapshot.result(timeout=3.)
        with self.assertRaises(AudioEngineLost):
            service.idle()
        self.assertEqual(service.take_recorded(), [(0., 0x90, 60, 80)])

    def test_cached_clock_and_pause_calibration_use_the_keypress_time(self):
        service = self.engine()
        doc = Document.from_events([], end=10.)
        app = Mock(backend=service, doc=doc, cursor=3., playing=True, native_playback=True,
                   _transport_pending=False, _play_clock_sampled=101., play_clock_origin=96.)
        with patch("piano_ui.time.perf_counter", return_value=101.1), patch.object(service, "_request", side_effect=AssertionError):
            self.assertAlmostEqual(Studio.playback_position(app), 5.1)
            app._transport_pending = True
            self.assertEqual(Studio.playback_position(app), 3.)
        app.playing, app.playback_paused = False, True
        app._pause_check = doc, doc.revision, 3., 101.1
        Studio.transport_started(app, (False, 101.6, 2.65))
        self.assertAlmostEqual(app.seek.call_args.args[0], 5.15)

    def test_engine_side_seek_chases_controllers_and_preserves_the_silent_tail(self):
        doc = Document.from_events([(0., 0x90, 61, 73), (.1, 0xb0, 64, 123),
                                    (.3, 0x80, 61, 50), (1.5, 0x90, 65, 93),
                                    (2., 0x80, 65, 34)], end=5., close_gates=False)
        host = Mock()
        Backend.set_playhead(host, (doc.duration, list(doc.events())), .5)
        self.assertEqual(host.playback.call_args.args[0], list(doc.events_from(.5)))
        self.assertEqual(host._timeline.duration, 5.)
        Backend.set_playhead(host, None, 2.)
        self.assertEqual(host.playback.call_args.args[0], list(doc.events_from(2.)))
