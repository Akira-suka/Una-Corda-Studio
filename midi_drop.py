"""Accept file drops from Explorer on the Tk window, using the Windows shell."""
import ctypes
import sys
from collections import deque
from ctypes import wintypes
from pathlib import Path


def install_drop(root, callback, devices_changed=None):
    """Queue callback(list[Path]) on the Tk thread after the shell releases the drop."""
    if sys.platform != "win32":
        return False
    if getattr(root, "_shell_drop_handler", None) is not None:
        return True

    root.update_idletasks()
    user = ctypes.WinDLL("user32")
    shell = ctypes.WinDLL("shell32")
    controls = ctypes.WinDLL("comctl32")
    hwnd_t, uint = wintypes.HWND, wintypes.UINT
    word, lparam = wintypes.WPARAM, wintypes.LPARAM
    handler_type = ctypes.WINFUNCTYPE(lparam, hwnd_t, uint, word, lparam, word, word)
    user.GetAncestor.argtypes = (hwnd_t, uint)
    user.GetAncestor.restype = hwnd_t
    shell.DragAcceptFiles.argtypes = (hwnd_t, wintypes.BOOL)
    shell.DragAcceptFiles.restype = None
    shell.DragQueryFileW.argtypes = (wintypes.HANDLE, uint, wintypes.LPWSTR, uint)
    shell.DragQueryFileW.restype = uint
    shell.DragFinish.argtypes = (wintypes.HANDLE,)
    shell.DragFinish.restype = None
    controls.SetWindowSubclass.argtypes = (hwnd_t, handler_type, word, word)
    controls.SetWindowSubclass.restype = wintypes.BOOL
    controls.RemoveWindowSubclass.argtypes = (hwnd_t, handler_type, word)
    controls.RemoveWindowSubclass.restype = wintypes.BOOL
    controls.DefSubclassProc.argtypes = (hwnd_t, uint, word, lparam)
    controls.DefSubclassProc.restype = lparam

    # A posted message arrives inside Tcl_DoOneEvent, outside a Tk Python
    # callback. Even calling after_idle there can corrupt _tkinter's saved
    # thread state. Hand off to a timer registered from the normal Tk loop.
    pending = deque()
    timer = None

    def dispatch():
        nonlocal timer
        timer = None
        try:
            while pending and root._shell_drop_handler is not None:
                action, args = pending.popleft()
                action(*args)
        finally:
            if root._shell_drop_handler is not None:
                timer = root.after(40, dispatch)

    def cancel_dispatch(event):
        if event.widget is root and timer is not None:
            root.after_cancel(timer)

    @handler_type
    def window_proc(hwnd, message, wparam, param, subclass_id, data):
        if message == 0x0219 and wparam in (0x0007, 0x8000, 0x8004) and devices_changed:
            pending.append((devices_changed, ()))
        if message == 0x0233:  # WM_DROPFILES
            paths = []
            try:
                count = shell.DragQueryFileW(wparam, 0xFFFFFFFF, None, 0)
                for index in range(count):
                    length = shell.DragQueryFileW(wparam, index, None, 0)
                    buf = ctypes.create_unicode_buffer(length + 1)
                    if shell.DragQueryFileW(wparam, index, buf, len(buf)):
                        paths.append(Path(buf.value))
            finally:
                shell.DragFinish(wparam)
            if paths:
                pending.append((callback, (paths,)))
            return 0
        if message == 0x0082:  # WM_NCDESTROY
            controls.RemoveWindowSubclass(hwnd, window_proc, subclass_id)
            root._shell_drop_handler = None
        return controls.DefSubclassProc(hwnd, message, wparam, param)

    # Tk draws inside a child HWND. Explorer delivers drops to its outer frame.
    hwnd = user.GetAncestor(root.winfo_id(), 2)  # GA_ROOT
    if not hwnd or not controls.SetWindowSubclass(hwnd, window_proc, 1, 0):
        return False
    root._shell_drop_handler = window_proc  # The native subclass retains a function pointer.
    root.bind("<Destroy>", cancel_dispatch, add="+")
    timer = root.after(40, dispatch)
    shell.DragAcceptFiles(hwnd, True)
    return True
