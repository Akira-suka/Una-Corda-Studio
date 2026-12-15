"""Keep the VST, its Win32 message loop, MIDI input and ASIO callback together.

Only controls, screen-key gestures and copies of captured events cross the pipe.
Physical MIDI and all audio buffers stay in the native engine.
"""
from __future__ import annotations

import ctypes as ct
from ctypes import wintypes
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from functools import partial
import multiprocessing as mp
import os
import queue
import tempfile
import time
import weakref

from backend import Backend, OfflineExports, native_exception


# Only these control calls may be sent over our inherited, private pipe.
COMMANDS = frozenset({
    "presets", "defaults", "devices", "start", "stop", "info", "editor", "export_state",
    "has_instrument", "prepare_render_state", "record", "drain", "record_seconds", "dropped",
    "practice_drain", "practice_seconds", "playing", "position", "playback", "stop_playback",
    "snapshot", "set_playhead", "preview_note", "virtual_key", "audio_settings", "set_monitor_db",
})
CAN_START = {"presets", "devices", "defaults", "start", "editor", "prepare_render_state", "audio_settings"}
SLOW = {"start", "stop", "editor", "presets", "devices", "export_state", "prepare_render_state", "close"}


class AudioEngineLost(RuntimeError):
    """The previous native session cannot be used or rolled back in place."""


class PlaybackRejected(RuntimeError):
    """The monitoring device is healthy; the requested schedule was rejected."""


def lower_ui_thread_priority():
    """Lower only this Windows thread, preserving the process class inherited by the engine."""
    if os.name == "nt":
        kernel = ct.windll.kernel32
        kernel.GetCurrentThread.restype = wintypes.HANDLE
        kernel.SetThreadPriority.argtypes = (wintypes.HANDLE, ct.c_int)
        return bool(kernel.SetThreadPriority(kernel.GetCurrentThread(), -1))  # THREAD_PRIORITY_BELOW_NORMAL
    return False


def _windows_pump():
    # VST editor windows and ASIO's private owner HWND are created on this thread.
    user = ct.windll.user32
    user.PeekMessageW.argtypes = (ct.POINTER(wintypes.MSG), wintypes.HWND,
                                  wintypes.UINT, wintypes.UINT, wintypes.UINT)
    user.TranslateMessage.argtypes = user.DispatchMessageW.argtypes = (ct.POINTER(wintypes.MSG),)
    user.DispatchMessageW.restype = ct.c_ssize_t
    msg = wintypes.MSG()
    def pump():
        # Bound one pass even when a third-party editor is posting continuously.
        for _ in range(128):
            if not user.PeekMessageW(ct.byref(msg), None, 0, 0, 1):
                break
            user.TranslateMessage(ct.byref(msg))
            user.DispatchMessageW(ct.byref(msg))
    return pump


def _report(connection, kind, exc):
    message = str(exc) or type(exc).__name__
    # ctypes can translate a native access violation into OSError. Don't call
    # the driver or plugin again, even for cleanup; Windows will reap its handles.
    if native_exception(exc):
        connection.send(("fatal", message))
        os._exit(70)
    connection.send((kind, message))


def _serve(connection, folder):
    host = None
    try:
        # Let the parent display the fault and offer recovery instead of a Windows crash dialog.
        ct.windll.kernel32.SetErrorMode(0x0001 | 0x0002 | 0x8000)
        pump = _windows_pump()
        host = Backend(session_dir=folder)
        host.preparation_changed = lambda *args: connection.send(("stage", args))
        reported = False
        next_idle = 0.
        while True:
            # An RPC burst must not turn into an equal burst of VST editor-idle
            # callbacks. Actual MIDI/audio scheduling is independent of this timer.
            interval = 1 / 30 if host.has_instrument() else .1
            if connection.poll(max(0., next_idle - time.monotonic())):
                method, args = connection.recv()
                if method == "close":
                    host.close()
                    host = None
                    connection.send(("result", None))
                    break
                try:
                    if method not in COMMANDS:
                        raise ValueError(f"Unknown audio command {method}")
                    result = getattr(host, method)(*args)
                    if method in {"start", "stop"}:
                        reported = False
                    connection.send(("result", result))
                except Exception as exc:
                    _report(connection, "error", exc)
            pump()
            now = time.monotonic()
            if now < next_idle:
                continue
            next_idle = now + interval
            try:
                host.idle()
            except Exception as exc:
                if not reported:
                    _report(connection, "fault", exc)
                    reported = True
    except (EOFError, BrokenPipeError, ConnectionError):
        pass  # The owning application closed its pipe.
    except Exception as exc:
        try:
            _report(connection, "fatal", exc)
        except OSError:
            pass
    finally:
        if host is not None:
            host.close()
        connection.close()


class AudioService(OfflineExports):
    def __init__(self, pump_ui, worker=_serve):
        super().__init__()
        self._pump_ui = pump_ui
        self._worker = worker
        self._session = tempfile.TemporaryDirectory(prefix="UnaCorda-engine-")
        self._process = self._pipe = None
        # Only this thread marshals performance data and waits on the child.
        # Synchronous setup and ordered transport commands use the same mailbox.
        self._io = ThreadPoolExecutor(max_workers=1, thread_name_prefix="UnaCorda-control",
                                      initializer=lower_ui_thread_priority)
        self._messages = queue.SimpleQueue()
        self._screen_keys = deque()
        self._snapshot = self._transport = None
        self._sequence = 0
        self._submitted_sequence = 0
        self._desired_transport = None
        self._timeline_key = None
        self._recorded = []
        self.last_record_seconds = 0.
        self._pending_practice = None
        self._fault = None
        self._stage = "启动音频引擎"
        self.preparation_changed = None

    def _spawn(self):
        context = mp.get_context("spawn")
        parent, child = context.Pipe()
        process = context.Process(target=self._worker, args=(child, self._session.name),
                                  name="Una Corda Audio", daemon=True)
        try:
            process.start()
        except BaseException:
            parent.close()
            raise
        finally:
            child.close()
        self._process, self._pipe = process, parent
        self._fault = None

    def _release(self, *, terminate=False):
        process, pipe = self._process, self._pipe
        self._process = self._pipe = None
        frame = self._snapshot
        if frame is not None and frame.done() and not frame.cancelled() and frame.exception() is None:
            self._capture_recording(frame.result())
        self._pending_practice = None
        for task in (self._snapshot, self._transport):
            if task is not None:
                task.cancel()
        self._snapshot = self._transport = None
        self._desired_transport = None
        self._timeline_key = None
        for key in self._screen_keys:
            key.cancel()
        self._screen_keys.clear()
        if pipe:
            pipe.close()
        if process is None:
            return None
        if not terminate:
            process.join(.4)
        if process.is_alive():
            process.terminate()
        process.join(2)
        code = process.exitcode
        if code is not None:
            process.close()
        return code

    def _lost(self):
        code = self._release()
        detail = f"（退出码 0x{code & 0xffffffff:08X}）" if code is not None else ""
        return AudioEngineLost(f"{self._stage}时音频引擎已退出{detail}。可从左下角音色菜单重新连接。")

    def _failed(self, message):
        self._release()
        return AudioEngineLost(f"{self._stage}失败：{message}。可从左下角重新连接。")

    def cancel_preparation(self):
        if not self._busy or self._process is None:
            return False
        self._release(terminate=True)
        return True

    def __getattr__(self, name):
        if name in COMMANDS:
            return partial(self._request, name)
        raise AttributeError(name)

    def _exchange(self, pipe, method, args):
        pipe.send((method, args))
        while True:
            kind, value = pipe.recv()
            if kind in {"stage", "fault"}:
                self._messages.put((pipe, kind, value))
            elif kind == "result":
                return value
            elif kind == "fatal":
                raise AudioEngineLost(value)
            elif kind == "error":
                raise RuntimeError(value)

    def _notices_from_engine(self):
        while not self._messages.empty():
            pipe, kind, value = self._messages.get()
            if self._pipe is not pipe:
                continue
            if kind == "fault":
                self._fault = value
            else:
                self._stage = value[0].removesuffix("…")
                if self.preparation_changed:
                    self.preparation_changed(*value)

    def _result(self, task):
        try:
            return task.result()
        except (EOFError, BrokenPipeError, OSError):
            raise self._lost() from None
        except AudioEngineLost as exc:
            raise self._failed(str(exc)) from None

    def _request(self, method, *args):
        if self._busy:
            raise RuntimeError("请等当前音频操作完成。")
        if self._process is None:
            if method in CAN_START:
                self._spawn()
            elif method in {"stop", "stop_playback", "close"}:
                return None
            else:
                raise RuntimeError("音频引擎未连接。")
        self._busy = True
        self._stage = {"start": "连接音源", "editor": "打开 VSL 面板", "stop": "关闭音源",
                       "close": "退出", "devices": "读取设备"}.get(method, "使用音频引擎")
        pipe = self._pipe
        try:
            # Explicit pause/stop must observe the most recent seek even if no
            # GUI tick has had a chance to dispatch it yet.
            if self._desired_transport is not None:
                self._submit_transport()
            task = self._io.submit(self._exchange, pipe, method, args)
            deadline = time.monotonic() + (3 if method == "close" else 5)
            while not task.done():
                try:
                    task.exception(timeout=.015)
                except TimeoutError:
                    pass
                self._notices_from_engine()
                if method in SLOW and method != "close" and self._pump_ui():
                    if self._pipe is not pipe:
                        raise AudioEngineLost("音频准备已取消。")
                elif time.monotonic() >= deadline:
                    self._release(terminate=True)
                    raise AudioEngineLost("音频引擎未响应，可从左下角重新连接。")
            self._notices_from_engine()
            if method in {"start", "stop"}:
                # FIFO completion fences the last snapshot of the old stream.
                # Its recording belongs to the take, its clock to the old device.
                self._pending_practice = None
                self._collect_frame()
            return self._result(task)
        finally:
            self._busy = False

    def poll_frame(self, record, visual, transport, meter):
        """At most one unread telemetry request. An idle editor asks for no visual events."""
        frame = self._pending_practice or self._collect_frame() or {}
        self._pending_practice = None
        if self._snapshot is None and (record or visual or transport or meter):
            self._snapshot_seq = self._submitted_sequence
            self._snapshot_time = time.monotonic()
            self._snapshot = self._io.submit(self._exchange, self._pipe, "snapshot",
                                             (record, visual, transport, meter))
        elif self._snapshot is not None and self._transport is None and time.monotonic() - self._snapshot_time > 5:
            self._release(terminate=True)
            raise AudioEngineLost("音频引擎未响应，可从左下角重新连接。")
        return frame

    def _capture_recording(self, frame):
        self._recorded.extend(frame.pop("recorded", ()))
        self.last_record_seconds = max(self.last_record_seconds, frame.get("record_seconds", 0.))

    def _collect_frame(self):
        task = self._snapshot
        if task is None or not task.done():
            return None
        self._snapshot = None
        frame = self._result(task)
        self._capture_recording(frame)
        if self._snapshot_seq != self._sequence:
            frame.pop("position", None)
        return frame

    def _collect_at_record_boundary(self):
        # Only poll_frame submits a new snapshot, so one slot suffices even
        # when the player starts and stops before the next UI tick.
        frame = self._collect_frame()
        if frame and "practice" in frame:
            self._pending_practice = {key: value for key, value in frame.items()
                                      if key in ("practice", "practice_seconds", "practice_sampled")}

    def take_recorded(self):
        rows, self._recorded = self._recorded, []
        return rows

    def drain(self):
        # record(False) / drain run in FIFO order after any pending snapshot.
        suffix = self._request("drain")
        self._collect_at_record_boundary()
        return self.take_recorded() + suffix

    def record(self, enabled):
        self._request("record", enabled)
        if enabled:
            self._collect_at_record_boundary()
            self._recorded.clear()
            self.last_record_seconds = 0.

    def virtual_key(self, pitch, velocity):
        if self._pipe is None:
            raise RuntimeError("请先连接音频输出。")
        # One task per key transition, never per mouse motion. Keeping these on
        # the command FIFO also orders releases against stop-record and reconnect.
        gesture = (pitch, velocity, time.perf_counter())
        self._screen_keys.append(self._io.submit(self._exchange, self._pipe, "virtual_key", gesture))

    def queue_transport(self, doc, position):
        """Coalesce unreached seeks; an in-flight one is superseded in FIFO order."""
        self._sequence += 1
        key = (self._pipe, weakref.ref(doc), doc.revision) if doc is not None else None
        # events() captures the already ordered ledger immediately. Only its
        # worker-side iterator performs the O(n) encoding, even if the editor
        # has meanwhile replaced the document or edited/undone this revision.
        view = (doc.duration, doc.events()) if doc is not None else None
        self._desired_transport = key, view, position
        if self._transport is None or self._transport.done() or (doc is None and self._transport.cancel()):
            self._submit_transport()

    def _submit_transport(self):
        if self._transport is not None:
            self._transport.cancel()
        key, view, position = self._desired_transport
        self._desired_transport = None
        self._submitted_sequence = self._sequence
        self._transport_time = time.monotonic()
        pipe = self._pipe
        def replace():
            source = (view[0], list(view[1])) if key and key != self._timeline_key else None
            try:
                reply = self._exchange(pipe, "set_playhead", (source, position if key else None))
            except BaseException:
                # A declined native schedule may already have installed the
                # new source in the child. Make the next caller resynchronize.
                self._timeline_key = None
                raise
            if key:
                self._timeline_key = key
            return reply
        self._transport = self._io.submit(replace)

    def transport_reply(self):
        task = self._transport
        if task is None or not task.done():
            if task is not None and time.monotonic() - self._transport_time > 60:
                self._release(terminate=True)
                raise AudioEngineLost("音频引擎未响应，可从左下角重新连接。")
            return None
        if self._desired_transport is not None:
            self._submit_transport()
            return None
        self._transport = None
        try:
            return self._result(task)
        except AudioEngineLost:
            raise
        except RuntimeError as exc:
            raise PlaybackRejected(str(exc)) from exc

    def idle(self):
        self.poll_exports()
        if self._busy or self._process is None:
            return
        self._notices_from_engine()
        while self._screen_keys and self._screen_keys[0].done():
            self._result(self._screen_keys.popleft())
        # When a command is active, only the I/O thread may read its reply.
        if not self._screen_keys and all(task is None or task.done() for task in (self._snapshot, self._transport)):
            try:
                while self._pipe.poll():
                    kind, value = self._pipe.recv()
                    if kind == "fatal":
                        raise self._failed(value)
                    if kind == "fault":
                        self._fault = value
            except (EOFError, OSError):
                raise self._lost() from None
        if not self._process.is_alive():
            # Windows keeps a completed pipe write readable after process exit.
            # Let the I/O worker collect that last recording batch (or EOF)
            # before closing the handle beneath its reader.
            if self._snapshot is not None and not self._snapshot.done():
                return
            raise self._lost()
        if self._fault:
            message, self._fault = self._fault, None
            raise RuntimeError(message)

    def playback(self, events):
        self._request("playback", list(events))

    def close(self):
        self.cancel_render()
        try:
            if self._process and self._process.is_alive():
                self._request("close")
        finally:
            self._release()
            self._io.shutdown(wait=True, cancel_futures=True)
            self._session.cleanup()
