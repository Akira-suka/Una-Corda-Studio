"""Single-performance MIDI document. Public editing and playback times are seconds."""
from __future__ import annotations

from bisect import bisect_left, bisect_right
from collections import defaultdict, deque
from dataclasses import dataclass, replace
import math
import os
from pathlib import Path
import struct
from tempfile import NamedTemporaryFile


def _seconds(value):
    value = float(value)
    if not math.isfinite(value) or value < 0:
        raise ValueError("时间必须是非负有限值")
    return value


def _integer(value, low, high, label):
    if not isinstance(value, int) or not low <= value <= high:
        raise ValueError(f"{label}应在 {low} 到 {high} 之间")
    return value


def _vlq(value):
    if not 0 <= value < (1 << 28):
        raise ValueError("MIDI 事件间隔超出文件格式范围")
    parts = [value & 127]
    value >>= 7
    while value:
        parts.append(128 | (value & 127))
        value >>= 7
    return bytes(reversed(parts))


class _Reader:
    def __init__(self, data):
        self.data = data
        self.pos = 0

    def take(self, n):
        end = self.pos + n
        if end > len(self.data):
            raise ValueError("MIDI 文件截断")
        data = self.data[self.pos:end]
        self.pos = end
        return data

    def byte(self):
        return self.take(1)[0]

    def vlq(self):
        value = 0
        for _ in range(4):
            b = self.byte()
            value = (value << 7) | (b & 127)
            if b < 128:
                return value
        raise ValueError("MIDI 变长整数超过四字节")


def _message(status, a, b):
    _integer(status, 0x80, 0xef, "MIDI 状态字")
    _integer(a, 0, 127, "MIDI 数据")
    if status >> 4 in (12, 13):
        return bytes((status, a))
    return bytes((status, a, _integer(b, 0, 127, "MIDI 数据")))


def _track_events(data):
    reader = _Reader(data)
    running = None
    tick = 0
    events = []
    while reader.pos < len(data):
        tick += reader.vlq()
        first = reader.byte()
        if first >= 0x80:
            status = first
            running = status if status < 0xf0 else None
        elif running is not None:
            status = running
            reader.pos -= 1
        else:
            raise ValueError("MIDI 事件缺少状态字")
        tempo = None
        if status == 0xff:
            kind = reader.byte()
            payload = reader.take(reader.vlq())
            if kind == 0x2f:
                if payload:
                    raise ValueError("MIDI 轨道结束标记无效")
                break
            if kind == 0x51:
                if len(payload) != 3 or int.from_bytes(payload, "big") == 0:
                    raise ValueError("MIDI 速度事件无效")
                tempo = int.from_bytes(payload, "big")
            msg = bytes((status, kind)) + _vlq(len(payload)) + payload
        elif status in (0xf0, 0xf7):
            payload = reader.take(reader.vlq())
            msg = bytes((status,)) + _vlq(len(payload)) + payload
        elif status < 0xf0:
            a = reader.byte()
            b = 0 if status >> 4 in (12, 13) else reader.byte()
            msg = _message(status, a, b)
        else:
            raise ValueError(f"不支持的 MIDI 文件状态字 0x{status:02X}")
        events.append((tick, msg, tempo))
    return events, tick


class _Clock:
    """The original PPQN and tempo segments (or SMPTE timebase) survive editing."""
    def __init__(self, division=960, changes=()):
        self.division = division
        self.ticks = [0]
        self.times = [0.0]
        if division & 0x8000:
            fps_code = 256 - (division >> 8)
            ticks_per_frame = division & 255
            if fps_code not in (24, 25, 29, 30) or not ticks_per_frame:
                raise ValueError("MIDI 的 SMPTE 时间基准无效")
            fps = 30000 / 1001 if fps_code == 29 else fps_code
            self.steps = [1 / (fps * ticks_per_frame)]
        else:
            if division == 0:
                raise ValueError("MIDI 的每拍 tick 数为零")
            self.steps = [0.5 / division]
            for tick, tempo in changes:
                self.tempo_at(tick, tempo)

    def tempo_at(self, tick, tempo):
        if self.division & 0x8000:
            return
        if tick != self.ticks[-1]:
            self.times.append(self.time(tick))
            self.ticks.append(tick)
            self.steps.append(0.)
        self.steps[-1] = tempo / (1_000_000 * self.division)

    def time(self, tick):
        i = bisect_right(self.ticks, tick) - 1
        return self.times[i] + (tick - self.ticks[i]) * self.steps[i]

    def tick(self, time):
        i = bisect_right(self.times, time) - 1
        return self.ticks[i] + round((time - self.times[i]) / self.steps[i])


@dataclass(frozen=True)
class _Event:
    time: float
    order: int
    message: bytes
    rank: float | None = None

    def sort_key(self):
        return (self.time, self.order if self.rank is None else self.rank, self.order)


@dataclass(frozen=True)
class _MidiSnapshot:
    division: int
    duration: float
    events: list[_Event]

    def midi_bytes(self):
        # Reserve the header so a long take needs only one serialization buffer.
        track = bytearray(22)
        previous = 0
        # A time splice can move a tempo marker to a different second. Derive
        # the tick conversion from the tempo events actually being written.
        clock = _Clock(self.division)
        for e in self.events:
            tick = clock.tick(e.time)
            track.extend(_vlq(tick - previous))
            track.extend(e.message)
            if e.message[:2] == b"\xff\x51":
                clock.tempo_at(tick, int.from_bytes(e.message[-3:], "big"))
            previous = tick
        track.extend(_vlq(clock.tick(self.duration) - previous))
        track.extend(b"\xff\x2f\x00")
        struct.pack_into(">4sIHHH4sI", track, 0, b"MThd", 6, 0, 1, self.division,
                         b"MTrk", len(track) - 22)
        return track


@dataclass(frozen=True)
class Note:
    start: float
    end: float
    pitch: int
    velocity: int
    channel: int
    release_velocity: int
    _on: int
    _off: int

    @property
    def event_id(self):
        return self._on


@dataclass(frozen=True)
class Pedal:
    time: float
    value: int
    channel: int
    _id: int
    controller: int = 64

    @property
    def event_id(self):
        return self._id


@dataclass(frozen=True)
class MidiClip:
    """An independent time selection, including leading and trailing silence."""
    duration: float
    events: tuple[tuple[float, bytes], ...]
    initial: tuple[bytes, ...]


def _releases_channel(msg):
    return msg[0] >> 4 == 11 and (msg[1] == 120 or msg[1] >= 123)


def _setting_key(msg):
    status = msg[0]
    kind = status >> 4
    if kind == 11 and msg[1] < 120 and msg[1] not in (96, 97):
        return status, msg[1]
    if kind in (12, 13, 14):
        return status, None
    if status == 0xff and msg[1] in (0x51, 0x58, 0x59):
        return status, msg[1]
    return None


def _remember(settings, msg):
    if msg[0] >> 4 == 11 and msg[1] == 121:
        # Reset controllers releases the pedals and recentres bend. The bank,
        # volume, pan and program remain in effect.
        channel = msg[0] & 15
        for key in list(settings):
            status, number = key
            if status == (0xb0 | channel) and number not in (0, 32, 7, 10):
                del settings[key]
            elif status in (0xd0 | channel, 0xe0 | channel):
                del settings[key]
    key = _setting_key(msg)
    if key is not None:
        settings.pop(key, None)
        settings[key] = msg


def _default_setting(key):
    status, sub = key
    if status == 0xff:
        return {0x51: bytes.fromhex("ff 51 03 07 a1 20"),
                0x58: bytes.fromhex("ff 58 04 04 02 18 08"), 0x59: bytes.fromhex("ff 59 02 00 00")}[sub]
    if status >> 4 == 11:
        value = {7: 100, 10: 64, 11: 127, 98: 127, 99: 127, 100: 127, 101: 127}.get(sub, 0)
        return bytes((status, sub, value))
    return bytes((status, 0, 64)) if status >> 4 == 14 else bytes((status, 0))


def _restore_settings(previous, desired, release_pedals=False):
    # On insertion the material on each side is independent. Lift its sustain
    # before the next phrase, even if the next phrase starts at the same depth.
    current = previous.copy()
    if release_pedals:
        for key, msg in previous.items():
            if msg[0] >> 4 == 11 and msg[1] in (64, 66, 69) and msg[2] > 0:
                current[key] = msg[:2] + b"\0"
                yield current[key]
    ordered = [key for key in current if key not in desired] + list(desired)
    for key in ordered:
        default = _default_setting(key)
        target = desired.get(key, default)
        if current.get(key, default) != target:
            yield target


class _ChaseChannel:
    """State needed to restart one piano channel in the middle of a take."""
    def __init__(self):
        self.controls = {}
        self.patch_bank = ()
        self.held = defaultdict(deque)
        self.sostenuto = 0
        self.latched = set()
        self.pressure = {}

    def release(self, msg):
        """Remove pre-cursor strikes. True means this note-off consumed one."""
        kind, pitch = msg[0] >> 4, msg[1]
        if kind == 8 or (kind == 9 and msg[2] == 0):
            held = self.held.get(pitch)
            if held:
                self.latched.discard(held.popleft().order)
                return True
        elif _releases_channel(msg):
            self.held.clear()
            self.latched.clear()
        return False

    def receive(self, event):
        msg = event.message
        kind, a = msg[0] >> 4, msg[1]
        b = msg[2] if len(msg) == 3 else 0
        if kind == 9 and b:
            self.held[a].append(event)
        elif kind in (8, 9):
            self.release(msg)
        elif kind == 10:
            self.pressure[a] = event
        elif kind == 11:
            if _releases_channel(msg):
                self.release(msg)
                return
            if a == 121:
                self.sostenuto = 0
                self.latched.clear()
                self.controls.pop((11, 66), None)
                self.pressure.clear()
            elif a == 66:
                if self.sostenuto < 64 <= b:
                    self.latched = {e.order for held in self.held.values() for e in held}
                elif b < 64:
                    self.latched.clear()
                self.sostenuto = b
            self.controls[kind, a] = event
        else:
            if kind == 12:
                # A later bank select may be pending for a future program.
                self.patch_bank = tuple(self.controls[11, cc] for cc in (0, 32)
                                        if (11, cc) in self.controls)
            self.controls[kind, None] = event

    def prefix(self):
        cc66 = self.controls.get((11, 66))
        settings = set(self.controls.values()) | set(self.patch_bank)
        if cc66 and self.sostenuto >= 64:
            settings.remove(cc66)
        # Make the instrument enter its program, CC, pressure and bend state
        # before sending any chased note-on, including continuously valued CC64.
        for e in sorted(settings, key=_Event.sort_key):
            yield e.message
        voices = sorted((on for held in self.held.values() for on in held), key=_Event.sort_key)
        if cc66 and self.sostenuto >= 64:
            for on in voices:
                if on.order in self.latched:
                    yield on.message
            yield cc66.message
        for on in voices:
            if on.order not in self.latched:
                yield on.message
        for pitch in sorted({on.message[1] for on in voices} & self.pressure.keys()):
            yield self.pressure[pitch].message


class Document:
    def __init__(self):
        self.source_track_count = 1
        self._clock = _Clock()
        self._end = 0.0
        self._items = {}
        self._next_order = 0
        self._history = []
        self._future = []
        self._next_revision = 1
        self._sorted = None
        self._notes = None
        self._pedals = None

    def _make(self, time, message):
        event = _Event(time, self._next_order, message)
        self._next_order += 1
        return event

    def _append(self, time, message):
        event = self._make(time, message)
        self._items[event.order] = event
        return event

    @classmethod
    def load(cls, path):
        return cls.from_bytes(Path(path).read_bytes())

    @classmethod
    def from_bytes(cls, data):
        reader = _Reader(data)
        if reader.take(4) != b"MThd":
            raise ValueError("文件缺少标准 MIDI 文件头")
        header = reader.take(int.from_bytes(reader.take(4), "big"))
        if len(header) < 6:
            raise ValueError("MIDI 文件头太短")
        fmt, count, division = struct.unpack(">HHH", header[:6])
        if fmt not in (0, 1) or not count or (fmt == 0 and count != 1):
            raise ValueError("仅支持标准 MIDI 文件 0 型和 1 型")
        all_events = []
        last_tick = 0
        seen = 0
        while seen < count:
            chunk = reader.take(4)
            data = reader.take(int.from_bytes(reader.take(4), "big"))
            if chunk != b"MTrk":
                continue
            track, end = _track_events(data)
            all_events.extend(track)
            last_tick = max(last_tick, end)
            seen += 1
        # Stable sort retains the source order within each track, including
        # coincident key releases, restrikes, pedal changes, and tempo changes.
        all_events.sort(key=lambda e: e[0])
        result = cls()
        result.source_track_count = count
        result._clock = _Clock(division, ((tick, tempo) for tick, _, tempo in all_events
                                          if tempo is not None))
        for tick, msg, _ in all_events:
            result._append(result._clock.time(tick), msg)
        result._end = result._clock.time(last_tick)
        result._close_gates(result._end, release_pedals=False)
        return result

    @classmethod
    def from_events(cls, events, end=None, *, close_gates=True):
        result = cls()
        for time, status, a, b in events:
            result._append(_seconds(time), _message(status, a, b))
        result._end = max((_seconds(end) if end is not None else 0.0),
                          max((e.time for e in result._items.values()), default=0.0))
        if close_gates:
            result._close_gates(result._end, release_pedals=True)
        return result

    def _close_gates(self, end, release_pedals):
        # Stopping a live take can precede the human player's key/pedal release.
        # Synthesize releases in the file only: they never affect live monitoring.
        held = defaultdict(int)
        pedals = {}
        for e in sorted(self._items.values(), key=_Event.sort_key):
            msg = e.message
            kind = msg[0] >> 4
            if kind not in (8, 9, 11):
                continue
            channel, a, b = msg[0] & 15, msg[1], msg[2]
            if kind in (8, 9):
                key = (channel, a)
                if kind == 9 and b:
                    held[key] += 1
                elif held[key]:
                    held[key] -= 1
            elif _releases_channel(msg):
                for key in [key for key in held if key[0] == channel]:
                    del held[key]
            elif a in (64, 66, 67, 69):
                pedals[channel, a] = b
            elif a == 121:
                pedals = {k: v for k, v in pedals.items() if k[0] != channel}
        for (channel, key), count in held.items():
            for _ in range(count):
                self._append(end, bytes((0x80 | channel, key, 0)))
        if release_pedals:
            for (channel, cc), value in pedals.items():
                if value:
                    self._append(end, bytes((0xb0 | channel, cc, 0)))

    def _ordered(self):
        if self._sorted is None:
            self._sorted = sorted(self._items.values(), key=_Event.sort_key)
        return self._sorted

    @property
    def notes(self):
        if self._notes is None:
            active = defaultdict(deque)
            notes = []
            for event in self._ordered():
                msg = event.message
                kind = msg[0] >> 4
                if _releases_channel(msg):
                    channel = msg[0] & 15
                    for key in [key for key in active if key[0] == channel]:
                        for on in active.pop(key):
                            notes.append(Note(on.time, event.time, key[1], on.message[2],
                                              channel, 0, on.order, event.order))
                    continue
                if kind not in (8, 9):
                    continue
                key = (msg[0] & 15, msg[1])
                if kind == 9 and msg[2]:
                    active[key].append(event)
                elif active[key]:
                    on = active[key].popleft()
                    notes.append(Note(on.time, event.time, key[1], on.message[2], key[0],
                                      msg[2] if kind == 8 else 0, on.order, event.order))
            self._notes = sorted(notes, key=lambda n: (n.start, n._on))
        return self._notes

    @property
    def pedals(self):
        if self._pedals is None:
            self._pedals = [Pedal(e.time, e.message[2], e.message[0] & 15, e.order)
                            for e in self._ordered()
                            if e.message[0] >> 4 == 11 and e.message[1] == 64]
        return self._pedals

    @property
    def duration(self):
        items = self._ordered()
        return max(self._end, items[-1].time if items else 0.0)

    def events(self):
        """Channel messages for VSL. Metadata and SysEx survive MIDI file saves."""
        return self.channel_events(self._ordered())

    @staticmethod
    def channel_events(ordered):
        # _apply replaces the sorted list. A reader holding the old list of
        # frozen events has a stable revision without copying it under a lock.
        for e in ordered:
            msg = e.message
            if msg[0] < 0xf0:
                yield e.time, msg[0], msg[1], msg[2] if len(msg) == 3 else 0

    def events_from(self, seconds):
        """Restart keys held across the cursor at their original attack velocity."""
        start = _seconds(seconds)
        if start == 0:
            yield from self.events()
            return
        if start > self.duration:
            return
        events = self._ordered()
        channels = {}
        first = 0
        while first < len(events) and events[first].time < start:
            event = events[first]
            if event.message[0] < 0xf0:
                channel = event.message[0] & 15
                if channel not in channels:
                    channels[channel] = _ChaseChannel()
                channels[channel].receive(event)
            first += 1
        # A piano tail already released into the pedals has no new hammer strike.
        # A key ending exactly at the cursor is also outside the sounding interval.
        # Consume its matching off here so it cannot cut a same-key retrigger.
        consumed = set()
        for i in range(first, len(events)):
            e = events[i]
            if e.time != start:
                break
            msg = e.message
            state = channels.get(msg[0] & 15)
            if msg[0] < 0xf0 and state is not None and state.release(msg):
                consumed.add(e.order)
        for state in channels.values():
            for msg in state.prefix():
                yield 0.0, msg[0], msg[1], msg[2] if len(msg) == 3 else 0
        for i in range(first, len(events)):
            e = events[i]
            msg = e.message
            if msg[0] < 0xf0 and e.order not in consumed:
                yield e.time - start, msg[0], msg[1], msg[2] if len(msg) == 3 else 0

    def midi_snapshot(self):
        # Edits replace the ordered list. Its frozen events remain valid while
        # the recovery worker serializes this revision without copying the map.
        return _MidiSnapshot(self._clock.division, self.duration, self._ordered())

    def save(self, path):
        path = Path(path)
        data = self.midi_snapshot().midi_bytes()
        temp = None
        try:
            with NamedTemporaryFile(dir=path.parent, delete=False) as stream:
                temp = Path(stream.name)
                stream.write(data)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temp, path)
        finally:
            if temp:
                temp.unlink(missing_ok=True)

    @staticmethod
    def _note_args(start, end, pitch, velocity, *, allow_instant=False):
        start, end = _seconds(start), _seconds(end)
        if end < start or (end == start and not allow_instant):
            raise ValueError("音符结束时间必须晚于起点")
        _integer(pitch, 0, 127, "音高")
        _integer(velocity, 1, 127, "力度")
        return start, end

    def add_note(self, start, end, pitch, velocity, channel=0, release_velocity=0):
        return self.add_notes([(start, end, pitch, velocity, channel, release_velocity)])[0]

    def add_notes(self, specs):
        pairs = {}
        order = self._next_order
        for start, end, pitch, velocity, channel, release_velocity in specs:
            start, end = self._note_args(start, end, pitch, velocity)
            _integer(channel, 0, 15, "MIDI 通道")
            _integer(release_velocity, 0, 127, "松键力度")
            pairs[order] = (_Event(start, order, bytes((0x90 | channel, pitch, velocity))),
                            _Event(end, order + 1, bytes((0x80 | channel, pitch, release_velocity))))
            order += 2
        self._commit_notes((), pairs, set(pairs))
        self._next_order = order
        return tuple(pairs)

    def update_note(self, index, start, end, pitch, velocity):
        return self.update_notes([(index, start, end, pitch, velocity)])[0]

    def update_notes(self, edits):
        removed, pairs, moved = [], {}, set()
        for index, start, end, pitch, velocity in edits:
            note = self.notes[index]
            # MIDI can contain a release on the same tick as its strike. A
            # velocity-only edit must preserve both original timestamps.
            instant = note.start == note.end == start == end and pitch == note.pitch
            start, end = self._note_args(start, end, pitch, velocity, allow_instant=instant)
            on, off = self._items[note._on], self._items[note._off]
            if on.order in pairs:
                raise ValueError("同一个音符不能在一次操作中出现两次")
            removed.append(on)
            if _releases_channel(off.message):
                # A channel-mode event may close a whole chord. Leave it in
                # place, and give only a retimed note its own release.
                if end != note.end:
                    off = self._make(end, bytes((0x80 | note.channel, pitch, 0)))
            else:
                removed.append(off)
                off = replace(off, time=end, message=bytes((off.message[0], pitch, off.message[2])))
            pairs[on.order] = (replace(on, time=start, message=bytes((on.message[0], pitch, velocity))), off)
            if (start, end, pitch) != (note.start, note.end, note.pitch):
                moved.add(on.order)
        self._commit_notes(tuple(removed), pairs, moved)
        return tuple(pairs)

    def _commit_notes(self, removed, pairs, moved):
        # Check only the final arrangement of affected channel/pitch lanes. Old
        # overlapping strikes may retain their timing when only velocity changes.
        lanes = defaultdict(list)
        stops = defaultdict(list)
        if moved:
            for event in self._ordered():
                if _releases_channel(event.message):
                    stops[event.message[0] & 15].append(event)
        for key in moved:
            on, off = pairs[key]
            channel = on.message[0] & 15
            cuts = stops.get(channel)
            if cuts:
                # A channel-wide release cannot be moved for just one note.
                # At the boundary itself, a new strike belongs after the cut.
                i = bisect_right(cuts, on.time, key=lambda e: e.time)
                if i < len(cuts) and cuts[i].time < off.time:
                    raise ValueError("音符不能跨过该通道的全部松键事件，请缩短音符或调整起点")
                if i and cuts[i-1].time == on.time and on.sort_key() < cuts[i-1].sort_key():
                    on = replace(on, rank=cuts[i-1].sort_key()[1] + .25)
                if i < len(cuts) and cuts[i].time == off.time and off.sort_key() > cuts[i].sort_key():
                    off = replace(off, rank=cuts[i].sort_key()[1] - .25)
                pairs[key] = on, off
            lanes[channel, on.message[1]].append((on, off))
        if lanes:
            for note in self.notes:
                lane = lanes.get((note.channel, note.pitch))
                if lane is not None and note._on not in moved:
                    lane.append((self._items[note._on], self._items[note._off]))
        for lane in lanes.values():
            end_any = end_moved = -1.
            first_on_rank = {}
            for on, off in sorted(lane, key=lambda pair: (pair[0].time, pair[1].time)):
                moving = on.order in moved
                if on.time < (end_any if moving else end_moved):
                    raise ValueError("同一通道的同音高音符不能重叠，请移开或缩短其中一个音符")
                end_any = max(end_any, off.time)
                if moving:
                    end_moved = max(end_moved, off.time)
                rank = on.sort_key()[1]
                first_on_rank[on.time] = min(first_on_rank.get(on.time, rank), rank)

            # At a shared boundary put every release before the next strike.
            # Re-rank only edited edges, leaving all unrelated messages in order.
            last_off_rank = {}
            for on, off in lane:
                rank = off.sort_key()[1]
                first = first_on_rank.get(off.time)
                if on.order in moved and first is not None and rank >= first and not _releases_channel(off.message):
                    rank = first - .25
                    pairs[on.order] = (on, replace(off, rank=rank))
                last_off_rank[off.time] = max(last_off_rank.get(off.time, rank), rank)
            for on, _ in lane:
                last = last_off_rank.get(on.time)
                if on.order in moved and last is not None and on.sort_key()[1] <= last:
                    pairs[on.order] = (replace(on, rank=last + .25), pairs[on.order][1])
        self._edit(removed, tuple(event for pair in pairs.values() for event in pair
                                  if not _releases_channel(event.message)))

    def delete_note(self, index):
        self.delete_notes([index])

    def delete_notes(self, indices):
        removed = []
        seen = set()
        for index in indices:
            note = self.notes[index]
            if note._on in seen:
                raise ValueError("同一个音符不能在一次操作中出现两次")
            seen.add(note._on)
            removed.append(self._items[note._on])
            off = self._items[note._off]
            if not _releases_channel(off.message):
                removed.append(off)
        self._edit(tuple(removed), ())

    def add_pedal(self, time, value, channel=0):
        _integer(channel, 0, 15, "MIDI 通道")
        event = self._make(_seconds(time), _message(0xb0 | channel, 64, value))
        self._edit((), (event,))
        return event.order

    def update_pedal(self, index, time, value):
        pedal = self._items[self.pedals[index]._id]
        event = replace(pedal, time=_seconds(time), message=_message(pedal.message[0], 64, value))
        self._edit((pedal,), (event,))
        return event.order

    def pedal_insert_position(self, index, time):
        """Insertion boundary in the current list, before removing the dragged event."""
        event = self._items[self.pedals[index].event_id]
        key = (time, *event.sort_key()[1:])
        return bisect_left(self.pedals, key, key=lambda p: self._items[p.event_id].sort_key())

    def delete_pedal(self, index):
        self._edit((self._items[self.pedals[index]._id],), ())

    def _range(self, start, end):
        start, end = _seconds(start), _seconds(end)
        if not start < end <= self.duration:
            raise ValueError("区间起点必须早于终点，终点不能超过全曲时长")
        return start, end

    def _settings_before(self, time):
        settings = {}
        for event in self._ordered():
            if event.time >= time:
                break
            _remember(settings, event.message)
        return settings

    def copy_range(self, start, end):
        start, end = self._range(start, end)
        # Clip paired note bodies, rather than picking only the messages that
        # fall inside. A held key therefore has both a strike and a release.
        note_edges = {}
        clipped_releases = []
        for note in self.notes:
            if (note.start < end and note.end > start) or start <= note.start == note.end < end:
                note_edges[note._on] = max(note.start, start)
                if _releases_channel(self._items[note._off].message):
                    if note.end >= end:
                        clipped_releases.append((end - start, bytes((0x80 | note.channel, note.pitch, 0))))
                else:
                    note_edges[note._off] = min(note.end, end)
        items = []
        for event in self._ordered():
            if event.message[0] >> 4 in (8, 9):
                if event.order in note_edges:
                    items.append((note_edges[event.order] - start, event.message))
            elif start <= event.time < end:
                items.append((event.time - start, event.message))
        items.extend(clipped_releases)
        return MidiClip(end - start, tuple(items), tuple(self._settings_before(start).values()))

    def _commit_timeline(self, timeline, end):
        # The input is already in playback order. At a splice, a chased control
        # or release must precede an original note at exactly the same time,
        # even when the synthetic event has a newer, larger identity.
        first = 0
        while first < len(timeline):
            stop = first + 1
            while stop < len(timeline) and timeline[stop].time == timeline[first].time:
                stop += 1
            if any(timeline[i-1].sort_key() > timeline[i].sort_key() for i in range(first+1, stop)):
                for i in range(first, stop):
                    timeline[i] = replace(timeline[i], rank=i-first)
            first = stop
        items = {e.order: e for e in timeline}
        removed = tuple(e for i, e in self._items.items() if e != items.get(i))
        added = tuple(e for i, e in items.items() if e != self._items.get(i))
        self._edit(removed, added, end)

    def delete_range(self, start, end):
        start, end = self._range(start, end)
        if start == 0 and end == self.duration:
            self._edit(tuple(self._items.values()), (), 0.)
            return
        self._splice(start, end, None)

    def paste_range(self, at, clip):
        at = _seconds(at)
        if not isinstance(clip, MidiClip):
            raise ValueError("剪贴板没有时间区间")
        self._splice(at, at, clip)
        return at + clip.duration

    def _splice(self, start, end, clip):
        resume = start + (clip.duration if clip else 0.)
        events = self._ordered()
        left = [e for e in events if e.time < start]
        close_left, open_right, skip = [], [], set()
        for note in self.notes:
            on, off = self._items[note._on], self._items[note._off]
            shared = _releases_channel(off.message)
            release = bytes((0x80 | note.channel, note.pitch, 0)) if shared else off.message
            if note.start < start <= note.end:
                if note.end <= end:
                    if shared:
                        close_left.append(self._make(start, release))
                    else:
                        close_left.append(off)
                        skip.add(off.order)
                elif clip:
                    # An insertion splits a straddling note into two. A
                    # deletion simply shortens it without an audible restrike.
                    close_left.append(self._make(start, release))
                    open_right.append(self._make(start, on.message))
            elif start <= note.start < end:
                if note.end > end:
                    open_right.append(on)
                elif note.end == end and not shared:
                    skip.add(off.order)

        left.extend(replace(e, time=start) for e in sorted(close_left, key=_Event.sort_key))
        original = self._settings_before(start)
        if clip:
            settings = {_setting_key(msg): msg for msg in clip.initial}
            left.extend(self._make(start, msg) for msg in _restore_settings(original, settings, True))
            for offset, msg in clip.events:
                left.append(self._make(start + offset, msg))
                _remember(settings, msg)
            left.extend(self._make(resume, msg) for msg in _restore_settings(settings, original, True))
        elif end < self.duration:
            desired = original.copy()
            pedal_lows = {}
            for e in events:
                if e.time >= end:
                    break
                if e.time < start:
                    continue
                msg = e.message
                if msg[0] >> 4 == 11:
                    depths = ((msg[1], msg[2]),) if msg[1] != 121 else ((64, 0), (66, 0), (69, 0))
                    for cc, depth in depths:
                        key = (msg[0], cc)
                        previous = original.get(key)
                        if cc in (64, 66, 69) and previous and (depth == 0 or depth < 64 <= previous[2]):
                            pedal_lows[key] = min(depth, pedal_lows.get(key, 127))
                _remember(desired, msg)
            # A release and re-pedal within the removed interval must damp
            # the old phrase. Equal pedal depths alone would leave it ringing.
            for key, depth in pedal_lows.items():
                target = desired.get(key)
                if target and depth < min(original[key][2], target[2]):
                    original[key] = target[:2] + bytes((depth,))
                    left.append(self._make(resume, original[key]))
            left.extend(self._make(resume, msg) for msg in _restore_settings(original, desired))
        left.extend(replace(e, time=resume) for e in sorted(open_right, key=_Event.sort_key))
        left.extend(replace(e, time=resume + (e.time - end)) for e in events
                    if e.time >= end and e.order not in skip)
        duration = resume + max(0., self.duration - end)
        self._commit_timeline(left, duration)

    def scale_range(self, start, end, factor):
        start, end = self._range(start, end)
        factor = float(factor)
        if not math.isfinite(factor) or factor <= 0:
            raise ValueError("播放倍速必须为正数")
        if factor == 1:
            return end
        resume = _seconds(start + (end - start) / factor)
        tempo_key = (0xff, 0x51)
        before = self._settings_before(start).get(tempo_key, _default_setting(tempo_key))
        tempo = before

        def scaled(msg):
            value = int.from_bytes(msg[-3:], "big") / factor
            if not .5 < value < 0xffffff + .5:
                raise ValueError("此倍速超出 MIDI 可记录的速度范围")
            return msg[:3] + round(value).to_bytes(3, "big")

        events = self._ordered()
        prefix = [e for e in events if e.time < start]
        middle = []
        for event in events:
            if start <= event.time < end:
                msg = event.message
                if _setting_key(msg) == tempo_key:
                    tempo = msg
                    msg = scaled(tempo)
                middle.append(replace(event, time=start + (event.time-start) / factor, message=msg))
        # Keep the musical beat lengths when the MIDI is opened in another
        # host. Restore the original tempo when the unscaled suffix starts.
        if not any(e.time == start and _setting_key(e.message) == tempo_key for e in middle):
            prefix.append(self._make(start, scaled(before)))
        prefix.extend(middle)
        if not any(e.time == end and _setting_key(e.message) == tempo_key for e in events):
            prefix.append(self._make(resume, tempo))
        prefix.extend(replace(e, time=resume + (e.time-end)) for e in events if e.time >= end)
        self._commit_timeline(prefix, resume + (self.duration-end))
        return resume

    def _apply(self, removed, added):
        for e in removed:
            del self._items[e.order]
        for e in added:
            self._items[e.order] = e
        self._sorted = self._notes = self._pedals = None

    def _edit(self, removed, added, end=None):
        end = self._end if end is None else end
        if removed != added or end != self._end:
            self._apply(removed, added)
            self._history.append((removed, added, self._next_revision, self._end, end))
            self._end = end
            self._next_revision += 1
            self._future.clear()

    @property
    def revision(self):
        # A fresh edit after undo must not match the saved revision on the discarded branch.
        return self._history[-1][2] if self._history else 0

    @property
    def can_undo(self):
        return bool(self._history)

    @property
    def can_redo(self):
        return bool(self._future)

    def undo(self):
        if not self._history:
            return False
        change = self._history.pop()
        removed, added, _, self._end, _ = change
        self._apply(added, removed)
        self._future.append(change)
        return True

    def redo(self):
        if not self._future:
            return False
        change = self._future.pop()
        removed, added, _, _, self._end = change
        self._apply(removed, added)
        self._history.append(change)
        return True
