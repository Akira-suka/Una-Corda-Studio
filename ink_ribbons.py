"""Shared paper and ribbons for the Tk and optional Direct2D surfaces."""
import ctypes as ct
from functools import lru_cache
import math
from pathlib import Path
import sys
import tkinter as tk
from desk_paper import centered_mark
from gpu_render import GpuRenderer
from piano_range import HIGH_PITCH, LOW_PITCH

_PAPER = (244, 239, 229)
_PERIOD = 24
# Keep even a pianissimo readable and let the paper show through fortissimo.
# Texture pigments have eight densities. Coverage follows every MIDI velocity.
_OPACITY = tuple(96 + round(136 * (max(1, v) - 1) / 126) for v in range(128))


def _paper_lch(rgb):
    """Read the paper's lightness, chroma and hue in perceptually uniform OKLCh."""
    r, g, b = ((v / 255 / 12.92 if v <= 10 else ((v / 255 + .055) / 1.055) ** 2.4)
               for v in rgb)
    l = (.4122214708*r + .5363325363*g + .0514459929*b) ** (1/3)
    m = (.2119034982*r + .6806995451*g + .1073969566*b) ** (1/3)
    s = (.0883024619*r + .2817188376*g + .6299787005*b) ** (1/3)
    light = .2104542553*l + .7936177850*m - .0040720468*s
    a = 1.9779984951*l - 2.4285922050*m + .4505937099*s
    b = .0259040371*l + .7827717662*m - .8086757660*s
    return light, math.hypot(a, b), math.atan2(b, a)


_PAPER_LIGHT, _PAPER_CHROMA, _PAPER_HUE = _paper_lch(_PAPER)


def _srgb(light, chroma, hue):
    a, b = chroma * math.cos(hue), chroma * math.sin(hue)
    l = (light + .3963377774*a + .2158037573*b) ** 3
    m = (light - .1055613458*a - .0638541728*b) ** 3
    s = (light - .0894841775*a - 1.2914855480*b) ** 3
    linear = (4.0767416621*l - 3.3077115913*m + .2309699292*s,
              -1.2684380046*l + 2.6097574011*m - .3413193965*s,
              -.0041960863*l - .7034186147*m + 1.7076147010*s)
    return tuple(round(255 * (12.92*v if v < .0031308 else 1.055 * v ** (1/2.4) - .055))
                 for v in (min(1., max(0., x)) for x in linear))


def ribbon_color_key(pitch, velocity):
    """MIDI pitch identifies the pigment; eight velocity steps control its density."""
    return (min(127, max(0, pitch)) << 3) | min(7, max(0, velocity) // 16)


def _pitch_hue(pitch):
    # Middle C retains the exact paper hue. A0 travels towards clay, C8 towards jade.
    shift = (pitch - 60) * (60 / 39 if pitch < 60 else 98 / 48)
    return _PAPER_HUE + math.radians(shift)


@lru_cache(maxsize=1024)
def _pigment(key):
    pitch, density = divmod(key, 8)
    return _srgb(_PAPER_LIGHT - .15 - density * .029, _PAPER_CHROMA * 2.85, _pitch_hue(pitch))


def _hex(rgb):
    return "#%02x%02x%02x" % tuple(round(v) for v in rgb)


@lru_cache(maxsize=1024)
def _material(key):
    base = _pigment(key)
    return (_hex(base), _hex(b + (p - b) * .48 for b, p in zip(base, _PAPER)),
            _hex(b * .78 for b in base))


def note_material(pitch, velocity):
    """Tk colours for the body, reflected light and lower edge of an editor mark."""
    return _material(ribbon_color_key(pitch, velocity))


def note_color(pitch, velocity):
    return note_material(pitch, velocity)[0]


# A playhead travels through the same pigments as the visible keyboard. The
# narrow strip needs stronger chroma than the much larger note surfaces.
_PROGRESS = tuple(_srgb(_PAPER_LIGHT - .32, _PAPER_CHROMA * 6.0, _pitch_hue(pitch))
                  for pitch in range(LOW_PITCH, HIGH_PITCH + 1))


def progress_color(fraction):
    index = round(max(0., min(1., fraction)) * (len(_PROGRESS) - 1))
    return _hex(_PROGRESS[index])


def progress_strip(master, width, height, background, opacity=1.):
    """Build a strip at its final size. Scrolling the playhead only masks this image."""
    paper = bytes.fromhex(background[1:])
    colors = [bytes(round(c + (p - c) * opacity) for p, c in zip(pigment, paper))
              for pigment in _PROGRESS]
    row = b"".join(colors[x * (len(colors) - 1) // max(1, width - 1)] for x in range(width))
    return tk.PhotoImage(master=master, format="ppm", data=b"P6\n%d %d\n255\n" % (width, height) + row * height)


def _paper_spans(start, length, tile):
    """Match adjacent edge pixels when the desk reaches the end of the printed sheet."""
    end = start + length
    for origin in range(start - start % tile, end, tile):
        a, b = max(start, origin), min(end, origin + tile)
        left, right = a-origin, b-origin
        if origin // tile % 2:
            yield tile-right, tile-left, -1, a-start
        else:
            yield left, right, 1, a-start


def paper_crop(master, paper, x, y, width, height):
    """Sample one continuous sheet, reflecting the source at its outer edges."""
    crop = tk.PhotoImage(master=master, width=width, height=height)
    for x0, x1, dx, u in _paper_spans(x, width, paper.width()):
        for y0, y1, dy, v in _paper_spans(y, height, paper.height()):
            master.tk.call(crop, "copy", paper, "-from", x0, y0, x1, y1,
                           "-subsample", dx, dy, "-to", u, v)
    return crop


@lru_cache(maxsize=192)
def _relief(width):
    """Neutral thickness and longitudinal paper fibres, reusable for every pigment."""
    rows = []
    for phase in range(_PERIOD):
        row = bytearray()
        for x in range(width):
            u = (x + .5) / width
            crest = 47 * math.exp(-((u - .26) / .18) ** 2)
            bevel = 34 * math.exp(-((u - .88) / .12) ** 2)
            # Broken strands run lengthwise. Fine paper tooth interrupts each strand.
            strand = (11 * x + 7 * (phase // 6)) % 23
            tooth = (29 * x + 11 * phase + 3 * x * phase) % 9 - 4
            fibre = 13 if strand < 4 else -9 if strand > 19 else 0
            row.append(round(135 + crest - bevel + fibre + tooth))
        rows.append(bytes(row))
    return tuple(rows)


@lru_cache(maxsize=768)
def _shades(base, paper):
    # 128 is full pigment; shadows retain the hue and highlights pick up the paper.
    return bytes(round(base * (.57 + i * .43 / 128)) if i < 128 else
                 round(base + (paper - base) * (i - 128) / 127) for i in range(256))


def _ink(mask, tone):
    rgb = bytearray(len(mask) * 3)
    for c, (base, paper) in enumerate(zip(_pigment(tone), _PAPER)):
        rgb[c::3] = mask.translate(_shades(base, paper))
    return bytes(rgb)


@lru_cache(maxsize=768)
def _ribbon_body(width, tone):
    return tuple(_ink(row, tone) for row in _relief(width))


@lru_cache(maxsize=384)
def _cap_mask(width, radius, y, upper):
    depth = y + .5
    inset = radius - math.sqrt(radius ** 2 - (radius - depth) ** 2)
    lift = (22 if upper else -15) * (1 - y / radius)
    row = bytearray()
    for x, shade in enumerate(_relief(width)[y]):
        coverage = min(1., max(0., min(x + .5, width - x - .5) - inset + .40))
        row.append(round(255 + (shade + lift - 255) * coverage))
    return bytes(row)


@lru_cache(maxsize=768)
def _caps(width, tone, radius):
    top = tuple(_ink(_cap_mask(width, radius, y, True), tone) for y in range(radius))
    bottom = tuple(_ink(_cap_mask(width, radius, y, False), tone) for y in reversed(range(radius)))
    return top, bottom


@lru_cache(maxsize=768)
def _ribbon_tile(width, tone, radius):
    top, bottom = _caps(width, tone, radius)
    tile = b"".join(top + _ribbon_body(width, tone) + bottom)
    if len(tile) != width * 3 * (_PERIOD + 2 * radius):
        raise ValueError("Invalid ribbon texture size")
    return tile


@lru_cache(maxsize=1)
def _native_blender():
    if sys.platform == "win32":
        try:
            fn = ct.CDLL(str(Path(__file__).resolve().parent / "native" / "ink_blend.dll")).ink_blend
            fn.restype = None
            fn.argtypes = [ct.c_void_p, ct.c_int, ct.c_int, ct.c_int, ct.c_char_p,
                           ct.c_int, ct.c_int, ct.c_int]
            return fn
        except (OSError, AttributeError):
            pass
    return None


@lru_cache(maxsize=128)
def _blend_tables(opacity):
    return (bytes((v * opacity + 128) >> 8 for v in range(256)),
            bytes((v * (256 - opacity) + 127) >> 8 for v in range(256)))


def _blend_portable(frame, start, stride, width_bytes, height, tile, cap, opacity):
    ink_table, paper_table = _blend_tables(opacity)
    tile = tile.translate(ink_table)
    for y in range(height):
        if y >= height - cap:
            row = cap + _PERIOD + y - (height - cap)
        elif y >= cap:
            row = cap + (y - cap) % _PERIOD
        else:
            row = y
        offset = row * width_bytes
        paper = frame[start:start+width_bytes].translate(paper_table)
        # Each pair of weighted channels sums to at most 255. A packed integer
        # adds the entire row in C without a carry between adjacent channels.
        blended = int.from_bytes(paper, "little") + int.from_bytes(tile[offset:offset+width_bytes], "little")
        frame[start:start+width_bytes] = blended.to_bytes(width_bytes, "little")
        start += stride


@lru_cache(maxsize=128)
def _roll_mask(width, height):
    # Rotate the same fibres to follow a horizontal piano-roll note.
    relief = _relief(height)
    return bytes(relief[x % _PERIOD][y] for y in range(height) for x in range(width))


def roll_texture(master, width, height, pitch, velocity):
    """One repeatable editor tile. Its owner holds the Tk image for its own interpreter."""
    width, height = min(48, max(1, width)), min(48, max(1, height))
    pixels = _ink(_roll_mask(width, height), ribbon_color_key(pitch, velocity))
    header = b"P6\n%d %d\n255\n" % (width, height)
    return tk.PhotoImage(master=master, data=header + pixels, format="ppm")


class _PhotoBlock(ct.Structure):
    # Public Tk 8.6 Tk_PhotoImageBlock, carrying a view into a packed RGB sheet.
    _fields_ = [("pixels", ct.c_void_p), ("width", ct.c_int), ("height", ct.c_int),
                ("stride", ct.c_int), ("channels", ct.c_int), ("offsets", ct.c_int * 4)]


class _TkPhotoWriter:
    """Use the Tk DLL already running this interpreter; the Tcl PPM path is portable."""
    @classmethod
    def from_photo(cls, photo):
        if sys.platform != "win32" or not str(photo.tk.call("package", "present", "Tk")).startswith("8.6."):
            return None
        try:
            get_module = ct.windll.kernel32.GetModuleHandleW
            get_module.argtypes, get_module.restype = [ct.c_wchar_p], ct.c_void_p
            module = get_module("tk86t.dll")
            if module:
                return cls(ct.CDLL("tk86t.dll", handle=module), photo)
        except (AttributeError, OSError):
            pass
        return None

    def __init__(self, lib, photo):
        lib.Tk_FindPhoto.argtypes = [ct.c_void_p, ct.c_char_p]
        lib.Tk_FindPhoto.restype = ct.c_void_p
        self.put_block = lib.Tk_PhotoPutBlock
        self.put_block.argtypes = [ct.c_void_p, ct.c_void_p, ct.POINTER(_PhotoBlock),
                                   ct.c_int, ct.c_int, ct.c_int, ct.c_int, ct.c_int]
        self.put_block.restype = ct.c_int
        self.interp = photo.tk.interpaddr()
        self.handle = lib.Tk_FindPhoto(self.interp, str(photo).encode("ascii"))

    def put(self, frame, stride, bounds):
        x, y, right, bottom = bounds
        w, h = right - x, bottom - y
        addr = ct.addressof(ct.c_char.from_buffer(frame)) + y * stride + x * 3
        block = _PhotoBlock(addr, w, h, stride, 3, (ct.c_int * 4)(0, 1, 2, 0))
        # Tk copies the supplied bytes on this GUI-thread call before returning.
        return self.handle and self.put_block(self.interp, self.handle, ct.byref(block), x, y, w, h, 1) == 0


class InkPlane(tk.Canvas):
    """Single backing surface, independent of the paper header and keyboard."""
    def __init__(self, canvas):
        super().__init__(canvas, bg="#f4efe5", borderwidth=0, highlightthickness=0)
        self.photo = tk.PhotoImage(master=self)
        # Unlike Label, Canvas can repaint just the rectangle changed by Tk_PhotoPutBlock.
        self.create_image(0, 0, anchor="nw", image=self.photo)
        self._writer = _TkPhotoWriter.from_photo(self.photo)
        self._blend = _native_blender()
        self._gpu = None
        self._scene = ()
        self.on_gpu_lost = None
        self.bind("<Destroy>", self._close_gpu, add="+")

    @property
    def gpu_active(self):
        return self._gpu is not None

    def _close_gpu(self, _event=None):
        if self._gpu is not None:
            renderer, self._gpu = self._gpu, None
            renderer.close()

    def set_gpu(self, enabled):
        if self.gpu_active == enabled:
            return enabled
        if enabled:
            try:
                self._gpu = GpuRenderer(self, _ribbon_tile, _OPACITY)
                self._gpu.paint(self._scene)
                return True
            except Exception:
                # The CPU surface still contains the complete last frame.
                self._close_gpu()
                return False
        self._close_gpu()
        if hasattr(self, "frame"):
            self._paint_cpu(self._scene)
        return False

    def _gpu_lost(self):
        # Restore the current scene, even if the clock is paused and the next
        # snapshot won't change any stamps. Never reset the held-note model.
        self.set_gpu(False)
        if self.on_gpu_lost is not None:
            self.on_gpu_lost()

    def check_gpu(self):
        if self._gpu is not None:
            try:
                self._gpu.check()
            except Exception:
                self._gpu_lost()

    def layout(self, left, top, right, bottom, paper, octaves, seconds):
        self.width, self.height = right - left, bottom - top
        self.stride = self.width * 3
        self.prefix = b"P6\n%d %d\n255\n" % (self.width, self.height)
        if paper is not None:
            # A crop matches the underlying sheet, even when the viewport is
            # wider than the texture. Only window resizes read pixels from Tk.
            tile = paper_crop(self, paper, left, top, self.width, self.height)
            # Bake the watermark below the grid once. Moving ribbons restore
            # their old pixels from this same static sheet on every frame.
            mark, x, y = centered_mark(self.master)
            x0, y0 = max(x, left), max(y, top)
            x1, y1 = min(x + mark.width(), right), min(y + mark.height(), bottom)
            if x0 < x1 and y0 < y1:
                self.tk.call(tile, "copy", mark, "-from", x0-x, y0-y, x1-x, y1-y,
                             "-to", x0-left, y0-top)
            data = self.tk.call(tile, "data", "-format", "ppm")
            pixels = bytearray(data[-self.stride * self.height:])
        else:
            pixels = bytearray(b"\xf4\xef\xe5" * (self.width * self.height))

        for x in octaves:
            for y in range(0, self.height, 5):
                pos = y * self.stride + x * 3
                pixels[pos:pos + 3] = b"\xd4\xd0\xc6"
        for y in seconds:
            for x in range(0, self.width, 5):
                pos = y * self.stride + x * 3
                pixels[pos:pos + 3] = b"\xc9\xc5\xbc"
        self.base = bytes(pixels)
        self.frame = pixels
        # Pin this layout's bytearray. A replacement gets its own address, and
        # accidental in-place resizing cannot invalidate the native pointer.
        self._frame_origin = ct.c_ubyte.from_buffer(pixels)
        self._last_bounds = None
        self.photo.configure(data=self.prefix + self.base, format="ppm")
        self.place(x=left, y=top, width=self.width, height=self.height)
        self._scene = ()
        if self._gpu is not None:
            try:
                self._gpu.resize(self)
            except Exception:
                self._gpu_lost()

    def paint(self, stamps, shift=0.):
        self._scene = tuple(stamps)
        if self._gpu is None:
            self._paint_cpu(self._scene)
        else:
            try:
                self._gpu.paint(self._scene, shift)
            except Exception:
                self._gpu_lost()

    def _paint_cpu(self, stamps):
        frame = self.frame
        old = self._last_bounds
        if old:
            left, top, right, bottom = old
            if (right-left) * (bottom-top) < self.width * self.height // 4:
                start, end = top*self.stride + left*3, top*self.stride + right*3
                for _ in range(top, bottom):
                    frame[start:end] = self.base[start:end]
                    start += self.stride
                    end += self.stride
            else:
                frame[:] = self.base
        leftmost, topmost, rightmost, bottommost = self.width, self.height, 0, 0
        frame_address = ct.addressof(self._frame_origin)
        for left, top, width, height, velocity, tone in stamps:
            if not (0 <= left < left + width <= self.width and 0 <= top < top + height <= self.height):
                raise ValueError("Ribbon outside the ink plane")
            leftmost, topmost = min(leftmost, left), min(topmost, top)
            rightmost, bottommost = max(rightmost, left + width), max(bottommost, top + height)
            start = top * self.stride + left * 3
            length = width * 3
            cap = min(4, width // 2, height // 2)
            tile = _ribbon_tile(width, tone, cap)
            opacity = _OPACITY[velocity]
            if self._blend is None:
                _blend_portable(frame, start, self.stride, length, height, tile, cap, opacity)
            else:
                self._blend(frame_address + start, self.stride, length, height, tile,
                            cap, _PERIOD, opacity)
        self._last_bounds = (leftmost, topmost, rightmost, bottommost) if stamps else None
        if old:
            leftmost, topmost = min(leftmost, old[0]), min(topmost, old[1])
            rightmost, bottommost = max(rightmost, old[2]), max(bottommost, old[3])
        if leftmost >= rightmost or topmost >= bottommost:
            return
        bounds = leftmost, topmost, rightmost, bottommost
        if self._writer and self._writer.put(frame, self.stride, bounds):
            return
        x, y, right, bottom = bounds
        width, height = right - x, bottom - y
        offset, length = y*self.stride + x*3, width*3
        pixels = b"".join(frame[i:i+length] for i in range(offset, offset+height*self.stride, self.stride))
        self.tk.call(self.photo, "put", b"P6\n%d %d\n255\n" % (width, height) + pixels,
                     "-format", "ppm", "-to", x, y)
