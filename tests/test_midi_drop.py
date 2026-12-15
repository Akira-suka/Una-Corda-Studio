"""Deliver the same Unicode HDROP payload Explorer supplies to a Windows Tk window."""
import ctypes
from ctypes import wintypes
from pathlib import Path
import struct
import sys
import tkinter as tk
import unittest

from midi_drop import install_drop


@unittest.skipUnless(sys.platform == "win32", "requires the Windows shell")
class MidiDropTest(unittest.TestCase):
    def test_posted_drop_is_delivered_once_in_mainloop_and_unhooks_on_destroy(self):
        try:
            root = tk.Tk()
        except tk.TclError as exc:
            self.skipTest(str(exc))
        def destroy_if_open():
            if root.tk.call("info", "commands", "."):
                root.destroy()
        self.addCleanup(destroy_if_open)

        user = ctypes.WinDLL("user32")
        user.GetAncestor.argtypes = (wintypes.HWND, wintypes.UINT)
        user.GetAncestor.restype = wintypes.HWND
        user.GetWindowLongW.argtypes = (wintypes.HWND, ctypes.c_int)
        user.GetWindowLongW.restype = wintypes.LONG
        user.PostMessageW.argtypes = (wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM)
        user.PostMessageW.restype = wintypes.BOOL
        kernel = ctypes.WinDLL("kernel32")
        kernel.GlobalAlloc.argtypes = (wintypes.UINT, ctypes.c_size_t)
        kernel.GlobalAlloc.restype = wintypes.HGLOBAL
        kernel.GlobalLock.argtypes = (wintypes.HGLOBAL,)
        kernel.GlobalLock.restype = ctypes.c_void_p
        kernel.GlobalUnlock.argtypes = (wintypes.HGLOBAL,)
        kernel.GlobalUnlock.restype = wintypes.BOOL

        received, other, devices = [], [], []
        def receive(paths):
            received.append(paths)
            root.after_idle(root.quit)

        self.assertTrue(install_drop(root, receive, lambda: devices.append(True)))
        self.assertTrue(install_drop(root, other.append))
        hwnd = user.GetAncestor(root.winfo_id(), 2)
        self.assertTrue(user.GetWindowLongW(hwnd, -20) & 0x10)  # WS_EX_ACCEPTFILES
        self.assertTrue(user.PostMessageW(hwnd, 0x0219, 0x0007, 0))  # WM_DEVICECHANGE

        paths = [Path(r"C:\琴谱\肖邦 大海.mid"), Path(r"C:\乐段\第二遍 🎹.midi")]
        # DROPFILES offsets are bytes, fWide is true, and a second NUL ends the list.
        names = ("\0".join(map(str, paths)) + "\0\0").encode("utf-16-le")
        payload = struct.pack("<IiiII", 20, 0, 0, 0, 1) + names
        handle = kernel.GlobalAlloc(0x42, len(payload))  # movable and zero-initialized
        self.assertTrue(handle)
        ptr = kernel.GlobalLock(handle)
        self.assertTrue(ptr)
        ctypes.memmove(ptr, payload, len(payload))
        kernel.GlobalUnlock(handle)

        # SendMessage from Python misses the _tkinter thread-state crash that
        # occurs when Windows dispatches a posted drop in the real main loop.
        self.assertTrue(user.PostMessageW(hwnd, 0x0233, handle, 0))
        self.assertEqual(received, [])
        timeout = root.after(3000, root.quit)
        root.mainloop()
        root.after_cancel(timeout)
        self.assertEqual(devices, [True])
        self.assertEqual(received, [paths])
        self.assertEqual(other, [])

        root.destroy()
        self.assertIsNone(root._shell_drop_handler)


if __name__ == "__main__":
    unittest.main()
