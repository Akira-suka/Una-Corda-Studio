"""Render a single piano performance through the selected local Synchron preset."""
import argparse
from contextlib import contextmanager, ExitStack
import ctypes as ct
import json
import math
import os
from pathlib import Path
import struct
import sys
import tempfile
import wave

import numpy as np


from audio_preferences import MIN_EXPORT_RATE, MAX_EXPORT_RATE

BLOCK = 256
FORMATS = {".wav": 0x010000, ".aif": 0x020000, ".aiff": 0x020000, ".flac": 0x170000}
FLOATS = ct.POINTER(ct.c_float)
BYTES = ct.POINTER(ct.c_ubyte)


def _bind(lib, name, result, *args):
    func = getattr(lib, name)
    func.restype, func.argtypes = result, args
    return func


def _codec_dir(dll):
    for root in (os.getenv("AUDACITY_DIR"), Path(os.getenv("ProgramFiles", "C:/Program Files")) / "Audacity"):
        if root and (Path(root) / dll).is_file():
            return Path(root).resolve()
    return None


class _SoundInfo(ct.Structure):
    _fields_ = [("frames", ct.c_int64), ("rate", ct.c_int), ("channels", ct.c_int),
                ("format", ct.c_int), ("sections", ct.c_int), ("seekable", ct.c_int)]


@contextmanager
def _pcm_writer(lib, path, ext, rate):
    open_file = _bind(lib, "sf_wchar_open", ct.c_void_p, ct.c_wchar_p, ct.c_int, ct.POINTER(_SoundInfo))
    write = _bind(lib, "sf_writef_float", ct.c_int64, ct.c_void_p, FLOATS, ct.c_int64)
    close = _bind(lib, "sf_close", ct.c_int, ct.c_void_p)
    describe = _bind(lib, "sf_strerror", ct.c_char_p, ct.c_void_p)
    info = _SoundInfo(0, rate, 2, FORMATS[ext] | 0x0003, 0, 0)  # PCM_24
    handle = open_file(str(path), 0x20, ct.byref(info))
    if not handle:
        raise OSError(describe(None).decode(errors="replace"))

    def write_block(data):
        if write(handle, data.ctypes.data_as(FLOATS), len(data)) != len(data):
            raise OSError(describe(handle).decode(errors="replace"))
    try:
        yield write_block
    finally:
        if close(handle) != 0:
            raise OSError("音频文件写入失败，请检查可用空间。")


@contextmanager
def _mp3_writer(lib, path, rate):
    ptr = ct.c_void_p
    close = _bind(lib, "lame_close", ct.c_int, ptr)
    handle = _bind(lib, "lame_init", ptr)()
    if not handle:
        raise RuntimeError("无法初始化 MP3 编码器。")
    try:
        for name, value in (("lame_set_in_samplerate", rate), ("lame_set_num_channels", 2),
                            ("lame_set_out_samplerate", 44100 if rate == 44100 else 48000),
                            ("lame_set_brate", 320), ("lame_set_quality", 2)):
            if _bind(lib, name, ct.c_int, ptr, ct.c_int)(handle, value) < 0:
                raise RuntimeError("MP3 编码器拒绝音频参数。")
        if _bind(lib, "lame_init_params", ct.c_int, ptr)(handle) < 0:
            raise RuntimeError("MP3 编码器无法应用参数。")
        encode = _bind(lib, "lame_encode_buffer_interleaved_ieee_float", ct.c_int,
                       ptr, FLOATS, ct.c_int, BYTES, ct.c_int)
        flush = _bind(lib, "lame_encode_flush", ct.c_int, ptr, BYTES, ct.c_int)
        tag = _bind(lib, "lame_get_lametag_frame", ct.c_size_t, ptr, BYTES, ct.c_size_t)
        buf = (ct.c_ubyte * (BLOCK * 2 + 8192))()
        with path.open("wb") as stream:
            def emit(count):
                if count < 0:
                    raise RuntimeError(f"MP3 编码失败 ({count})。")
                if count:
                    stream.write(bytes(buf[:count]))

            def write_block(data):
                emit(encode(handle, data.ctypes.data_as(FLOATS), len(data), buf, len(buf)))
            yield write_block
            emit(flush(handle, buf, len(buf)))
            # Replace LAME's reserved first frame with its duration and gapless trim values.
            size = tag(handle, buf, len(buf))
            if size > len(buf):
                raise RuntimeError("MP3 时长标记超过缓冲容量。")
            if size:
                stream.seek(0)
                emit(size)
    finally:
        close(handle)


def _pcm24(data, *, big_endian=False):
    samples = np.rint(data * 8388607).astype("<i4", order="C")
    packed = samples.view(np.uint8).reshape(-1, 4)[:, :3]
    return (packed[:, ::-1] if big_endian else packed).tobytes()


@contextmanager
def _wav_writer(path, rate):
    with wave.open(str(path), "wb") as stream:
        stream.setparams((2, 3, rate, 0, "NONE", "not compressed"))
        yield lambda data: stream.writeframesraw(_pcm24(data))


@contextmanager
def _aiff_writer(path, rate):
    # COMM stores an 80-bit extended sample rate, including the explicit leading bit.
    exponent = rate.bit_length() - 1
    extended_rate = struct.pack(">HQ", 16383 + exponent, rate << (63 - exponent))
    header = struct.Struct(">4sI4s4sIHIH10s4sIII")
    with path.open("wb") as stream:
        stream.write(bytes(header.size))
        yield lambda data: stream.write(_pcm24(data, big_endian=True))
        size = stream.tell()
        if size - 8 > 0xffffffff:
            raise ValueError("AIFF 文件超过 4 GiB，请缩短演奏或选择 FLAC。")
        # Stereo 24-bit frames are six bytes; SSND needs no alignment pad.
        pcm_size = size - header.size
        stream.seek(0)
        stream.write(header.pack(b"FORM", size - 8, b"AIFF", b"COMM", 18, 2, pcm_size // 6, 24,
                                 extended_rate, b"SSND", pcm_size + 8, 0, 0))


@contextmanager
def audio_writer(path, ext, rate):
    if ext in {".wav", ".aif", ".aiff"}:
        writer = _wav_writer if ext == ".wav" else _aiff_writer
        with writer(path, rate) as write:
            yield write
        return
    dll = "libmp3lame.dll" if ext == ".mp3" else "sndfile.dll"
    root = _codec_dir(dll)
    if not root:
        raise RuntimeError(f"{ext} 编码需要 {dll}。请安装 64 位 Audacity，或通过 AUDACITY_DIR 指定目录。")
    with ExitStack() as stack:
        try:
            stack.enter_context(os.add_dll_directory(str(root)))
            lib = ct.CDLL(str(root / dll))
        except OSError as exc:
            raise RuntimeError(f"{ext} 编码器加载失败，请检查 64 位 {dll} 及其依赖：{exc}") from exc
        try:
            writer = _mp3_writer(lib, path, rate) if ext == ".mp3" else _pcm_writer(lib, path, ext, rate)
            write = stack.enter_context(writer)
        except AttributeError as exc:
            raise RuntimeError(f"{ext} 编码器 {dll} 缺少所需入口：{exc}") from exc
        yield write


def _seconds(value):
    if type(value) not in (int, float) or not math.isfinite(value) or value < 0:
        raise ValueError("事件时间和演奏时长须为非负有限秒数。")
    return value


def timeline(score, rate):
    if not isinstance(score, dict) or not isinstance(score.get("events"), list):
        raise ValueError("缺少 MIDI 事件列表。")
    end = round(_seconds(score.get("duration")) * rate)
    events = []
    for row in score["events"]:
        if not isinstance(row, (list, tuple)) or len(row) != 4:
            raise ValueError("MIDI 事件必须包含秒数、状态字节和两个数据字节。")
        sec, status, a, b = row
        if (any(type(x) is not int for x in (status, a, b)) or not 128 <= status <= 239
                or not 0 <= a <= 127 or not 0 <= b <= 127):
            raise ValueError("MIDI 事件包含无效字节。")
        frame = round(_seconds(sec) * rate)
        events.append((frame, status, a, b))
        end = max(end, frame)
    if not any(status & 0xf0 == 0x90 and b for _, status, _, b in events):
        raise ValueError("演奏为空，没有可导出的按键。")
    # Stable sorting preserves the order of pedal, note-off and retrigger at the same tick.
    events.sort(key=lambda event: event[0])
    down, pedals = set(), set()
    for _, status, a, b in events:
        cmd, ch = status & 0xf0, status & 15
        if cmd == 0x90 and b:
            down.add((ch, a))
        elif cmd in (0x80, 0x90):
            down.discard((ch, a))
        elif cmd == 0xb0 and a in (64, 66, 69):
            # Preserve half-pedal values. Even a position below 64 may extend VSL's decay.
            (pedals.add if b else pedals.discard)((ch, a))
        elif cmd == 0xb0 and (a == 120 or a >= 123):
            down = {key for key in down if key[0] != ch}
        elif cmd == 0xb0 and a == 121:
            pedals = {pedal for pedal in pedals if pedal[0] != ch}
    # Stopping a recording mid-gesture may leave notes or pedals physically held.
    events.extend((end, 0x80 | ch, key, 64) for ch, key in sorted(down))
    events.extend((end, 0xb0 | ch, cc, 0) for ch, cc in sorted(pedals))
    return events, end


def render(score, preset, output, rate, synth_factory, progress, cancel_file=None):
    def check_cancelled():
        if cancel_file is not None and cancel_file.exists():
            raise InterruptedError("导出已取消。")

    check_cancelled()
    if not isinstance(rate, int) or not MIN_EXPORT_RATE <= rate <= MAX_EXPORT_RATE:
        raise ValueError("采样率必须在 22050 到 192000 Hz 之间。")
    ext = output.suffix.lower()
    if ext not in FORMATS and ext != ".mp3":
        raise ValueError("请选择 WAV、FLAC、MP3 或 AIFF。")
    if not preset.is_file():
        raise FileNotFoundError(f"找不到所选预设：{preset}")
    events, end = timeline(score, rate)
    # Create the temporary file on the target volume, so publication is one atomic rename.
    fd, temp_name = tempfile.mkstemp(prefix=".piano-render-", suffix=".tmp", dir=output.parent)
    os.close(fd)
    temp = Path(temp_name)
    try:
        with audio_writer(temp, ext, rate) as write:
            synth = synth_factory(preset, rate, BLOCK)
            try:
                check_cancelled()
                cursor = index = quiet = 0
                heard = False
                last_progress = -1
                cutoff = end + 45 * rate
                while cursor < cutoff:
                    n = min(BLOCK, cutoff - cursor)
                    packet = []
                    while index < len(events) and events[index][0] < cursor + n:
                        frame, status, a, b = events[index]
                        packet.append((frame - cursor, status, a, b))
                        index += 1
                    data = np.ascontiguousarray(synth.render(n, packet), dtype=np.float32)
                    if data.shape != (n, 2) or not np.isfinite(data).all():
                        raise RuntimeError("音源返回了无效的立体声音频。")
                    peak = float(np.max(np.abs(data)))
                    heard |= peak > 1e-7
                    quiet = quiet + n if cursor >= end and peak < 1e-5 else 0
                    if cutoff - cursor <= rate // 4 + BLOCK:
                        # Exceptionally long reverbs are faded only at the hard 45-second limit.
                        data = data * np.minimum(1, np.arange(cutoff - cursor, cutoff - cursor - n, -1,
                                                               dtype=np.float32) / (rate * 0.25))[:, None]
                    write(np.clip(data, -1, 1))
                    cursor += n
                    if cursor % (BLOCK * 32) == 0:
                        synth.idle()
                        check_cancelled()
                    # Reserve the last percent for release tails and encoder finalization.
                    percent = min(99, int(99 * cursor / max(end, 1)))
                    if percent > last_progress:
                        progress(percent / 100)
                        last_progress = percent
                    if quiet >= rate:
                        break
                if not heard:
                    raise RuntimeError("整段渲染无声。请在音源窗口确认钢琴和所选预设已加载。")
            finally:
                synth.close()
        check_cancelled()
        os.replace(temp, output)
        progress(1.0)
    finally:
        temp.unlink(missing_ok=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--events", required=True, type=Path)
    parser.add_argument("--preset", required=True, type=Path)
    parser.add_argument("--output", required=True, type=Path)
    parser.add_argument("--rate", default=48000, type=int)
    parser.add_argument("--cancel-file", type=Path)
    args = parser.parse_args()
    try:
        from backend import NativeSynth
        with args.events.open(encoding="utf-8-sig") as source:
            score = json.load(source)
        render(score, args.preset, args.output, args.rate, NativeSynth,
               lambda fraction: print(f"PROGRESS {fraction:.3f}", flush=True), args.cancel_file)
    except (Exception, KeyboardInterrupt) as exc:
        print(str(exc) or "导出已取消。", file=sys.stderr, flush=True)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
