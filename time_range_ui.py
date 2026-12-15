"""Time selection and transport gestures on the piano roll ruler."""
from dataclasses import dataclass
import math
import re
import tkinter as tk
from tkinter import ttk

from paper_ui import MONO, MUTED, PANEL, PAPER, RED, label


def timestamp(seconds):
    ms = round(seconds * 1000)
    return f"{ms // 60000:02d}:{ms // 1000 % 60:02d}.{ms % 1000:03d}"


def parse_timestamp(text):
    parts = text.strip().replace("：", ":").split(":")
    if (len(parts) not in (1, 2, 3) or any(not p.isdecimal() for p in parts[:-1])
            or not re.fullmatch(r"(?:\d+(?:\.\d*)?|\.\d+)", parts[-1])):
        raise ValueError("请输入秒数或 分:秒.毫秒")
    seconds = float(parts[-1])
    if len(parts) > 1 and seconds >= 60 or len(parts) == 3 and int(parts[1]) >= 60:
        raise ValueError("冒号右侧的分、秒应小于 60")
    if len(parts) >= 2:
        seconds += int(parts[-2]) * 60
    if len(parts) == 3:
        seconds += int(parts[0]) * 3600
    if not math.isfinite(seconds):
        raise ValueError("时间超出可用范围")
    return seconds


@dataclass
class RulerDrag:
    mode: str
    x: int
    anchor: float
    before: tuple | None
    grid: bool
    note: int | None = None
    home: bool = False
    moved: bool = False


class RulerTimeline:
    def __init__(self, roll):
        self.roll = roll
        self.app = roll.app
        self.canvas = roll.cv
        # Tk for Windows puts Num Lock in Mod1. Its Alt bit is separate.
        self.alt_mask = 0x20000 if self.canvas.tk.call("tk", "windowingsystem") == "win32" else 0x8
        self.selection = None
        self.drag = None
        self.preview = None
        self.edge_timer = None
        self.pointer_x = 0
        self.last_was_drag = False
        self.hint_job = None
        self.range_parts = {}

    def enabled(self):
        return self.app.workspace == "edit" and (self.app.playing or self.app.editable)

    def position_at(self, x):
        x = max(self.roll.left, min(self.canvas.winfo_width(), x))
        return self.roll.sec(x)

    def handle(self, e):
        roll = self.roll
        state = getattr(e, "state", 0)
        if state & 1:
            return "range"
        if state & self.alt_mask:
            return "seek"
        if self.selection:
            a, b = self.selection
            nearest = min((abs(roll.x(a) - e.x), "start"), (abs(roll.x(b) - e.x), "end"))
            if nearest[0] <= 6:
                return nearest[1]
        return "seek"

    def hint(self, x, mode):
        self.hide_hint()
        self.hint_job = self.canvas.after(350, self._show_hint, x, mode)

    def _show_hint(self, x, mode):
        self.hint_job = None
        if self.drag or not self.roll.winfo_viewable():
            return
        help_text = {"range": "按住 Shift 拖动，选中这段时间",
                     "seek": "拖动定位  ·  Shift + 拖动选时间区间",
                     "start": "拖动调整区间起点", "end": "拖动调整区间终点"}
        self._caption(x, help_text[mode], "ruler_hint", MUTED)

    def hide_hint(self):
        if self.hint_job is not None:
            self.canvas.after_cancel(self.hint_job)
            self.hint_job = None
        self.canvas.delete("ruler_hint")

    def _caption(self, x, value, tag, color):
        cv = self.canvas
        text = cv.create_text(x + 8, self.roll.ruler + 4, text=value, anchor="nw",
                              fill=color, font=(MONO, 10), tags=tag)
        x1, y1, x2, y2 = cv.bbox(text)
        shift = min(0, cv.winfo_width() - 5 - x2)
        cv.move(text, shift, 0)
        bg = cv.create_rectangle(x1 + shift - 3, y1 - 1, x2 + shift + 3, y2 + 1, fill=PANEL,
                                 outline="#bba78a", tags=tag)
        cv.tag_lower(bg, text)

    def press(self, e, double=False, note=None):
        if not self.enabled():
            return
        self.hide_hint()
        mode = self.handle(e)
        anchor = self.position_at(e.x)
        if mode in ("start", "end"):
            anchor = self.selection[1 if mode == "start" else 0]
        self.drag = RulerDrag(mode, e.x, anchor, self.selection, e.y >= self.roll.ruler,
                              note=note, home=double and not self.last_was_drag)
        self.pointer_x = e.x

    def motion(self, x):
        drag = self.drag
        if not drag:
            return
        if not self.enabled():
            self.cancel()
            return
        if not drag.moved and abs(x - drag.x) < 3:
            return
        drag.moved = True
        self.pointer_x = x
        limit = self.app.doc.duration
        at = self.position_at(x)
        if drag.mode == "seek":
            self.preview = min(limit, at) if self.app.playing or self.app.playback_paused else at
        else:
            a, b = sorted((min(limit, drag.anchor), min(limit, at)))
            self.selection = (a, b) if a < b else None
            self.app.selection_changed()
        self.draw()
        if (x < self.roll.left or x > self.canvas.winfo_width()) and self.edge_timer is None:
            self.edge_timer = self.canvas.after(45, self.edge_scroll)

    def edge_scroll(self):
        self.edge_timer = None
        if not self.drag:
            return
        x = self.pointer_x
        distance = x - self.roll.left if x < self.roll.left else max(0, x - self.canvas.winfo_width())
        if distance:
            limit = max(0., self.app.doc.duration - self.roll.span * .90)
            delta = math.copysign(min(.3, max(.04, abs(distance) / self.roll.px)), distance)
            start = max(0., min(limit, self.roll.x0 + delta))
            if start != self.roll.x0:
                self.roll.x0 = start
                self.roll.draw()
                self.motion(x)

    def end_drag(self):
        if self.edge_timer is not None:
            self.canvas.after_cancel(self.edge_timer)
            self.edge_timer = None
        self.drag = self.preview = None

    def cancel(self):
        if self.drag:
            self.selection = self.drag.before
            self.end_drag()
            self.draw()
            self.app.selection_changed()
            return "break"

    def release(self, x):
        if not self.enabled():
            self.cancel()
            return
        self.motion(x)
        drag = self.drag
        self.last_was_drag = drag.moved
        if drag.grid and not drag.moved:
            self.end_drag()
            if drag.note is not None and self.app.editable:
                self.roll.select_notes(self.roll.note_indices ^ {drag.note}, drag.note)
                self.roll.draw()
                self.app.selection_changed()
            return
        at = self.preview if self.preview is not None else self.position_at(x)
        span = self.selection if drag.moved and drag.mode != "seek" else None
        self.end_drag()
        self.roll.selected = None
        self.selection = span
        if not drag.moved or drag.mode == "seek":
            if drag.home and not drag.moved:
                at = 0.
            if self.app.playing or self.app.playback_paused:
                self.app.seek_playback(at)
            else:
                self.app.seek(at, follow=True)
        self.roll.draw()
        self.app.selection_changed()

    def draw(self):
        roll, cv = self.roll, self.canvas
        cv.delete("seek_preview")
        left, right = roll.left, cv.winfo_width()
        if self.selection:
            # The roll recreates its layers on a viewport change. During a
            # gesture keep the fixed endpoint alive so it is never repainted.
            if self.range_parts and not cv.find_withtag("time_range"):
                self.range_parts.clear()
            a, b = (roll.x(t) for t in self.selection)
            lo, hi = max(left, a), min(right, b)
            visible = hi > lo
            bottom = cv.winfo_height()
            self._range_part("ruler_fill", cv.create_rectangle,
                             (lo, 1, hi, roll.ruler-1) if visible else None,
                             fill="#ab967b", stipple="gray25", outline="")
            # Fill the whole selected area just once when the gesture commits.
            self._range_part("shade", cv.create_rectangle,
                             (lo, roll.ruler, hi, bottom) if visible and not self.drag else None,
                             fill="#cabeaa", stipple="gray12", outline="")
            self._range_part("bar", cv.create_line,
                             (lo, roll.ruler-3, hi, roll.ruler-3) if visible else None, fill="#9c805c", width=3)
            for side, x in (("start", a), ("end", b)):
                on_screen = visible and left <= x <= right
                self._range_part(side, cv.create_line, (x, 2, x, bottom) if on_screen else None,
                                 dash=(4, 4), fill="#968164")
                self._range_part(side+" handle", cv.create_rectangle,
                                 (x-2, 2, x+2, roll.ruler-2) if on_screen else None, fill="#947a55", outline="")
            cv.tag_raise("playhead")
        elif self.range_parts:
            cv.delete("time_range")
            self.range_parts.clear()
        if self.preview is not None:
            x = max(left, min(right, roll.x(self.preview)))
            cv.create_line(x, 0, x, cv.winfo_height(), width=2, fill="#805239", tags="seek_preview")
            self._caption(x, timestamp(self.preview), "seek_preview", PAPER)

    def _range_part(self, name, create, coords, **options):
        previous = self.range_parts.get(name)
        if coords is None:
            if previous:
                self.canvas.delete(previous[0])
                del self.range_parts[name]
        elif previous is None:
            item = create(*coords, tags="time_range", **options)
            if name == "shade" and self.range_parts:
                self.canvas.tag_lower(item, next(iter(self.range_parts.values()))[0])
            self.range_parts[name] = item, coords
        elif coords != previous[1]:
            self.canvas.coords(previous[0], *coords)
            self.range_parts[name] = previous[0], coords

    def menu(self, e):
        menu = self.roll.context_menu
        menu.delete(0, "end")
        at = self.position_at(e.x)
        active = self.selection and self.selection[0] <= at <= self.selection[1]
        if active:
            writable = "normal" if self.app.editable else "disabled"
            menu.add_command(label="复制区间", accelerator="Ctrl+C", command=self.app.copy_selected)
            menu.add_command(label="区间变速…", accelerator="Ctrl+Shift+R", command=self.speed_dialog, state=writable)
            menu.add_command(label="移除区间并前移", accelerator="Delete", command=self.app.remove, state=writable)
            menu.add_separator()
        menu.add_command(label="按时间戳裁剪…", accelerator="Ctrl+Shift+T", command=self.trim_dialog,
                         state="normal" if self.app.editable and self.app.doc.duration else "disabled")
        try:
            menu.tk_popup(e.x_root, e.y_root)
        finally:
            menu.grab_release()

    def copy(self, cut=False):
        if self.selection and self.enabled() and (not cut or self.app.editable):
            a, b = self.selection
            self.app.event_clipboard = self.app.doc.copy_range(a, b)
            if cut:
                self.trim(a, b)
            if not self.app.playing and not self.app.playback_paused:
                self.app.status.set(("已剪切区间" if cut else "已复制区间") + "，单击标尺后可粘贴")

    def edit(self, operation, cursor, selection=None):
        app = self.app
        if not app.editable:
            return
        try:
            end = operation()
        except (ValueError, IndexError, OverflowError) as exc:
            app.error(exc)
            return
        app.dirty = app.doc.revision != app.saved_revision
        app.schedule_draft_edit()
        self.roll.selected = None
        self.selection = (selection, end) if selection is not None else None
        app.seek(cursor, follow=True)
        app.play_start = min(app.play_start, app.doc.duration)
        app.take_cue = min(app.take_cue, app.doc.duration)
        app.refresh()
        self.roll.draw()

    def trim(self, a, b):
        self.edit(lambda: self.app.doc.delete_range(a, b), a)

    def paste(self, clip):
        a = self.app.cursor
        self.edit(lambda: self.app.doc.paste_range(a, clip), a, a)

    def trim_dialog(self):
        if self.app.editable and self.app.doc.duration:
            a, b = self.selection or (min(self.app.cursor, self.app.doc.duration), self.app.doc.duration)
            self.dialog("按时间戳裁剪", [("起点", timestamp(a)), ("终点", timestamp(b))],
                        "输入秒数或 分:秒.毫秒。回车删除这段时间，后续演奏前移。", (a, b))

    def speed_dialog(self):
        if self.app.editable and self.selection:
            self.dialog("区间变速", [("播放倍速", "1.00")],
                        "2 倍速将所选时长减半，0.5 倍速将时长加倍。回车应用。", self.selection)

    def dialog(self, title, fields, hint, bounds):
        app = self.app
        doc, revision = app.doc, app.doc.revision
        dlg = app.modal(title)
        values = []
        for i, (name, initial) in enumerate(fields):
            label(dlg, name).grid(row=i, column=0, sticky="w", padx=(0, 12), pady=3)
            entry = ttk.Entry(dlg, width=16, font=(MONO, 11))
            entry.insert(0, initial)
            entry.grid(row=i, column=1, sticky="ew")
            values.append(entry)
        message = label(dlg, hint, fg=MUTED, size=9, wraplength=320)
        message.grid(row=len(fields), column=0, columnspan=2, sticky="w", pady=(9, 0))

        def apply(_):
            if app.doc is not doc or doc.revision != revision or not app.editable:
                dlg.destroy()
                return "break"
            try:
                if len(fields) == 2:
                    a, b = [old if entry.get() == initial else parse_timestamp(entry.get())
                            for old, (_, initial), entry in zip(bounds, fields, values)]
                    if not 0 <= a < b <= doc.duration:
                        raise ValueError(f"请满足 0 ≤ 起点 < 终点 ≤ {timestamp(doc.duration)}")
                else:
                    a, b = bounds
                    try:
                        factor = float(values[0].get())
                    except ValueError:
                        raise ValueError("请输入数值，例如 2 或 0.5") from None
                    if not math.isfinite(factor) or factor <= 0:
                        raise ValueError("请输入大于零的有限倍速")
            except (ValueError, OverflowError) as exc:
                message.configure(text=str(exc), fg=RED)
                return "break"
            dlg.destroy()
            if len(fields) == 2:
                self.trim(a, b)
            else:
                self.edit(lambda: doc.scale_range(a, b, factor), a, a)
            return "break"

        dlg.bind("<Return>", apply)
        app.show_modal(dlg)
        values[0].focus_set()
        values[0].selection_range(0, "end")
