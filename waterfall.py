"""A recent-history MIDI display. Only the Tk thread touches this module."""
from collections import deque
from dataclasses import dataclass, field
from itertools import islice
import time

from display_quality import AnimationTimer, DEFAULT_PROFILE
from desk_paper import paper_stock
from ink_ribbons import InkPlane, paper_crop, ribbon_color_key
from keyboard_skin import BLACK, WHITE, KeyboardSkin
from piano_range import HIGH_PITCH, LOW_PITCH
import tkinter as tk


HISTORY = 6.0
MAX_BARS = 320
MAX_VISUAL_BATCH = 1024
PAPER = "#f4efe5"


@dataclass(slots=True)
class Bar:
    start: float
    channel: int
    pitch: int
    velocity: int
    end: float | None = None


@dataclass(slots=True)
class Held:
    visible: deque = field(default_factory=deque)
    earlier: int = 0
    velocity: int = 0


class WaterfallNotes:
    """Bounded visual state, independent of the complete recorded event list."""
    def __init__(self):
        self.reset()

    def reset(self):
        self.bars = deque()
        self.held = {}
        self.pedals = [0] * 16
        self.note_count = 0

    def _on(self, stamp, channel, pitch, velocity):
        if len(self.bars) == MAX_BARS:
            old = self.bars.popleft()
            if old.end is None:
                # An evicted keypress may still receive a release. Consume that
                # release before its later, visible retriggers on the same key.
                pending = self.held[old.channel, old.pitch]
                pending.visible.popleft()
                pending.earlier += 1
        bar = Bar(stamp, channel, pitch, velocity)
        self.bars.append(bar)
        key = channel, pitch
        if key not in self.held:
            self.held[key] = Held()
        held = self.held[key]
        held.visible.append(bar)
        held.velocity = velocity

    def _off(self, stamp, channel, pitch):
        key = channel, pitch
        held = self.held.get(key)
        if held is None:
            return
        if held.earlier:
            held.earlier -= 1
        elif held.visible:
            bar = held.visible.popleft()
            bar.end = max(stamp, bar.start)
        if not held.earlier and not held.visible:
            del self.held[key]

    def _release_channel(self, stamp, channel):
        for key in [key for key in self.held if key[0] == channel]:
            for bar in self.held.pop(key).visible:
                bar.end = max(stamp, bar.start)

    def _consume_backlog(self, events, excess):
        # Count old presses without allocating a Bar per event. Sustain, held
        # notes and FIFO release counts carry across the discarded visual span.
        counts = [0] * 2048
        velocities = [0] * 2048
        for (ch, pitch), held in self.held.items():
            key = ch * 128 + pitch
            counts[key] = held.earlier + len(held.visible)
            velocities[key] = held.velocity
        self.bars.clear()
        for _, status, a, b in islice(events, excess):
            kind, ch = status & 0xf0, status & 15
            if kind == 0x90 and b:
                self.note_count += 1
                if LOW_PITCH <= a <= HIGH_PITCH:
                    key = ch * 128 + a
                    counts[key] += 1
                    velocities[key] = b
            elif kind in (0x80, 0x90):
                key = ch * 128 + a
                if counts[key]:
                    counts[key] -= 1
            elif kind == 0xb0:
                if a == 64:
                    self.pedals[ch] = b
                elif a == 121:
                    self.pedals[ch] = 0
                elif a == 120 or a >= 123:
                    start = ch * 128
                    counts[start:start + 128] = [0] * 128
        self.held = {divmod(key, 128): Held(earlier=count, velocity=velocities[key])
                     for key, count in enumerate(counts) if count}

    def feed(self, events):
        # A stalled window can receive a whole native MIDI ring at once. Only
        # the newest slice creates graphic objects. The caller has already
        # stored any recorded events independently.
        excess = len(events) - MAX_VISUAL_BATCH
        if excess > 0:
            self._consume_backlog(events, excess)
            events = events[-MAX_VISUAL_BATCH:]
        for stamp, status, a, b in events:
            kind, ch = status & 0xf0, status & 15
            if kind == 0x90 and b:
                self.note_count += 1
                if LOW_PITCH <= a <= HIGH_PITCH:
                    self._on(stamp, ch, a, b)
            elif kind in (0x80, 0x90):
                self._off(stamp, ch, a)
            elif kind == 0xb0:
                if a == 64:
                    self.pedals[ch] = b
                elif a == 121:
                    self.pedals[ch] = 0
                elif a == 120 or a >= 123:
                    self._release_channel(stamp, ch)


class PlaybackNotes:
    """Advance once through the original, ordered take on the transport clock."""
    def __init__(self, events):
        self.model = WaterfallNotes()
        self.events = iter(events)
        self.pending = next(self.events, None)
        self.target = 0.
        self.caught_up = True

    def advance(self, seconds):
        """Consume one visual batch and report whether the requested clock was reached."""
        self.target = max(self.target, seconds)
        batch = []
        while (len(batch) < MAX_VISUAL_BATCH and self.pending is not None
               and self.pending[0] <= self.target):
            batch.append(self.pending)
            self.pending = next(self.events, None)
        if batch:
            self.model.feed(batch)
        self.caught_up = self.pending is None or self.pending[0] > self.target
        return self.caught_up


class RecordingWaterfall(tk.Canvas):
    """Display the current monitor session on its own continuous MIDI clock."""
    def __init__(self, parent, virtual_key=None):
        super().__init__(parent, background=PAPER, borderwidth=0, highlightthickness=0)
        self.live_model = self.model = WaterfallNotes()
        self.playback = None
        self._take_job = None
        self._plane = InkPlane(self)
        self._key_canvas = tk.Canvas(self, bg=PAPER, borderwidth=0, highlightthickness=0,
                                     cursor="hand2" if virtual_key else "")
        self._keyboard = KeyboardSkin(self._key_canvas)
        self._virtual_key = virtual_key
        self._mouse_pitch = None
        self._mouse_velocity = 80
        self._hover_xy = self._hover_job = None
        self._key_canvas.bind("<Motion>", self._inspect_key)
        self._key_canvas.bind("<Leave>", self._leave_keys)
        self._key_canvas.bind("<ButtonPress-1>", self._press_key)
        for event in ("<ButtonRelease-1>", "<FocusOut>", "<Unmap>"):
            self._key_canvas.bind(event, self.release_key)
        self._paper = paper_stock(self)
        self._margins = []
        self._size = None
        self._resize_job = None
        self._key_items = {}
        self._key_velocity = {}
        self._count_value = self._pedal_value = None
        self._shown = 0
        self._stamps = []
        self._shift = 0.
        self._clock = 0.
        self._animation_profile = DEFAULT_PROFILE
        self._timer = AnimationTimer()
        self._frame_job = None
        self._anchor = None
        self._needs_sync = True
        self._moving = False
        self._last_frame = 0.
        self.on_animation_error = None
        self.bind("<Map>", self._first_frame)
        self.bind("<Configure>", self._schedule_resize)
        self.bind("<Unmap>", self.stop_animation, add="+")
        self.bind("<Destroy>", self.stop_animation, add="+")
        self.bind("<Destroy>", self._discard_resize, add="+")
        self.bind("<Destroy>", self._cancel_hover, add="+")

    def _first_frame(self, _):
        if self.winfo_viewable():
            self._discard_resize()
            self.draw(self._clock)

    def _schedule_resize(self, _):
        if (self._resize_job is None and self.winfo_viewable()
                and self._size != (self.winfo_width(), self.winfo_height())):
            # Resizing the keyboard and its backing paper is much heavier than
            # moving a note. Coalesce geometry changes and use the latest size.
            self._resize_job = self.winfo_toplevel().after(65, self._finish_resize)

    def _finish_resize(self):
        self._resize_job = None
        if self._size != (self.winfo_width(), self.winfo_height()):
            self.draw(self._clock)

    def _discard_resize(self, event=None):
        if (event is None or event.widget is self) and self._resize_job is not None:
            self.winfo_toplevel().after_cancel(self._resize_job)
            self._resize_job = None

    @property
    def note_count(self):
        return self.model.note_count

    def set_animation_profile(self, profile):
        self._animation_profile = profile
        self.stop_animation()

    def stop_animation(self, event=None):
        if event is not None and event.widget is not self:
            return
        if self._frame_job is not None:
            self.after_cancel(self._frame_job)
            self._frame_job = None
        self._timer.set_active(False)
        self._cancel_take_job()
        self._anchor = None
        self._needs_sync = True

    def sync_clock(self, seconds, sampled, until):
        """Adopt an audio clock sample; the paint timer never contacts the engine."""
        now = time.perf_counter()
        self._anchor = seconds, sampled, until
        if not self.winfo_viewable():
            self.stop_animation()
            return
        # Key and pedal changes are shown on receipt. Ordinary snapshots only
        # calibrate the existing timer, so its cadence is independent of IPC.
        if self._frame_job is None or self._needs_sync:
            self._render_clock(now)
        self._schedule_frame(now)

    def _sample_position(self, now):
        seconds, sampled, until = self._anchor
        return max(self._clock, min(until, seconds + max(0., now - sampled)))

    def _render_clock(self, now):
        stamp = self._sample_position(now)
        upcoming = self.playback is not None and self.playback.pending is not None
        due = upcoming and self.playback.pending[0] <= stamp
        if due and self._take_job is None:
            self.playback.advance(stamp)
        if self._needs_sync or due or self._moving:
            start = time.perf_counter()
            self.draw(stamp)
            self._needs_sync = False
            self._last_frame = time.perf_counter() - start

    def _schedule_frame(self, now, previous_deadline=None):
        profile = self._animation_profile
        if self._frame_job is not None:
            return
        if (not profile.interpolate_waterfall or self._anchor is None
                or self._take_job is not None or self._sample_position(now) >= self._anchor[2]):
            self._timer.set_active(False)
            return
        self._timer.set_active(self._moving)
        # Leave CPU to the audio engine under dense polyphony or large windows.
        period = max(profile.period, min(.5, self._last_frame * 3))
        base = now if previous_deadline is None or abs(now - previous_deadline) >= period else previous_deadline
        deadline = base + period
        if not self._moving:
            if self.playback is None or self.playback.pending is None:
                return
            next_note = self.playback.pending[0]
            if next_note > self._anchor[2]:
                return
            deadline = max(deadline, now + next_note - self._sample_position(now))
        # Win32 may round a 32 ms timer to three 15.6 ms ticks. Request it a
        # little early, pacing against the target deadline to avoid drift.
        lead = 3 if self._moving else 0
        delay_ms = max(1, int((deadline - time.perf_counter()) * 1000 - lead))
        self._frame_job = self.after(delay_ms, self._animate, deadline)

    def _animate(self, deadline):
        self._frame_job = None
        try:
            if self._anchor is None or not self.winfo_viewable():
                self._timer.set_active(False)
                return
            now = time.perf_counter()
            self._render_clock(now)
            self._schedule_frame(now, deadline)
        except Exception:
            self.stop_animation()
            if self.on_animation_error is None:
                raise
            self.on_animation_error()

    def reset(self):
        self.stop_animation()
        self._discard_resize()
        self.playback = None
        self.model = self.live_model
        self.live_model.reset()
        self.draw(0.)
        if not self.winfo_viewable() and self._size:
            self._stamps.clear()
            self._plane.paint(())
            self._shown = 0
            self._indicators()

    def feed(self, batch):
        self.live_model.feed(batch)
        if self.playback is None and batch:
            self._needs_sync = True

    def show_take(self, events, seconds, *, paint=True):
        self.stop_animation()
        self._discard_resize()
        self.playback = PlaybackNotes(events)
        self.model = self.playback.model
        self._clock = seconds
        if paint:
            self.playback.advance(seconds)
            self.draw(seconds)

    def _cancel_take_job(self):
        if self._take_job is not None:
            self.after_cancel(self._take_job)
            self._take_job = None

    def _continue_take(self, playback):
        if playback is not self.playback:
            return
        self._take_job = None
        playback.advance(playback.target)
        self.draw(playback.target)
        self._schedule_frame(time.perf_counter())

    def show_live(self, seconds, *, paint=True):
        self.stop_animation()
        self._discard_resize()
        self.playback = None
        self.model = self.live_model
        self._clock = seconds
        if paint:
            self.draw(seconds)

    def _paper_margin(self, x, y, w, h):
        if self._paper is None or min(w, h) <= 0:
            return
        crop = paper_crop(self, self._paper, x, y, w, h)
        self._margins.append(crop)
        self.create_image(x, y, anchor="nw", image=crop)

    def _layout(self, w, h):
        self.delete("all")
        self._margins.clear()
        self._stamps.clear()
        self._shown = 0
        self._key_velocity.clear()
        self._count_value = self._pedal_value = None
        self._size = w, h
        gutter = max(38, min(48, round(w * .04)))
        left, right = gutter, w - gutter
        top = min(66, round(h * .23))
        key_end = h - 13
        self._bar_width = (right - left) / len(WHITE)
        # Size the white key face from its width, like a piano key. In a short
        # window leave at least 70% of the playable area for the six-second roll.
        key_depth = min(max(39, self._bar_width * 6), (key_end - top) * .30)
        strike = key_end - round(key_depth)
        self._stage = top, strike

        # The moving roll and the keybed have their own native windows. Keep
        # only the exposed paper strips here so label changes repaint no music.
        self._paper_margin(0, 0, w, top)
        self._paper_margin(0, top, left, h-top)
        self._paper_margin(right, top, w-right, h-top)
        self._paper_margin(left, key_end, right-left, h-key_end)
        self._count_id = self.create_text(left, 28, anchor="w", fill="#746f65",
                                          font=("Microsoft YaHei UI", 9))
        self._hover_pitch = None
        self._pitch_id = self.create_text(left + 110, 28, anchor="w", fill="#625a4b",
                                          font=("Consolas", 10))
        self.create_text(right - 112, 28, text="延音踏板", fill="#625f57", anchor="e",
                         font=("Microsoft YaHei UI", 9))
        self._pedal_x = right - 97
        self.create_line(self._pedal_x, 28, right - 33, 28, fill="#d7d1c8",
                         width=4, capstyle=tk.ROUND)
        self._pedal_id = self.create_line(self._pedal_x, 28, self._pedal_x, 28,
                                          fill="#607694", width=4, capstyle=tk.ROUND)
        self._pedal_number = self.create_text(right, 28, anchor="e", fill="#4c5c72",
                                              font=("Consolas", 10))
        for age in range(1, int(HISTORY) + 1):
            y = round(strike - age * (strike - top) / HISTORY)
            if age % 2 == 0:
                self.create_text(left - 10, y, text=f"−{age}s", anchor="e",
                                 fill="#858075", font=("Consolas", -11))
        self._keyboard.draw_case(self, left, strike, right, key_end)
        self._key_canvas.place(x=left, y=strike-1, width=right-left, height=key_end-strike+1)
        self._key_items = self._keyboard.layout(0, 1, right-left, key_end-strike+1)
        self._center = {pitch: x+left for pitch, x in self._keyboard.centers.items()}
        # Hit-test the unpressed surfaces, independent of the animated key dip.
        # The rear strip includes black keys; the front exposes only white keys.
        self._front_keys = [None] * (right-left)
        self._rear_keys = self._front_keys.copy()
        self._black_bottom = 0
        for pitch, item in self._key_items.items():
            x1, y1, x2, y2 = self._key_canvas.bbox(item)
            x1, x2 = max(0, x1), min(right-left, x2)
            keys = [pitch] * (x2-x1)
            if pitch % 12 not in BLACK:
                self._front_keys[x1:x2] = keys
            else:
                self._black_bottom = y2
            self._rear_keys[x1:x2] = keys
        self._plane.layout(left, top, right, strike-1, self._paper,
                           [round(self._center[n]) - left for n in WHITE if n % 12 == 0],
                           [round((strike - top) * i / HISTORY) for i in range(int(HISTORY))])
        self._plane_x = left

    def _inspect_key(self, event):
        self._hover_xy = (event.x, event.y)
        if self._hover_job is None:
            self._hover_job = self.winfo_toplevel().after(25, self._refresh_hover)

    def _cancel_hover(self, _):
        if self._hover_job is not None:
            self.winfo_toplevel().after_cancel(self._hover_job)
            self._hover_job = None

    def _leave_keys(self, event):
        self._cancel_hover(event)
        self.release_key()
        self._show_pitch(None)

    def _pitch_at(self, x, y):
        if (self._size is None or not 0 <= x < len(self._front_keys)
                or not 1 <= y < self._key_canvas.winfo_height()):
            return None
        return (self._rear_keys if y < self._black_bottom else self._front_keys)[x]

    def _press_key(self, event):
        pitch = self._pitch_at(event.x, event.y)
        if self._virtual_key is not None and pitch is not None:
            self._cancel_hover(event)
            self._key_canvas.focus_set()
            self._change_key(pitch)
            self._show_pitch(pitch)

    def _change_key(self, pitch):
        if pitch == self._mouse_pitch:
            return
        previous, self._mouse_pitch = self._mouse_pitch, None
        if previous is not None:
            self._virtual_key(previous, 0)
        if pitch is not None and self._virtual_key(pitch, self._mouse_velocity) is not False:
            self._mouse_pitch = pitch
        # Only paint a pressed face here. The real visual/recording queues
        # deliver each MIDI event once, on the same clock as the hardware.
        self._indicators()

    def release_key(self, _=None):
        if self._mouse_pitch is not None:
            self._change_key(None)

    def _refresh_hover(self):
        self._hover_job = None
        x, y = self._hover_xy
        pitch = self._pitch_at(x, y)
        if self._mouse_pitch is not None:
            self._change_key(pitch)
        self._show_pitch(pitch)

    def _show_pitch(self, pitch):
        if self._size is None or pitch == self._hover_pitch:
            return
        self._hover_pitch = pitch
        text = ""
        if pitch is not None:
            notes = ("C", "C♯", "D", "D♯", "E", "F", "F♯", "G", "G♯", "A", "A♯", "B")
            text = f"{notes[pitch % 12]}{pitch // 12 - 1}  ·  MIDI {pitch}"
        self.itemconfigure(self._pitch_id, text=text)

    def draw(self, now):
        self._clock = now
        if not self.winfo_viewable():
            return
        if self.playback is not None and not self.playback.caught_up:
            # Rebuild pedal and held-key history cooperatively. Painting the
            # partial history would briefly show notes from the wrong instant.
            if self._take_job is None:
                self._take_job = self.after_idle(self._continue_take, self.playback)
            return
        w, h = self.winfo_width(), self.winfo_height()
        if w < 180 or h < 110:
            return
        if self._size != (w, h):
            if self._resize_job is not None and self._size is not None:
                return
            self._layout(w, h)
        top, strike = self._stage
        scale = (strike - top) / HISTORY
        cutoff = now - HISTORY
        while self.model.bars and self.model.bars[0].end is not None and self.model.bars[0].end <= cutoff:
            self.model.bars.popleft()

        # Both renderers use the same clipped geometry and audio clock.
        # A short six-second viewport may move by less than a pixel per tick.
        # Keep the CPU geometry integer and pass only the phase to Direct2D.
        smooth = self._animation_profile.key == "ultra" and self._plane.gpu_active
        offset = now * scale
        scroll = int(offset) if smooth else round(offset)
        stamps = []
        self._moving = False
        for bar in self.model.bars:
            if bar.start > now or (bar.end is not None and bar.end <= cutoff):
                continue
            if bar.start > cutoff or bar.end is not None:
                self._moving = True
            y1 = min(strike - 5, max(top, strike + round(bar.start * scale) - scroll))
            end = now if bar.end is None else bar.end
            y2 = min(strike - 1, max(y1 + 4, strike + round(end * scale) - scroll))
            width = max(3, round(self._bar_width * (.57 if bar.pitch % 12 in BLACK else .75)))
            x = min(self._plane.width - width, max(0, round(self._center[bar.pitch] - self._plane_x - width / 2)))
            stamps.append((x, y1 - top, width, y2 - y1, bar.velocity, ribbon_color_key(bar.pitch, bar.velocity)))
        shift = offset - scroll if smooth and self._moving else 0.
        if stamps != self._stamps or shift != self._shift:
            self._plane.paint(stamps, shift)
            self._stamps = stamps
            self._shift = shift
        self._shown = len(stamps)
        self._indicators()

    def _indicators(self):
        pressed = {}
        for (_, pitch), held in self.model.held.items():
            pressed[pitch] = max(held.velocity, pressed.get(pitch, 0))
        if self._mouse_pitch is not None:
            pressed[self._mouse_pitch] = max(self._mouse_velocity, pressed.get(self._mouse_pitch, 0))
        for pitch in self._key_velocity.keys() | pressed.keys():
            velocity = pressed.get(pitch, 0)
            if velocity != self._key_velocity.get(pitch, 0):
                self._keyboard.set_pressed(pitch, velocity)
        self._key_velocity = pressed
        if self._count_value != self.note_count:
            self.itemconfigure(self._count_id, text=f"{self.note_count:,} 个音符")
            self._count_value = self.note_count
        pedal = max(self.model.pedals)
        if self._pedal_value != pedal:
            self.coords(self._pedal_id, self._pedal_x, 28, self._pedal_x + 64 * pedal / 127, 28)
            self.itemconfigure(self._pedal_id, state="normal" if pedal else "hidden")
            self.itemconfigure(self._pedal_number, text=str(pedal))
            self._pedal_value = pedal
