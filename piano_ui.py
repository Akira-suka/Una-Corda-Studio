"""Single-track piano workspace. The GUI never participates in the audio callback."""
from __future__ import annotations

from bisect import bisect_left, bisect_right
from collections import Counter
from contextlib import contextmanager
from datetime import datetime
from itertools import accumulate, chain
import math
import os
from pathlib import Path
import queue
import sys
import time
import tkinter as tk
import weakref
from tkinter import filedialog, font as tkfont, messagebox, ttk

from audio_preferences import (MONITOR_LEVELS, buffer_choices, load_audio_profile, load_monitor_db,
                               load_plugin_path, minifuse_control_center, resolve_audio_profile,
                               save_audio_profile, save_monitor_db, save_plugin_path, validate_profile)
from audio_service import AudioEngineLost, AudioService, PlaybackRejected, lower_ui_thread_priority
from audio_preferences import factory_browser_state, remember_external_preset
from backend import Backend
import vsl_plugin
from display_quality import AnimationTimer, PROFILES, load_display, preference_path, save_profile
from ink_ribbons import note_material, progress_color, progress_strip
from midi_drop import install_drop
from piano_range import HIGH_PITCH, LOW_PITCH, PIANO_KEYS
from roll_art import RollSurface, black_cap_end, black_cap_row
from mididoc import Document, MidiClip, Note
from paper_ui import (BG, PANEL, FIELD, PAPER, MUTED, DIM, EDGE, GREEN, INK, RED, F, MONO,
                      PaperDesk, button, label, menu_button, monitor_work_area, setup_theme, size_window)
from shortcuts import install as install_shortcuts, populate_reference
from take_recovery import TakeRecovery
from time_range_ui import RulerTimeline, timestamp
from waterfall import RecordingWaterfall


def keyname(key):
    return ("C", "C♯", "D", "D♯", "E", "F", "F♯", "G", "G♯", "A", "A♯", "B")[key % 12] + str(key // 12 - 1)


def clock(seconds):
    hundredths = int(max(0, seconds) * 100)
    return f"{hundredths // 6000:02d}:{hundredths // 100 % 60:02d}.{hundredths % 100:02d}"


def velocity_text(value):
    return f"{value:.2f}".rstrip("0").rstrip(".")


def mean_velocity_edits(notes, indices, target):
    """Choose the closest reachable mean after applying one offset and clipping each note."""
    levels = Counter(notes[i].velocity for i in indices)
    wanted = target * len(indices)

    def total(offset):
        return sum(max(1, min(127, level + offset)) * count for level, count in levels.items())

    low, high = -126, 126
    while low < high:
        mid = (low + high) // 2
        if total(mid) < wanted:
            low = mid + 1
        else:
            high = mid
    candidates = (low, max(-126, low - 1), 0)
    offset = min(candidates, key=lambda step: (abs(total(step) - wanted), abs(step)))
    edits = []
    for i in indices:
        n = notes[i]
        edits.append((i, n.start, n.end, n.pitch, max(1, min(127, n.velocity + offset))))
    return edits


class TakeProgress(tk.Canvas):
    """Click or drag to cue the take. Schedule audio only on release."""
    def __init__(self, parent, seek):
        super().__init__(parent, bg=PANEL, bd=0, highlightthickness=0, width=110, height=24,
                         cursor="hand2")
        self.seek = seek
        self.seconds = self.duration = 0.
        self.preview = None
        self.auditioning = False
        self.caption_font = tkfont.Font(root=self, family=MONO, size=9)
        self.caption_width = 0
        self.ink = None
        self.fill = self.create_image(0, 0, anchor="nw")
        self.track = self.create_rectangle(0, 0, 0, 0, fill=EDGE, outline="")
        self.thumb = self.create_oval(0, 0, 0, 0, outline=PANEL)
        self.caption = self.create_text(0, 0, anchor="e", fill=PAPER, font=self.caption_font)
        self.bind("<Configure>", lambda _: self.draw())
        self.bind("<Button-1>", self.drag)
        self.bind("<B1-Motion>", self.drag)
        self.bind("<ButtonRelease-1>", self.release)
        self.bind("<Unmap>", lambda _: self.cancel_drag())

    def set(self, seconds, duration):
        self.seconds, self.duration = max(0., min(seconds, duration)), duration
        self.draw()

    def bounds(self):
        return 6, max(7, self.winfo_width() - self.caption_width - 12)

    def draw(self):
        elapsed = self.seconds if self.preview is None else self.preview
        current, total = clock(elapsed), clock(self.duration).split(".")[0]
        compact = current.split(".")[0]
        captions = ([f"{current} / {total}", f"{compact} / {total}", compact]
                    if self.auditioning else [current, compact])
        available = self.winfo_width() - 52
        text = next((s for s in captions if self.caption_font.measure(s) <= available), "")
        self.caption_width = self.caption_font.measure(text)
        start, end = self.bounds()
        fraction = elapsed / self.duration if self.duration else 0.
        x = start + (end - start) * fraction
        y = self.winfo_height() // 2
        width = end - start
        if self.ink is None or self.ink.width() != width:
            self.ink = progress_strip(self, width, 3, PANEL)
            self.itemconfigure(self.fill, image=self.ink)
        self.coords(self.fill, start, y-1)
        self.coords(self.track, round(x), y-1, end, y+2)
        self.coords(self.thumb, x-4, y-4, x+4, y+4)
        self.itemconfigure(self.thumb, fill=progress_color(fraction))
        self.coords(self.caption, self.winfo_width()-2, y)
        self.itemconfigure(self.caption, text=text)

    def drag(self, event):
        start, end = self.bounds()
        self.preview = self.duration * max(0., min(1., (event.x-start) / (end-start)))
        self.draw()

    def cancel_drag(self):
        self.preview = None

    def release(self, event):
        if self.preview is not None:
            self.drag(event)
            target, self.preview = self.preview, None
            self.seek(target)
            self.draw()


def dismiss_workspace_popup(popup, canvas):
    # Closing a focused override-redirect window first leaves Win32 without a
    # focused child. Return focus while Tk still owns the active window.
    if canvas.winfo_viewable():
        canvas.focus_set()
    popup.destroy()


class Roll(tk.Frame):
    left, ruler, lane = 65, 30, 85
    key_counts = (1, 12, 24, 36, 48, 61, 88, PIANO_KEYS)
    select_ink, hover_ink = "#604732", "#876b4f"

    def __init__(self, parent, app):
        super().__init__(parent, bg=PANEL, bd=0)
        self.app = app
        self.key_count = 24
        self.key_caption = tk.StringVar(self, value="24 键 ▾")
        self.layer_caption = tk.StringVar(self, value="延音踏板\nCC64 ▾")
        self.zoom_caption = tk.StringVar(self, value="100%")
        self.view_popup = None
        line_height = int(self.tk.call("font", "metrics", (F, 10), "-linespace"))
        self.left = max(self.left, int(self.tk.call("font", "measure", (F, 10), "延音踏板 ▾")) + 12)
        self.ruler = max(self.ruler, line_height + 10)
        self.head_width = max(4, round(self.ruler * .14))
        self.head_height = self.head_width * 2 + 1
        self.key_area_height = 1
        self.px, self.x0, self.high = 96., 0., 82
        self.layer = "pedal"
        self.position = 0.0
        self._selected = None
        self.note_indices = set()
        self.marquee = None
        self.drag = None
        self.pedal_preview = None
        self.hits = []
        self.points = []
        self._pedal_dots = set()
        self._pedal_dots_for = -1
        self._viewport = self._index_doc = None
        self._view_job = self._pointer_job = self._pointer_event = None
        self._pointer_time = 0.
        self.cv = tk.Canvas(self, bg="#f8f6ef", bd=0, highlightthickness=0, takefocus=True)
        self.timeline = RulerTimeline(self)
        self.surface = RollSurface(self.cv)
        self.note_images = {}
        self._note_items = {}
        self.selection_washes = {}
        self.light_labels = {}
        self.darkened_labels = set()
        self.board_ids = []
        self.hovered = None
        self.cursor_mark = None
        self.hbar = ttk.Scrollbar(self, orient="horizontal", command=lambda *args: self.scroll_x(*args, defer=True))
        self.vbar = ttk.Scrollbar(self, orient="vertical", command=lambda *args: self.scroll_y(*args, defer=True))
        self.cv.grid(row=0, column=0, sticky="nsew")
        self.vbar.grid(row=0, column=1, sticky="ns")
        self.hbar.grid(row=1, column=0, sticky="ew")
        self.columnconfigure(0, weight=1)
        self.rowconfigure(0, weight=1)
        self.cv.bind("<Configure>", lambda _: self.request_draw(resize=True))
        self.cv.bind("<Button-1>", self.press)
        self.cv.bind("<Double-Button-1>", self.double)
        self.cv.bind("<B1-Motion>", lambda e: self.pointer_motion(e, True))
        self.cv.bind("<ButtonRelease-1>", self.release)
        self.cv.bind("<Escape>", self.cancel_gesture)
        self.cv.bind("<Button-3>", self.menu)
        self.cv.bind("<MouseWheel>", self.wheel)
        self.cv.bind("<Motion>", lambda e: self.pointer_motion(e, False))
        self.cv.bind("<Leave>", self.pointer_leave)
        self.cursor_id = None
        self.view_button = ttk.Button(self.cv, textvariable=self.key_caption, command=self.open_view_options,
                                      style="Quiet.TButton", padding=(2, 1), cursor="hand2", takefocus=True)
        self.view_button.place(x=1, y=1, width=self.left-2, height=self.ruler-3)
        self.layer_button = ttk.Menubutton(self.cv, textvariable=self.layer_caption, padding=(2, 1),
                                           style="Quiet.TMenubutton", cursor="hand2", takefocus=True)
        self.layer_button.place(x=1, rely=1, y=4-self.lane, width=self.left-2,
                                height=min(self.lane-24, line_height*2+7))
        self.layer_menu = self.paper_menu(self.layer_button)
        self.layer_button.configure(menu=self.layer_menu)
        self.layer_choice = tk.StringVar(self, value=self.layer)
        for name, key in (("力度", "velocity"), ("延音踏板 CC64", "pedal")):
            self.layer_menu.add_radiobutton(label=name, value=key, variable=self.layer_choice,
                                            command=lambda value=key: self.app.set_layer(value))
        self.context_menu = self.paper_menu(self.cv)
        self.bind("<Unmap>", self.on_unmap)
        self.bind("<Destroy>", self.cancel_input_frames, add=True)

    @staticmethod
    def paper_menu(parent):
        return tk.Menu(parent, tearoff=False, bg=PANEL, fg=PAPER, activebackground="#e3e9ec",
                       activeforeground=GREEN, selectcolor=GREEN, relief="flat", bd=0, font=(F, 10))

    @property
    def bottom(self):
        return self.ruler + self.key_area_height

    @property
    def row(self):
        return self.key_area_height / self.key_count

    @property
    def selected(self):
        return self._selected

    @selected.setter
    def selected(self, event):
        self.set_pedal_preview(None)
        self.timeline.end_drag()
        self.timeline.selection = None
        self._selected = event
        self.note_indices = {event[1]} if event and event[0] == "note" else set()
        self.marquee = self.drag = None

    def select_notes(self, indices, focus=None):
        indices = set(indices)
        self.selected = ("note", focus if focus in indices else min(indices)) if indices else None
        self.note_indices = indices

    def open_view_options(self):
        if self.view_popup is not None:
            self.close_view_options()
            return
        popup = self.view_popup = tk.Toplevel(self, bg=EDGE, padx=1, pady=1)
        popup.withdraw()
        popup.transient(self.winfo_toplevel())
        popup.overrideredirect(True)
        panel = tk.Frame(popup, bg=PANEL, padx=12, pady=9)
        panel.pack()
        label(panel, f"可见琴键（1–{PIANO_KEYS}）", fg=MUTED, size=9).grid(row=0, column=0, sticky="w", padx=(0, 12))
        picker = self.key_count_picker = ttk.Combobox(panel, width=7, justify="center",
                                                      values=self.key_counts, font=(MONO, 10))
        picker.set(str(self.key_count))
        picker.grid(row=0, column=1, columnspan=3, sticky="ew")
        label(panel, "时间缩放", fg=MUTED, size=9).grid(row=1, column=0, sticky="w", pady=(5, 0))
        for col, sign, factor in ((1, "−", .8), (3, "＋", 1.25)):
            step = button(panel, sign, lambda f=factor: self.zoom(f), look="Glass")
            step.configure(padding=(6, 3), width=2)
            step.grid(row=1, column=col, pady=(5, 0))
        label(panel, textvariable=self.zoom_caption, size=9, width=5).grid(row=1, column=2, pady=(5, 0))

        def commit(event):
            try:
                count = int(picker.get())
            except ValueError:
                count = self.key_count
            if count != self.key_count:
                self.set_key_count(count)
            picker.set(str(self.key_count))
            if event.type == tk.EventType.KeyPress:
                self.close_view_options()
                return "break"

        def outside(event):
            dx, dy = event.x_root-popup.winfo_rootx(), event.y_root-popup.winfo_rooty()
            if not (0 <= dx < popup.winfo_width() and 0 <= dy < popup.winfo_height()):
                commit(event)
                self.close_view_options()
                return "break"

        picker.bind("<<ComboboxSelected>>", commit)
        picker.bind("<Return>", commit)
        picker.bind("<FocusOut>", commit)
        popup.bind("<ButtonPress-1>", outside)
        popup.bind("<Escape>", lambda _: self.close_view_options())
        popup.update_idletasks()
        anchor = self.view_button
        host = self.winfo_toplevel()
        x = min(anchor.winfo_rootx(), host.winfo_rootx() + host.winfo_width() - popup.winfo_reqwidth())
        y = anchor.winfo_rooty() + anchor.winfo_height()
        if y + popup.winfo_reqheight() > host.winfo_rooty() + host.winfo_height():
            y = anchor.winfo_rooty() - popup.winfo_reqheight()
        popup.geometry(f"+{x}+{y}")
        popup.deiconify()
        popup.grab_set()
        picker.focus_set()
        picker.selection_range(0, "end")

    def close_view_options(self):
        popup, self.view_popup = self.view_popup, None
        if popup is not None:
            dismiss_workspace_popup(popup, self.cv)

    def set_key_count(self, count, anchor_y=None, *, defer=False):
        count = max(1, min(PIANO_KEYS, count))
        previous = self.key_count
        if count == 88:
            self.high = HIGH_PITCH  # A0–C8 on a standard concert grand.
        elif anchor_y is not None and self.ruler <= anchor_y < self.bottom:
            index = ((int(anchor_y) - self.ruler + 1) * count - 1) // self.key_area_height
            self.high = self.pitch(anchor_y) + index
        elif self.selected and self.selected[0] == "note" and self.selected[1] < len(self.app.doc.notes):
            pitch = self.app.doc.notes[self.selected[1]].pitch
            fraction = (self.high - pitch + .5) / previous
            self.high = pitch + max(0, min(count - 1, int(fraction * count)))
        else:
            self.high += round((count - previous) / 2)
        self.key_count = count
        self.high = max(LOW_PITCH + count - 1, min(HIGH_PITCH, self.high))
        self.key_caption.set(f"{count} 键 ▾")
        self.request_draw(defer)

    def step_key_count(self, delta):
        self.set_key_count(self.key_count + delta)

    @property
    def span(self):
        return max(1., (self.cv.winfo_width() - self.left) / self.px)

    def extent(self):
        return max(20., self.app.doc.duration + 2., self.position + 2., self.span)

    def x(self, sec):
        return self.left + (sec - self.x0) * self.px

    def sec(self, x):
        return max(0., self.x0 + (x - self.left) / self.px)

    def y(self, pitch):
        return self.ruler + (self.high - pitch) * self.key_area_height // self.key_count

    def pitch(self, y):
        # Invert the integer pixel boundaries in y(), including the first pixel of each row.
        index = ((int(y) - self.ruler + 1) * self.key_count - 1) // self.key_area_height
        return max(LOW_PITCH, min(HIGH_PITCH, self.high - index))

    def keyboard_pitch(self, x, y):
        pitch = self.pitch(y)
        if pitch % 12 in (1, 3, 6, 8, 10):
            top = self.y(pitch)
            height = self.y(pitch-1) - top
            if x > black_cap_end(self.left) or not black_cap_row(y-top, height):
                # The visible ivory behind a black cap belongs to its white neighbours.
                return pitch + (1 if y-top < height // 2 else -1)
        return pitch

    def cc_value(self, y):
        return max(0, min(127, round((self.cv.winfo_height() - 9 - y) * 127 / (self.lane - 18))))

    def cc_y(self, value):
        return self.cv.winfo_height() - 9 - value / 127 * (self.lane - 18)

    def scroll_x(self, cmd, a, b=None, *, defer=False):
        self.x0 = float(a) * self.extent() if cmd == "moveto" else self.x0 + int(a) * (self.span * .8 if b == "pages" else .5)
        self.x0 = max(0., min(max(0., self.extent() - self.span), self.x0))
        self.request_draw(defer)

    def scroll_y(self, cmd, a, b=None, *, defer=False):
        page = max(1, self.key_count - 1)
        self.high = (HIGH_PITCH - round(float(a) * PIANO_KEYS) if cmd == "moveto"
                     else self.high - int(a) * (page if b == "pages" else 2))
        self.high = max(LOW_PITCH + self.key_count - 1, min(HIGH_PITCH, self.high))
        self.request_draw(defer)

    def zoom(self, factor, anchor=None, *, defer=False):
        anchor = self.left + (self.cv.winfo_width() - self.left) / 2 if anchor is None else max(self.left, anchor)
        when = self.sec(anchor)
        self.px = min(640., max(8., self.px * factor))
        self.zoom_caption.set(f"{round(self.px / 96. * 100)}%")
        self.x0 = when - (anchor - self.left) / self.px
        self.x0 = max(0., min(max(0., self.extent() - self.span), self.x0))
        self.request_draw(defer)

    def wheel(self, e):
        direction = 1 if e.delta > 0 else -1
        if e.state & 4 and e.state & 1:
            if direction > 0:
                count = next((n for n in reversed(self.key_counts) if n < self.key_count), 1)
            else:
                count = next((n for n in self.key_counts if n > self.key_count), PIANO_KEYS)
            self.set_key_count(count, e.y, defer=True)
        elif e.state & 4:
            self.zoom(1.25 ** direction, e.x, defer=True)
        elif e.state & 1:
            self.scroll_x("scroll", -direction, "units", defer=True)
        else:
            self.scroll_y("scroll", -direction, "units", defer=True)
        return "break"

    def focus_document(self):
        self.x0 = 0.
        notes = self.app.doc.notes
        pitches = sorted(n.pitch for n in notes if LOW_PITCH <= n.pitch <= HIGH_PITCH)
        center = pitches[len(pitches) // 2] if pitches else 60
        self.high = HIGH_PITCH if self.key_count == 88 else center + self.key_count // 2
        self.position = 0.
        self.selected = self.drag = None
        self.draw()

    @staticmethod
    def note_box(x1, x2, y1, y2):
        inset = min(2, max(0, (y2 - y1 - 2) // 2))
        return math.floor(x1), y1 + inset, math.ceil(x2), y2 - inset

    def mark_note(self, box, ink, tag):
        x1, y1, right, bottom = box
        x2, y2 = right - 1, bottom - 1
        if y2 <= y1 + 2 or x2 <= x1 + 2:
            self.cv.create_rectangle(x1, y1, right, bottom, fill=ink, outline="", tags=tag)
            return
        self.cv.create_polygon(x1+1, y1, x2-1, y1, x2, y1+1, x2, y2-1,
                               x2-1, y2, x1+1, y2, x1, y2-1, x1, y1+1,
                               fill="", outline=ink, tags=tag)

    @property
    def frame_ms(self):
        return self.app.display_profile.frame_ms

    def request_draw(self, defer=True, resize=False):
        if not defer:
            self.draw()
        elif self._view_job is None:
            self._view_job = (self.after_idle(self.draw) if resize else self.after(self.frame_ms, self.draw))

    def flush_view(self):
        if self._view_job is not None:
            self.draw()

    def pointer_motion(self, e, dragging):
        # Only the newest preview matters. The release processes its own exact
        # coordinates and never waits for this display timer.
        self._pointer_event = (e, dragging)
        if self._pointer_job is None:
            remaining = self.frame_ms - (time.perf_counter() - self._pointer_time) * 1000
            if remaining > 0:
                self._pointer_job = self.after(math.ceil(remaining), self.paint_pointer)
            else:
                self.paint_pointer()

    def paint_pointer(self):
        event, self._pointer_event = self._pointer_event, None
        self._pointer_job = None
        if event:
            self._pointer_time = time.perf_counter()
            e, dragging = event
            if dragging:
                self.motion(e)
            else:
                self.hover(e)

    def cancel_pointer(self):
        if self._pointer_job is not None:
            self.after_cancel(self._pointer_job)
        self._pointer_event = self._pointer_job = None
        self._pointer_time = 0.

    def cancel_input_frames(self, _=None):
        self.cancel_pointer()
        if self._view_job is not None:
            self.after_cancel(self._view_job)
            self._view_job = None

    def pointer_leave(self, e):
        if self._pointer_event and not self._pointer_event[1]:
            self.cancel_pointer()
        self.leave(e)

    def draw_note(self, idx, note, x1, x2, y1, y2, material, simple, retained, entering, shift):
        box = self.note_box(x1, x2, y1, y2)
        left, top, right, bottom = box
        width = right - left
        old = retained.pop(idx, None)
        if old is None or old[2] != width:
            image = self.surface.note_image(width, bottom-top, note.pitch, note.velocity, material, simple)
            self.note_images[idx] = image
        if old is None:
            item = self.cv.create_image(left, top, image=image, anchor="nw", tags="printed_note")
            if retained:
                entering.append(item)
        else:
            item, old_left, old_width = old
            # Correct clipping and subpixel rounding from the absolute note box.
            if old_left + shift != left:
                self.cv.coords(item, left, top)
            if old_width != width:
                self.cv.itemconfigure(item, image=image)
            # Notes entering on the left must stay below later, overlapping strikes.
            for new in entering:
                self.cv.tag_lower(new, item)
            entering.clear()
        self._note_items[idx] = item, left, width
        if right-left > 39 and y2-y1 >= 14:
            # Choose a readable ink on both the pale and the denser pigments.
            base = material[0]
            r, g, b = (int(base[i:i+2], 16) for i in (1, 3, 5))
            text_ink = "#302820" if 299*r + 587*g + 114*b >= 143000 else "#fffbef"
            label = self.cv.create_text(left+5, (y1+y2)/2, text=keyname(note.pitch), anchor="w",
                                        fill=text_ink, font=(MONO, 8), tags="note_label")
            if text_ink == "#fffbef":
                self.light_labels[idx] = label

    def draw(self):
        if self._view_job is not None:
            self.after_cancel(self._view_job)
            self._view_job = None
        self.high = max(LOW_PITCH + self.key_count - 1, min(HIGH_PITCH, self.high))
        if self.app.recording or not self.winfo_ismapped():
            return
        cv, w, h = self.cv, self.cv.winfo_width(), self.cv.winfo_height()
        if w <= max(100, self.left) or h <= self.ruler + self.lane:
            return
        self.key_area_height = h - self.ruler - self.lane
        if self.layer_choice.get() != self.layer:
            self.layer_choice.set(self.layer)
        caption = "力度 ▾" if self.layer == "velocity" else "延音踏板\nCC64 ▾"
        if self.layer_caption.get() != caption:
            self.layer_caption.set(caption)
        self.x0 = max(0., min(max(0., self.extent() - self.span), self.x0))
        doc = self.app.doc
        simple = not self.app.display_profile.textured_notes
        view = (weakref.ref(doc), doc.revision, self.high, self.key_count, self.px, simple)
        viewport = (view, w, h, self.layer, self.x0)
        if self._viewport == viewport:
            self.draw_selection()
            self.set_position(self.position, False)
            self.timeline.draw()
            return
        # Only a short horizontal pan of the same revision can reuse note bodies.
        # Rebuild hit boxes, labels, controller lane and overlays from the new view.
        retained, entering, shift = {}, [], 0
        if (self._note_items and self._viewport and self._viewport[:-1] == viewport[:-1]
                and abs(self._viewport[-1] - self.x0) < self.span / 2):
            shift = round((self._viewport[-1] - self.x0) * self.px)
            retained, self._note_items = self._note_items, {}
            cv.delete("!board&&!printed_note")
            cv.move("printed_note", shift, 0)
        else:
            cv.delete("!board")
            self._note_items.clear()
            self.note_images.clear()
        self._viewport = viewport
        self.cursor_id = self.cursor_mark = self.hovered = None
        self.light_labels.clear()
        self.darkened_labels.clear()
        self.hits.clear()
        self.points.clear()
        self._pedal_dots.clear()
        self._pedal_dots_for = -1
        previous = self.surface.image
        board = self.surface.render(w, self.key_area_height, self.left, self.high, self.key_count)
        if board is not previous:
            for item in self.board_ids[len(board):]:
                cv.delete(item)
            del self.board_ids[len(board):]
            for row, (y, strip) in enumerate(board):
                if row == len(self.board_ids):
                    self.board_ids.append(cv.create_image(0, self.ruler+y, anchor="nw", image=strip, tags="board"))
                else:
                    item = self.board_ids[row]
                    if previous[row][0] != y:
                        cv.coords(item, 0, self.ruler+y)
                    if previous[row][1] is not strip:
                        cv.itemconfigure(item, image=strip)
        self.surface.draw_watermark()
        for k in range(self.high, self.high - self.key_count, -1):
            if k % 12 == 0:
                y, y2 = self.y(k), self.y(k - 1)
                mid = max(self.ruler + 6, min(self.bottom - 6, (y + y2) / 2))
                cv.create_text(self.left - 6, mid, text=keyname(k), fill="#534e45", anchor="e",
                               font=(MONO, 8 if self.row < 12 else 9))
                cv.create_line(self.left, y2 - 1, w, y2 - 1, fill="#d7d2c6")
        cv.create_rectangle(0, self.bottom, w, h, fill="#f4f1e9", outline="")
        cv.create_rectangle(0, 0, w, self.ruler, fill="#f1eee6", outline="")
        cv.create_line(0, self.ruler - 1, w, self.ruler - 1, fill="#dbd7cd")
        secstep = next(step for step in (.25, .5, 1, 2, 5, 10, 30, 60, 120) if step * self.px >= 70)
        sub = secstep / (4 if secstep * self.px >= 100 else 2)
        i = max(0, math.ceil(self.x0 / sub))
        while (x := self.x(i * sub)) <= w:
            major = abs((i * sub / secstep) % 1) < .001
            cv.create_line(x, self.ruler, x, h, fill="#dcd8cf" if major else "#e7e3da")
            cv.create_line(x, self.ruler - (6 if major else 3), x, self.ruler - 1,
                           fill="#aaa69a" if major else "#cfc9bc")
            if major:
                t = i * sub
                stamp = f"{int(t) // 60}:{int(t) % 60:02d}" if t.is_integer() else f"{t:g}s"
                cv.create_text(x + 6, self.ruler / 2 - 1, text=stamp, fill="#635f55", anchor="w", font=(MONO, 9))
            i += 1
        cv.create_line(0, self.bottom, w, self.bottom, fill="#d1ccbf")
        cv.create_line(0, self.bottom + 1, w, self.bottom + 1, fill="#fffaf2")
        cv.create_line(self.left, self.cc_y(0), w, self.cc_y(0), fill="#dcd8cf")
        grid_top = cv.create_text(self.left / 2, h - 12, text="1–127" if self.layer == "velocity" else "0–127",
                                  fill="#777166", font=(MONO, 8))
        notes = self.app.doc.notes
        if self._index_doc != view[:2]:
            self._index_doc = view[:2]
            # A prefix maximum includes long notes that began before the left
            # edge. Positions and CC events are already sorted by Document.
            self._starts = [n.start for n in notes]
            self._ends = list(accumulate((n.end for n in notes), max))
            self._pedal_times = [p.time for p in doc.pedals]
        right_time = self.x0 + self.span
        for idx in range(bisect_left(self._ends, self.x0), bisect_right(self._starts, right_time)):
            note = notes[idx]
            end = self.position if note.end is None else note.end
            if end < self.x0 or not LOW_PITCH <= note.pitch <= HIGH_PITCH:
                continue
            x1, x2, y = self.x(note.start), self.x(end), self.y(note.pitch)
            material = note_material(note.pitch, note.velocity)
            if self.high - self.key_count < note.pitch <= self.high:
                a, b = max(self.left, x1), min(w, max(x1 + 3, x2))
                y2 = self.y(note.pitch - 1)
                if a < b and y2 > y:
                    self.draw_note(idx, note, a, b, y, y2, material, simple, retained, entering, shift)
                    self.hits.append((idx, a, b, y, x2))
            if self.layer == "velocity" and self.left <= x1 < w:
                vy = self.cc_y(note.velocity)
                cv.create_line(x1, h - 8, x1, vy, fill=material[0], width=2)
                r = 2.5
                cv.create_oval(x1-r, vy-r, x1+r, vy+r, fill=material[0],
                               outline=material[2], tags=f"point-{idx}")
                self.points.append((idx, x1, vy))
        for idx, (item, _, _) in retained.items():
            cv.delete(item)
            del self.note_images[idx]
        # Keep note labels above all overlapping note bodies.
        cv.tag_raise("printed_note", grid_top)
        if self.layer == "pedal":
            pedals = doc.pedals
            first = bisect_left(self._pedal_times, self.x0)
            for idx in range(first, bisect_right(self._pedal_times, right_time)):
                pedal = pedals[idx]
                self.points.append((idx, self.x(pedal.time), self.cc_y(pedal.value)))
            cv.create_polygon(0, 0, 0, 0, 0, 0, fill="#e6ddca", outline="", tags="pedal_fill")
            cv.create_line(0, 0, 0, 0, fill="#968465", width=1.5, tags="pedal_curve")
            self.draw_pedal_curve()
        if not notes and not self.app.recording and not self.app.doc.pedals:
            cv.create_text((self.left + w) / 2, (self.ruler + self.bottom) / 2,
                           text="双击网格写入第一个音", fill="#6d6a62",
                           font=(F, 10))
        self.draw_selection()
        self.set_position(self.position, False)
        self.timeline.draw()
        ex = self.extent()
        self.hbar.set(self.x0 / ex, min(1., (self.x0 + self.span) / ex))
        first_row = HIGH_PITCH - self.high
        self.vbar.set(first_row / PIANO_KEYS, (first_row + self.key_count) / PIANO_KEYS)

    def draw_pedal_curve(self):
        doc, points = self.app.doc, self.points
        previous = bisect_left(self._pedal_times, self.x0) - 1
        initial = doc.pedals[previous].value if previous >= 0 else 0
        if self.pedal_preview is not None:
            idx = self.selected[1]
            when, value = self.pedal_preview
            slot = doc.pedal_insert_position(idx, when)
            # The event can cross the viewport edge or another event at the same time.
            if previous == idx:
                previous -= 1
                initial = doc.pedals[previous].value if previous >= 0 else 0
            points = [p for p in points if p[0] != idx]
            if when < self.x0 and slot > previous:
                initial = value
            elif self.x0 <= when <= self.x0 + self.span:
                offset = bisect_left(points, slot, key=lambda p: p[0])
                points.insert(offset, (idx, self.x(when), self.cc_y(value)))
        y = self.cc_y(initial)
        path = [self.left, y]
        for _, x, next_y in points:
            path.extend((x, y, x, next_y))
            y = next_y
        w, floor = self.cv.winfo_width(), self.cc_y(0)
        path.extend((w, y))
        self.cv.coords("pedal_curve", *path)
        self.cv.coords("pedal_fill", *path, w, floor, self.left, floor)

    def draw_pedal_dots(self):
        # The selected handle moves independently. Sample the stationary handles
        # once per selection so a nearby point stays visible when it moves away.
        selected = self.selected[1] if self.selected and self.selected[0] == "pedal" else None
        if self._pedal_dots_for == selected:
            return
        self._pedal_dots_for = selected
        visible = set()
        dot_x, dot_y = -20, -20
        for idx, x, y in self.points:
            if idx == selected or (x - dot_x < 8 and abs(y - dot_y) < 7):
                continue
            dot_x, dot_y = x, y
            visible.add(idx)
            if idx not in self._pedal_dots:
                self.cv.create_oval(x-2.5, y-2.5, x+2.5, y+2.5, fill="#fffaf0",
                                    outline="#887653", tags=f"point-{idx}")
        for idx in self._pedal_dots - visible:
            self.cv.delete(f"point-{idx}")
        self._pedal_dots = visible

    def draw_selected_pedal(self):
        idx = self.selected[1]
        point = self.app.doc.pedals[idx]
        when, value = self.pedal_preview or (point.time, point.value)
        x, y = self.x(when), self.cc_y(value)
        if not self.left <= x <= self.cv.winfo_width():
            self.cv.delete("selected_point")
            return
        bounds = (x-3.5, y-3.5, x+3.5, y+3.5)
        if self.cv.find_withtag("selected_point"):
            self.cv.coords("selected_point", *bounds)
        else:
            self.cv.create_oval(*bounds, fill=self.select_ink, outline=self.select_ink, tags="selected_point")

    def set_pedal_preview(self, values):
        if self.pedal_preview == values:
            return
        self.pedal_preview = values
        doc = self.app.doc
        if self.layer != "pedal" or self._index_doc != (weakref.ref(doc), doc.revision):
            return  # A document or layer change rebuilds the lane in draw().
        self.draw_pedal_curve()
        self.draw_selected_pedal()
        point = doc.pedals[self.selected[1]]
        when, value = values or (point.time, point.value)
        self.app.entries[0][2].set(f"{when:.5f}")
        self.app.entries[-1][2].set(value)

    def draw_selection(self):
        cv = self.cv
        cv.delete("selected_note", "selected_point")
        if self.layer == "pedal":
            self.draw_pedal_dots()
        darken = self.note_indices.intersection(self.light_labels)
        for idx in self.darkened_labels - darken:
            cv.itemconfigure(self.light_labels[idx], fill="#fffbef")
        for idx in darken - self.darkened_labels:
            cv.itemconfigure(self.light_labels[idx], fill="#302820")
        self.darkened_labels = darken
        if not self.selected:
            self.selection_washes.clear()
            return
        notes = self.app.doc.notes
        visible_washes = {}
        for idx, a, b, y, _ in self.hits:
            if idx in self.note_indices:
                left, top, right, bottom = self.note_box(a, b, y, self.y(notes[idx].pitch - 1))
                size = right-left, bottom-top
                wash = self.selection_washes.get(size)
                if wash is None:
                    wash = self.selection_washes[size] = self.surface.selection_wash(*size)
                visible_washes[size] = wash
                cv.create_image(left, top, image=wash, anchor="nw", tags="selected_note")
        self.selection_washes = visible_washes
        cv.tag_raise("note_label")
        if self.layer == "pedal" and self.selected[0] == "pedal":
            self.draw_selected_pedal()
        elif self.layer == "velocity":
            for idx, x, y in self.points:
                if idx not in self.note_indices:
                    continue
                cv.create_line(x, cv.winfo_height()-8, x, y, fill=self.select_ink, width=2, tags="selected_point")
                fill = note_material(notes[idx].pitch, notes[idx].velocity)[0]
                cv.create_oval(x-3.5, y-3.5, x+3.5, y+3.5, fill=fill, outline=self.select_ink, tags="selected_point")
        cv.tag_raise("playhead")

    def set_position(self, pos, follow):
        self.position = pos
        if follow and not self.timeline.drag and (pos < self.x0 or pos > self.x0 + self.span * .96):
            self.x0 = max(0., pos - self.span * .12)
            self.draw()
            return
        x = round(self.x(pos))
        visible = self.left <= x <= self.cv.winfo_width()
        pixel = x if visible else None
        if self.cursor_id is None:
            self.cursor_id = self.cv.create_line(0, 0, 0, 0, fill=self.select_ink, tags="playhead")
            self.cursor_mark = self.cv.create_polygon(0, 0, 0, 0, 0, 0, fill=self.select_ink,
                                                      outline="", tags="playhead")
            self.cv.itemconfigure("playhead", state="normal" if visible else "hidden")
        elif self._cursor_pixel == pixel:
            return
        elif pixel is None or self._cursor_pixel is None:
            self.cv.itemconfigure("playhead", state="normal" if visible else "hidden")
        self._cursor_pixel = pixel
        if visible:
            self.cv.coords(self.cursor_id, x, self.ruler - 1, x, self.cv.winfo_height())
            w, top = self.head_width, self.ruler - self.head_height
            self.cv.coords(self.cursor_mark, x-w, top, x+w, top, x+w, self.ruler-w,
                           x, self.ruler, x-w, self.ruler-w)

    def target(self, e):
        if e.x >= self.left and self.ruler <= e.y < self.bottom:
            row_top = self.y(self.pitch(e.y))
            for idx, a, b, y, tail in reversed(self.hits):
                if a - 1 <= e.x <= b + 1 and y == row_top:
                    return "note", idx, "length" if abs(e.x - tail) < min(7, max(2, (b - a) / 3)) else "move"
        if e.x >= self.left and e.y >= self.bottom:
            close = (p for p in self.points if abs(p[1] - e.x) <= 6 and
                     (abs(e.y - p[2]) <= 8 or self.layer == "velocity"))
            point = min(close, key=lambda p: abs(p[1] - e.x) + abs(p[2] - e.y), default=None)
            if point:
                return ("pedal", point[0], "pedal") if self.layer == "pedal" else ("note", point[0], "velocity")
        return None

    def leave(self, _=None):
        if self.hovered:
            if self.hovered[0] == "time":
                self.timeline.hide_hint()
            self.cv.delete("roll_hover")
            self.hovered = None
        self.cv.configure(cursor="")

    def hover(self, e):
        if self.timeline.drag:
            return
        shift = getattr(e, "state", 0) & 1
        if e.x >= self.left and (e.y < self.ruler or (shift and e.y < self.bottom)) and self.timeline.enabled():
            mode = self.timeline.handle(e)
            if self.hovered == ("time", mode):
                return
            self.leave()
            self.hovered = ("time", mode)
            self.timeline.hint(e.x, mode)
            self.cv.configure(cursor={"start": "sb_h_double_arrow", "end": "sb_h_double_arrow",
                                      "seek": "hand2", "range": "crosshair"}[mode])
            return
        if self.drag or self.marquee or not self.app.editable:
            return
        target = self.target(e)
        if e.x < self.left and self.ruler <= e.y < self.bottom:
            target = ("key", self.keyboard_pitch(e.x, e.y), "key")
        if self.hovered == target:
            return
        self.leave()
        if not target:
            return
        self.hovered = target
        kind, idx, mode = target
        if kind == "key":
            self.cv.configure(cursor="hand2")
            y = (self.y(idx) + self.y(idx - 1)) / 2
            y = min(self.bottom - 7, max(self.ruler + 7, y))
            self.cv.create_rectangle(self.left - 33, y - 7, self.left, y + 7,
                                     fill=self.select_ink, outline="", tags="roll_hover")
            self.cv.create_text(self.left - 3, y, text=keyname(idx), anchor="e", fill="#fbf7ee",
                                font=(MONO, 8), tags="roll_hover")
            return
        if mode in ("velocity", "pedal"):
            if kind == "pedal":
                point = self.app.doc.pedals[idx]
                x, y = self.x(point.time), self.cc_y(point.value)
            else:
                note = self.app.doc.notes[idx]
                x, y = self.x(note.start), self.cc_y(note.velocity)
            fill = "#fffaf0" if kind == "pedal" else note_material(note.pitch, note.velocity)[1]
            self.cv.create_oval(x - 4, y - 4, x + 4, y + 4, fill=fill, outline=self.select_ink,
                                width=2, tags="roll_hover")
        else:
            note = self.app.doc.notes[idx]
            x1 = self.x(note.start)
            x2 = self.x(self.position if note.end is None else note.end)
            box = self.note_box(max(self.left, x1), min(self.cv.winfo_width(), max(x1+3, x2)),
                                self.y(note.pitch), self.y(note.pitch-1))
            if idx not in self.note_indices:
                self.mark_note(box, self.hover_ink, "roll_hover")
        cursor = {"length": "sb_h_double_arrow", "move": "fleur", "velocity": "sb_v_double_arrow", "pedal": "fleur"}
        self.cv.configure(cursor=cursor[mode])

    def press(self, e):
        self.cancel_pointer()
        self.set_pedal_preview(None)
        self.flush_view()
        self.cv.focus_set()
        self.marquee = self.drag = None
        self.cv.delete("marquee", "ghost")
        if e.x >= self.left and 0 <= e.y < self.ruler:
            self.timeline.press(e)
            return
        state = getattr(e, "state", 0)
        if e.x >= self.left and self.ruler <= e.y < self.bottom and state & 1:
            hit = self.target(e)
            self.leave()
            self.timeline.press(e, note=hit[1] if hit else None)
            return
        if not self.app.editable:
            return
        if 0 <= e.x < self.left and self.ruler <= e.y < self.bottom:
            pitch, start = self.keyboard_pitch(e.x, e.y), self.app.cursor
            self.app.change(lambda: self.app.doc.add_note(start, start + .5, pitch, 80), "note")
            return
        if self.timeline.selection:
            self.timeline.selection = None
            self.timeline.draw()
            self.app.selection_changed()
        target = self.target(e)
        extend = bool(state & 4)  # Ctrl adds notes; Shift drags select time.
        if not target and e.x >= self.left and self.ruler <= e.y < self.bottom:
            self.drag = None
            self.leave()
            self.marquee = (e.x, e.y, self.note_indices.copy() if extend else set())
            return
        if target and target[0] == "note" and extend:
            self.select_notes(self.note_indices ^ {target[1]}, target[1])
            self.app.selection_changed()
            self.draw()
            return
        if target and target[0] == "note" and target[1] in self.note_indices:
            self._selected = target[:2]
        else:
            self.selected = target[:2] if target else None
        self.drag = (target, e.x, e.y) if target else None
        if target and target[0] == "pedal":
            self.leave()
        self.app.selection_changed()
        self.draw()

    def double(self, e):
        self.cancel_pointer()
        self.flush_view()
        self.marquee = None
        self.cv.delete("marquee")
        if 0 <= e.x < self.left and self.ruler <= e.y < self.bottom:
            # Adjacent small keys can fall within Tk's double-click tolerance.
            note = self.app.doc.notes[self.selected[1]] if self.selected and self.selected[0] == "note" else None
            if not note or note.pitch != self.keyboard_pitch(e.x, e.y) or note.start != self.app.cursor:
                self.press(e)
            return
        if getattr(e, "state", 0) & (1 | 4):
            self.press(e)
            return
        if e.x >= self.left and 0 <= e.y < self.ruler:
            self.timeline.press(e, double=True)
            return
        target = self.target(e)
        if self.app.editable and target and target[0] == "note" and target[2] != "velocity":
            self.press(e)
            return
        if not self.app.editable or e.x < self.left or target:
            return
        self.drag = None
        insertion = self.insertion_at(e)
        if insertion:
            insertion[1]()

    def insertion_at(self, e):
        # The inspector can resize the roll while a context menu is open.
        # Capture the musical position at the original click.
        if e.x < self.left or e.y < self.ruler:
            return None
        t = self.sec(e.x)
        if e.y < self.bottom:
            pitch = self.pitch(e.y)
            def insert_note():
                self.app.change(lambda: self.app.doc.add_note(t, t + .25, pitch, 80), "note")
            return "添加音符", insert_note
        if self.layer == "pedal":
            value = self.cc_value(e.y)
            def insert_pedal():
                self.app.change(lambda: self.app.doc.add_pedal(t, value), "pedal")
            return "添加踏板点", insert_pedal
        return None

    def drag_values(self, target, sx, sy, e):
        kind, idx, mode = target
        dx = (e.x - sx) / self.px
        if kind == "pedal":
            return max(0., self.app.doc.pedals[idx].time + dx), self.cc_value(e.y)
        note = self.app.doc.notes[idx]
        start, end, pitch, velocity = note.start, note.end, note.pitch, note.velocity
        if mode == "move":
            start = max(0., start + dx)
            end = start + note.end - note.start
            pitch = max(LOW_PITCH, min(HIGH_PITCH, pitch - round((e.y - sy) / self.row)))
        elif mode == "length":
            end = max(start + .005, end + dx)
        else:
            velocity = max(1, self.cc_value(e.y))
        return start, end, pitch, velocity

    def note_edits(self, *, seconds=0., steps=0, velocity=0, length=0.):
        """Apply a shared offset, keeping the group's timing and intervals intact at the limits."""
        notes = [(idx, self.app.doc.notes[idx]) for idx in sorted(self.note_indices)]
        seconds = max(seconds, -min(n.start for _, n in notes))
        if steps:
            steps = max(LOW_PITCH-min(n.pitch for _, n in notes),
                        min(steps, HIGH_PITCH-max(n.pitch for _, n in notes)))
        if velocity:
            velocity = max(1-min(n.velocity for _, n in notes), min(velocity, 127-max(n.velocity for _, n in notes)))
        if length < 0:
            length = max(length, min(0., .005-min(n.end-n.start for _, n in notes)))
        return [(idx, n.start + seconds, n.end + seconds + length, n.pitch + steps, n.velocity + velocity)
                for idx, n in notes]

    def group_drag_edits(self, target, sx, sy, e):
        dx = (e.x-sx) / self.px
        if target[2] == "length":
            return self.note_edits(length=dx)
        if target[2] == "velocity":
            return self.note_edits(velocity=self.cc_value(e.y)-self.app.doc.notes[target[1]].velocity)
        return self.note_edits(seconds=dx, steps=-round((e.y-sy) / self.row))

    def marquee_bounds(self, e):
        sx, sy, _ = self.marquee
        x = max(self.left, min(self.cv.winfo_width(), e.x))
        y = max(self.ruler, min(self.bottom, e.y))
        return min(sx,x), min(sy,y), max(sx,x), max(sy,y)

    def cancel_gesture(self, _=None):
        self.cancel_pointer()
        if self.timeline.drag:
            return self.timeline.cancel()
        if self.marquee or self.drag:
            velocity_preview = self.drag and self.drag[0][2] == "velocity" and len(self.note_indices) > 1
            self.set_pedal_preview(None)
            self.marquee = self.drag = None
            self.cv.delete("marquee", "ghost")
            if velocity_preview:
                self.app.selection_changed()
            return "break"

    def on_unmap(self, _):
        self.timeline.hide_hint()
        self.cancel_gesture()
        self.cancel_input_frames()
        self.close_view_options()

    def motion(self, e):
        if self.timeline.drag:
            self.timeline.motion(e.x)
            return
        if self.marquee and self.app.editable:
            bounds = self.marquee_bounds(e)
            if self.cv.find_withtag("marquee"):
                self.cv.coords("marquee", *bounds)
            else:
                self.cv.create_rectangle(*bounds, fill="#c8b899", stipple="gray12", outline=self.hover_ink,
                                         dash=(4, 2), tags="marquee")
            return
        if not self.drag or not self.app.editable:
            return
        target, sx, sy = self.drag
        if target[0] == "pedal":
            values = self.drag_values(target, sx, sy, e) if abs(e.x-sx) + abs(e.y-sy) >= 3 else None
            self.set_pedal_preview(values)
            return
        self.cv.delete("ghost")
        previews = (self.group_drag_edits(target, sx, sy, e) if len(self.note_indices) > 1
                    else [(target[1], *self.drag_values(target, sx, sy, e))])
        if target[2] == "velocity" and len(previews) > 1:
            idx = previews[0][0]
            offset = previews[0][-1] - self.app.doc.notes[idx].velocity
            self.app.entries[-1][2].set(velocity_text(self.app.group_velocity + offset))
        right = self.cv.winfo_width()
        for _, start, end, pitch, velocity in previews:
            x = self.x(start)
            if target[2] == "velocity":
                if self.left <= x < right:
                    y = self.cc_y(velocity)
                    self.cv.create_oval(x-4, y-4, x+4, y+4, fill="#fffaf0", outline=self.select_ink,
                                        width=2, tags="ghost")
            elif self.high - self.key_count < pitch <= self.high and x < right and self.x(end) > self.left:
                self.cv.create_rectangle(max(self.left,x), self.y(pitch), min(right,self.x(end)), self.y(pitch-1),
                                         outline=self.select_ink, width=2, dash=(4, 2), tags="ghost")

    def release(self, e):
        self.cancel_pointer()
        self.flush_view()
        if self.timeline.drag:
            self.timeline.release(e.x)
            return
        if self.marquee:
            sx, sy, indices = self.marquee
            left, top, right, bottom = self.marquee_bounds(e)
            self.marquee = None
            self.cv.delete("marquee")
            if self.app.editable:
                if abs(e.x-sx) + abs(e.y-sy) >= 3:
                    for idx, a, b, y, _ in self.hits:
                        if a <= right and b >= left and y <= bottom and self.y(self.app.doc.notes[idx].pitch-1) > top:
                            indices.add(idx)
                self.select_notes(indices)
                self.app.selection_changed()
                self.draw()
            return
        if not self.drag:
            return
        target, sx, sy = self.drag
        self.drag = None
        self.cv.delete("ghost")
        if not self.app.editable or abs(e.x-sx) + abs(e.y-sy) < 3:
            self.set_pedal_preview(None)
            if self.app.editable and target[0] == "note" and target[2] != "velocity":
                self.app.preview_note(self.app.doc.notes[target[1]])
            if self.app.editable and len(self.note_indices) > 1:
                self.selected = target[:2]
                self.app.selection_changed()
                self.draw()
            return
        if len(self.note_indices) > 1:
            edits = self.group_drag_edits(target, sx, sy, e)
            self.app.change(lambda: self.app.doc.update_notes(edits), "notes")
            return
        values = self.drag_values(target, sx, sy, e)
        kind, idx, _ = target
        if kind == "pedal":
            self.app.change(lambda: self.app.doc.update_pedal(idx, *values), kind)
            self.set_pedal_preview(None)
        else:
            self.app.change(lambda: self.app.doc.update_note(idx, *values), kind)

    def menu(self, e):
        self.cancel_pointer()
        self.flush_view()
        span = self.timeline.selection
        if self.timeline.enabled() and e.x >= self.left and (
                e.y < self.ruler or e.y < self.bottom and span and span[0] <= self.sec(e.x) <= span[1]):
            self.cv.focus_set()
            self.timeline.menu(e)
            return
        if not self.app.editable:
            return
        self.cv.focus_set()
        target = self.target(e)
        insertion = None if target else self.insertion_at(e)
        if target and target[0] == "note" and target[1] in self.note_indices:
            self._selected = target[:2]
        else:
            self.selected = target[:2] if target else None
        self.drag = None
        self.app.selection_changed()
        self.draw()
        menu = self.context_menu
        menu.delete(0, "end")
        menu.add_command(label="撤销", accelerator="Ctrl+Z", command=lambda: self.app.history(False),
                         state="normal" if self.app.doc.can_undo else "disabled")
        menu.add_command(label="重做", accelerator="Ctrl+Y", command=lambda: self.app.history(True),
                         state="normal" if self.app.doc.can_redo else "disabled")
        if self.selected:
            menu.add_separator()
            name = "删除踏板点" if self.selected[0] == "pedal" else "删除音符"
            menu.add_command(label=name, image=getattr(self.app, "delete_icon", None), compound="none",
                             accelerator="Delete", command=self.app.remove)
        elif insertion:
            menu.add_separator()
            menu.add_command(label=insertion[0], command=insertion[1])
        try:
            menu.tk_popup(e.x_root, e.y_root)
        finally:
            menu.grab_release()


class Studio:
    def __init__(self, root, backend=None, *, recovery=None):
        self.root = root
        self.recovery = recovery
        self.draft = self.take_draft = self.snapshot_job = None
        self.recovery_choices = []
        self.restore_context = None
        self.recovery_warning = ""
        self.recovered_document = False
        self.display_preference = preference_path()
        self.display_profile, restore_gpu = load_display(self.display_preference)
        self._refresh_display = None
        self.gpu_notice = ""
        root.title("Una Corda · 钢琴录音室")
        root.configure(bg=BG)
        size_window(root)
        setup_theme(root)
        self.doc = Document()
        self.saved_revision = self.doc.revision
        self.path = None
        self.save_single_track_copy = False
        self.dirty = self.live = self.recording = self.playing = self.rendering = self.busy = False
        self.cursor = 0.
        self.take_cue = 0.
        self.playback_paused = False
        self.play_start = 0.
        self.native_playback = False
        self.play_clock_origin = 0.
        self._transport_pending = False
        self._pause_check = None
        self._play_clock_sampled = self._practice_stamp = 0.
        self._playhead_job = None
        self._playhead_timer = AnimationTimer()
        self.shutdown = False
        self.close_after_prepare = False
        self.monitor_crashed = False
        self.asio = tk.StringVar()
        self.midi = tk.StringVar()
        self.instrument = tk.StringVar()
        self.active_preset = None
        self.active_midi = None
        self.active_audio_profile = None
        self.panel_preset = None
        self.monitor_checked = False
        self.status = tk.StringVar(value="就绪")
        self.device_text = tk.StringVar(value="未开启监听")
        self.play_time = tk.StringVar(value=clock(0))
        self.workspace = "practice"
        self.focus_new_document = True
        self.recorded_document = False
        self.last_midi_dir = None
        self.drop_target = False
        self.render_events = queue.SimpleQueue()
        self.take = []
        self.animation_paused = False
        self.visual_error = False
        self.next_record_stats = self.last_meter = 0.
        self.setup_layout()
        self.show_workspace("practice")
        self.bind_keys()
        self.device_change_pending = False
        root.protocol("WM_DELETE_WINDOW", self.close)
        with self.preparing("正在准备音频宿主…", 1, 2):
            # Win32 needs its first map message before the desktop can present the
            # sheet. All commands are disabled and the audio poll is not running yet.
            root.update()
            if restore_gpu:
                self.set_gpu(True, restoring=True)
            self.backend = backend if backend is not None else AudioService(self.pump_preparation)
            if hasattr(self.backend, "preparation_changed"):
                self.backend.preparation_changed = self.prepare_stage
            if hasattr(self.backend, "set_window"):
                self.backend.set_window(root.winfo_id())
            self.prepare_stage("正在查找钢琴预设与设备…", 2, 2)
            self.discover()
            self.drop_target = install_drop(root, self.drop_files, self.devices_changed)
        root.after_idle(self.start_default_listening)
        root.after(80, self.poll)

    @property
    def editable(self):
        return not (self.recording or self.playing or self.busy or self.rendering)

    def prepare_stage(self, message, step, total):
        self.desk.show_preparation(message, step, total)
        self.root.update_idletasks()

    def pump_preparation(self):
        # All editing and transport commands are gated by busy. The worker owns
        # the native message loop; Tk can repaint, resize and handle WM_CLOSE.
        if self.busy:
            self.root.update()
        return self.busy

    @contextmanager
    def preparing(self, message, step=1, total=1):
        self.busy = True
        try:
            self.refresh()
            self.prepare_stage(message, step, total)
            yield
        finally:
            self.busy = False
            self.desk.show_preparation()
            self.refresh()
            if self.close_after_prepare:
                self.root.after_idle(self.close)

    def setup_layout(self):
        page = tk.Frame(self.root, bg=BG)
        page.pack(fill="both", expand=True)
        self.desk = desk = PaperDesk(page, self.status)
        desk.place(x=0, y=0, relwidth=1, relheight=1)

        self.hint = label(page, bg=FIELD, size=9, fg=PAPER, padx=9, pady=4)
        self.hint_target = None
        self.hint_text = ""
        self.file_header = ttk.Frame(page)
        self.file_btn, self.file_menu = menu_button(self.file_header, "文件 ▾", look="Nav.Quiet")
        self.file_btn.pack(side="right")
        self.doc_name = ttk.Label(self.file_header, font=(F, 10), foreground=PAPER, anchor="e")
        self.add_hint(self.doc_name, lambda: str(self.path) if self.path else self.document_name)
        self.rec_header = ttk.Frame(page)
        self.rec_btn = button(self.rec_header, "●  录制", self.toggle_record, look="Record", width=10)
        self.rec_btn.pack(side="right")
        self.rec_time = ttk.Label(self.rec_header, textvariable=self.play_time,
                                  foreground=RED, font=(MONO, 14))

        self.edit_header = ttk.Frame(page)
        self.edit_back = button(self.edit_header, "‹  返回演奏", self.toggle_workspace, look="Nav.Quiet")
        self.edit_back.pack(side="left")

        self.edit_transport = ttk.Frame(page)
        self.play_icons = self.make_play_icons()
        self.edit_play = self.play_button(self.edit_transport, "回放", self.toggle_transport, look="Nav.Glass")
        self.edit_play.pack(side="left")
        play_clock = ttk.Label(self.edit_transport, textvariable=self.play_time,
                               foreground=PAPER, font=(MONO, 14))
        play_clock.pack(side="left", padx=(8, 0))
        for widget in (self.file_header, self.doc_name, self.rec_header, self.rec_time,
                       self.edit_header, self.edit_transport, play_clock):
            desk.blend_header(widget)
        for widget in (self.file_btn, self.edit_back, self.edit_play):
            desk.blend_header(widget, "play" if widget is self.edit_play else "quiet")

        arrow, disabled_arrow, active_arrow = self.root._paper_arrows
        self.sound_btn = button(page, "", self.sound_settings, look="Nav.Glass", compound="right",
                                image=(arrow, "disabled", disabled_arrow, "active", active_arrow))
        self.view_btn, self.view_menu = menu_button(page, "视图 ▾", look="Nav.Quiet")
        for widget, side in ((self.sound_btn, "w"), (self.view_btn, "e")):
            widget.place(relx=0 if side == "w" else 1, x=16 if side == "w" else -16, rely=1,
                         y=-desk.footer // 2, anchor=side)
        desk.footer_left, desk.footer_right = self.sound_btn, self.view_btn
        self.view_menu.add_command(label="暂停动画", command=self.toggle_animation)
        self.view_menu.add_command(label="快捷键", accelerator="F1", command=self.show_shortcuts)

        body = tk.Frame(page, bg=PANEL)
        body.place(x=21, y=desk.board_top, relwidth=1, width=-42, relheight=1,
                   height=-desk.board_top-desk.footer-3)
        self.record_workspace = tk.Frame(body, bg=PANEL)
        self.waterfall = RecordingWaterfall(self.record_workspace, virtual_key=self.virtual_key)
        self.waterfall.on_animation_error = self.disable_visual
        self.waterfall._plane.on_gpu_lost = self._gpu_lost
        self.waterfall.set_animation_profile(self.display_profile)
        self.waterfall.pack(fill="both", expand=True)
        self.take_strip = tk.Frame(self.record_workspace, bg=PANEL, padx=12, pady=3)
        self.take_info = tk.StringVar(self.root)
        self.take_label = label(self.take_strip, textvariable=self.take_info)
        self.take_label.pack(side="left")
        self.take_play = self.play_button(self.take_strip, "回听", self.audition_take)
        self.take_edit = button(self.take_strip, "编辑", self.toggle_workspace)
        for widget in (self.take_edit, self.take_play):
            widget.pack(side="right", padx=3)
        self.take_progress = TakeProgress(self.take_strip, self.cue_take)
        self.take_progress.pack(side="left", expand=True, fill="x", padx=(12, 8))

        self.edit_workspace = tk.Frame(body, bg=PANEL)
        self.roll = Roll(self.edit_workspace, self)
        self.roll.bind("<Destroy>", lambda _: self._playhead_timer.set_active(False), add="+")
        self.roll.pack(fill="both", expand=True)
        self.inspector_slot = tk.Frame(self.edit_workspace, bg=PANEL)
        self.inspector_slot.pack(side="bottom", fill="x", before=self.roll)
        self.inspector_slot.pack_propagate(False)
        self.summary = label(self.inspector_slot, "", fg=MUTED, anchor="w", padx=12)
        self.range_level = tk.Frame(self.inspector_slot, bg=PANEL, padx=6)
        label(self.range_level, "平均力度", size=9, fg=MUTED).pack(side="left", padx=(0, 4))
        self.range_level_text = tk.StringVar(self.root)
        self.range_entry = tk.Entry(self.range_level, width=6, bd=0, bg=FIELD, fg=PAPER,
                                    insertbackground=PAPER, relief="flat", font=(MONO, 10),
                                    textvariable=self.range_level_text, readonlybackground=FIELD)
        self.range_entry.pack(side="left", ipady=3)
        self.range_entry.bind("<Return>", self.apply_mean_velocity)
        self.add_hint(self.range_entry, lambda: "输入目标平均力度并按回车 · 超出 1–127 的音符取边界值")
        self._summary_index = None
        self.inspector = tk.Frame(self.inspector_slot, bg=PANEL, pady=5, padx=12)
        # Select the closest authored icon size for the detail row and roll menu.
        dpi_size = self.root.winfo_fpixels("12p")
        icon_size, offset = min(((16, 0), (24, 16), (32, 40)), key=lambda tile: abs(tile[0] - dpi_size))
        atlas = tk.PhotoImage(master=self.root, file=Path(__file__).with_name("assets") / "delete.png")
        self.delete_icon = tk.PhotoImage(master=self.root)
        self.root.tk.call(self.delete_icon, "copy", atlas, "-from", offset, 0, offset + icon_size, icon_size)

        def delete_selection(_=None):
            self.remove()
            self.roll.cv.focus_set()
            return "break"

        self.delete_btn = button(self.inspector, "删除所选", delete_selection, look="Quiet", image=self.delete_icon,
                                 compound="image", padding=(6, 3))
        self.delete_btn.pack(side="right")
        self.delete_btn.bind("<Return>", delete_selection)
        self.add_hint(self.delete_btn, "删除所选事件 · Delete")
        self.item_type = label(self.inspector, "", fg=GREEN)
        self.item_type.pack(side="left", padx=(0, 10))
        self.velocity_limits = label(self.inspector, "", fg=MUTED, size=9)
        self.entries = []
        for title, width in (("起点 / 秒", 8), ("时长 / 秒", 8), ("音高", 5), ("力度", 5)):
            group = tk.Frame(self.inspector, bg=PANEL)
            name = label(group, title, size=9, fg=MUTED)
            name.pack(side="left", padx=(0, 4))
            var = tk.StringVar(self.root)
            entry = tk.Entry(group, width=width, bd=0, bg=FIELD, fg=PAPER, insertbackground=PAPER,
                             relief="flat", textvariable=var, font=(MONO, 10))
            entry.pack(side="left", ipady=3)
            entry.bind("<Return>", self.apply_fields)
            self.entries.append((group, name, var, entry))
        # Reserve the tallest possible row, including each entry's six pixels
        # of vertical packing. Hiding the controls then never resizes the roll.
        row_height = max(self.delete_btn.winfo_reqheight(), self.item_type.winfo_reqheight(),
                         *(max(name.winfo_reqheight(), entry.winfo_reqheight() + 6)
                           for _, name, _, entry in self.entries))
        self.inspector_slot.configure(height=row_height + 2 * int(self.inspector.cget("pady")))
        desk.bind("<Configure>", self.fit_header_footer, add=True)

    @property
    def document_name(self):
        return self.path.name if self.path else "未命名录音" if self.recorded_document else "未命名演奏"

    @property
    def has_practice_document(self):
        return self.recorded_document or self.path is not None

    def make_play_icons(self):
        # Render once at the current DPI. Transparent margins keep the paper visible.
        target = self.root.winfo_fpixels("15p")
        size = min((16, 20, 24, 28, 32, 40, 48, 56, 64), key=lambda n: abs(n - target))
        icons = {}
        for glyph in ("play", "pause"):
            states = []
            for state, color in (("normal", PAPER), ("active", GREEN), ("focus", GREEN),
                                 ("pressed", "#202020"), ("disabled", DIM)):
                image = tk.PhotoImage(master=self.root, width=size, height=size)
                if glyph == "play":
                    for y in range(size):
                        extent = .78 - 1.5 * abs((y + .5) / size - .5)
                        if extent > .27:
                            image.put(color, to=(round(.27*size), y, round(extent*size)+1, y+1))
                else:
                    for x in (.25, .56):
                        image.put(color, to=(round(size*x), round(size*.17),
                                             round(size*(x+.19)), round(size*.83)))
                states.append((state, image))
            normal, hover, focus, pressed, disabled = states
            icons[glyph] = (normal[1], *disabled, *pressed, *hover, *focus)
        return icons

    def play_button(self, parent, title, action, *, look="Glass"):
        widget = button(parent, title, action, look=look, compound="none",
                        image=self.play_icons["play"])
        def hint():
            stop = "　Esc 停止" if self.playing or self.playback_paused else ""
            return f"{widget.cget('text')} · 空格{stop}"

        def activate(_):
            widget.invoke()
            return "break"

        self.add_hint(widget, hint)
        widget.bind("<Return>", activate)
        return widget

    def add_hint(self, widget, text):
        def show(_):
            self.hint_target, self.hint_text = widget, text
            self.update_hint()

        def hide(_):
            if self.hint_target is widget:
                self.hint_target = None
                self.hint.place_forget()

        for event in ("<Enter>", "<FocusIn>"):
            widget.bind(event, show, add=True)
        for event in ("<Leave>", "<FocusOut>", "<Unmap>"):
            widget.bind(event, hide, add=True)

    def update_hint(self):
        widget = self.hint_target
        if widget is None or not widget.winfo_viewable():
            self.hint.place_forget()
            return
        page = self.hint.master
        self.hint.configure(text=self.hint_text() if callable(self.hint_text) else self.hint_text,
                            wraplength=max(200, page.winfo_width() - 32))
        x = widget.winfo_rootx() - page.winfo_rootx() + widget.winfo_width() // 2
        x = max(8, min(x-self.hint.winfo_reqwidth()//2, page.winfo_width()-self.hint.winfo_reqwidth()-8))
        y = widget.winfo_rooty() - page.winfo_rooty()
        above = y > page.winfo_height() / 2
        self.hint.place(x=x, y=y-4 if above else y+widget.winfo_height()+4, anchor="sw" if above else "nw")
        self.hint.lift()

    def fit_header_footer(self, event=None):
        desk = self.desk
        width = max(self.root.minsize()[0], desk.winfo_width())
        font = desk.title_font
        warning = self.monitor_warning()
        suffix = f"  ·  {warning}" if warning else ""
        sound_room = min(width * .56, width - self.view_btn.winfo_reqwidth() - 42)
        text_room = sound_room - 40 - self.root._paper_arrows[0].width()
        preset = desk.clipped(self.instrument.get() or "选择音色", text_room - font.measure(suffix), font)
        self.sound_btn.configure(text=preset + suffix)
        desk.labels()
        edit = self.workspace == "edit"
        if not (edit or self.has_practice_document or self.doc.duration or self.dirty):
            self.doc_name.pack_forget()
            self.file_header.place(relx=0, x=desk.brand_end+14, y=desk.header_y, anchor="w")
            return
        if edit:
            right_margin = 16
            left_limit = (width + self.edit_transport.winfo_reqwidth()) / 2 + 14
        else:
            right_margin = 30 + self.rec_btn.winfo_reqwidth()
            if self.recording:
                right_margin += 10 + self.rec_time.winfo_reqwidth()
            left_limit = desk.brand_end + 14
        name_room = width - right_margin - self.file_btn.winfo_reqwidth() - left_limit - 6
        marker = " *" if self.dirty else ""
        name = desk.clipped(self.document_name, name_room - font.measure(marker), font)
        self.doc_name.configure(text=name + marker)
        self.doc_name.pack(side="right", padx=(0, 6))
        self.file_header.place(relx=1, x=-right_margin, y=desk.header_y, anchor="e")

    def show_workspace(self, mode):
        if mode == "edit":
            self.waterfall.release_key()
        self.workspace = mode
        desk = self.desk
        desk.set_workspace(mode)
        if mode == "edit":
            self.rec_header.place_forget()
            self.record_workspace.pack_forget()
            self.edit_workspace.pack(fill="both", expand=True)
            self.edit_header.place(x=16, y=desk.header_y, anchor="w")
            self.edit_transport.place(relx=.5, y=desk.header_y, anchor="center")
            self.fit_header_footer()
            self.root.update_idletasks()
            if self.focus_new_document:
                self.roll.focus_document()
                self.focus_new_document = False
            self.roll.set_position(self.cursor, follow=self.playback_paused)
            self.root.after_idle(self.roll.draw)
            self.roll.cv.focus_set()
        else:
            self.edit_header.place_forget()
            self.edit_transport.place_forget()
            self.edit_workspace.pack_forget()
            self.record_workspace.pack(fill="both", expand=True)
            self.rec_header.place(relx=1, x=-18, y=desk.header_y, anchor="e")
            self.fit_header_footer()
            if self.root.focus_get() is not self.waterfall._key_canvas:
                self.waterfall.focus_set()

    def toggle_workspace(self):
        if self.playing:
            self.pause_playback()
        if not self.editable:
            return
        if self.workspace == "edit":
            self.show_workspace("practice")
            if self.playback_paused and not self.has_practice_document:
                self.playback_paused = False
                self.status.set("监听中" if self.live else "就绪")
        elif self.has_practice_document:
            self.show_workspace("edit")
        self.refresh()

    def toggle_record(self):
        if self.recording:
            self.stop_transport()
        else:
            self.record()

    def audition_take(self):
        if self.playing:
            self.pause_playback()
        elif self.editable and self.has_practice_document:
            self.seek(self.take_cue if self.take_cue < self.doc.duration else 0.)
            self.play()

    def cue_take(self, seconds):
        if self.workspace != "practice" or not self.has_practice_document or not (self.editable or self.playing):
            return
        if self.seek_playback(seconds):
            self.take_cue = self.cursor
            self.take_progress.set(self.take_cue, self.doc.duration)

    def start_default_listening(self):
        if self.shutdown or self.live:
            return
        if self.busy:
            self.root.after(50, self.start_default_listening)
        elif self.editable:
            if self.asio.get():
                self.begin_live(automatic=True)
            else:
                self.monitor_checked = True
                self.device_text.set("实时监听未连接，可选择音色离线导出")
                self.status.set(self.device_text.get())
                self.refresh()

    def bind_keys(self):
        self.event_clipboard = None
        self.shortcut_dialog = None
        self.shortcut_groups = install_shortcuts(self)

    def show_shortcuts(self):
        if self.busy:
            return
        if self.shortcut_dialog is not None and self.shortcut_dialog.winfo_exists():
            self.shortcut_dialog.lift()
            self.shortcut_dialog.focus_set()
            return
        dlg = self.shortcut_dialog = self.modal("快捷键与操作")
        label(dlg, "快捷键与操作", size=15).pack(anchor="w", pady=(0, 8))
        book = ttk.Notebook(dlg)
        populate_reference(book, self.shortcut_groups, (PANEL, PAPER, MUTED, GREEN), F, MONO)
        book.pack(fill="both", expand=True)
        button(dlg, "关闭", dlg.destroy).pack(anchor="e", pady=(6, 0))
        self.show_modal(dlg)
        # Leave the transport accessible while this reference is on screen.
        dlg.grab_release()

    def toggle_transport(self):
        if self.recording:
            self.stop_transport()
        elif self.playing:
            self.pause_playback()
        elif self.workspace == "edit":
            self.play()
        elif self.has_practice_document:
            self.audition_take()

    def selected_event(self):
        if self.editable and self.roll.selected:
            kind, idx = self.roll.selected
            rows = self.doc.notes if kind == "note" else self.doc.pedals
            if 0 <= idx < len(rows):
                return rows[idx]
        return None

    def step_editor(self, direction):
        if self.workspace != "edit" or not (self.playing or self.editable):
            return
        if not self.playing and self.selected_event() is not None:
            self.nudge_selected(seconds=direction * .01)
        else:
            self.seek_playback(self.playback_position() + direction * 5., follow=True)

    def copy_selected(self, cut=False):
        if self.roll.timeline.selection:
            self.roll.timeline.copy(cut)
            return
        event = self.selected_event()
        if event is None:
            return
        count = len(self.roll.note_indices)
        self.event_clipboard = tuple(self.doc.notes[i] for i in sorted(self.roll.note_indices)) if count > 1 else event
        if cut:
            self.remove()
        name = f"{count} 个音符" if count > 1 else "音符" if isinstance(event, Note) else "踏板点"
        self.status.set(("已剪切" if cut else "已复制") + name + "，点击标尺后可粘贴")

    def paste_event(self, duplicate=False):
        if not self.editable:
            return
        event = self.selected_event() if duplicate else self.event_clipboard
        if not duplicate and isinstance(event, MidiClip):
            self.roll.timeline.paste(event)
            return
        if duplicate and len(self.roll.note_indices) > 1:
            event = tuple(self.doc.notes[i] for i in sorted(self.roll.note_indices))
        if event is None:
            return
        start = self.cursor
        if isinstance(event, tuple):
            origin = min(n.start for n in event)
            if duplicate:
                start = max(n.end for n in event)
            specs = [(start + (n.start-origin), start + (n.end-origin), n.pitch, n.velocity, n.channel, n.release_velocity)
                     for n in event]
            self.change(lambda: self.doc.add_notes(specs), "notes")
        elif isinstance(event, Note):
            if duplicate:
                start = event.end
            end = start + (event.end - event.start)
            self.change(lambda: self.doc.add_note(start, end, event.pitch, event.velocity,
                                                  event.channel, event.release_velocity), "note")
        else:
            if duplicate:
                start = event.time + .1
            self.set_layer("pedal")
            self.change(lambda: self.doc.add_pedal(start, event.value, event.channel), "pedal")

    def nudge_selected(self, *, seconds=0., steps=0, velocity=0):
        event = self.selected_event()
        if event is None:
            return
        if len(self.roll.note_indices) > 1:
            edits = self.roll.note_edits(seconds=seconds, steps=steps, velocity=velocity)
            self.change(lambda: self.doc.update_notes(edits), "notes")
            return
        _, idx = self.roll.selected
        if isinstance(event, Note):
            start = max(0., event.start + seconds)
            end = event.end + (start - event.start)
            pitch = max(LOW_PITCH, min(HIGH_PITCH, event.pitch + steps)) if steps else event.pitch
            level = max(1, min(127, event.velocity + velocity))
            if (start, end, pitch, level) != (event.start, event.end, event.pitch, event.velocity):
                self.change(lambda: self.doc.update_note(idx, start, end, pitch, level), "note")
        elif not velocity:
            start = max(0., event.time + seconds)
            delta = {12: 10, -12: -10}.get(steps, steps)
            level = max(0, min(127, event.value + delta))
            if (start, level) != (event.time, event.value):
                self.change(lambda: self.doc.update_pedal(idx, start, level), "pedal")

    def discover(self):
        self.presets = {}
        self._manual_presets = {}
        self.devices = {"asio": [], "midi": []}
        self.presets.update(self.read_setting(self.backend.presets, {}))
        self.devices = self.read_setting(self.backend.devices, self.devices)
        defaults = self.read_setting(self.backend.defaults, {})
        for name, var in (("asio", self.asio), ("midi", self.midi)):
            choices = self.devices[name]
            preferred = defaults.get(name)
            var.set(preferred if preferred in choices else (choices[0] if choices else ""))
        names = list(self.presets)
        preferred = defaults.get("preset")
        self.instrument.set(preferred if preferred in names else names[0] if names else "")

    def read_setting(self, read, fallback):
        try:
            return read()
        except Exception as exc:
            self.device_text.set(str(exc))
            self.status.set(str(exc))
            return fallback

    def refresh_presets(self, selected=None):
        catalog = self.read_setting(self.backend.presets, None)
        if catalog is None:
            return
        keep = dict(self._manual_presets)
        for name in (selected, self.instrument.get(), self.active_preset, self.panel_preset):
            if name in self.presets:
                keep[name] = self.presets[name]
        self.presets = keep
        for name, path in catalog.items():
            self.add_preset(path, label=name, manual=False)

    def refresh(self):
        free = self.editable
        edit = self.workspace == "edit"
        has_data = bool(self.doc.notes or self.doc.pedals or self.doc.duration)
        has_document = edit or has_data or self.has_practice_document
        playable = has_data and bool(self.instrument.get())
        normal = lambda enabled: "normal" if enabled else "disabled"

        self.file_menu.delete(0, "end")
        self.file_menu.add_command(label="打开 MIDI…", accelerator="Ctrl+O", command=self.open)
        self.file_menu.add_command(label="新建演奏", accelerator="Ctrl+N", command=self.new)
        for key in self.recovery_choices:
            try:
                stamp = datetime.strptime(key[:15], "%Y%m%d-%H%M%S").strftime("%m-%d %H:%M:%S")
            except ValueError:
                stamp = key
            self.file_menu.add_command(label=f"恢复录音 · {stamp}",
                                       command=lambda k=key: self.request_restore(k))
        if has_document:
            self.file_menu.add_separator()
            self.file_menu.add_command(label="保存 MIDI", accelerator="Ctrl+S", command=self.save)
            self.file_menu.add_command(label="MIDI 另存为…", accelerator="Ctrl+Shift+S", command=lambda: self.save(True))
            self.file_menu.add_command(label="导出音频…", accelerator="Ctrl+E", command=self.export, state=normal(playable))
        self.file_btn.configure(state=normal(free))
        self.rec_btn.configure(text="■  停止录制" if self.recording else "●  录制",
                               style="Recording.TButton" if self.recording else "Record.TButton",
                               state=normal(self.recording or free and self.asio.get() and self.instrument.get()))
        if self.recording:
            self.rec_time.pack(side="left", padx=(0, 10))
        else:
            self.rec_time.pack_forget()
        self.sound_btn.configure(state=normal(free))
        self.view_menu.entryconfigure(0, label="继续动画" if self.animation_paused else "暂停动画",
                                      state=normal(not edit and not self.visual_error))
        self.view_btn.configure(state=normal(not self.busy))
        can_play = self.playing or free and playable
        glyph = "pause" if self.playing else "play"
        image = self.play_icons[glyph]
        for widget, name in ((self.take_play, "回听"), (self.edit_play, "回放")):
            action = "暂停" + name if self.playing else "继续" + name if self.playback_paused else name
            widget.configure(image=image, text=action, state=normal(can_play))
        self.edit_back.configure(state=normal(free or self.playing))
        self.take_edit.configure(state=normal(free or self.playing))
        if self.has_practice_document and not self.recording and not edit:
            duration = "" if self.playing else f"  ·  {clock(self.doc.duration).split('.')[0]}"
            title = "本次录音" if self.recorded_document else "当前 MIDI"
            if self.recovered_document:
                title = "已恢复录音"
            self.take_info.set(f"{title}{duration}  ·  {'未保存' if self.dirty else '已保存'}")
            self.take_label.configure(fg=RED if self.dirty else MUTED)
            self.take_progress.auditioning = self.playing
            self.take_progress.set(self.take_progress.seconds if self.playing else self.take_cue, self.doc.duration)
            self.take_strip.pack(side="bottom", fill="x", before=self.waterfall)
        else:
            self.take_strip.pack_forget()
        self.fit_header_footer()
        self.update_hint()
        window_title = self.document_name if edit else "正在录制" if self.recording else "演奏"
        self.root.title(f"{window_title}{' *' if self.dirty and not self.recording else ''} · Una Corda")
        self.selection_changed()

    def show_summary(self, selection):
        self.inspector.pack_forget()
        doc = self.doc
        if selection is None:
            self.range_level.pack_forget()
            text = (f"全曲  {clock(doc.duration)}   ·   {len(doc.notes)} 个音符"
                    f"   ·   {len(doc.pedals)} 个踏板点")
        else:
            start, end = selection
            # During a ruler drag only the two bounds change. Count intersecting
            # notes and CC64 events without scanning the piece on every motion.
            version = (weakref.ref(doc), doc.revision)
            if self._summary_index is None or self._summary_index[0] != version:
                by_end = sorted(doc.notes, key=lambda n: n.end)
                instant, instant_level = Counter(), Counter()
                for n in doc.notes:
                    if n.start == n.end:
                        instant[n.start] += 1
                        instant_level[n.start] += n.velocity
                self._summary_index = (version, [n.start for n in doc.notes], [n.end for n in by_end],
                                       instant, [p.time for p in doc.pedals], instant_level,
                                       list(accumulate((n.velocity for n in doc.notes), initial=0)),
                                       list(accumulate((n.velocity for n in by_end), initial=0)))
            _, starts, ends, instant, pedals, instant_level, start_sum, end_sum = self._summary_index
            entered, exited = bisect_left(starts, end), bisect_right(ends, start)
            notes = entered - exited + instant[start]
            points = bisect_left(pedals, end) - bisect_left(pedals, start)
            text = (f"区间 {timestamp(start)}–{timestamp(end)} · 时长 {timestamp(end - start)}"
                    f" · {notes} 个音符 · {points} 个踏板点")
            if notes:
                self.range_level_text.set(velocity_text((start_sum[entered] - end_sum[exited] + instant_level[start]) / notes))
                self.range_entry.configure(state="normal" if self.editable else "readonly")
                if not self.range_level.winfo_manager():
                    if self.summary.winfo_manager():
                        self.range_level.pack(side="right", before=self.summary)
                    else:
                        self.range_level.pack(side="right")
            else:
                self.range_level.pack_forget()
        self.summary.configure(text=text)
        self.summary.pack(fill="both", expand=True)

    def selection_changed(self):
        sel = self.roll.selected
        self.velocity_limits.pack_forget()
        if self.workspace != "edit":
            self.range_level.pack_forget()
            self.summary.pack_forget()
            self.inspector.pack_forget()
            return
        selection = self.roll.timeline.selection
        if selection is not None or not sel:
            self.show_summary(selection)
            return
        self.summary.pack_forget()
        self.range_level.pack_forget()
        if not self.editable:
            self.inspector.pack_forget()
            return
        selected_notes = len(self.roll.note_indices)
        if selected_notes > 1:
            for group, _, _, _ in self.entries:
                group.pack_forget()
            self.item_type.configure(text=f"已选 {selected_notes} 个音符")
            notes = self.doc.notes
            levels = [notes[i].velocity for i in self.roll.note_indices]
            self.group_velocity = sum(levels) / selected_notes
            group, name, var, _ = self.entries[-1]
            name.configure(text="平均力度")
            var.set(velocity_text(self.group_velocity))
            group.pack(side="left", padx=(0, 10))
            self.velocity_limits.configure(text="1–127 · 回车应用")
            self.velocity_limits.pack(side="left")
            self.inspector.pack(fill="both", expand=True)
            return
        kind, idx = sel
        note = kind == "note"
        rows = self.doc.notes if note else self.doc.pedals
        if not 0 <= idx < len(rows):
            self.roll.selected = None
            self.show_summary(None)
            return
        self.inspector.pack(fill="both", expand=True)
        item = rows[idx]
        self.item_type.configure(text=keyname(item.pitch) if note else "CC64")
        if note:
            values = [f"{item.start:.5f}", f"{(item.end - item.start):.5f}", item.pitch, item.velocity]
        else:
            when, depth = self.roll.pedal_preview or (item.time, item.value)
            values = [f"{when:.5f}", "", "", depth]
        self.entries[0][1].configure(text="起点 / 秒" if note else "时间 / 秒")
        self.entries[-1][1].configure(text="力度" if note else "深度")
        for i, (group, _, var, _) in enumerate(self.entries):
            group.pack_forget()
            if note or i in (0, 3):
                group.pack(side="left", padx=(0, 10))
                var.set(values[i])

    def set_layer(self, layer):
        self.roll.layer = layer
        if self.roll.selected and self.roll.selected[0] == "pedal" and layer != "pedal":
            self.roll.selected = None
        self.roll.draw()
        self.refresh()

    def change(self, fn, kind=None):
        if not self.editable:
            return
        try:
            event_id = fn()
        except (ValueError, IndexError, OverflowError) as exc:
            self.error(exc)
            return
        self.dirty = self.doc.revision != self.saved_revision
        self.schedule_draft_edit()
        span = self.roll.timeline.selection
        self.roll.selected = None
        if kind == "notes":
            ids = set(event_id)
            self.roll.select_notes(i for i, item in enumerate(self.doc.notes) if item.event_id in ids)
        elif kind == "range":
            self.roll.timeline.selection = span
        elif kind:
            rows = self.doc.notes if kind == "note" else self.doc.pedals
            idx = next((i for i, item in enumerate(rows) if item.event_id == event_id), None)
            if idx is not None:
                self.roll.selected = (kind, idx)
        self.roll.draw()
        self.refresh()

    def apply_mean_velocity(self, event=None):
        if not self.editable:
            return "break"
        span = self.roll.timeline.selection
        notes = self.doc.notes
        if span is not None:
            start, end = span
            indices = [i for i, n in enumerate(notes) if n.start < end and
                       (n.end > start or n.start == n.end == start)]
            text = self.range_level_text.get()
        else:
            indices = sorted(self.roll.note_indices)
            text = self.entries[-1][2].get()
        if not indices:
            return "break"
        try:
            target = float(text)
        except ValueError:
            target = math.nan
        if not 1 <= target <= 127:
            self.error("平均力度应为 1–127 之间的数值")
            return "break"
        edits = mean_velocity_edits(notes, indices, target)
        self.change(lambda: self.doc.update_notes(edits), "range" if span is not None else "notes")
        self.roll.cv.focus_set()
        return "break"

    def apply_fields(self, event=None):
        if self.roll.selected and self.editable:
            kind, idx = self.roll.selected
            try:
                when, length, pitch, level = [var.get() for _, _, var, _ in self.entries]
                if len(self.roll.note_indices) > 1:
                    return self.apply_mean_velocity(event)
                value = int(level)
                if kind == "note":
                    item = self.doc.notes[idx]
                    start = item.start if when == f"{item.start:.5f}" else float(when)
                    span = item.end - item.start
                    if length == f"{span:.5f}":
                        end = item.end if start == item.start else start + span
                    else:
                        end = start + float(length)
                    pitch = int(pitch)
                    if pitch != item.pitch and not LOW_PITCH <= pitch <= HIGH_PITCH:
                        raise ValueError(f"钢琴音高范围为 C0–C8（MIDI {LOW_PITCH}–{HIGH_PITCH}）")
                    self.change(lambda: self.doc.update_note(idx, start, end, pitch, value), kind)
                else:
                    at = self.doc.pedals[idx].time
                    start = at if when == f"{at:.5f}" else float(when)
                    self.change(lambda: self.doc.update_pedal(idx, start, value), kind)
            except ValueError as exc:
                self.error(exc)
        return "break"

    def remove(self):
        if self.roll.timeline.selection and self.editable:
            self.roll.timeline.trim(*self.roll.timeline.selection)
            return
        if self.roll.selected and self.editable:
            if len(self.roll.note_indices) > 1:
                self.change(lambda: self.doc.delete_notes(self.roll.note_indices))
                return
            kind, idx = self.roll.selected
            fn = self.doc.delete_note if kind == "note" else self.doc.delete_pedal
            self.change(lambda: fn(idx))

    def history(self, redo):
        if self.editable and (self.doc.redo() if redo else self.doc.undo()):
            self.dirty = self.doc.revision != self.saved_revision
            self.schedule_draft_edit()
            self.roll.selected = None
            if self.cursor > self.doc.duration:
                self.seek(self.doc.duration, follow=True)
            self.roll.draw()
            self.refresh()

    def error(self, exc):
        self.status.set(str(exc).splitlines()[0] if str(exc) else "操作失败")
        messagebox.showerror("Una Corda", str(exc) or "操作失败", parent=self.root)

    def replace_ok(self, during_export=False):
        if not self.dirty:
            return True
        choice = messagebox.askyesnocancel("保存演奏", "是否先保存当前 MIDI 的修改？", parent=self.root)
        return choice is False or choice is True and self.save(during_export=during_export)

    def release_draft(self):
        if self.snapshot_job:
            self.root.after_cancel(self.snapshot_job)
            self.snapshot_job = None
        if self.recovery:
            self.recovery.release(self.draft, discard=True)
        self.draft = None

    def schedule_draft_edit(self):
        if not self.recovery or not self.recorded_document:
            return
        if not self.dirty:
            self.release_draft()
            return
        if self.draft is None:
            self.draft = self.recovery.new_key()
        if self.snapshot_job is None:
            self.snapshot_job = self.root.after(800, self.write_draft_edit)

    def write_draft_edit(self):
        self.snapshot_job = None
        self.recovery.snapshot(self.draft, self.doc.midi_snapshot())

    def request_restore(self, key):
        if self.editable and self.restore_context is None:
            self.restore_context = self.doc, self.doc.revision
            self.recovery.restore(key)

    def poll_recovery(self):
        while not self.recovery.results.empty():
            op, value = self.recovery.results.get_nowait()
            if op == "available":
                self.recovery_choices = value
                if value:
                    self.refresh()
                    if not (self.dirty or self.path or self.recorded_document):
                        self.request_restore(value[0])
            elif op == "restored":
                key, doc = value
                unchanged = self.restore_context == (self.doc, self.doc.revision)
                self.restore_context = None
                if unchanged and self.editable and self.replace_ok():
                    self.recovery_choices.remove(key)
                    self.set_doc(doc, dirty=True, edit=False, recorded=True, recovery_key=key, restored=True)
                else:
                    self.recovery.release(key)
            elif op == "restore_failed":
                self.restore_context = None
            else:
                self.recovery_warning = "自动恢复异常"
                self.status.set(f"录音自动恢复异常 · {value}")
                self.fit_header_footer()

    def set_doc(self, doc, path=None, dirty=False, *, edit=True, recorded=False, recovery_key=None, restored=False):
        self.release_draft()
        self.draft = recovery_key
        self.recovered_document = restored
        if self.playback_paused:
            self.status.set("就绪")
        self.playback_paused = False
        self.play_start = 0.
        self.doc, self.path, self.dirty = doc, Path(path) if path else None, dirty
        self.saved_revision = None if dirty else doc.revision
        self.recorded_document = recorded
        self.take_cue = 0.
        self.save_single_track_copy = bool(path and doc.source_track_count > 1)
        self.cursor = 0.
        self.roll.layer = "pedal"
        self.roll.selected = self.roll.drag = None
        self.focus_new_document = True
        self.play_time.set(clock(0.))
        self.show_workspace("edit" if edit else "practice")
        self.refresh()

    def new(self):
        if self.editable and self.replace_ok():
            self.set_doc(Document(), edit=False)
            self.status.set("已新建演奏")

    def open(self):
        if not self.editable:
            return
        name = filedialog.askopenfilename(parent=self.root, title="打开钢琴 MIDI",
                                          filetypes=[("MIDI", "*.mid *.midi"), ("所有文件", "*.*")])
        if name:
            self.open_path(Path(name))

    def drop_files(self, paths):
        if not self.editable or self.root.tk.call("grab", "current", self.root):
            self.status.set("请先完成当前操作，再拖入 MIDI 文件")
            return
        if len(paths) != 1 or Path(paths[0]).suffix.lower() not in {".mid", ".midi"}:
            self.status.set("请一次拖入一个 .mid 或 .midi 文件")
            return
        self.open_path(Path(paths[0]))

    def open_path(self, path):
        try:
            doc = Document.load(path)
            had_changes = self.dirty
            if not self.replace_ok():
                return
            # Save As can replace the file we just validated, including via
            # another spelling of its path. Keep the current document on error.
            if had_changes and not self.dirty and self.path and Path(path).samefile(self.path):
                doc = Document.load(path)
            self.set_doc(doc, path)
            self.status.set("已合并为钢琴单轨，首次保存可另选文件" if self.save_single_track_copy else "已打开 MIDI")
        except Exception as exc:
            self.error(exc)

    def save(self, save_as=False, *, during_export=False, dialog_parent=None):
        if not (self.editable or during_export and self.rendering):
            return False
        if self.workspace == "practice" and not (self.path or self.recorded_document or self.dirty):
            return False
        path = self.path
        if not path or save_as or self.save_single_track_copy:
            suggested = path.name if path else datetime.now().strftime("Piano-%Y%m%d-%H%M%S.mid")
            if path and self.save_single_track_copy:
                suggested = path.stem + "-piano.mid"
            music = Path.home() / "Music"
            folder = path.parent if path else self.last_midi_dir or (music if music.is_dir() else Path.home())
            name = filedialog.asksaveasfilename(parent=dialog_parent or self.root, title="保存钢琴 MIDI", defaultextension=".mid",
                                               initialdir=str(folder), initialfile=suggested,
                                               filetypes=[("MIDI", "*.mid"), ("MIDI", "*.midi")])
            if not name:
                return False
            path = Path(name)
        try:
            self.doc.save(path)
            self.release_draft()
            self.recovered_document = False
            self.path, self.dirty = path, False
            self.saved_revision = self.doc.revision
            self.last_midi_dir = path.parent
            self.save_single_track_copy = False
            self.refresh()
            self.status.set(f"已保存到 {path.resolve()}")
            return True
        except Exception as exc:
            self.error(exc)
            return False

    def modal(self, title):
        dlg = tk.Toplevel(self.root, bg=PANEL, padx=18, pady=15)
        dlg.withdraw()
        dlg.title(title)
        dlg.transient(self.root)
        dlg.resizable(False, False)
        dlg.bind("<Escape>", lambda _: dlg.destroy())
        return dlg

    def show_modal(self, dlg):
        dlg.update_idletasks()
        x = self.root.winfo_rootx() + (self.root.winfo_width() - dlg.winfo_reqwidth()) // 2
        y = self.root.winfo_rooty() + (self.root.winfo_height() - dlg.winfo_reqheight()) // 2
        dlg.geometry(f"+{max(0,x)}+{max(0,y)}")
        dlg.deiconify()
        dlg.grab_set()
        dlg.focus_set()

    def monitor_warning(self):
        if self.recovery_warning:
            return self.recovery_warning
        if not self.monitor_checked or self.busy:
            return ""
        if not self.asio.get():
            return "实时监听未连接"
        if not self.midi.get() and self.active_midi:
            return "无 MIDI 输入"
        return "" if self.live else "监听未启动"

    def devices_changed(self):
        self.device_change_pending = True

    def check_midi_connection(self):
        if not self.live or not self.midi.get():
            return
        try:
            self.devices = self.backend.devices()
        except AudioEngineLost as exc:
            self.audio_failed(exc)
            return
        except Exception as exc:
            self.device_text.set(str(exc))
            return
        if self.midi.get() in self.devices["midi"]:
            return
        message = "MIDI 输入已断开 · 点开设备可重新连接"
        if self.recording:
            self.finish_take()
            message = f"{self.status.get()} · {message}"
        self.midi.set("")
        self.status.set(message)
        self.refresh()

    def set_display_quality(self, key):
        if key == "ultra" and not self.waterfall._plane.gpu_active:
            key = "high"
        profile = PROFILES[key]
        if self.display_profile == profile:
            return
        redraw = self.display_profile.textured_notes != profile.textured_notes
        self.display_profile = profile
        self.waterfall.set_animation_profile(profile)
        if self.workspace == "edit" and redraw:
            self.roll.draw()
        self._save_display()

    def set_gpu(self, enabled, *, restoring=False):
        active = self.waterfall._plane.set_gpu(enabled)
        if enabled and not active:
            self._gpu_lost()
        else:
            self.gpu_notice = "已连接" if active else ""
            if not active and self.display_profile.key == "ultra":
                self.set_display_quality("high")
            elif not restoring:
                self._save_display()
        return active

    def _gpu_lost(self):
        self.gpu_notice = "已切回普通模式，可重新勾选"
        if self.display_profile.key == "ultra":
            self.set_display_quality("high")
        else:
            self._save_display()

    def _save_display(self):
        if self._refresh_display is not None:
            self._refresh_display()
        try:
            save_profile(self.display_preference, self.display_profile, self.waterfall._plane.gpu_active)
        except OSError:
            self.status.set("显示模式已切换，本次设置未能保存")

    def sound_settings(self):
        if not self.editable:
            return
        audio = {}
        with self.preparing("正在读取音频与 MIDI 设备…"):
            self.refresh_presets()
            self.devices = self.read_setting(self.backend.devices, self.devices)
            if hasattr(self.backend, "audio_settings"):
                audio = self.read_setting(self.backend.audio_settings, {})
        dlg = self.modal("音色与设备")
        canvas = self.roll.cv if self.workspace == "edit" else self.waterfall

        def dismiss(_=None):
            dismiss_workspace_popup(dlg, canvas)
            return "break"

        dlg.bind("<Escape>", dismiss)
        dlg.protocol("WM_DELETE_WINDOW", dismiss)
        dlg.overrideredirect(True)
        dlg.configure(highlightthickness=1, highlightbackground=EDGE)
        viewport = tk.Canvas(dlg, bg=PANEL, highlightthickness=0)
        body = tk.Frame(viewport, bg=PANEL)
        viewport.create_window(0, 0, anchor="nw", window=body)
        vertical = ttk.Scrollbar(dlg, orient="vertical", command=viewport.yview)
        horizontal = ttk.Scrollbar(dlg, orient="horizontal", command=viewport.xview)
        viewport.configure(yscrollcommand=vertical.set, xscrollcommand=horizontal.set)
        viewport.pack(fill="both", expand=True)
        heading = tk.Frame(body, bg=PANEL)
        heading.pack(fill="x")
        label(heading, "音色", size=14).pack(side="left")
        button(heading, "VSL 插件位置…",
               lambda: self.plugin_location(dlg, audio.get("loaded_plugin")), look="Quiet").pack(side="right")
        preset = tk.StringVar(dlg, self.instrument.get())
        picker = ttk.Combobox(body, textvariable=preset, values=list(self.presets),
                              state="readonly", width=44, font=(F, 10))
        picker.pack(fill="x", pady=(4, 6))
        browser_path = factory_browser_state()
        browser_name = None

        def browse():
            path = filedialog.askopenfilename(parent=dlg, title="选择钢琴预设或 SF2 音色库",
                                              filetypes=[("钢琴音色", "*.vsynpreset *.sf2"), ("SoundFont 2", "*.sf2")])
            if path:
                preset.set(self.add_preset(path))
                if Path(path).suffix.lower() == ".vsynpreset":
                    try:
                        remember_external_preset(path)
                    except OSError:
                        self.status.set("音色本次可用，未能记住原文件位置。")
                picker.configure(values=list(self.presets))

        def save_sound():
            self.save_preset(dlg)
            picker.configure(values=list(self.presets))

        def open_panel():
            if self.live and not apply(include_audio=False):
                show_failure(self.status.get())
                return
            self.instrument.set(preset.get())
            dismiss()
            self.editor()

        def factory_presets():
            preset.set(browser_name)
            if not apply():
                show_failure(self.status.get())
                return
            dismiss()
            self.editor()

        actions = tk.Frame(body, bg=PANEL)
        actions.pack(fill="x")
        browse_btn = button(actions, "浏览预设…", browse)
        browse_btn.pack(side="left")
        factory_btn = None

        def sync_browser():
            nonlocal browser_name, factory_btn
            browser_name = next((name for name, path in self.presets.items() if path == browser_path), None)
            if browser_name is not None and factory_btn is None:
                factory_btn = button(actions, "原厂预设…", factory_presets)
                factory_btn.pack(side="left", before=browse_btn, padx=(0, 5))
            elif browser_name is None and factory_btn is not None:
                factory_btn.destroy()
                factory_btn = None

        sync_browser()
        panel_btn = button(actions, "VSL 音色与引擎…", open_panel)
        panel_btn.pack(side="left", padx=5)
        save_btn = button(actions, "保存当前音色…", save_sound)
        save_btn.pack(side="left")

        def update_actions(*_):
            name = preset.get()
            vsl = name in self.presets and Path(self.presets[name]).suffix.lower() != ".sf2"
            panel_btn.configure(state="normal" if vsl else "disabled")
            current = self.active_preset if self.live else self.panel_preset
            save_btn.configure(state="normal" if vsl and name == current else "disabled")

        preset.trace_add("write", update_actions)
        update_actions()
        label(body, "设备", size=14).pack(anchor="w", pady=(15, 4))
        routes = tk.Frame(body, bg=PANEL)
        routes.pack(fill="x")
        routes.columnconfigure(1, weight=1)
        selected, route_pickers = {}, {}
        screen_only = "仅屏幕琴键"
        offline_only = "仅离线导出"
        for row, (name, title, current) in enumerate((("asio", "音频输出", self.asio),
                                                      ("midi", "MIDI 输入", self.midi))):
            choices = self.devices[name]
            value = current.get() if current.get() in choices else next(iter(choices), "")
            if name == "midi":
                choices = [*choices, screen_only]
                if not value or (self.live and self.active_midi == ""):
                    value = screen_only
            else:
                choices = [*choices, offline_only]
                value = current.get() if current.get() in choices else offline_only
            selected[name] = tk.StringVar(dlg, value)
            label(routes, title, fg=MUTED, size=9).grid(row=row, column=0, sticky="w", padx=(0, 9))
            route_pickers[name] = ttk.Combobox(routes, textvariable=selected[name], values=choices,
                                               state="readonly", width=35, font=(F, 10))
            route_pickers[name].grid(row=row, column=1, sticky="ew", pady=3)

        def open_minifuse():
            path = minifuse_control_center(selected["asio"].get())
            if path is None:
                show_failure("未找到 MiniFuse Control Center。")
                return
            dismiss()
            try:
                os.startfile(path)
            except OSError as exc:
                self.error(exc)

        driver_panel = button(routes, "MiniFuse 面板", open_minifuse, look="Quiet")
        sample_rate = tk.StringVar(dlg)
        buffer_size = tk.StringVar(dlg)
        rate_picker = ttk.Combobox(routes, textvariable=sample_rate, state="readonly", font=(F, 10))
        buffer_picker = ttk.Combobox(routes, textvariable=buffer_size, font=(F, 10))
        for row, (title, widget) in enumerate((("采样率", rate_picker), ("音频缓冲", buffer_picker)), 2):
            label(routes, title, fg=MUTED, size=9).grid(row=row, column=0, sticky="w", padx=(0, 9))
            widget.grid(row=row, column=1, sticky="ew", pady=3)
        label(routes, "监听增益", fg=MUTED, size=9).grid(row=4, column=0, sticky="w")
        gain_picker = ttk.Combobox(routes, state="readonly", font=(F, 10),
                                   values=[f"{db} dB" for db in MONITOR_LEVELS])
        gain_picker.grid(row=4, column=1, sticky="ew", pady=3)
        label(routes, "按音色即时保存", fg=MUTED, size=9).grid(row=4, column=2, padx=(5, 0))

        def read_gain(*_):
            path = self.presets.get(preset.get())
            if path is None:
                gain_picker.set("")
                gain_picker.configure(state="disabled")
            else:
                gain_picker.configure(state="readonly")
                gain_picker.current(MONITOR_LEVELS.index(load_monitor_db(path)))

        def change_gain(_):
            name = preset.get()
            path = self.presets[name]
            gain = MONITOR_LEVELS[gain_picker.current()]
            previous = load_monitor_db(path)
            active = self.live and self.presets.get(self.active_preset) == path
            try:
                if active:
                    self.backend.set_monitor_db(gain)
                try:
                    save_monitor_db(path, gain)
                except OSError:
                    if active:
                        self.backend.set_monitor_db(previous)
                    raise
            except Exception as exc:
                read_gain()
                show_failure(str(exc))

        read_gain()
        preset.trace_add("write", read_gain)
        gain_picker.bind("<<ComboboxSelected>>", change_gain)
        rate_labels, frame_labels = {}, {}

        def show_audio_choices(*_):
            asio = selected["asio"].get()
            offline = asio == offline_only
            rate_picker.configure(state="disabled" if offline else "readonly")
            buffer_picker.configure(state="disabled" if offline else "normal")
            if minifuse_control_center(asio):
                driver_panel.grid(row=0, column=2, sticky="w", padx=(5, 0))
            else:
                driver_panel.grid_remove()
            active = asio == audio.get("active_asio") and self.live
            limits = audio.get("buffer_limits") if active else None
            rate, frames = (self.active_audio_profile if self.live and asio == self.asio.get()
                            else load_audio_profile(asio))
            vsl_rate = audio.get("standalone_rate")
            vsl_frames = audio.get("standalone_frames")
            vsl_asio = audio.get("standalone_asio", "")
            if vsl_asio and asio.casefold() != vsl_asio.casefold():
                follow_rate, follow_frames = "跟随 VSL（此设备用当前采样率）", "跟随 VSL（此设备用驱动推荐）"
            else:
                follow_rate = f"跟随 VSL（{vsl_rate} Hz）" if vsl_rate else "跟随 VSL"
                follow_frames = "跟随 VSL"
                if vsl_frames is not None:
                    follow_frames += f"（{vsl_frames} 帧）" if vsl_frames > 0 else "（驱动推荐）"
            preferred = f"驱动推荐（{limits['preferred']} 帧）" if limits else "驱动推荐"
            rates = {44100, 48000, 88200, 96000, 176400, 192000, rate}
            if active and audio.get("active_rate"):
                rates.add(audio["active_rate"])
            if vsl_rate:
                rates.add(vsl_rate)
            sizes = set(buffer_choices(limits))
            sizes.add(frames)
            rate_labels.clear()
            rate_labels.update({-1: follow_rate, 0: "驱动当前采样率"})
            rate_labels.update((n, f"{n} Hz") for n in sorted(rates) if n > 0)
            frame_labels.clear()
            frame_labels.update({-1: follow_frames, 0: preferred})
            frame_labels.update((n, f"{n} 帧") for n in sorted(sizes) if n > 0)
            if asio.startswith("WASAPI: "):
                rate_labels[-1] = "Windows 共享模式默认值"
                frame_labels[-1] = "Windows 共享模式默认值"
            rate_picker.configure(values=list(rate_labels.values()))
            buffer_picker.configure(values=list(frame_labels.values()))
            sample_rate.set(rate_labels[rate])
            buffer_size.set(frame_labels[frames])

        show_audio_choices()
        selected["asio"].trace_add("write", show_audio_choices)
        device_label = label(body, textvariable=self.device_text, fg=MUTED, size=9, wraplength=410,
                             justify="left")
        device_label.pack(anchor="w", pady=(6, 10))
        if audio.get("preset_warning"):
            label(body, audio["preset_warning"], fg=RED, size=9, wraplength=410,
                  justify="left").pack(anchor="w", pady=(0, 6))
        multicore = audio.get("multicore")
        multicore_text = "请在原厂面板确认" if multicore is None else ("已开启" if multicore else "已关闭")
        engine = [f"多核处理：{multicore_text}"]
        if audio.get("stream_threads") is not None:
            engine.append(f"流式读取线程 {audio['stream_threads']}")
        if audio.get("preload_samples") is not None:
            engine.append(f"预载 {audio['preload_samples']:,} 采样")
        label(body, "  ·  ".join(engine), fg=MUTED, size=9, wraplength=410, justify="left").pack(anchor="w")
        label(body, "点「VSL 音色与引擎…」→ 齿轮 → Engine，可调整 Enable Multicore Processing。",
              fg=MUTED, size=9, wraplength=410, justify="left").pack(anchor="w", pady=(0, 8))
        gpu_row = tk.Frame(body, bg=PANEL)
        gpu_row.pack(anchor="w", pady=(0, 4))
        gpu = tk.BooleanVar(dlg, value=self.waterfall._plane.gpu_active)
        display_style = ttk.Style(dlg)
        for style in ("Display.TCheckbutton", "Display.TRadiobutton"):
            display_style.configure(style, background=PANEL, foreground=PAPER, font=(F, 10))
            display_style.map(style, background=[("active", PANEL)])

        def toggle_gpu():
            if gpu.get():
                notice.configure(text="正在连接…")
                notice.update_idletasks()
            self.set_gpu(gpu.get())

        ttk.Checkbutton(gpu_row, text="使用 GPU 加速", variable=gpu, style="Display.TCheckbutton",
                        command=toggle_gpu).pack(side="left")
        notice = label(gpu_row, self.gpu_notice, fg=MUTED, size=9, wraplength=290, justify="left")
        notice.pack(side="left", padx=(10, 0))
        quality_row = tk.Frame(body, bg=PANEL)
        quality_row.pack(anchor="w", pady=(0, 8))
        label(quality_row, "显示负载", fg=MUTED, size=9).pack(side="left", padx=(0, 10))
        quality = tk.StringVar(dlg, value=self.display_profile.key)

        def radio(profile):
            return ttk.Radiobutton(quality_row, text=profile.label, variable=quality, value=profile.key,
                                   style="Display.TRadiobutton",
                                   command=lambda: self.set_display_quality(quality.get()))

        high = radio(PROFILES["high"])
        high.pack(side="left", padx=(0, 8))
        for key in ("medium", "low"):
            radio(PROFILES[key]).pack(side="left", padx=(0, 8))
        ultra = None

        def refresh_display():
            nonlocal ultra
            gpu.set(self.waterfall._plane.gpu_active)
            quality.set(self.display_profile.key)
            notice.configure(text=self.gpu_notice)
            if gpu.get() and ultra is None:
                ultra = radio(PROFILES["ultra"])
                ultra.pack(side="left", before=high, padx=(0, 8))
            elif not gpu.get() and ultra is not None:
                ultra.destroy()
                ultra = None

        def detach_display(event):
            if event.widget is dlg and self._refresh_display is refresh_display:
                self._refresh_display = None

        self._refresh_display = refresh_display
        dlg.bind("<Destroy>", detach_display, add="+")
        refresh_display()
        row = tk.Frame(dlg, bg=PANEL)
        row.pack(side="bottom", fill="x", pady=(6, 0), before=viewport)
        failure = label(row, fg=RED, size=9, anchor="w")
        details = button(row, "详情…", lambda: None, look="Quiet")

        def apply(include_audio=True):
            midi = selected["midi"].get()
            asio = selected["asio"].get()
            if asio == offline_only:
                return self.apply_sound(preset.get(), "", "" if midi == screen_only else midi)
            profile = self.active_audio_profile if asio == self.asio.get() else None
            if include_audio:
                index = buffer_picker.current()
                if index >= 0:
                    frames = tuple(frame_labels)[index]
                else:
                    raw = buffer_size.get().strip().removesuffix("帧").strip()
                    try:
                        frames = int(raw)
                    except ValueError:
                        frames = 0
                    if frames <= 0:
                        self.status.set("请输入正整数帧数，或选择跟随 VSL、驱动推荐。")
                        return False
                try:
                    profile = validate_profile(tuple(rate_labels)[rate_picker.current()], frames)
                except ValueError as exc:
                    self.status.set(str(exc))
                    return False
            return self.apply_sound(preset.get(), asio, "" if midi == screen_only else midi, profile,
                                    readback=audio if include_audio else None)

        def needs_reconnect():
            return selected["asio"].get() != offline_only and (not self.live or (not self.midi.get() and self.active_midi))

        def show_failure(message):
            summary = message.splitlines()[0] if message else "连接失败"
            failure.configure(text=summary[:22] + ("…" if len(summary) > 22 else ""))
            details.configure(command=lambda: messagebox.showinfo("连接详情", message, parent=dlg))
            details.pack(side="right")
            failure.pack(side="left", fill="x", expand=True)
            if self.device_text.get() and self.device_text.get() in message:
                device_label.pack_forget()
            connect_btn.configure(text="重新连接" if needs_reconnect() else "应用")
            update_actions()
            fit_tray()

        def connect():
            if self.busy:
                return
            if needs_reconnect():
                try:
                    with self.preparing("正在查找可用设备…"):
                        self.devices = self.backend.devices()
                except Exception as exc:
                    show_failure(str(exc))
                    return
                for name, widget in route_pickers.items():
                    choices = self.devices[name]
                    if name == "midi":
                        choices = [*choices, screen_only]
                    else:
                        choices = [*choices, offline_only]
                    widget.configure(values=choices)
                    if selected[name].get() not in choices:
                        selected[name].set(next(iter(choices), ""))
            if apply():
                open_factory = preset.get() == browser_name
                dismiss()
                if open_factory:
                    self.editor()
                return
            show_failure(self.status.get())

        connect_btn = button(row, "重新连接" if needs_reconnect() else "应用", connect, accent=True)
        connect_btn.pack(side="right")
        selected["asio"].trace_add("write", lambda *_: connect_btn.configure(
            text="重新连接" if needs_reconnect() else "应用"))
        button(row, "取消", dismiss, look="Quiet").pack(side="right", padx=6)

        def outside(event):
            if event.widget is dlg:
                x, y = event.x_root - dlg.winfo_rootx(), event.y_root - dlg.winfo_rooty()
                if not (0 <= x < dlg.winfo_width() and 0 <= y < dlg.winfo_height()):
                    return dismiss()

        def fit_tray(_=None):
            left, top, right, bottom = monitor_work_area(self.sound_btn)
            width, height = body.winfo_reqwidth(), body.winfo_reqheight()
            max_w = max(1, right - left - 46)
            max_h = max(1, bottom - top - row.winfo_reqheight() - 46)
            if height > max_h or width > max_w:
                max_w -= vertical.winfo_reqwidth()
                max_h -= horizontal.winfo_reqheight()
            if height > max_h:
                vertical.pack(side="right", fill="y", before=viewport)
            else:
                vertical.pack_forget()
            if width > max_w:
                horizontal.pack(side="bottom", fill="x", before=viewport)
            else:
                horizontal.pack_forget()
            viewport.configure(width=min(width, max_w), height=min(height, max_h),
                               scrollregion=(0, 0, width, height))
            w = min(right - left, max(width, row.winfo_reqwidth()) + 38 +
                    (vertical.winfo_reqwidth() if height > max_h else 0))
            h = min(bottom - top, height + row.winfo_reqheight() + 38 +
                    (horizontal.winfo_reqheight() if width > max_w else 0))
            x = max(left, min(self.sound_btn.winfo_rootx(), right - w))
            y = max(top, min(self.sound_btn.winfo_rooty() - h - 4, bottom - h))
            dlg.geometry(f"{w}x{h}+{x}+{y}")

        def refresh_browser(_):
            self.refresh_presets(preset.get())
            picker.configure(values=list(self.presets))
            sync_browser()
            update_actions()

        dlg.bind("<<PluginLocationChanged>>", refresh_browser)
        dlg.bind("<ButtonPress-1>", outside)
        dlg.bind("<MouseWheel>", lambda e: viewport.yview_scroll(-1 if e.delta > 0 else 1, "units"))
        body.bind("<Configure>", fit_tray)
        row.bind("<Configure>", fit_tray)
        dlg.update_idletasks()
        fit_tray()
        dlg.deiconify()
        dlg.grab_set()
        dlg.focus_set()
        return dlg

    def plugin_location(self, tray, loaded):
        dlg = self.modal("VSL 插件位置")
        dlg.transient(tray)
        location = tk.StringVar(dlg)
        notice = tk.StringVar(dlg)
        label(dlg, textvariable=location, wraplength=450, justify="left").pack(anchor="w")
        if loaded:
            label(dlg, f"当前已加载：{loaded}", fg=MUTED, wraplength=450, justify="left").pack(anchor="w")
        label(dlg, textvariable=notice, fg=MUTED, wraplength=450, justify="left").pack(anchor="w", pady=(4, 8))

        def refresh():
            found = next(vsl_plugin.candidates(), None)
            saved = load_plugin_path()
            lines = [f"{found[1]}：{found[0]}" if found else vsl_plugin.MISSING]
            if saved and (not found or found[1] != "手动指定"):
                lines.append(f"原指定位置不可用：{saved}")
            location.set("\n".join(lines))
            reset.configure(state="normal" if saved else "disabled")

        def save(path):
            try:
                if path is not None:
                    vsl_plugin.verify_choice(path)
                save_plugin_path(path)
            except (OSError, ValueError, RuntimeError) as exc:
                notice.set(str(exc))
                return
            refresh()
            tray.event_generate("<<PluginLocationChanged>>")
            notice.set("新位置将在下次加载插件时使用。已打开的音源可重启应用后切换。"
                       if loaded else "设置已保存。返回音色与设备，选择预设后连接。")

        def browse():
            path = filedialog.askopenfilename(parent=dlg, title="选择 Synchron Pianos x64 立体声插件",
                                              filetypes=[("Synchron Pianos", (vsl_plugin.DLL_NAME, vsl_plugin.VST3_NAME)),
                                                         ("VST2 / VST3", ("*.dll", "*.vst3"))])
            if path:
                save(Path(path))

        def close(_=None):
            dlg.destroy()
            tray.grab_set()
            tray.focus_set()
            return "break"

        actions = tk.Frame(dlg, bg=PANEL)
        actions.pack(fill="x")
        button(actions, "选择插件文件…", browse).pack(side="left")
        reset = button(actions, "恢复自动查找", lambda: save(None), look="Quiet")
        reset.pack(side="left", padx=5)
        button(actions, "返回", close).pack(side="right")
        dlg.protocol("WM_DELETE_WINDOW", close)
        dlg.bind("<Escape>", close)
        refresh()
        self.show_modal(dlg)
        return dlg

    def output_matches(self, asio, requested, readback):
        previous = self.active_audio_profile
        # Shared output reports the running block as "preferred". Only a
        # new stream can negotiate Windows defaults after an explicit override.
        if asio.startswith("WASAPI: ") and previous:
            if any(old > 0 and new <= 0 for old, new in zip(previous, requested)):
                return False
        if not readback or asio.casefold() != (readback.get("active_asio") or "").casefold():
            return previous == requested
        rate, frames = resolve_audio_profile(asio, *requested, readback)
        actual = readback["active_rate"], readback["active_frames"]
        preferred = (readback.get("buffer_limits") or {}).get("preferred")
        targets = rate or actual[0], frames or preferred
        for before, after, target, active in zip(previous, requested, targets, actual):
            if target and active:
                if target != active:
                    return False
            elif before != after:
                return False  # A different policy with no driver readback needs negotiation.
        return True

    def apply_sound(self, preset, asio, midi, audio_profile=None, *, readback=None):
        if not self.editable:
            return False
        if preset not in self.presets:
            self.status.set("请先选择钢琴音色。")
            return False
        if not asio:
            if self.live:
                self.end_live()
            self.instrument.set(preset)
            self.asio.set("")
            self.midi.set(midi)
            self.monitor_checked = True
            self.device_text.set("可离线导出，实时监听未连接")
            self.status.set(self.device_text.get())
            self.refresh()
            return True
        saved_profile = load_audio_profile(asio)
        requested = saved_profile if audio_profile is None else audio_profile
        old = self.instrument.get(), self.asio.get(), self.midi.get()
        old_profile = self.active_audio_profile
        restore = self.live
        same_route = self.live and old == (preset, asio, midi) and midi == self.active_midi
        if same_route and self.output_matches(asio, requested, readback):
            if requested != old_profile:
                self.status.set("音频设置已应用")
        else:
            if self.live:
                with self.preparing("正在释放原音色与设备…"):
                    self.end_live()
            self.instrument.set(preset)
            self.asio.set(asio)
            self.midi.set(midi)
            if not self.begin_live(automatic=True, audio_profile=requested if requested != saved_profile else None):
                reason = self.status.get()
                if restore and not self.close_after_prepare and not self.monitor_crashed:
                    self.instrument.set(old[0])
                    self.asio.set(old[1])
                    self.midi.set(old[2])
                    previous = old_profile if old_profile != load_audio_profile(old[1]) else None
                    # "Follow VSL" may now resolve to the very settings the driver rejected.
                    if (readback and readback.get("active_asio") == old[1] and
                            readback.get("active_rate") and readback.get("active_frames")):
                        previous = readback["active_rate"], readback["active_frames"]
                    if self.begin_live(automatic=True, audio_profile=previous):
                        self.active_audio_profile = old_profile
                        reason += "（已恢复原音色与设备）"
                    else:
                        reason += f"；原设备也未连接：{self.status.get()}"
                if not restore:
                    self.instrument.set(old[0])
                    self.asio.set(old[1])
                    self.midi.set(old[2])
                    self.refresh()
                self.status.set(reason)
                return False
        self.active_audio_profile = requested
        if requested != saved_profile:
            try:
                save_audio_profile(asio, *requested)
            except OSError:
                self.status.set("音频设置已生效，本次设置未能保存")
        return True

    def add_preset(self, path, *, label=None, manual=True):
        path = Path(path)
        existing = next((name for name, p in self.presets.items() if Path(p) == path), None)
        if existing:
            return existing
        base = name = label or path.stem
        n = 2
        while name in self.presets:
            name = f"{base} ({n})"
            n += 1
        self.presets[name] = path
        if manual:
            self._manual_presets[name] = path
        return name

    def save_preset(self, dlg):
        path = filedialog.asksaveasfilename(parent=dlg, title="保存当前 VSL 音色快照", defaultextension=".vsynpreset",
                                            filetypes=[("Synchron Pianos 预设", "*.vsynpreset")])
        if path:
            try:
                with self.preparing("正在保存 VSL 音色…"):
                    self.backend.export_state(Path(path))
                self.add_preset(path)
                self.status.set("已保存 VSL 音色")
            except Exception as exc:
                self.error(exc)

    def editor(self):
        name = self.instrument.get()
        if not self.editable or name not in self.presets:
            return
        try:
            with self.preparing("正在打开 VSL 音色面板…"):
                self.backend.editor(self.presets[name])
                self.panel_preset = None if self.live else name
                self.status.set("VSL 音色面板已打开")
        except Exception as exc:
            self.error(exc)

    def begin_live(self, *, automatic=False, audio_profile=None):
        if self.live:
            return True
        if not self.editable:
            return False
        self.monitor_crashed = False
        self.monitor_checked = True
        if not self.asio.get() or self.instrument.get() not in self.presets:
            message = "请先选择可用的音频输出设备和钢琴音色。"
            self.device_text.set(message)
            if automatic:
                self.status.set(message)
            else:
                self.error(message)
            self.fit_header_footer()
            return False
        try:
            with self.preparing("正在连接钢琴音源与设备…", 1, 3):
                preset = self.instrument.get()
                asio = self.asio.get()
                self.backend.start(asio, self.midi.get(), self.presets[preset], *(audio_profile or ()))
                self.live = True
                self.active_preset = preset
                self.active_midi = self.midi.get()
                self.active_audio_profile = audio_profile or load_audio_profile(asio)
                self.panel_preset = None
                self.device_text.set(self.backend.info())
                self.status.set("监听中")
                self.reset_waterfall()
            return True
        except Exception as exc:
            self.monitor_crashed = isinstance(exc, AudioEngineLost)
            if self.live:
                self.end_live()
            self.live = False
            self.active_preset = None
            self.device_text.set(str(exc))
            if automatic:
                self.status.set(f"自动监听未启动 · {exc}")
            else:
                self.error(exc)
            self.refresh()
            return False

    def end_live(self):
        self.waterfall.release_key()
        try:
            self.backend.stop()
        except Exception as exc:
            self.error(exc)
        finally:
            self.live = False
            self.active_preset = None
            self.active_midi = None
            self.active_audio_profile = None
            self.reset_waterfall()
            self.device_text.set("未开启监听")
            self.status.set("已释放音频设备")
            self.refresh()

    def virtual_key(self, pitch, velocity):
        if not self.live or self.shutdown or (velocity and (self.busy or self.workspace != "practice")):
            return False
        try:
            self.backend.virtual_key(pitch, velocity)
        except Exception as exc:
            self.status.set(f"屏幕琴键未送达 · {exc}")
            return False
        return True

    def record(self):
        if not self.editable:
            return
        if not self.begin_live():
            return
        try:
            self.backend.record(True)
        except Exception as exc:
            self.error(exc)
            return
        # Keep the previous performance intact until at least one MIDI message arrived.
        self.recording = True
        self.playback_paused = False
        self.take.clear()
        self.take_draft = self.recovery.new_key() if self.recovery else None
        self.draft_seconds = 0.
        self.confirmed_seconds = 0.
        self.next_record_stats = 0.
        self.show_workspace("practice")
        self.play_time.set(clock(0.))
        self.status.set("正在录制 · 按空格停止")
        self.refresh()

    def reset_waterfall(self):
        self._practice_stamp = 0.
        self.visual_error = False
        try:
            self.waterfall.reset()
        except Exception:
            self.disable_visual()

    def toggle_animation(self):
        if self.workspace == "practice" and not self.visual_error:
            self.animation_paused = not self.animation_paused
            self.waterfall.stop_animation()
            if self.recording:
                self.status.set("动画已暂停 · MIDI 录制中" if self.animation_paused else "正在录制 · 按空格停止")
            self.refresh()

    def disable_visual(self):
        self.visual_error = True
        self.waterfall.stop_animation()
        self.view_menu.entryconfigure(0, state="disabled")
        self.status.set("瀑布显示已暂停 · MIDI 录制中" if self.recording else "瀑布显示已暂停")

    def waterfall_visible(self):
        if self.workspace != "practice" or self.animation_paused or self.visual_error:
            return False
        try:
            return self.waterfall.winfo_viewable()
        except Exception:
            self.disable_visual()
            return False

    def update_waterfall(self, now, frame, playhead, visible):
        if self.visual_error:
            return
        try:
            if "practice" in frame:
                self._practice_stamp = frame["practice_seconds"]
                if frame["practice"]:
                    self.waterfall.feed(frame["practice"])
            if not visible:
                return
            if self.waterfall.playback is not None and playhead is not None:
                horizon = 0. if self._transport_pending else .25
                if self.native_playback:
                    horizon = min(horizon, max(0., self._play_clock_sampled + .25 - now))
                self.waterfall.sync_clock(playhead, now, min(self.doc.duration, playhead + horizon))
            elif self.waterfall.playback is None and "practice" in frame:
                self.waterfall.sync_clock(self._practice_stamp, frame.get("practice_sampled", now),
                                          self._practice_stamp + .25)
        except Exception:
            self.disable_visual()

    def choose_take(self):
        """The old MIDI is still active until the user decides which take to keep."""
        dlg = self.modal("上一份 MIDI 尚未保存")
        label(dlg, "上一份 MIDI 尚未保存", size=14).pack(anchor="w")
        label(dlg, "本次录音已完成。要保留两份，可以先保存上一份。", fg=MUTED).pack(anchor="w", pady=(5, 14))
        actions = tk.Frame(dlg, bg=PANEL)
        actions.pack(fill="x")
        use_new = False

        def accept(save_old=False):
            nonlocal use_new
            if save_old and not self.save(dialog_parent=dlg):
                return
            use_new = True
            dlg.destroy()

        def cancel(_=None):
            if messagebox.askyesno("保留上一份", "放弃刚录好的这一遍，保留上一份 MIDI？",
                                   parent=dlg, default="no"):
                dlg.destroy()
            return "break"

        button(actions, "保存上一份", lambda: accept(True), accent=True).pack(side="left")
        button(actions, "仅保留本次", accept).pack(side="left", padx=5)
        button(actions, "仅保留上一份", dlg.destroy).pack(side="left")
        dlg.protocol("WM_DELETE_WINDOW", cancel)
        dlg.bind("<Escape>", cancel)
        self.show_modal(dlg)
        self.root.wait_window(dlg)
        return use_new

    def capture_events(self, events, end=None):
        self.take.extend(events)
        self.confirmed_seconds = max(self.confirmed_seconds, end or 0., self.take[-1][0] if self.take else 0.)
        # Deliver the drained list itself to the worker. A held chord also
        # needs a clock checkpoint even if the player sends no more messages.
        if self.take_draft and self.take:
            now = self.confirmed_seconds
            if events or now >= self.draft_seconds + 1.:
                self.recovery.append(self.take_draft, events, now)
                self.draft_seconds = now

    def finish_take(self, *, disconnected=False):
        if not self.recording:
            return
        failed = None
        lost = 0
        try:
            if not disconnected:
                self.backend.record(False)
                self.capture_events(self.backend.drain())
                self.confirmed_seconds = max(self.confirmed_seconds, self.backend.record_seconds())
                lost = self.backend.dropped()
        except Exception as exc:
            failed = str(exc)
        if isinstance(self.backend, AudioService):
            self.capture_events(self.backend.take_recorded(), self.backend.last_record_seconds)
        end = self.confirmed_seconds
        self.recording = False
        key, self.take_draft = self.take_draft, None
        if self.take:
            if key:
                self.recovery.append(key, (), end, final=True)
            try:
                captured = Document.from_events(self.take, end=end)
                if not self.dirty or self.choose_take():
                    self.set_doc(captured, dirty=True, edit=False, recorded=True, recovery_key=key)
                    self.play_time.set(clock(captured.duration))
                    self.status.set("录音尚未写入文件 · Ctrl+S 保存 MIDI")
                else:
                    if key:
                        self.recovery.release(key, discard=True)
                    self.play_time.set(clock(self.cursor))
                    self.status.set("已保留上一份 MIDI")
                self.take.clear()
            except Exception as exc:
                if key:
                    self.recovery.release(key)
                failed = str(exc)
        else:
            self.play_time.set(clock(self.cursor))
            self.status.set("本次录音没有收到 MIDI 事件")
        if failed:
            self.error(failed)
        elif lost:
            messagebox.showwarning("录音不完整", f"本次录音发生事件溢出（{lost}）；请检查后再保存。", parent=self.root)
        self.refresh()

    def preview_note(self, note):
        if not self.live:
            self.status.set("试听音符需要连接音源，请在左下角选择音色和音频输出。")
            return
        try:
            self.backend.preview_note(note.channel, note.pitch, note.velocity,
                                      note.end - note.start, note.release_velocity)
        except Exception as exc:
            self.error(exc)

    def play(self):
        if not self.editable or not (self.doc.notes or self.doc.pedals or self.doc.duration):
            return
        if not self.begin_live():
            return
        try:
            if self.cursor >= self.doc.duration:
                self.playback_paused = False
                self.seek(0., follow=True)
            if isinstance(self.backend, AudioService):
                self.backend.queue_transport(self.doc, self.cursor)
                self.native_playback = self._transport_pending = True
            else:
                events = iter(self.doc.events_from(self.cursor))
                first = next(events, None)
                self.native_playback = first is not None
                if self.native_playback:
                    self.backend.playback(chain((first,), events))
            if not self.playback_paused:
                self.play_start = self.cursor
            self.playback_paused = False
            self._play_clock_sampled = time.perf_counter()
            self.play_clock_origin = self._play_clock_sampled - self.cursor
            self.playing = True
            if self.workspace == "edit":
                self.roll.set_position(self.cursor, True)
                self.start_playhead_animation()
            elif not self.visual_error:
                try:
                    self.waterfall.show_take(self.doc.events(), self.cursor, paint=not self.animation_paused)
                    self.take_progress.set(self.cursor, self.doc.duration)
                except Exception:
                    self.disable_visual()
            self.status.set("按space暂停")
            self.refresh()
        except Exception as exc:
            self.error(exc)

    def start_playhead_animation(self):
        if self._playhead_job is None and self.playing and self.workspace == "edit":
            self._paint_playhead()

    def _paint_playhead(self):
        """Extrapolate between audio-clock samples without querying the engine."""
        self._playhead_job = None
        if not self.playing or self.shutdown or self.workspace != "edit":
            self._playhead_timer.set_active(False)
            return
        visible = self.roll.winfo_viewable()
        moving = False
        if visible and not self._transport_pending:
            now = time.perf_counter()
            if self.native_playback:
                # If the device stops delivering snapshots, freeze the visual
                # clock until a fresh sample arrives. A silent tail has no
                # native clock and can advance to the document end normally.
                now = min(now, self._play_clock_sampled + .25)
            pos = min(self.doc.duration, max(self.cursor, now - self.play_clock_origin))
            moving = pos > self.roll.position
            self.roll.set_position(max(self.roll.position, pos), follow=True)
        self._playhead_timer.set_active(moving and self.display_profile.key != "low")
        # On Windows systems with a 15.6 ms timer quantum, asking Tk for
        # 16 ms can skip the next tick and halve the effective frame rate.
        interval = self.display_profile.timer_ms
        self._playhead_job = self.root.after(interval if visible else 200, self._paint_playhead)

    def seek(self, seconds, follow=False):
        if not self.editable:
            return
        self._pause_check = None
        self.cursor = max(0., seconds)
        if self.playback_paused and self.has_practice_document:
            self.take_cue = min(self.doc.duration, self.cursor)
            if self.workspace == "practice":
                self.take_progress.set(self.take_cue, self.doc.duration)
        self.play_time.set(clock(self.cursor))
        if self.workspace == "edit":
            self.roll.set_position(self.cursor, follow)

    def playback_position(self):
        if not self.playing:
            return self.cursor
        now = time.perf_counter()
        if self.native_playback:
            if isinstance(self.backend, AudioService):
                if self._transport_pending:
                    return self.cursor
                sampled = min(now, self._play_clock_sampled + .25)
                return max(self.cursor, min(self.doc.duration, sampled - self.play_clock_origin))
            frame = {"position": self.backend.position(), "playing": self.backend.playing(), "sampled": now}
            self.sync_play_clock(frame)
            if self.native_playback:
                return min(self.doc.duration, self.cursor + frame["position"])
        return min(self.doc.duration, now - self.play_clock_origin)

    def transport_started(self, ack):
        if ack is not None and self._pause_check is not None:
            doc, revision, start, pressed = self._pause_check
            self._pause_check = None
            if self.playback_paused and self.doc is doc and doc.revision == revision and len(ack) == 3 and ack[2] is not None:
                # The stop may have waited behind a slow control operation. The
                # resume point belongs to the keypress, not to its later reply.
                position = start + max(0., ack[2] - max(0., ack[1] - pressed))
                self.seek(min(doc.duration, position), follow=True)
        if ack is not None and self.playing and self._transport_pending:
            self.native_playback, self._play_clock_sampled = ack[:2]
            self._transport_pending = False
            self.play_clock_origin = self._play_clock_sampled - self.cursor

    def sync_play_clock(self, frame):
        if not self.native_playback or self._transport_pending or "position" not in frame:
            return
        position = self.cursor + frame["position"]
        self._play_clock_sampled = frame["sampled"]
        if frame["playing"]:
            self.play_clock_origin = self._play_clock_sampled - position
        else:
            # Native scheduling ends on the last MIDI message; EOT can be later.
            self.native_playback = False
            self.play_clock_origin = min(self.play_clock_origin, self._play_clock_sampled - position)

    def seek_playback(self, seconds, *, follow=True):
        if not (self.playing or self.editable):
            return False
        target = max(0., min(self.doc.duration, seconds))
        running = self.playing
        if running:
            if isinstance(self.backend, AudioService):
                # The replacement cancels the previous plan in the audio process.
                # Even a very long MIDI file cannot block the release gesture.
                if target >= self.doc.duration:
                    self.backend.queue_transport(None, target)
            elif not self.cancel_schedule():
                return False
            self.playing = False
        self.seek(target, follow=follow)
        if running and target < self.doc.duration:
            self.play()
        if self.playback_paused and target == self.doc.duration:
            self.finish_playback("回放结束")
        elif running and not self.playing:
            self.finish_playback("回放结束" if target == self.doc.duration else self.status.get())
        return True

    def cancel_schedule(self):
        if self.native_playback:
            try:
                if isinstance(self.backend, AudioService):
                    self.backend.queue_transport(None, None)
                else:
                    self.backend.stop_playback()
            except Exception as exc:
                self.error(exc)
                return False
        self.native_playback = False
        return True

    def finish_playback(self, message, *, paused=False):
        self._transport_pending = False
        self.playing = self.native_playback = False
        self._playhead_timer.set_active(False)
        if self._playhead_job is not None:
            self.root.after_cancel(self._playhead_job)
            self._playhead_job = None
        self.playback_paused = paused
        if not paused and self.cursor >= self.doc.duration:
            self.take_cue = 0.
        if self.waterfall.playback is not None:
            try:
                stamp = self._practice_stamp if isinstance(self.backend, AudioService) else self.backend.practice_seconds()
                self.waterfall.show_live(stamp, paint=not self.animation_paused)
            except Exception:
                self.disable_visual()
        self.seek(self.cursor, follow=True)
        self.status.set(message)
        self.refresh()

    def pause_playback(self):
        if not self.playing:
            return
        calibration = None
        if isinstance(self.backend, AudioService) and self.native_playback and not self._transport_pending:
            calibration = self.doc, self.doc.revision, self.cursor, time.perf_counter()
        try:
            position = self.playback_position()
        except Exception as exc:
            self.error(exc)
            return
        if self.cancel_schedule():
            self.cursor = position
            if position >= self.doc.duration:
                self.finish_playback("回放结束")
            else:
                self.finish_playback("按space开始", paused=True)
                self._pause_check = calibration

    def stop_transport(self):
        if self.recording:
            self.finish_take()
        elif (self.playing or self.playback_paused) and self.cancel_schedule():
            self.cursor = min(self.doc.duration, self.play_start)
            if self.has_practice_document:
                self.take_cue = self.cursor
            self.finish_playback("回放已停止")

    def export(self):
        if not self.editable or not (self.doc.notes or self.doc.pedals or self.doc.duration) or not self.instrument.get():
            return
        dlg = self.modal("导出音频")
        label(dlg, "导出音频", size=15).pack(anchor="w", pady=(0, 5))
        label(dlg, self.instrument.get(), fg=GREEN).pack(anchor="w", pady=(0, 12))
        label(dlg, "文件格式", fg=MUTED, size=9).pack(anchor="w")
        options = {"WAV · 无损": ".wav", "FLAC · 无损压缩": ".flac", "MP3": ".mp3", "AIFF · 无损": ".aiff"}
        fmt = tk.StringVar(value=next(iter(options)))
        ttk.Combobox(dlg, values=list(options), textvariable=fmt, width=34, state="readonly",
                     font=(F, 10)).pack(fill="x", pady=(3, 14))
        def choose():
            ext = options[fmt.get()]
            filename = filedialog.asksaveasfilename(parent=dlg, title="导出音频", defaultextension=ext,
                                                    initialfile=(self.path.stem if self.path else "Piano") + ext,
                                                    filetypes=[(ext[1:].upper(), "*" + ext)])
            if not filename:
                return
            if Path(filename).suffix.lower() != ext:
                messagebox.showerror("文件格式", f"所选格式需要 {ext} 扩展名。", parent=dlg)
                return
            dlg.destroy()
            self.do_render(Path(filename))
        button(dlg, "选择位置并导出…", choose, accent=True).pack(anchor="e")
        self.show_modal(dlg)

    def do_render(self, path):
        self.rendering = True
        self.status.set("正在载入离线渲染音色…")
        try:
            with self.preparing("正在准备离线渲染音色…"):
                self.backend.start_render(self.doc, self.presets[self.instrument.get()], path,
                                          lambda v: self.render_events.put(("progress", v)),
                                          lambda err=None: self.render_events.put(("done", (path, err))))
            self.desk.show_preparation("正在载入离线渲染音色…")
        except Exception as exc:
            self.rendering = False
            self.refresh()
            self.error(exc)

    def audio_failed(self, exc):
        if self.recording:
            self.finish_take(disconnected=isinstance(exc, AudioEngineLost))
        if self.live:
            self.end_live()
            self.device_text.set(str(exc))
        if self.playing:
            self.finish_playback(str(exc))
        self.error(exc)

    def poll_audio(self, now, visual):
        """Only failures while talking to the engine can end monitoring."""
        try:
            self.backend.idle()
            if not self.live or self.busy:
                return None
            flags = (self.recording, visual, self.playing and self.native_playback, now - self.last_meter > 1.)
            if isinstance(self.backend, AudioService):
                ack = self.backend.transport_reply()
                frame = self.backend.poll_frame(*flags)
                return ack, frame, self.backend.take_recorded()
            frame = Backend.snapshot(self.backend, *flags)
            if "position" in frame:
                frame["sampled"] = now
            return None, frame, frame.get("recorded", ())
        except PlaybackRejected as exc:
            self.finish_playback(str(exc))
            self.error(exc)
        except Exception as exc:
            self.audio_failed(exc)
        return None

    def poll(self):
        if self.shutdown:
            return
        visual = False
        try:
            self.waterfall._plane.check_gpu()
            if self.device_change_pending and not self.busy:
                self.device_change_pending = False
                self.check_midi_connection()
            visual = self.waterfall_visible()
            now = time.perf_counter()
            sample = None if self.busy else self.poll_audio(now, visual)
            if sample is not None:
                ack, frame, captured = sample
                if ack is not None:
                    self.transport_started(ack)
                playhead = None
                if self.recording:
                    self.capture_events(captured, frame.get("record_seconds"))
                    if now >= self.next_record_stats and "record_seconds" in frame:
                        self.play_time.set(clock(frame["record_seconds"]))
                        self.next_record_stats = now + .12
                elif self.playing:
                    self.sync_play_clock(frame)
                    sampled = min(now, self._play_clock_sampled + .25) if self.native_playback else now
                    playhead = self.cursor if self._transport_pending else min(self.doc.duration, sampled - self.play_clock_origin)
                    self.play_time.set(clock(playhead))
                    if self.workspace == "practice":
                        self.take_progress.set(playhead, self.doc.duration)
                    if not self.native_playback and playhead >= self.doc.duration:
                        self.cursor = self.doc.duration
                        self.finish_playback("回放结束")
                        playhead = None
                self.update_waterfall(now, frame, playhead, visual)
                if "info" in frame:
                    self.device_text.set(frame["info"])
                    self.last_meter = now
            if self.recovery:
                self.poll_recovery()
            while not self.render_events.empty():
                event, value = self.render_events.get_nowait()
                if event == "progress":
                    percent = max(0, min(100, round(value * 100)))
                    if percent != self.desk.render_percent:
                        self.status.set(f"离线渲染　{percent}%")
                        self.desk.show_render_progress(percent)
                else:
                    path, err = value
                    self.rendering = False
                    self.desk.show_render_progress(None)
                    self.refresh()
                    if err:
                        self.error(err)
                    else:
                        self.status.set(f"已导出 {path.name}")
        finally:
            if not self.shutdown:
                active = self.playing or self.recording or visual
                self.root.after(self.display_profile.poll_ms if active else 150, self.poll)

    def close(self):
        self.waterfall.release_key()
        if self.busy:
            service = getattr(self, "backend", None)
            if isinstance(service, AudioService) and service.cancel_preparation():
                self.close_after_prepare = True
            return
        self.close_after_prepare = False
        if self.recording:
            if not messagebox.askokcancel("结束录音", "停止本次录音并退出？", parent=self.root):
                return
            self.finish_take()
        if self.playing:
            self.stop_transport()
        if self.rendering:
            if not messagebox.askokcancel("取消导出", "音频仍在导出。取消本次导出并退出？", parent=self.root):
                return
        if not self.replace_ok(during_export=True):
            return
        self.shutdown = True
        self.release_draft()
        if self.rendering:
            self.backend.cancel_render()
            self.rendering = False
        try:
            self.backend.close()
        except Exception as exc:
            self.error(exc)
        finally:
            self.root.destroy()


def main():
    if sys.platform == "win32":
        lower_ui_thread_priority()
        import ctypes
        # Request native DPI before Tk creates its first HWND. The default
        # pythonw context may otherwise bitmap-scale even the high-DPI glyphs.
        ctypes.windll.user32.SetProcessDPIAware()
        # Give this pythonw process its own taskbar group before Tk maps a window.
        set_app_id = ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID
        set_app_id.argtypes = (ctypes.c_wchar_p,)
        set_app_id("UnaCorda.Piano.Studio")
    root = tk.Tk()
    recovery = TakeRecovery(preference_path().parent / "Recovery")
    try:
        Studio(root, recovery=recovery)
        root.mainloop()
    except Exception as exc:
        root.withdraw()
        messagebox.showerror("Una Corda · 启动失败", str(exc), parent=root)
        root.destroy()
    finally:
        recovery.close()


if __name__ == "__main__":
    main()
