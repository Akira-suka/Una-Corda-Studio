"""Direct2D C ABI tests on a hidden parent, independent of Tk and audio."""
import ctypes as ct
from ctypes import wintypes
from pathlib import Path
import sys
import threading
import unittest


DLL = Path(__file__).resolve().parents[1] / "native" / "ink_gpu.dll"
P, I, RGB = ct.c_void_p, ct.c_int, ct.c_char_p


def bind(lib, name, result, *types):
    fn = getattr(lib, name)
    fn.argtypes, fn.restype = types, result


@unittest.skipUnless(sys.platform == "win32" and DLL.is_file(), "Optional Windows renderer not built")
class NativeGpuTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        lib = cls.lib = ct.CDLL(str(DLL))
        bind(lib, "boot", I, ct.POINTER(P), P, I, I, RGB, I)
        bind(lib, "finish", None, P)
        bind(lib, "upload", I, P, I, I, I, RGB)
        bind(lib, "draw", I, P, ct.POINTER(I), I)
        bind(lib, "draw_smooth", I, P, ct.POINTER(I), I, ct.c_float)
        bind(lib, "resize", I, P, I, I, RGB)
        bind(lib, "handle", P, P)
        bind(lib, "status", I, P)
        user = cls.user = ct.WinDLL("user32")
        bind(user, "CreateWindowExW", P, I, ct.c_wchar_p, ct.c_wchar_p, I, I, I, I, I, P, P, P, P)
        bind(user, "DestroyWindow", I, P)
        bind(user, "GetParent", P, P)
        bind(user, "GetClientRect", I, P, ct.POINTER(wintypes.RECT))
        bind(user, "SendMessageW", ct.c_ssize_t, P, I, ct.c_size_t, ct.c_ssize_t)
        bind(user, "IsWindow", I, P)

    def setUp(self):
        self.parent = self.user.CreateWindowExW(0, "STATIC", "", 0, 0, 0, 420, 320, None, None, None, None)
        self.assertTrue(self.parent)
        self.addCleanup(self.close_parent)

    def close_parent(self):
        if self.parent:
            self.user.DestroyWindow(self.parent)
            self.parent = None

    def boot(self):
        d = P()
        hr = self.lib.boot(ct.byref(d), self.parent, 128, 224, b"rgb" * (128 * 224), 1)
        if hr & 0xffffffff in (0x8899000B, 0x887A0004, 0x887A0022):
            self.skipTest("No hardware Direct2D device in this session")
        self.assertEqual(hr, 0, hex(hr & 0xffffffff))
        self.assertTrue(d)
        self.addCleanup(self.lib.finish, d)
        return d

    def test_failed_initialization_never_publishes_a_handle(self):
        for w, h, paper in ((0, 8, b""), (1, 1, None), (2**31 - 1, 9, b"")):
            d = P(1)
            self.assertLess(self.lib.boot(ct.byref(d), self.parent, w, h, paper, 1), 0)
            self.assertFalse(d)
        self.lib.finish(None)
        self.assertLess(self.lib.status(None), 0)

    def test_frame_validation_repaint_resize_and_teardown(self):
        d, lib = self.boot(), self.lib
        child = lib.handle(d)
        self.assertEqual(self.user.GetParent(child), self.parent)
        self.assertEqual(self.user.SendMessageW(child, 0x84, 0, 0), -1)  # HTTRANSPARENT
        self.assertEqual(self.user.SendMessageW(child, 0x21, 0, 0), 3)  # MA_NOACTIVATE
        tile = b"abc" * (9 * (24 + 2*4))
        self.assertLess(lib.upload(d, 0, 9, 5, tile), 0)
        self.assertLess(lib.upload(d, 0, 9, 4, None), 0)
        self.assertEqual(lib.upload(d, 0, 9, 4, tile), 0)
        self.assertEqual(lib.upload(d, 1, 9, 4, tile), 0)
        valid = (I * 10)(0, 119, 0, 224, 256, 1, 0, 216, 8, 128)
        self.assertEqual(lib.draw(d, valid, 2), 0)
        for args in ((0, 120, 0, 8, 256), (0, 0, 2**31-1, 8, 128), (0, 0, 0, 7, 256),
                     (0, 0, 0, 9, 257), (2, 0, 0, 8, 80)):
            self.assertLess(lib.draw(d, (I * 5)(*args), 1), 0)
        self.assertLess(lib.draw(d, None, 1), 0)
        self.assertLess(lib.draw(d, valid, 1025), 0)
        self.user.SendMessageW(child, 0x0f, 0, 0)  # WM_PAINT reuses last valid frame
        self.assertEqual(lib.status(d), 0)
        self.assertEqual(lib.resize(d, 260, 280, b"abc" * (260 * 280)), 0)
        size = wintypes.RECT()
        self.assertTrue(self.user.GetClientRect(child, ct.byref(size)))
        self.assertEqual((size.right, size.bottom), (260, 280))
        self.assertLess(lib.draw(d, valid, 2), 0)  # Layout starts a fresh texture cache.
        self.assertEqual(lib.draw(d, None, 0), 0)
        lib.finish(d)
        self.assertFalse(self.user.IsWindow(child))
        self.assertFalse(lib.handle(d))

    def test_native_parent_can_close_first_and_foreign_thread_cannot_destroy(self):
        d = self.boot()
        other = threading.Thread(target=self.lib.finish, args=(d,))
        other.start()
        other.join()
        self.assertEqual(self.lib.status(d), 0)
        self.close_parent()
        self.assertFalse(self.lib.handle(d))
        self.assertLess(self.lib.status(d), 0)
        self.assertLess(self.lib.draw(d, None, 0), 0)

    def test_subpixel_scroll_short_caps_period_boundaries_and_invalid_offsets(self):
        d, lib = self.boot(), self.lib
        for cap in range(5):
            self.assertEqual(lib.upload(d, cap, 9, cap, b"rgb" * (9 * (24 + 2*cap))), 0)
        commands = []
        for cap in range(5):
            for middle in (0, 1, 23, 24, 95, 96, 97, 192):
                h = max(1, 2*cap + middle)
                for y in (0, 9, 224-h):
                    commands.extend((cap, cap*12, y, h, 160))
        rows = (I * len(commands))(*commands)
        n = len(commands)//5
        for shift in (0., .25, .5, .75, .99999994):
            self.assertEqual(lib.draw_smooth(d, rows, n, shift), 0)
        for invalid in (-.01, 1., float("nan"), float("inf")):
            self.assertLess(lib.draw_smooth(d, rows, n, invalid), 0)
        self.user.SendMessageW(lib.handle(d), 0x0f, 0, 0)
        self.assertEqual(lib.status(d), 0)
        self.assertEqual(lib.draw(d, rows, n), 0)
