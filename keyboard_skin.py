"""Static ivory and graphite key faces for the performance keyboard."""
from pathlib import Path
import tkinter as tk

from piano_range import HIGH_PITCH, LOW_PITCH


BLACK = frozenset((1, 3, 6, 8, 10))
WHITE = tuple(n for n in range(LOW_PITCH, HIGH_PITCH + 1) if n % 12 not in BLACK)
MATERIALS = Path(__file__).resolve().parent / "assets" / "keys" / "key-materials.png"


def _spans(source, target):
    # Adjacent nearest-neighbour indices can be copied in one native Tk call.
    start = src = 0
    for i in range(target):
        at = (2 * i + 1) * source // (2 * target)
        if i == 0:
            src = at
        elif at != src + i - start:
            yield src, start, i - start
            start, src = i, at
    yield src, start, target - start


def fit_sprite(canvas, image, box, width, height):
    """Fit a static sprite in native Tk, copying consecutive source pixels together."""
    x, y, sw, sh = box
    copy = canvas.tk.call
    dx, dy = max(1, round(sw / width)), max(1, round(sh / height))
    coarse = tk.PhotoImage(master=canvas)
    copy(coarse, "copy", image, "-from", x + dx // 2, y + dy // 2, x + sw, y + sh,
         "-subsample", dx, dy)
    fitted = tk.PhotoImage(master=canvas, width=width, height=coarse.height())
    for sx, tx, size in _spans(coarse.width(), width):
        copy(fitted, "copy", coarse, "-from", sx, 0, sx + size, coarse.height(), "-to", tx, 0)
    result = tk.PhotoImage(master=canvas, width=width, height=height)
    for sy, ty, size in _spans(coarse.height(), height):
        copy(result, "copy", fitted, "-from", 0, sy, width, sy + size, "-to", 0, ty)
    return result


class KeyboardSkin:
    def __init__(self, canvas):
        self.canvas = canvas
        self.atlas = tk.PhotoImage(master=canvas, file=str(MATERIALS))
        self.case_images = []
        self.tiles = {}
        self.centers = {}
        self.keys = {}
        self.faces = {}
        self.home = {}

    def _tile(self, index, width, height):
        """Resample the small authored key face in Tk only when the keyboard resizes."""
        cache_key = index, width, height
        if cache_key in self.tiles:
            return self.tiles[cache_key]
        src_w, src_h = self.atlas.width() // 8, self.atlas.height()
        result = fit_sprite(self.canvas, self.atlas, (index * src_w, 0, src_w, src_h), width, height)
        self.tiles[cache_key] = result
        return result

    def draw_case(self, paper, left, strike, right, key_end):
        """The end blocks and front rail live on the static paper, outside key hits."""
        top = strike - 1
        # The cheek fills the existing margin, keeping every playable key inside its old bounds.
        cheek_width = max(1, left - 2)
        height = max(1, key_end - top)
        side = tk.PhotoImage(master=paper, width=cheek_width, height=height)
        side.put("#484641", to=(0, 0, cheek_width, height))
        if cheek_width >= 3:
            side.put("#777166", to=(1, 0, 2, height))
            side.put("#363431", to=(cheek_width - 1, 0, cheek_width, height))
        self.case_images[:] = [side]
        for x in (left - cheek_width, right):
            paper.create_image(x, top, image=side, anchor="nw")
        for y, color in enumerate(("#363431", "#57534d", "#514e48", "#494640",
                                   "#403e39", "#878177", "#c6bfb2")):
            paper.create_line(left - cheek_width, key_end + y, right + cheek_width, key_end + y,
                              fill=color)

    def layout(self, left, strike, right, key_end):
        """Lay out the 57 white and 40 black keys from C0 through C8."""
        cv = self.canvas
        cv.delete("grand-keys")
        self.centers.clear()
        self.keys.clear()
        self.faces.clear()
        self.home.clear()
        if len(self.tiles) >= 40:
            self.tiles.clear()
        tag = "grand-keys"
        left, right, strike, key_end = map(round, (left, right, strike, key_end))
        step = (right - left) / len(WHITE)
        height = max(1, key_end - strike)
        dark_height = max(2, round(height * .69))

        for i, pitch in enumerate(WHITE):
            x1, x2 = (round(left + pos * step) for pos in (i, i + 1))
            width = max(1, x2 - x1)
            self.centers[pitch] = (x1 + x2) / 2
            faces = tuple(self._tile(idx, width, height) for idx in (i % 3, 3, 4))
            self.faces[pitch] = faces
            self.home[pitch] = x1, strike
            self.keys[pitch] = cv.create_image(x1, strike, anchor="nw", image=faces[0], tags=tag)
        for i, pitch in enumerate(WHITE[:-1]):
            if WHITE[i + 1] == pitch + 1:
                continue
            sharp = pitch + 1
            # Slightly offset the black keys towards their respective groups, as
            # on a piano. This also positions each falling note over its own key.
            offset = {1: -.045, 3: .045, 6: -.067, 8: 0, 10: .067}[sharp % 12]
            center = left + (i + 1 + offset) * step
            self.centers[sharp] = center
            width = max(2, round(step * .79))
            faces = tuple(self._tile(idx, width, dark_height) for idx in (5, 6, 7))
            self.faces[sharp] = faces
            self.home[sharp] = round(center - width * .48), strike
            self.keys[sharp] = cv.create_image(*self.home[sharp],
                                               anchor="nw", image=faces[0], tags=tag)
        # Fit the mark to the exposed white face; a wide, shallow window can
        # have much less vertical room than another window of the same width.
        front_height = height - dark_height
        label_px = min(round(step * .55) + 2, front_height // 2)
        if step >= 11 and label_px >= 8:
            label_y = strike + dark_height + round(front_height * .44)
            for pitch in range(LOW_PITCH, HIGH_PITCH + 1, 12):
                cv.create_text(self.centers[pitch], label_y, text=f"C{pitch // 12 - 1}",
                               font=("Consolas", -label_px), fill="#625f59", tags=tag)
        # A muted felt rail sits flush with the back of the keyboard.
        cv.create_line(left, strike - 1, right, strike - 1, fill="#c4b9a6", tags=tag)
        cv.create_line(left, strike, right, strike, fill="#aa9e8b", tags=tag)
        return self.keys

    def set_pressed(self, pitch, velocity):
        index = 0 if not velocity else 1 if velocity < 90 else 2
        item = self.keys[pitch]
        x, y = self.home[pitch]
        self.canvas.coords(item, x, y + index)
        self.canvas.itemconfigure(item, image=self.faces[pitch][index])
