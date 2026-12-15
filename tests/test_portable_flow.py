"""Portable acceptance through Tk, the audio service and the packaged export worker."""
import math
import os
import struct
import tempfile
import time
import tkinter as tk
import unittest
import wave
from pathlib import Path
from tkinter import ttk
from unittest.mock import patch

from audio_service import AudioService
from backend import NativeSynth
from mididoc import Document
from piano_ui import Studio


def tone_soundfont():
    # One 440 Hz mono sample in a single preset. All samples are generated here.
    def chunk(tag, data):
        return tag + struct.pack("<I", len(data)) + data + bytes(len(data) % 2)

    def rows(tag, fmt, *values):
        return chunk(tag, b"".join(struct.pack("<" + fmt, *row) for row in values))

    def group(tag, *children):
        return chunk(b"LIST", tag + b"".join(children))

    length = 4410
    data = [round(9000 * math.sin(2 * math.pi * 440 * i / 44100)) for i in range(length)]
    pcm = struct.pack(f"<{length}h", *data) + bytes(92)
    info = group(b"INFO", rows(b"ifil", "HH", (2, 1)), chunk(b"isng", b"EMU8000\0"),
                 chunk(b"INAM", b"Studio test\0"))
    hydra = group(b"pdta",
        rows(b"phdr", "20sHHHIII", (b"Tone", 0, 0, 0, 0, 0, 0), (b"EOP", 0, 0, 1, 0, 0, 0)),
        rows(b"pbag", "HH", (0, 0), (1, 0)), chunk(b"pmod", bytes(10)),
        rows(b"pgen", "HH", (41, 0), (0, 0)),
        rows(b"inst", "20sH", (b"Tone", 0), (b"EOI", 1)),
        rows(b"ibag", "HH", (0, 0), (1, 0)), chunk(b"imod", bytes(10)),
        rows(b"igen", "HH", (53, 0), (0, 0)),
        rows(b"shdr", "20sIIIIIBbHH", (b"Sine", 0, length, 8, length-8, 44100, 69, 0, 0, 1),
             (b"EOS", length+46, length+46, length+46, length+46, 44100, 0, 0, 0, 1)))
    return chunk(b"RIFF", b"sfbk" + info + group(b"sdta", chunk(b"smpl", pcm)) + hydra)


class PortableFlowTest(unittest.TestCase):
    def test_soundfont_reset_releases_only_its_own_sustain(self):
        with tempfile.TemporaryDirectory() as folder:
            sf = Path(folder) / "两通道.sf2"
            sf.write_bytes(tone_soundfont())
            synth = NativeSynth(sf, 48000, 256)
            try:
                synth.render(256, [(0, 0xb0, 64, 127), (0, 0x90, 69, 100),
                                   (0, 0xb1, 64, 127), (0, 0x91, 69, 80)])
                synth.render(256, [(0, 0x80, 69, 0), (0, 0x81, 69, 0)])
                for ch in (0, 1):
                    synth.render(256, [(0, 0xb0 | ch, 121, 0)])
                    for _ in range(4):
                        block = synth.render(256, [])
                    self.assertEqual(abs(block).max() > .001, ch == 0)
            finally:
                synth.close()

    @staticmethod
    def button(parent, title):
        pending = [parent]
        for w in pending:
            if isinstance(w, ttk.Button) and w.cget("text") == title:
                return w
            pending.extend(w.winfo_children())
        raise AssertionError(title)

    def test_no_device_edit_save_and_export_from_menu(self):
        with tempfile.TemporaryDirectory(prefix="钢琴 QA ") as folder, patch.dict(os.environ, APPDATA=folder, LOCALAPPDATA=folder):
            files = Path(folder)
            cfg = files / "VSL/Vienna Synchron Pianos Standalone.ini"
            cfg.parent.mkdir()
            cfg.write_text("[General]\nsamplerate=Automatic", "utf-8")
            sf = files / "试听.sf2"
            sf.write_bytes(tone_soundfont())
            source, saved, wav = (files / name for name in ("源.mid", "修改.mid", "导出.wav"))
            doc = Document()
            doc.add_note(0., .25, 69, 75)
            doc.save(source)
            root = tk.Tk()
            try:
                # Device discovery alone is substituted. IPC, UI and rendering are real.
                with patch.object(AudioService, "devices", create=True, return_value={"asio": [], "midi": []}):
                    app = Studio(root)
                    try:
                        root.update()
                        self.assertTrue(app.monitor_checked and app.editable)
                        with patch("piano_ui.filedialog.askopenfilename", return_value=str(source)):
                            app.file_menu.invoke("打开 MIDI…")
                        self.assertEqual(app.workspace, "edit")
                        app.roll.selected = ("note", 0)
                        app.nudge_selected(velocity=9)
                        with patch("piano_ui.filedialog.asksaveasfilename", return_value=str(saved)):
                            app.file_menu.invoke("MIDI 另存为…")
                        self.assertEqual(Document.load(saved).notes[0].velocity, 84)
                        app.sound_btn.invoke()
                        tray = root.grab_current()
                        with patch("piano_ui.filedialog.askopenfilename", return_value=str(sf)):
                            self.button(tray, "浏览预设…").invoke()
                        self.button(tray, "应用").invoke()
                        self.assertFalse(tray.winfo_exists())
                        self.assertIn("可离线导出", app.status.get())
                        app.file_menu.invoke("导出音频…")
                        with patch("piano_ui.filedialog.asksaveasfilename", return_value=str(wav)):
                            self.button(root.grab_current(), "选择位置并导出…").invoke()
                        deadline = time.monotonic() + 30
                        while app.rendering and time.monotonic() < deadline:
                            root.update()
                            time.sleep(.01)
                        self.assertFalse(app.rendering)
                        with wave.open(str(wav)) as result:
                            self.assertEqual(result.getparams()[:3], (2, 3, 48000))
                            self.assertGreater(result.getnframes(), 12000)
                            self.assertTrue(any(result.readframes(result.getnframes())))
                    finally:
                        app.backend.close()
            finally:
                for timer in root.tk.splitlist(root.tk.call("after", "info")):
                    root.after_cancel(timer)
                root.destroy()

