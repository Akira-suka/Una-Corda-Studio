"""Optional Direct2D surface. All calls, including disposal, belong to the Tk thread."""
from array import array
import ctypes as ct
from pathlib import Path
import sys


def _library():
    if sys.platform != "win32":
        raise OSError("Direct2D unavailable")
    dll = ct.CDLL(str(Path(__file__).resolve().parent / "native" / "ink_gpu.dll"))
    ptr, num, rgb = ct.c_void_p, ct.c_int, ct.c_char_p
    dll.boot.argtypes = [ct.POINTER(ptr), ptr, num, num, rgb, num]
    dll.resize.argtypes = [ptr, num, num, rgb]
    dll.upload.argtypes = [ptr, num, num, num, rgb]
    dll.draw.argtypes = [ptr, ptr, num]
    dll.draw_smooth.argtypes = [ptr, ptr, num, ct.c_float]
    dll.status.argtypes = [ptr]
    dll.finish.argtypes = [ptr]
    dll.finish.restype = None
    for fn in (dll.boot, dll.resize, dll.upload, dll.draw, dll.draw_smooth, dll.status):
        fn.restype = num  # signed HRESULT, including D2DERR_RECREATE_TARGET
    return dll


def _check(result):
    if result < 0:
        raise OSError(f"Direct2D 0x{result & 0xffffffff:08x}")


def _paper(plane):
    if not hasattr(plane, "base"):
        # The first layout can be deferred while the window is minimized.
        return 1, 1, b"\xf4\xef\xe5"
    if len(plane.base) != plane.width * plane.height * 3:
        raise ValueError("Invalid paper size")
    return plane.width, plane.height, plane.base


class GpuRenderer:
    def __init__(self, plane, tile, opacity):
        self._lib = _library()
        self._device = ct.c_void_p()
        self._keys = {}
        self._tile, self._opacity = tile, opacity
        _check(self._lib.boot(ct.byref(self._device), plane.winfo_id(), *_paper(plane), 1))

    def resize(self, plane):
        _check(self._lib.resize(self._device, *_paper(plane)))
        self._keys.clear()

    def paint(self, stamps, shift=0.):
        commands = array("i")
        for x, y, width, height, velocity, tone in stamps:
            cap = min(4, width // 2, height // 2)
            key = width, tone, cap
            code = self._keys.get(key)
            if code is None:
                code = len(self._keys)
                tile = self._tile(*key)
                if len(tile) != 3 * width * (24 + 2 * cap):
                    raise ValueError("Invalid GPU ribbon size")
                _check(self._lib.upload(self._device, code, width, cap, tile))
                self._keys[key] = code
            commands.extend((code, x, y, height, self._opacity[velocity]))
        address = commands.buffer_info()[0]
        if shift:
            _check(self._lib.draw_smooth(self._device, address, len(stamps), min(shift, .999999)))
        else:
            _check(self._lib.draw(self._device, address, len(stamps)))

    def check(self):
        _check(self._lib.status(self._device))

    def close(self):
        if self._device:
            self._lib.finish(self._device)
            self._device = None
