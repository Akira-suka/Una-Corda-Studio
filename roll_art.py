"""Cached keyboard, paper and note surfaces for the piano roll."""
from collections import OrderedDict
import math
import tkinter as tk

from desk_paper import centered_mark, roll_papers
from ink_ribbons import ribbon_color_key, roll_texture


def _image(master, width, height, pixels):
    header = f"P6\n{width} {height}\n255\n".encode("ascii")
    return tk.PhotoImage(master=master, data=header + pixels, format="PPM")


def black_cap_row(y, height):
    return height < 6 or .07 <= (y + .5) / height <= .92


def black_cap_end(width):
    return round(width * .66)


def _key(master, width, height, black, edge):
    """One key lane, including the ivory behind a black key's shoulder."""
    data = bytearray()
    black_end = black_cap_end(width)
    for y in range(height):
        seam = y == (height // 2 if black else height - 1) and (black or edge)
        v = (y + .5) / height
        # A little clearance shows the ivory beneath each raised key.
        on_black = black and black_cap_row(y, height)
        for x in range(width):
            fiber = ((x * 79 + y * 31) ^ (x * y * 7)) % 5 - 2
            ivory = (244, 237, 219)
            shading = round(5 * math.sin(x / width * math.pi) + 2 * math.sin(x * .24 + y * .06)) + fiber
            if x >= width - 5:
                shading -= (2, 3, 7, 14, 25)[x - (width - 5)]
            if seam:
                shading -= 29
            elif (black and y == height // 2 + 1) or y == 0:
                shading += 4
            if on_black and x <= black_end:
                ivory = (70, 68, 65)
                grain = ((x + 9 * y) % 11 < 2) - ((x * 3 + y) % 8 < 2)
                shading = round(8 * math.sin(math.pi * x / black_end) + 7 * (1 - v)) + grain
                if height >= 7 and v < .25:
                    shading += 14
                if x >= black_end - 5:
                    shading -= (0, 4, 7, 12, 21, 26)[x - (black_end - 5)]
                if height >= 7 and v > .76:
                    shading -= 14
            elif black and black_end < x <= black_end + 4 and v > .16:
                shading -= (21, 12, 6, 2)[x - black_end - 1]
            data.extend(max(0, min(255, c + shading)) for c in ivory)
    return _image(master, width, height, data)


class RollSurface:
    def __init__(self, master):
        self.master = master
        self.paper = roll_papers(master)
        self.key_images = {}
        self.strips = {}
        self.signature = self.image = None
        self.note_tiles = OrderedDict()
        self.note_faces = OrderedDict()
        self.face_pixels = 0
        self.wash_pixel = None

    def selection_wash(self, width, height):
        """An ivory glaze with real alpha, shared by notes of the same size."""
        if self.wash_pixel is None:
            ivory = _image(self.master, 1, 1, b"\xff\xf8\xe8")
            png = self.master.tk.call(ivory, "data", "-format", "png")
            self.wash_pixel = tk.PhotoImage(master=self.master, data=png, format="png -alpha 0.56")
        wash = tk.PhotoImage(master=self.master, width=width, height=height)
        # Let the original pigment frame larger notes. Even a one-pixel note
        # still has a lit centre in the full-keyboard view.
        inset = int(min(width, height) >= 5)
        self.master.tk.call(wash, "copy", self.wash_pixel, "-to",
                            inset, inset, width-inset, height-inset, "-compositingrule", "set")
        return wash

    def draw_watermark(self):
        # Canvas retains the Tk image name only. Keep its owner even while the
        # hidden editor and the visible performance page have different sizes.
        self.mark, x, y = centered_mark(self.master)
        self.master.create_image(x, y, image=self.mark, anchor="nw", tags="paper-mark")

    def note_image(self, width, height, pitch, velocity, material, simple):
        """Reuse bounded note sprites so panning never uploads a transparent viewport."""
        tone = ribbon_color_key(pitch, velocity)
        key = (width, height, tone, simple)
        image = self.note_faces.get(key)
        if image is not None:
            self.note_faces.move_to_end(key)
            return image
        image = tk.PhotoImage(master=self.master, width=width, height=height)
        if width <= 2 or height <= 2 or simple:
            image.put(material[2] if min(width, height) <= 2 else material[0], to=(0, 0, width, height))
        else:
            tile_key = (tone, min(48, height))
            tile = self.note_tiles.get(tile_key)
            if tile is None:
                tile = roll_texture(self.master, 48, height, pitch, velocity)
                self.note_tiles[tile_key] = tile
                if len(self.note_tiles) > 192:
                    self.note_tiles.popitem(last=False)
            else:
                self.note_tiles.move_to_end(tile_key)
            bevel = int(width >= 6 and height >= 5)
            image.tk.call(image, "copy", tile, "-to", 0, bevel, width, height-bevel)
            if bevel:
                image.put(material[1], to=(1, 0, width-1, 1))
                image.put(material[2], to=(1, height-1, width-1, height))
        self.note_faces[key] = image
        self.face_pixels += width * height
        # Current canvas items also own their images. Bound the additional
        # offscreen cache by pixels as well as count, including at extreme zoom.
        while self.face_pixels > 2_000_000 or len(self.note_faces) > 1024:
            (w, h, _, _), _ = self.note_faces.popitem(last=False)
            self.face_pixels -= w * h
        return image

    def render(self, width, height, key_width, high, count):
        signature = (width, height, key_width, count, high)
        if signature == self.signature:
            return self.image
        # Only a handful of distinct strips are needed at any vertical offset.
        # Cache them for this geometry; vertical panning just reorders references.
        if self.signature is None or signature[:-1] != self.signature[:-1]:
            self.strips.clear()
            if self.signature is None or signature[1:-1] != self.signature[1:-1]:
                self.key_images.clear()
        rows = []
        for index in range(count):
            y, end = index * height // count, (index + 1) * height // count
            if y == end:
                continue
            pc = (high - index) % 12
            black = pc in (1, 3, 6, 8, 10)
            key = (key_width, end - y, black, pc in (0, 5))
            strip = self.strips.get(key)
            if strip is None:
                strip = tk.PhotoImage(master=self.master, width=width, height=end-y)
                strip.tk.call(strip, "copy", self.paper[black], "-to", key_width, 0, width, end-y)
                strip.put("#d6d2c5" if black else "#dfdbce", to=(key_width, 0, key_width+1, end-y))
                if key not in self.key_images:
                    self.key_images[key] = _key(self.master, *key)
                strip.tk.call(strip, "copy", self.key_images[key], "-to", 0, 0)
                self.strips[key] = strip
            rows.append((y, strip))
        self.signature, self.image = signature, rows
        return rows
