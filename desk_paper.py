"""Paper stock and the window-centred Una Corda watermark."""
from pathlib import Path
import tkinter as tk

from keyboard_skin import fit_sprite

_ASSETS = Path(__file__).resolve().parent / "assets"
_MARK_HEIGHTS = (130, 195, 293, 440, 660, 990)


def paper_stock(master):
    root = master.winfo_toplevel()
    if not hasattr(root, "_paper_stock"):
        # The fibre-only 500 x 900 crop of paper.png is blurred in the asset
        # (Gaussian radius 1.25 px), so even the first frame only decodes it.
        root._paper_stock = tk.PhotoImage(master=root, file=_ASSETS / "paper-stock.png")
    return root._paper_stock


def roll_papers(master):
    # The two lane tints use small mirrored tiles of the softened desk fibres.
    return [tk.PhotoImage(master=master, file=_ASSETS / f"roll-paper-{tint}.png")
            for tint in ("ivory", "ash")]


def centered_mark(master):
    """Return the shared image and its window-relative top left in this widget."""
    root = master.winfo_toplevel()
    height = max(1, round(root.winfo_height() * .30))
    mark = getattr(root, "_center_mark", None)
    if mark is None or mark.height() != height:
        # Tk 8.6 scales by nearest neighbour. Start with the nearest
        # antialiased, preblurred export of the vector artwork, including at 4K.
        level = min(_MARK_HEIGHTS, key=lambda h: max(h / height, height / h))
        source = getattr(root, "_mark_source", None)
        if source is None or source.height() != level:
            source = root._mark_source = tk.PhotoImage(
                master=root, file=_ASSETS / "watermark" / f"{level}.png", format="png -alpha 0.095")
        width = max(1, round(height * 105 / 130))
        mark = root._center_mark = (source if height == level else
                                    fit_sprite(root, source, (0, 0, source.width(), level), width, height))
    x = root.winfo_rootx() - master.winfo_rootx() + (root.winfo_width() - mark.width()) // 2
    y = root.winfo_rooty() - master.winfo_rooty() + (root.winfo_height() - height) // 2
    return mark, x, y
