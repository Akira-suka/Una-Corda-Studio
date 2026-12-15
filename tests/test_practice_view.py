"""Exercise the practice-first workflow with the real Tk views and MIDI queues."""
from pathlib import Path
import tempfile
import tkinter as tk
from tkinter import ttk
import unittest
from unittest.mock import patch

from mididoc import Document
from piano_ui import Studio
from test_recording_view import MidiSource


class PracticeViewTest(unittest.TestCase):
    def setUp(self):
        try:
            self.root = tk.Tk()
        except tk.TclError as exc:
            self.skipTest(f"Tk display unavailable: {exc}")
        self.addCleanup(self.destroy_window)
        self.source = MidiSource()
        self.app = Studio(self.root, self.source)

    def destroy_window(self):
        for timer in self.root.tk.splitlist(self.root.tk.call("after", "info")):
            self.root.after_cancel(timer)
        self.root.destroy()

    def start(self):
        self.root.update_idletasks()
        for timer in self.root.tk.splitlist(self.root.tk.call("after", "info")):
            self.root.after_cancel(timer)

    def poll(self):
        with patch.object(self.root, "after"):
            self.app.poll()

    def test_practice_actions_and_record_stop_in_place(self):
        self.start()
        app = self.app
        def visible_actions(parent):
            result = []
            for child in parent.winfo_children():
                if isinstance(child, (ttk.Button, ttk.Menubutton)) and child.winfo_viewable():
                    result.append(child)
                result.extend(visible_actions(child))
            return result
        self.assertCountEqual(visible_actions(self.root), [app.file_btn, app.rec_btn, app.sound_btn, app.view_btn])
        self.assertEqual([app.file_menu.entrycget(i, "label") for i in range(2)], ["打开 MIDI…", "新建演奏"])
        self.assertEqual(app.file_menu.index("end"), 1)
        self.assertEqual(app.sound_btn.cget("text"), "Piano")
        self.assertNotIn("监听中", app.desk.itemcget(app.desk.status_line, "text"))
        self.assertFalse(app.rec_time.winfo_viewable())
        self.assertFalse(app.take_strip.winfo_viewable())
        old_center = (app.rec_btn.winfo_rootx() + app.rec_btn.winfo_width() // 2,
                      app.rec_btn.winfo_rooty() + app.rec_btn.winfo_height() // 2)
        app.rec_btn.invoke()
        self.root.update_idletasks()
        self.assertTrue(app.rec_btn.winfo_ismapped())
        left, top = app.rec_btn.winfo_rootx(), app.rec_btn.winfo_rooty()
        x, y = old_center
        self.assertTrue(left <= x < left + app.rec_btn.winfo_width())
        self.assertTrue(top <= y < top + app.rec_btn.winfo_height())
        self.assertTrue(app.rec_time.winfo_viewable())
        self.assertIn("停止录制", app.rec_btn.cget("text"))
        app.view_menu.invoke(0)
        self.assertTrue(app.animation_paused)
        app.rec_btn.invoke()
        self.root.update_idletasks()
        self.assertFalse(app.take_strip.winfo_viewable() or app.rec_time.winfo_viewable())
        self.assertCountEqual(visible_actions(self.root), [app.file_btn, app.rec_btn, app.sound_btn, app.view_btn])
        self.assertIn("没有收到 MIDI", app.status.get())

    def test_take_strip_play_edit_save_and_empty_retry(self):
        self.start()
        app, source = self.app, self.source
        app.rec_btn.invoke()
        source.on_stop = [(0., 0x90, 61, 84), (18., 0x80, 61, 54)]
        source.time = 18.42
        app.rec_btn.invoke()
        self.root.update_idletasks()
        self.assertEqual(app.workspace, "practice")
        self.assertTrue(app.take_strip.winfo_viewable())
        self.assertEqual(app.file_menu.entrycget("保存 MIDI", "accelerator"), "Ctrl+S")
        self.assertEqual(app.doc_name.cget("text"), "未命名录音 *")
        self.assertIn("00:18", app.take_info.get())
        self.assertIn("未保存", app.take_info.get())
        app.take_play.invoke()
        self.assertTrue(app.playing)
        self.assertIn("暂停", app.take_play.cget("text"))
        app.take_play.invoke()
        self.assertFalse(app.playing)
        previous = app.doc
        with patch.object(app, "choose_take", side_effect=AssertionError("empty take asked to replace MIDI")), \
             patch("piano_ui.messagebox.askyesnocancel", side_effect=AssertionError("recording opened a dialog")):
            app.rec_btn.invoke()
            app.rec_btn.invoke()
        self.root.update_idletasks()
        self.assertIs(app.doc, previous)
        self.assertIn("没有收到 MIDI", app.status.get())
        self.assertTrue(app.take_strip.winfo_viewable() and app.dirty)
        app.take_play.invoke()
        app.take_edit.invoke()
        self.root.update_idletasks()
        self.assertEqual(app.workspace, "edit")
        self.assertFalse(app.playing or app.take_strip.winfo_viewable())
        self.assertTrue(app.live and app.doc_name.cget("text").endswith(" *"))
        with tempfile.TemporaryDirectory() as folder:
            saved = Path(folder) / "测试回听.mid"
            with patch("piano_ui.filedialog.asksaveasfilename", return_value=str(saved)):
                app.file_menu.invoke("保存 MIDI")
            self.root.update_idletasks()
            self.assertTrue(saved.is_file())
            self.assertEqual(app.doc_name.cget("text"), saved.name)
            app.edit_back.invoke()
            self.root.update_idletasks()
            self.assertIn("已保存", app.take_info.get())
            self.assertEqual(app.doc_name.cget("text"), saved.name)
            self.assertTrue(app.take_strip.winfo_viewable() and app.live)
        self.assertEqual((source.starts, source.stops), (1, 0))

    def test_opened_midi_auditions_in_practice_and_returns_to_the_same_editor(self):
        self.start()
        app = self.app
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "练习.mid"
            Document.from_events([(0., 0x90, 62, 70), (1., 0x80, 62, 40),
                                  (2., 0x90, 70, 95), (8., 0x80, 70, 40)]).save(path)
            with patch("piano_ui.filedialog.askopenfilename", return_value=str(path)):
                app.file_menu.invoke("打开 MIDI…")
            loaded = app.doc
            self.assertEqual((app.workspace, app.path, app.recorded_document), ("edit", path, False))
            app.edit_back.invoke()
            self.root.update()
            self.assertTrue(app.take_strip.winfo_viewable())
            self.assertIn("当前 MIDI", app.take_info.get())
            self.assertIn("已保存", app.take_info.get())
            self.assertEqual(app.doc_name.cget("text"), path.name)
            app.waterfall.focus_force()
            self.root.update()
            self.root.event_generate("<space>")
            self.assertTrue(app.playing)
            self.assertEqual(app.waterfall.playback.model.held.keys(), {(0, 62)})

            progress = app.take_progress
            start, end = progress.bounds()
            progress.event_generate("<Button-1>", x=start)
            progress.event_generate("<B1-Motion>", x=(start+end)//2)
            self.assertEqual(app.cursor, 0.)
            progress.event_generate("<ButtonRelease-1>", x=(start+end)//2)
            self.assertAlmostEqual(app.cursor, 4., delta=.06)
            self.assertEqual(app.waterfall.playback.model.held.keys(), {(0, 70)})
            self.source.position = lambda: .5
            self.poll()
            self.assertAlmostEqual(progress.seconds, 4.5, delta=.07)
            self.root.event_generate("<space>")
            self.assertTrue(app.playback_paused)
            self.assertIsNone(app.waterfall.playback)
            pause_at = app.take_cue
            self.assertAlmostEqual(pause_at, 4.5, delta=.07)
            app.take_edit.invoke()
            self.assertEqual((app.workspace, app.cursor, app.roll.position), ("edit", pause_at, pause_at))
            app.edit_back.invoke()
            app.take_play.invoke()
            self.assertEqual((app.workspace, app.cursor, app.playing), ("practice", pause_at, True))
            self.assertIs(app.doc, loaded)
            self.assertFalse(app.dirty)
            self.assertEqual((self.source.starts, self.source.stops), (1, 0))

    def test_named_document_stays_next_to_the_right_file_menu_on_both_pages(self):
        self.start()
        app = self.app
        self.root.geometry("840x560")
        doc = Document.from_events([(0., 0x90, 60, 80), (1., 0x80, 60, 32)])
        app.set_doc(doc, path=Path("演奏会彩排录音" * 20 + ".mid"), dirty=True)
        for mode in ("edit", "practice"):
            if mode == "practice":
                app.edit_back.invoke()
            self.root.update()
            name_left = app.doc_name.winfo_rootx()
            menu_left = app.file_btn.winfo_rootx()
            self.assertTrue(app.doc_name.cget("text").endswith("… *"))
            self.assertGreater(menu_left, self.root.winfo_rootx() + self.root.winfo_width() // 2)
            self.assertLessEqual(menu_left - name_left - app.doc_name.winfo_width(), 8)
            self.assertGreaterEqual(menu_left, name_left + app.doc_name.winfo_width())
            if mode == "edit":
                self.assertGreater(name_left, app.edit_transport.winfo_rootx() + app.edit_transport.winfo_width())
            else:
                self.assertGreater(app.rec_btn.winfo_rootx(), menu_left + app.file_btn.winfo_width())
        app.rec_btn.invoke()
        self.root.update_idletasks()
        self.assertLessEqual(app.file_btn.winfo_rootx() + app.file_btn.winfo_width(), app.rec_time.winfo_rootx())

    def test_editor_header_keeps_the_sheet_aligned_after_resize(self):
        self.start()
        app = self.app
        app.set_doc(Document(), path=Path("纸纹.mid"))
        def paper_pixel(position, size):
            tile, offset = divmod(position, size)
            return size - 1 - offset if tile % 2 else offset

        for size in ("840x560", "1180x750"):
            self.root.geometry(size)
            self.root.update()
            for widget in (app.edit_back, app.edit_transport, app.edit_play, app.doc_name, app.file_btn):
                patch, (x, y, w, h) = app.desk.header_patches[widget]
                self.assertEqual((x, y), (widget.winfo_rootx()-app.desk.winfo_rootx(),
                                         widget.winfo_rooty()-app.desk.winfo_rooty()))
                self.assertEqual((patch.width(), patch.height()), (w, h))
                for u, v in ((0, 0), (w//2, h//2), (w-1, h-1)):
                    self.assertEqual(patch.get(u, v), app.desk.paper.get(
                        paper_pixel(x+u, app.desk.paper.width()), paper_pixel(y+v, app.desk.paper.height())))

    def test_second_take_can_save_previous_after_cancelled_file_chooser(self):
        self.start()
        app = self.app
        first = Document.from_events([(0., 0x90, 61, 84), (.5, 0x80, 61, 54)])
        app.set_doc(first, dirty=True, edit=False, recorded=True)
        with patch("piano_ui.messagebox.askyesnocancel", side_effect=AssertionError("prompted before playing")):
            app.rec_btn.invoke()
        self.source.on_stop = [(0., 0x90, 73, 80), (.75, 0x80, 73, 36)]
        self.source.time = .75
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "上一遍.mid"
            show = app.show_modal
            def choose_save(dialog):
                show(dialog)
                actions = dialog.winfo_children()[-1].winfo_children()
                self.assertEqual(actions[0].cget("text"), "保存上一份")
                self.root.after_idle(actions[0].invoke)
                self.root.after(75, actions[0].invoke)
            with patch.object(app, "show_modal", side_effect=choose_save), \
                 patch("piano_ui.filedialog.asksaveasfilename", side_effect=["", str(path)]):
                app.rec_btn.invoke()
            self.assertEqual(list(Document.load(path).events()), list(first.events()))
        self.assertEqual([note.pitch for note in app.doc.notes], [73])
        self.assertTrue(app.dirty and app.live)
        self.assertIsNone(app.path)
        self.assertEqual(app.workspace, "practice")
        self.assertEqual((self.source.starts, self.source.stops), (1, 0))

    def test_unrecorded_input_is_visible_and_take_boundaries_do_not_reset_waterfall(self):
        self.start()
        app, source = self.app, self.source
        self.assertTrue(app.live and app.waterfall.winfo_viewable())
        self.assertFalse(app.recording or app.roll.winfo_viewable())
        self.assertEqual(source.record_switches, [])
        source.visual = [(2., 0x90, 33, 100), (2.1, 0xb0, 64, 65)]
        source.time = 2.2
        self.poll()
        self.assertEqual((app.waterfall.note_count, app.waterfall.model.pedals[0]), (1, 65))
        self.assertFalse(app.take or app.doc.notes or app.dirty)
        app.rec_btn.invoke()
        source.visual = [(2.3, 0x80, 33, 7), (2.4, 0x90, 60, 90), (2.5, 0x80, 60, 40)]
        source.pending = [(.15, 0x90, 60, 90), (.25, 0x80, 60, 40)]
        self.poll()
        app.rec_btn.invoke()
        self.assertEqual([note.pitch for note in app.doc.notes], [60])
        self.assertEqual(app.doc.notes[0].release_velocity, 40)
        self.assertEqual(app.waterfall.note_count, 2)
        self.assertTrue(app.dirty and app.live and app.waterfall.winfo_viewable())
        self.assertIsNone(app.path)
        source.visual = [(3., 0x90, 72, 65)]
        self.poll()
        self.assertEqual(app.waterfall.note_count, 3)
        self.assertEqual(len(app.doc.notes), 1)
        self.assertEqual((source.starts, source.stops), (1, 0))
        app.take_edit.invoke()
        self.root.update_idletasks()
        self.assertTrue(app.roll.winfo_viewable() and app.live)
        app.edit_back.invoke()
        self.root.update_idletasks()
        self.assertTrue(app.waterfall.winfo_viewable() and app.dirty)

    def test_drop_protects_unsaved_take_and_saved_path_is_visible(self):
        self.start()
        app = self.app
        with tempfile.TemporaryDirectory() as folder:
            saved = Path(folder) / "录音 01.mid"
            imported = Path(folder) / "另一首.MIDI"
            doc = Document.from_events([(0., 0x91, 51, 100), (.5, 0x81, 51, 30)])
            doc.save(imported)
            app.set_doc(doc, dirty=True, edit=False, recorded=True)
            app.drop_files([imported, imported])
            self.assertEqual(app.workspace, "practice")
            with patch("piano_ui.messagebox.askyesnocancel", return_value=None):
                app.drop_files([imported])
            self.assertIs(app.doc, doc)
            self.assertTrue(app.dirty)
            with patch("piano_ui.filedialog.asksaveasfilename", return_value=str(saved)) as ask:
                self.assertTrue(app.save())
                self.assertTrue(Path(ask.call_args.kwargs["initialdir"]).is_dir())
            self.assertIn(str(saved.resolve()), app.status.get())
            self.assertEqual((app.workspace, app.path, app.dirty), ("practice", saved, False))
            self.assertEqual(Document.load(saved).notes[0].pitch, 51)
            app.drop_files([imported])
            self.assertEqual((app.workspace, app.path), ("edit", imported))
            app.change(lambda: app.doc.add_note(1., 2., 74, 90), "note")
            edited = app.doc
            app.edit_back.invoke()
            self.root.update_idletasks()
            self.assertTrue(app.take_strip.winfo_viewable())
            self.assertIn("未保存", app.take_info.get())
            self.assertEqual(app.doc_name.cget("text"), imported.name + " *")
            app.take_play.invoke()
            app.take_edit.invoke()
            self.assertEqual(app.workspace, "edit")
            self.assertIs(app.doc, edited)
            self.assertTrue(app.dirty)
            self.assertEqual(app.doc.notes[-1].pitch, 74)
            app.edit_back.invoke()
            with patch("piano_ui.messagebox.askyesnocancel", return_value=False), patch("piano_ui.filedialog.askopenfilename", return_value=str(saved)):
                app.open()
            self.assertEqual((app.workspace, app.path), ("edit", saved))

    def test_auto_start_failure_keeps_practice_and_edit_available(self):
        with patch.object(self.source, "start", side_effect=RuntimeError("device busy")), \
                patch("piano_ui.messagebox.showerror") as dialog:
            self.start()
            dialog.assert_not_called()
        self.assertIn("device busy", self.app.status.get())
        self.assertTrue(self.app.waterfall.winfo_viewable())
        self.assertFalse(self.app.live)
        self.assertIn("监听未启动", self.app.sound_btn.cget("text"))
        self.app.sound_btn.invoke()
        windows = [widget for widget in self.root.winfo_children() if isinstance(widget, tk.Toplevel)]
        self.assertEqual(len(windows), 1)
        widgets = list(windows[0].winfo_children())
        for widget in widgets:
            widgets.extend(widget.winfo_children())
        retry = next(widget for widget in widgets if isinstance(widget, (ttk.Button, tk.Button))
                     and widget.cget("text") == "重新连接")
        retry.invoke()
        self.assertTrue(self.app.live)
        self.assertEqual(self.source.starts, 1)
        self.assertEqual(self.app.sound_btn.cget("text"), "Piano")

    def test_long_preset_retains_device_warning_and_fits_the_footer(self):
        self.start()
        app = self.app
        self.root.geometry("840x560")
        preset = "哑光琴房的音乐会大钢琴预设" * 12
        app.instrument.set(preset)
        self.root.update()
        app.refresh()
        self.assertTrue(app.sound_btn.cget("text").endswith("…"))
        self.assertEqual(app.sound_btn.cget("style"), "Nav.Glass.TButton")
        for asio, midi, expected in (("Test ASIO", "", "无 MIDI 输入"), ("", "Test MIDI", "实时监听未连接")):
            app.asio.set(asio)
            app.midi.set(midi)
            app.refresh()
            self.root.update_idletasks()
            text = app.sound_btn.cget("text")
            self.assertIn("…", text)
            self.assertTrue(text.endswith(expected))
            self.assertLess(app.sound_btn.winfo_x() + app.sound_btn.winfo_width(), app.view_btn.winfo_x())
            self.assertLessEqual(app.sound_btn.winfo_width(), .56 * app.desk.winfo_width() + 2)
