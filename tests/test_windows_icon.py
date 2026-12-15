"""Check the native window icons Explorer sees when the launcher uses pythonw."""
import ctypes as ct
from ctypes import wintypes
import sys
import tkinter as tk
import unittest

from paper_ui import setup_theme


@unittest.skipUnless(sys.platform == "win32", "Windows window icons")
class WindowIconTest(unittest.TestCase):
    def test_main_window_and_future_dialog_share_both_native_icons(self):
        root = tk.Tk()
        self.addCleanup(root.destroy)
        setup_theme(root)
        child = tk.Toplevel(root)
        child.transient(root)
        root.update_idletasks()

        user = ct.windll.user32
        gdi = ct.windll.gdi32
        user.GetAncestor.restype = wintypes.HWND
        user.SendMessageW.restype = ct.c_ssize_t
        get_class_icon = user.GetClassLongPtrW if ct.sizeof(ct.c_void_p) == 8 else user.GetClassLongW
        get_class_icon.restype = ct.c_size_t

        class IconInfo(ct.Structure):
            _fields_ = [("icon", wintypes.BOOL), ("x", wintypes.DWORD), ("y", wintypes.DWORD),
                        ("mask", wintypes.HBITMAP), ("colour", wintypes.HBITMAP)]

        def pixels(handle):
            info = IconInfo()
            self.assertTrue(user.GetIconInfo(wintypes.HICON(handle), ct.byref(info)))
            try:
                data = ct.create_string_buffer(256 * 256 * 4)
                count = gdi.GetBitmapBits(wintypes.HBITMAP(info.colour), len(data), data)
                self.assertGreater(count, 0)
                return data.raw[:count]
            finally:
                gdi.DeleteObject(wintypes.HBITMAP(info.mask))
                gdi.DeleteObject(wintypes.HBITMAP(info.colour))

        main, dialog = [wintypes.HWND(user.GetAncestor(wintypes.HWND(w.winfo_id()), 2))
                        for w in (root, child)]
        images = []
        for kind, class_index in ((0, -34), (1, -14)):  # ICON_SMALL / BIG, GCLP_HICONSM / HICON
            # WM_GETICON must succeed on the main window itself. Owned dialogs
            # can instead inherit their icon from the native Tk toplevel class.
            icon = user.SendMessageW(main, 0x7F, kind, 0)
            inherited = user.SendMessageW(dialog, 0x7F, kind, 0) or get_class_icon(dialog, class_index)
            self.assertTrue(icon and inherited)
            images.append(pixels(icon))
            self.assertEqual(images[-1], pixels(inherited))
        self.assertLess(len(images[0]), len(images[1]))
