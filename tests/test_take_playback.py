from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import tkinter as tk
import unittest
from unittest.mock import Mock, patch

from mididoc import Document
from piano_ui import Studio
from test_recording_view import MidiSource
from waterfall import MAX_VISUAL_BATCH, PlaybackNotes


class PlaybackNotesTest(unittest.TestCase):
    def test_later_events_are_consumed_once_and_short_notes_keep_their_duration(self):
        yielded = []
        def rows():
            for i in range(1000):
                yielded.append(i)
                yield (i * .001, 0x90 if i % 2 == 0 else 0x80, 60, 87)
        notes = PlaybackNotes(rows())
        notes.advance(.2)
        self.assertEqual(len(yielded), 202)
        for _ in range(10):
            notes.advance(.2)
        self.assertEqual(len(yielded), 202)
        notes.advance(.3)
        self.assertEqual(len(yielded), 302)
        self.assertEqual(notes.model.note_count, 151)
        self.assertEqual(notes.model.bars[0].end, .001)


class TakePlaybackTest(unittest.TestCase):
    def setUp(self):
        try:
            self.root = tk.Tk()
        except tk.TclError as exc:
            self.skipTest(str(exc))
        self.addCleanup(self.destroy)
        self.source = MidiSource()
        self.schedules = []
        self.offset = 0.
        self.source.position = lambda: self.offset
        def start(events):
            self.schedules.append(list(events))
            self.offset = 0.
            self.source.playback_active = True
        self.source.playback = start
        self.app = Studio(self.root, self.source)
        self.root.update_idletasks()
        self.cancel_window_timers()
        self.app.error = Mock(side_effect=AssertionError)

    def cancel_window_timers(self):
        # Some timers belong to child widgets. Each owner removes its own Tcl
        # callback on destruction; cancel only the pending timer here.
        for job in self.root.tk.call("after", "info"):
            self.root.tk.call("after", "cancel", job)

    def destroy(self):
        self.cancel_window_timers()
        self.root.destroy()

    def take(self, events, end):
        self.app.set_doc(Document.from_events(events, end=end), dirty=True, edit=False, recorded=True)
        self.root.update_idletasks()

    def poll(self):
        self.app.next_draw = 0.
        with patch.object(self.root, "after"):
            self.app.poll()

    def test_take_visual_progress_and_restore_live_keys_and_pedal(self):
        self.take([(0., 0x91, 60, 45), (.018, 0x81, 60, 12), (.11, 0xb1, 64, 91),
                   (.16, 0x91, 67, 102), (1., 0x81, 67, 32), (1.1, 0xb1, 64, 0)], end=2.)
        app = self.app
        self.source.visual = [(10., 0x90, 74, 80)]
        self.source.time = 10.2
        self.poll()
        live = app.waterfall.model
        app.take_play.invoke()
        self.offset = .2
        self.source.visual = [(10.2, 0x80, 74, 40), (10.25, 0x90, 36, 96), (10.26, 0xb0, 64, 35)]
        self.source.time = 10.3
        self.poll()
        view = app.waterfall
        self.assertIs(view.model, view.playback.model)
        self.assertFalse(view.find_withtag("waterfall-heading"))
        self.assertEqual(view._shown, 2)
        self.assertEqual(view.model.bars[0].end, .018)
        self.assertEqual((view._key_velocity, view._pedal_value), ({67: 102}, 91))
        self.assertAlmostEqual(app.take_progress.seconds, .2)
        self.assertEqual(set(live.held), {(0, 36)})
        app.take_play.invoke()
        self.assertIs(view.model, live)
        self.assertIsNone(view.playback)
        self.assertEqual((view._key_velocity, view._pedal_value), ({36: 96}, 35))
        self.assertEqual((self.source.starts, self.source.stops), (1, 0))

    def test_long_waterfall_seek_yields_and_can_be_superseded_or_paused(self):
        view = self.app.waterfall
        view.feed([(0., 0x90, 30, 71), (0., 0xb0, 64, 22)])
        rows = [(0., 0x91, 72, 96), (0., 0xb1, 64, 94)]
        for i in range(MAX_VISUAL_BATCH * 4):
            rows.append((i * .001, 0x80 if i % 2 else 0x90, 62, 81))
        reads = []
        def source():
            for i, row in enumerate(rows):
                reads.append(i)
                yield row

        view.show_take(source(), 6.)
        stale = view.playback
        self.assertFalse(stale.caught_up)
        self.assertEqual(len(reads), MAX_VISUAL_BATCH + 1)
        view.show_take(iter(rows), 6.)
        self.root.update_idletasks()
        self.assertEqual(len(reads), MAX_VISUAL_BATCH + 1)
        self.assertTrue(view.playback.caught_up)
        self.assertEqual((view.model.note_count, set(view.model.held), view._pedal_value),
                         (1 + MAX_VISUAL_BATCH * 2, {(1, 72)}, 94))
        self.assertEqual(view._key_velocity, {72: 96})

        view.show_take(source(), 6.)
        self.assertIsNotNone(view._take_job)
        before_pause = len(reads)
        view.show_live(6.)
        self.root.update_idletasks()
        self.assertEqual(len(reads), before_pause)
        self.assertIsNone(view._take_job)
        self.assertEqual((view._key_velocity, view._pedal_value), ({30: 71}, 22))

    def test_silent_tail_and_seek_into_silence_agree_with_document_duration(self):
        self.take([(0., 0x90, 67, 85), (.5, 0x80, 67, 40)], end=10.)
        with patch("piano_ui.time.perf_counter") as monotonic:
            monotonic.return_value = 500.
            self.app.take_play.invoke()
            monotonic.return_value = 500.3
            self.offset = .3
            self.poll()
            self.source.playback_active, self.offset = False, .505
            monotonic.return_value = 501.1
            self.poll()
            self.assertTrue(self.app.playing)
            self.assertAlmostEqual(self.app.take_progress.seconds, 1.1)
            self.app.seek_playback(7.)
            self.assertFalse(self.app.native_playback)
            self.assertEqual(len(self.schedules), 1)
            monotonic.return_value = 503.1
            self.poll()
            self.assertAlmostEqual(self.app.playback_position(), 9.)
            monotonic.return_value = 504.3
            self.poll()
            self.assertFalse(self.app.playing)
            self.assertIs(self.app.waterfall.model, self.app.waterfall.live_model)
            self.assertEqual(self.app.playback_position(), 10.)

    def test_space_and_both_buttons_pause_at_the_audio_head_and_resume(self):
        self.take([(0., 0x91, 61, 85), (.4, 0xb1, 64, 75),
                   (3., 0x81, 61, 40), (4., 0xb1, 64, 0)], end=7.)
        app = self.app
        app.take_play.invoke()
        self.assertEqual(app.status.get(), "按space暂停")
        self.offset = 1.25  # Pause between GUI ticks, after the last painted position.
        app.toggle_transport()
        self.assertEqual((app.status.get(), app.cursor, app.take_progress.seconds), ("按space开始", 1.25, 1.25))
        self.assertFalse(app.playing or self.source.playing())
        app.take_play.invoke()
        self.assertEqual(app.status.get(), "按space暂停")
        self.assertEqual(self.schedules[-1], list(app.doc.events_from(1.25)))

        self.offset = .5
        app.take_edit.invoke()
        self.assertEqual((app.workspace, app.cursor, app.roll.position, app.status.get()),
                         ("edit", 1.75, 1.75, "按space开始"))
        app.edit_play.invoke()
        self.assertEqual(self.schedules[-1], list(app.doc.events_from(1.75)))
        self.assertEqual(app.status.get(), "按space暂停")
        self.offset = .5
        app.edit_play.invoke()
        self.assertEqual((app.status.get(), app.cursor), ("按space开始", 2.25))
        app.step_editor(1)
        self.assertEqual(app.cursor, 7.)
        self.assertFalse(app.playing or app.playback_paused)
        app.edit_play.invoke()
        self.assertEqual(self.schedules[-1], list(app.doc.events()))
        self.assertEqual((self.source.starts, self.source.stops), (1, 0))

    def test_mid_note_edit_and_audition_restart_only_held_keys_at_edited_velocity(self):
        app = self.app
        with TemporaryDirectory() as folder:
            path = Path(folder) / "phrase.mid"
            Document.from_events([
                (0., 0x90, 60, 45), (.125, 0xb0, 64, 103),
                (.25, 0x90, 64, 83), (.375, 0x80, 64, 127),
                (.5, 0x90, 67, 65), (.75, 0x80, 67, 127),
                (2., 0x80, 60, 127), (2.25, 0x90, 71, 127),
                (2.5, 0xb0, 64, 0), (3., 0x80, 71, 11),
            ]).save(path)
            with patch("piano_ui.filedialog.askopenfilename", return_value=str(path)):
                app.file_menu.invoke("打开 MIDI…")
        self.root.update()

        def click(canvas, x, y):
            for event in ("<ButtonPress-1>", "<ButtonRelease-1>"):
                canvas.event_generate(event, x=round(x), y=round(y))

        roll = app.roll
        click(roll.cv, roll.x(.125), roll.y(60) + roll.row/2)
        self.assertEqual(roll.selected, ("note", 0))
        _, _, level, field = app.entries[-1]
        field.focus_force()
        self.root.update()
        level.set("29")
        field.event_generate("<Return>")
        self.assertEqual(app.doc.notes[0].velocity, 29)

        def check_attack():
            schedule = self.schedules[-1]
            self.assertEqual([row[1:] for row in schedule if row[0] == 0],
                             [(0xb0, 64, 103), (0x90, 60, 29)])
            self.assertIn((0x90, 71, 127), [row[1:] for row in schedule if row[0] > 0])

        click(roll.cv, roll.x(1.), roll.ruler/2)
        app.edit_play.invoke()
        check_attack()
        self.offset = .125
        app.edit_play.invoke()
        app.edit_play.invoke()
        check_attack()

        app.edit_back.invoke()
        self.root.update()
        bar = app.take_progress
        left, right = bar.bounds()
        click(bar, (left + right)/2, bar.winfo_height()/2)
        app.take_play.invoke()
        check_attack()

    def test_esc_stops_instead_of_resuming_the_previous_pause(self):
        self.take([(0., 0x90, 61, 85), (6., 0x80, 61, 40)], end=7.)
        app = self.app
        app.cue_take(2.)
        app.take_play.invoke()
        self.offset = 1.75
        app.take_play.invoke()
        self.assertEqual(app.cursor, 3.75)
        app.stop_transport()
        self.assertFalse(app.playback_paused or app.playing)
        self.assertEqual((app.cursor, app.take_progress.seconds), (2., 2.))
        app.take_play.invoke()
        self.assertEqual(self.schedules[-1], list(app.doc.events_from(2.)))

    def test_space_after_dismissing_workspace_popups_without_clicking_the_canvas(self):
        self.take([(0., 0x90, 61, 85), (6., 0x80, 61, 40)], end=7.)
        app = self.app
        self.root.focus_force()
        self.root.update()
        for mode in ("practice", "edit"):
            app.show_workspace(mode)
            canvas = app.waterfall if mode == "practice" else app.roll.cv
            dlg = app.sound_settings()
            self.root.update()
            self.assertIs(self.root.focus_get(), dlg)
            dlg.event_generate("<space>")
            self.assertFalse(app.playing)
            dlg.event_generate("<Escape>")
            self.root.update()
            self.assertIs(self.root.focus_get(), canvas)
            self.root.event_generate("<space>")
            self.assertTrue(app.playing)
            self.root.event_generate("<space>")
            self.assertTrue(app.playback_paused)

        app.roll.open_view_options()
        self.root.update()
        picker = app.roll.key_count_picker
        self.assertIs(self.root.focus_get(), picker)
        picker.event_generate("<Return>")
        self.root.update()
        self.assertIs(self.root.focus_get(), app.roll.cv)
        self.root.event_generate("<space>")
        self.assertTrue(app.playing)

    def test_space_from_closed_menu_buttons_only_controls_playback(self):
        self.take([(0., 0x90, 61, 85), (6., 0x80, 61, 40)], end=7.)
        app = self.app
        # Catch any attempt to post a native menu without entering its modal loop.
        post = Mock(return_value="break")
        self.root.bind_class("TMenubutton", "<space>", post)
        self.root.focus_force()
        self.root.update()
        for mode in ("practice", "edit"):
            app.show_workspace(mode)
            buttons = [app.file_btn, app.view_btn]
            if mode == "edit":
                buttons.append(app.roll.layer_button)
            for button in buttons:
                button.focus_set()
                self.root.update()
                self.assertIs(self.root.focus_get(), button)
                self.root.event_generate("<space>")
                self.assertTrue(app.playing)
                self.root.event_generate("<space>")
                self.assertTrue(app.playback_paused)
        post.assert_not_called()

    def test_play_icons_offer_keyboard_focus_and_follow_pause_and_resume(self):
        self.take([(0., 0x90, 61, 85), (3., 0x80, 61, 40)], end=4.)
        app = self.app
        for widget, name in ((app.take_play, "回听"), (app.edit_play, "回放")):
            if widget is app.edit_play:
                app.take_edit.invoke()
            self.root.update()
            widget.focus_force()
            self.root.update()
            self.assertIs(self.root.focus_get(), widget)
            self.assertTrue(app.hint.winfo_viewable())
            self.assertEqual(app.hint.cget("text"), f"{name} · 空格")
            self.assertEqual(str(widget.cget("compound")), "none")
            triangle = widget.cget("image")
            width = widget.winfo_width()
            widget.event_generate("<Return>")
            self.root.update()
            self.assertTrue(app.playing)
            self.assertNotEqual(widget.cget("image"), triangle)
            self.assertIn("暂停" + name, app.hint.cget("text"))
            self.assertEqual(widget.winfo_width(), width)
            widget.event_generate("<space>")
            self.root.update()
            self.assertTrue(app.playback_paused)
            self.assertEqual(widget.cget("image"), triangle)
            self.assertIn("继续" + name, app.hint.cget("text"))
            widget.event_generate("<Escape>")
            self.root.update()
            self.assertFalse(app.playback_paused)

    def test_failed_cancel_keeps_the_running_state_and_device_fault_releases_it(self):
        self.take([(0., 0x90, 61, 85), (6., 0x80, 61, 40)], end=7.)
        app = self.app
        app.take_play.invoke()
        app.error = Mock()
        with patch.object(self.source, "stop_playback", side_effect=RuntimeError("busy")):
            app.take_play.invoke()
            self.assertTrue(app.playing and app.native_playback)
            self.assertFalse(app.playback_paused)
            with patch.object(self.source, "idle", side_effect=RuntimeError("driver disconnected")):
                self.poll()
        self.assertFalse(app.playing or app.playback_paused or app.live or app.native_playback)
        self.assertTrue(app.editable)
        self.assertEqual(app.error.call_count, 2)

    def test_silent_tail_pause_freezes_until_resume_and_subsequent_take_starts_at_zero(self):
        self.take([(0., 0x90, 64, 85), (.5, 0x80, 64, 40)], end=4.)
        app = self.app
        with patch("piano_ui.time.perf_counter") as monotonic:
            monotonic.return_value = 500.
            app.take_play.invoke()
            self.source.playback_active, self.offset = False, .505
            monotonic.return_value = 501.25
            app.take_play.invoke()
            self.assertEqual((app.cursor, app.status.get()), (1.25, "按space开始"))
            monotonic.return_value = 640.
            self.poll()
            self.assertEqual(app.playback_position(), 1.25)
            app.take_play.invoke()
            self.assertTrue(app.playing)
            self.assertFalse(app.native_playback)
            self.assertEqual(len(self.schedules), 1)
            monotonic.return_value = 643.
            self.poll()
            self.assertFalse(app.playback_paused or app.playing)
            app.take_play.invoke()
            self.assertEqual(app.cursor, 0.)
            self.assertEqual(self.schedules[-1], list(app.doc.events()))
            app.take_play.invoke()
        self.assertTrue(app.playback_paused)
        app.record()
        self.assertTrue(app.recording)
        self.assertFalse(app.playback_paused)
        app.stop_transport()
        self.take([(0., 0x90, 80, 88), (1., 0x80, 80, 44)], end=1.)
        self.assertEqual((app.cursor, app.take_cue), (0., 0.))
        self.assertFalse(app.playback_paused)

    def test_scrub_schedules_once_on_release_and_rebuilds_history_after_rewind(self):
        self.take([(0., 0x90, 40, 60), (8., 0x80, 40, 40), (2., 0xb0, 64, 88),
                   (4., 0x90, 75, 110), (7., 0x80, 75, 38), (9., 0xb0, 64, 0)], end=10.)
        bar = self.app.take_progress
        self.app.take_play.invoke()
        start, end = bar.bounds()
        def at(fraction):
            return SimpleNamespace(x=round(start + fraction * (end-start)))
        bar.drag(at(.4))
        bar.drag(at(.6))
        self.assertEqual(len(self.schedules), 1)
        bar.release(at(.6))
        self.assertEqual(len(self.schedules), 2)
        view = self.app.waterfall
        self.assertEqual(set(view.model.held), {(0, 40), (0, 75)})
        self.assertEqual(view.model.pedals[0], 88)
        self.app.seek_playback(.1)
        self.assertEqual(set(view.model.held), {(0, 40)})
        self.assertEqual(view.model.pedals[0], 0)
        self.app.seek_playback(15.)
        self.assertFalse(self.app.playing)
        self.assertEqual(self.app.cursor, 10.)
        self.assertEqual((self.source.starts, self.source.stops), (1, 0))


if __name__ == "__main__":
    unittest.main()
