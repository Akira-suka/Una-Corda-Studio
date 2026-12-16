"""Tk surfaces for the paper desk. Static images are rebuilt only when a window resizes."""
from functools import lru_cache
from math import hypot
from pathlib import Path
import sys
from time import monotonic
import tkinter as tk
from tkinter import font as tkfont, ttk

from desk_paper import paper_stock
from ink_ribbons import note_material, paper_crop, progress_color, progress_strip

ASSETS = Path(__file__).resolve().parent / "assets"
BG, PANEL, FIELD = "#f2ede3", "#f8f5ee", "#eeeae1"
PAPER, MUTED, DIM = "#302e2a", "#625f57", "#817e73"
EDGE, GREEN, INK, RED = "#ded8cb", "#405578", "#fffdf8", "#a05045"
F, MONO = "Microsoft YaHei UI", "Consolas"


def size_window(root):
    """Start at a consistent physical scale and leave room for the Windows frame and taskbar."""
    width, height = root.winfo_screenwidth(), root.winfo_screenheight()
    if sys.platform == "win32":
        import ctypes as ct
        from ctypes.wintypes import RECT
        work = RECT()
        if ct.windll.user32.SystemParametersInfoW(0x0030, 0, ct.byref(work), 0):  # SPI_GETWORKAREA
            width, height = work.right - work.left, work.bottom - work.top
    scale = root.winfo_fpixels("1i") / 96
    available_w = max(1, width - round(24 * scale))
    available_h = max(1, height - round(56 * scale))
    root.minsize(min(840, available_w), min(560, available_h))
    root.geometry(f"{min(round(1180 * scale), available_w)}x{min(round(780 * scale), available_h)}")


def monitor_work_area(anchor):
    if sys.platform == "win32":
        import ctypes as ct
        from ctypes.wintypes import DWORD, HWND, RECT

        class MonitorInfo(ct.Structure):
            _fields_ = [("size", DWORD), ("screen", RECT), ("work", RECT), ("flags", DWORD)]

        user = ct.WinDLL("user32")
        user.MonitorFromWindow.argtypes = (HWND, DWORD)
        user.MonitorFromWindow.restype = ct.c_void_p
        user.GetMonitorInfoW.argtypes = (ct.c_void_p, ct.POINTER(MonitorInfo))
        monitor = user.MonitorFromWindow(anchor.winfo_id(), 2)
        info = MonitorInfo(ct.sizeof(MonitorInfo))
        if monitor and user.GetMonitorInfoW(monitor, ct.byref(info)):
            return info.work.left, info.work.top, info.work.right, info.work.bottom
    return 0, 0, anchor.winfo_screenwidth(), anchor.winfo_screenheight()


def label(parent, text="", *, size=10, fg=PAPER, bg=None, **kw):
    return tk.Label(parent, text=text, fg=fg, bg=bg or parent.cget("bg"),
                    font=(F, size), bd=0, **kw)


def button(parent, title, callback, *, accent=False, look=None, **kw):
    return ttk.Button(parent, text=title, command=callback, takefocus=True, cursor="hand2",
                      style=(look or ("Primary" if accent else "Glass")) + ".TButton", **kw)


def menu_button(parent, title, *, look="Quiet"):
    btn = ttk.Menubutton(parent, text=title, cursor="hand2", takefocus=True, style=look + ".TMenubutton")
    menu = tk.Menu(btn, tearoff=False, bg=PANEL, fg=PAPER, activebackground="#e3e9ec",
                   activeforeground=GREEN, selectcolor=GREEN, bd=0, relief="flat", font=(F, 10))
    btn.configure(menu=menu)
    return btn, menu


@lru_cache(maxsize=32)
def _tint_table(shift):
    return bytes(min(255, max(0, v + shift)) for v in range(256))


@lru_cache(maxsize=8)
def _record_edges(width, pressed):
    """Coverage of the rounded border, contact shadow and inset keyboard-focus ring."""
    result = []
    radius = 8
    for y in range(36):
        dy = max(0., radius + (2.5 if pressed else 1.5) - y, y - (31.5 - radius))
        row = []
        for x in range(width):
            dx = max(0., radius + 1.5 - x, x - (width - 2.5 - radius))
            distance = hypot(dx, dy) - radius
            if distance < -4.15:
                continue
            cover = min(1., max(0., .5 - distance))
            shadow = .09 * max(0., min(1., (2.4 - distance) / 2.8))
            bevel = 1. - .09 * max(0., min(1., distance + 1.5))
            ring = cover * max(0., min(1., 1.35 - abs(distance + 2.8)))
            row.append((3 * x, (1. - shadow) * (1. - cover), bevel, cover, ring))
        result.append(row)
    return result


@lru_cache(maxsize=48)
def _record_face(width, recording, state, focused):
    """Render the transport glaze once at the local font size, using the piano's pigments."""
    height = 36
    paper = bytes.fromhex(BG[1:])
    pressed = state == "pressed"
    disabled = state == "disabled"
    # The ready button follows the keyboard; the running take uses the denser bass inks.
    pitches = (12, 38, 63) if recording else (18, 60, 105)
    colors = []
    for pitch in pitches:
        rgb = bytes.fromhex(note_material(pitch, 127 if recording else 72)[2 if recording else 0][1:])
        gray = .2126 * rgb[0] + .7152 * rgb[1] + .0722 * rgb[2]
        colors.append(tuple(gray + .45 * (c - gray) for c in rgb))
    gradient = bytearray()
    for x in range(width):
        t = 2 * x / (width - 1)
        i = min(1, int(t))
        for c, a, b in zip(paper, colors[i], colors[i + 1]):
            ink = a + (b - a) * (t - i)
            wash = .85 if disabled else 0. if recording else .20
            gradient.append(round(ink + (c - ink) * wash))
    pixels = bytearray()
    ring = (248, 234, 211) if recording else (84, 92, 75)
    for y, edge in enumerate(_record_edges(width, pressed)):
        lift = (y / height - .5) * 10 if pressed else (.5 - y / height) * 12
        lift += 8 if state == "active" else -8 if pressed else 0
        row = gradient.translate(_tint_table(round(lift)))
        for at, backdrop, bevel, cover, focus in edge:
            focus = focus if focused else 0.
            pigment = bevel * (cover - focus)
            for c in range(3):
                row[at + c] = round(paper[c] * backdrop + row[at + c] * pigment + ring[c] * focus)
        pixels.extend(row)
    return b"P6\n%d %d\n255\n" % (width, height) + pixels


def _record_styles(root, style, images):
    width = max(75, tkfont.Font(root=root, family=F, size=10).measure("0"*10) + 24)
    for name, recording in (("Record", False), ("Recording", True)):
        variants = []
        for state in ("disabled", "pressed", "active", "normal"):
            for focus in ((False,) if state == "disabled" else (True, False)):
                skin = tk.PhotoImage(master=root, data=_record_face(width, recording, state, focus), format="ppm")
                images[name, state, focus] = skin
                flags = ((state,) if state != "normal" else ()) + (("focus",) if focus else ())
                if flags:
                    variants.append((*flags, skin))
        part = "paper." + name.lower()
        # Tk tiles the centre of a nine-slice. A one-pixel centre keeps the gradient continuous.
        half = width // 2
        style.element_create(part, "image", images[name, "normal", False], *variants,
                             border=(half, 17, width - half - 1, 18), padding=0, sticky="nsew")
        button_style = name + ".TButton"
        style.layout(button_style, [(part, {"sticky": "nswe", "children": [
            ("Button.padding", {"sticky": "nswe", "children": [("Button.label", {"sticky": ""})]})]})])
        caption = INK if recording else "#50241c"
        style.configure(button_style, width=0, padding=(12, 6, 12, 8), foreground=caption,
                        background=BG, font=(F, 10))
        style.map(button_style, background=[("!disabled", BG), ("disabled", BG)],
                  foreground=[("disabled", "#58554e"), ("!disabled", caption)])


def setup_theme(root):
    style = ttk.Style(root)
    style.theme_use("clam")
    # Small nine-slice backgrounds, drawn once per theme.
    cell = 36
    colors = {
        "Glass": (PANEL, INK, "#e8e1d5", FIELD, PANEL),
        "Quiet": (BG, PANEL, "#e4ded2", BG, PANEL),
        "Primary": (GREEN, "#35496d", "#293c5e", FIELD, GREEN),
        "Selected": ("#dfe5ed", "#e7edf4", "#c9d5e3", FIELD, "#dfe5ed"),
        "Panel": (PANEL,),
    }
    images = {}
    for name, palette in colors.items():
        for state, color in zip(("normal", "active", "pressed", "disabled", "focus"), palette):
            img = tk.PhotoImage(master=root, width=cell, height=cell)
            border = GREEN if state == "focus" else EDGE if name != "Quiet" else color
            for y in range(1, cell - 2):
                edge = min(y - 1, cell - 3 - y)
                inset = (6, 4, 3, 2, 2, 1)[min(edge, 5)]
                img.put(border, to=(inset, y, cell-inset, y+1))
                if edge:
                    img.put(color, to=(inset+1, y, cell-inset-1, y+1))
            images[name, state] = img
        if name == "Panel":
            continue
        part = "paper." + name.lower()
        alternatives = [(state, images[name, state]) for state in ("disabled", "pressed", "active", "focus")]
        style.element_create(part, "image", images[name, "normal"], *alternatives,
                             border=(10, 9, 10, 11), padding=0, sticky="nsew")
        for kind in ("TButton", "TMenubutton"):
            stylename = name + "." + kind
            style.layout(stylename, [(part, {"sticky": "nswe", "children": [
                ("Button.padding", {"sticky": "nswe", "children": [("Button.label", {"sticky": ""})]})]})])
            style.configure(stylename, width=0, anchor="center", padding=(12, 6, 12, 8),
                            foreground=INK if name == "Primary" else GREEN if name == "Selected" else PAPER,
                            background=PANEL, font=(F, 10))
            # Clam supplies a hard gray backdrop for disabled widgets unless even the
            # disabled/pressed states explicitly inherit the surface behind the image.
            style.map(stylename, background=[("disabled", PANEL), ("!disabled", PANEL)],
                      foreground=[("disabled", DIM), ("active", INK if name == "Primary" else GREEN)])
    _record_styles(root, style, images)
    root._paper_skins = images

    def chevron(stroke):
        icon = tk.PhotoImage(master=root, width=20, height=14)
        for x, y in ((3,5),(4,6),(5,7),(6,8),(7,8),(8,7),(9,6),(10,5)):
            icon.put(stroke, to=(x,y,x+1,y+2))
        return icon
    arrows = [chevron(color) for color in (MUTED, DIM, GREEN)]
    root._paper_arrows = arrows
    style.element_create("paper.chevron", "image", arrows[0], ("disabled", arrows[1]), ("active", arrows[2]))
    style.layout("TCombobox", [("paper.glass", {"sticky": "nswe", "children": [
        ("paper.chevron", {"side": "right", "sticky": "e"}),
        ("Combobox.padding", {"expand": True, "sticky": "nswe", "children": [
            ("Combobox.textarea", {"sticky": "nswe"})]})]})])
    style.configure("TCombobox", padding=(9, 6, 4, 7), arrowsize=13, arrowcolor=MUTED,
                    fieldbackground=PANEL, background=PANEL, foreground=PAPER,
                    selectbackground=PANEL, selectforeground=PAPER, borderwidth=0)
    style.map("TCombobox", foreground=[("disabled", DIM), ("readonly", PAPER)],
              fieldbackground=[("readonly", PANEL)], arrowcolor=[("disabled", DIM), ("active", GREEN)],
              background=[("disabled", PANEL), ("!disabled", PANEL)], selectbackground=[("readonly", PANEL)])
    style.configure("TScrollbar", background="#d6d4cd", troughcolor=PANEL, bordercolor=PANEL,
                    arrowcolor=MUTED, lightcolor=PANEL, darkcolor=PANEL, arrowsize=10)
    root.option_add("*TCombobox*Listbox.background", PANEL)
    root.option_add("*TCombobox*Listbox.foreground", PAPER)
    root.option_add("*TCombobox*Listbox.selectBackground", "#d7e1e9")
    root.option_add("*TCombobox*Listbox.selectForeground", GREEN)
    root.option_add("*TCombobox*Listbox.font", (F, 10))
    if root.tk.call("tk", "windowingsystem") == "win32":
        # The class default covers new dialogs. Set the main window's own
        # small and large icons too, so Explorer can query its native wrapper.
        icon_path = str(ASSETS / "icon.ico")
        root.iconbitmap(icon_path)
        root.iconbitmap(default=icon_path)
    else:
        icon = tk.PhotoImage(master=root, file=ASSETS / "icon.png")
        root.iconphoto(True, icon)
        root._paper_icon = icon


class PaperDesk(tk.Canvas):
    """Page background, softly glazed frames and live labels outside the music surface."""
    margin = 16
    header_y = 32
    board_top = 69
    footer = 46

    def __init__(self, root, status):
        super().__init__(root, bg=BG, bd=0, highlightthickness=0)
        self.skins = root.winfo_toplevel()._paper_skins
        self.paper = paper_stock(self)
        self.header_patches = {}
        self.header_job = None
        self.header_inks = []
        atlas = tk.PhotoImage(master=self, file=ASSETS / "header-ink.png")
        for col in range(6):
            image = tk.PhotoImage(master=self, width=24, height=24)
            self.tk.call(image, "copy", atlas, "-from", col*24, 0, (col+1)*24, 24)
            self.header_inks.append(image)
        style = ttk.Style(self)
        clear, face, hover, pressed, focus, disabled = self.header_inks
        for name, normal in (("quiet", clear), ("play", face)):
            # Black ink at fractional alpha multiplies the sheet's own RGB.
            style.element_create("header." + name, "image", normal,
                                 ("disabled", disabled if name == "play" else clear),
                                 ("pressed", pressed), ("focus", focus), ("active", hover),
                                 border=9, padding=0, sticky="nsew")
        self.brand = tk.PhotoImage(master=self, file=ASSETS / "brand.png")
        # The windowed music editor covers the centre. Paint the four visible
        # paper margins and the eight edges/corners of its translucent frame.
        self.paper_margins = [self.create_image(0, 0, anchor="nw") for _ in range(4)]
        self.glass_edges = [self.create_image(0, 0, anchor="nw") for _ in range(8)]
        self._pieces = {}
        self.create_image(22, self.header_y, anchor="w", image=self.brand, tags="brand")
        self.wordmark = tk.PhotoImage(master=self, file=ASSETS / "wordmark.png")
        wordmark = self.create_image(78, self.header_y, anchor="w", image=self.wordmark, tags="brand")
        self.brand_end = self.bbox(wordmark)[2]
        self.status_line = self.create_text(0, 0, anchor="w", fill=MUTED, font=(F, 9))
        self.preparation_brush = tk.PhotoImage(master=self, file=ASSETS / "preparation-strip.png")
        self.preparation_line = self.create_image(0, 0, anchor="sw", state="hidden")
        self.preparation_pulse = self.create_line(0, 0, 0, 0, state="hidden", width=3, capstyle="round")
        self.preparation_image = self.preparation = None
        self._progress_width = self._pulse_job = None
        self._pulse_start = 0.
        self.render_percent = None
        self.status = status
        self.footer_left = self.footer_right = None
        self.text_font = tkfont.Font(root=root, family=F, size=9)
        self.title_font = tkfont.Font(root=root, family=F, size=10)
        self._size = self._paint_job = self._hint_job = self._path_hint = None
        self.tag_bind(self.status_line, "<Enter>", self.show_path_hint)
        self.tag_bind(self.status_line, "<Leave>", self.hide_path_hint)
        status.trace_add("write", self.labels)
        self.bind("<Configure>", self.resize)
        self.bind("<Destroy>", self.destroyed, add=True)
        for kind in ("Quiet.TMenubutton", "Quiet.TButton", "Glass.TButton"):
            nav = "Nav." + kind
            style = ttk.Style(self)
            style.configure(nav, background=BG)
            style.map(nav, background=[("disabled", BG), ("!disabled", BG)])

    def set_workspace(self, mode):
        self.itemconfigure("brand", state="normal" if mode == "practice" else "hidden")

    def blend_header(self, widget, ink=None):
        """Give a native widget the exact piece of the sheet beneath it."""
        style = ttk.Style(widget)
        kind = widget.winfo_class()
        element = "paperHeader" + str(len(self.header_patches))
        image = tk.PhotoImage(master=self, width=1, height=1)
        style.element_create(element, "image", image, width=1, height=1, sticky="nsew")
        children = []
        if ink:
            children = [("header." + ink, {"sticky": "nsew", "children": [
                ("Button.padding", {"sticky": "nsew", "children": [("Button.label", {"sticky": ""})]})]})]
        elif kind == "TLabel":
            children = [("Label.label", {"sticky": "nsew"})]
        name = element + "." + (str(widget.cget("style")) or kind)
        options = {"sticky": "nsew"}
        if children:
            options["children"] = children
        style.layout(name, [(element, options)])
        widget.configure(style=name)
        self.header_patches[widget] = [image, None]
        for event in ("<Map>", "<Configure>"):
            widget.bind(event, self.schedule_header, add=True)

    def schedule_header(self, _=None):
        if self.header_job is None:
            self.header_job = self.after_idle(self.paint_header)

    def paint_header(self):
        self.header_job = None
        ox, oy = self.winfo_rootx(), self.winfo_rooty()
        for widget, patch in self.header_patches.items():
            if not widget.winfo_viewable():
                continue
            geometry = (widget.winfo_rootx()-ox, widget.winfo_rooty()-oy,
                        widget.winfo_width(), widget.winfo_height())
            if geometry == patch[1]:
                continue
            x, y, w, h = geometry
            crop = paper_crop(self, self.paper, x, y, w, h)
            patch[0].configure(width=w, height=h)
            self.tk.call(patch[0], "copy", crop)
            patch[1] = geometry

    def show_preparation(self, message="", step=1, total=1):
        """Each segment is an operation. The highlighted segment is currently running."""
        self.preparation = (message, step, total) if message else None
        self._pulse_start = monotonic()
        self.draw_preparation()
        self.labels()

    def draw_preparation(self):
        if self._pulse_job is not None:
            self.after_cancel(self._pulse_job)
            self._pulse_job = None
        self.itemconfigure(self.preparation_pulse, state="hidden")
        if not self.preparation and self.render_percent is None:
            self.itemconfigure(self.preparation_line, state="hidden")
            return
        width = self.winfo_width() - 2 * self.margin
        if width < 24:
            return
        if self.preparation:
            _, step, total = self.preparation
            spans = []
            for i in range(1, total + 1):
                left = (i - 1) * width // total
                right = i * width // total - (3 if i < total else 0)
                column = 2 if i == step else 1 if i < step else 0
                spans.append((left, right, column))
        else:
            filled = width * self.render_percent // 100
            spans = [(0, filled, 2), (filled, width, 0)]
        brush = self.preparation_brush
        height = 5
        if width != self._progress_width:
            self._progress_width = width
            self._progress_current = progress_strip(self, width, height, BG, .78)
            self._progress_done = progress_strip(self, width, height, BG, .46)
        bar = tk.PhotoImage(master=self, width=width, height=height)
        for left, right, column in spans:
            if right > left:
                if column == 0:
                    self.tk.call(bar, "copy", brush, "-from", 0, 0, 1, brush.height(),
                                 "-to", left, 0, right, brush.height())
                else:
                    ink = self._progress_current if column == 2 else self._progress_done
                    self.tk.call(bar, "copy", ink, "-from", left, 0, right, height, "-to", left, 0)
        self.preparation_image = bar
        self.coords(self.preparation_line, self.margin, self.winfo_height()-2)
        self.itemconfigure(self.preparation_line, image=bar, state="normal")
        if self.preparation:
            self._animate_preparation()

    def _animate_preparation(self):
        _, step, total = self.preparation
        width = self._progress_width
        left, right = (step - 1) * width // total, step * width // total - 3
        length = min(64, (right - left) // 4)
        phase = (monotonic() - self._pulse_start) % 1.8 / 1.8
        x = left - length + (right - left + length) * phase
        a, b = max(left, x), min(right, x + length)
        y = self.winfo_height() - 4
        self.coords(self.preparation_pulse, self.margin+a, y, self.margin+b, y)
        self.itemconfigure(self.preparation_pulse, fill=progress_color((a+b)/(2*width)), state="normal")
        self._pulse_job = self.after(60, self._animate_preparation)

    def show_render_progress(self, percent):
        self.preparation = None
        self.render_percent = percent
        self.draw_preparation()
        self.labels()

    def destroyed(self, event):
        if event.widget == self:
            if self._pulse_job is not None:
                self.after_cancel(self._pulse_job)
                self._pulse_job = None
            if self.header_job is not None:
                self.after_cancel(self.header_job)
                self.header_job = None
            if self._paint_job is not None:
                self.after_cancel(self._paint_job)
                self._paint_job = None
            self.hide_path_hint()

    def show_path_hint(self, _):
        value = self.status.get()
        if not value.startswith("已保存到") or self.itemcget(self.status_line, "text") == value:
            return
        self.hide_path_hint()
        def show():
            self._hint_job = None
            if self.status.get() != value:
                return
            hint = self._path_hint = tk.Toplevel(self)
            hint.withdraw()
            hint.overrideredirect(True)
            hint.transient(self.winfo_toplevel())
            tk.Label(hint, text=value, bg=PANEL, fg=PAPER, font=(F, 9), padx=10, pady=6,
                     wraplength=min(670,self.winfo_screenwidth()-32), justify="left").pack()
            hint.update_idletasks()
            x = min(self.winfo_pointerx(), self.winfo_screenwidth()-hint.winfo_reqwidth()-6)
            y = self.winfo_pointery()-hint.winfo_reqheight()-9
            hint.geometry(f"+{max(0,x)}+{max(0,y)}")
            hint.deiconify()
        self._hint_job = self.after(400,show)

    def hide_path_hint(self, _=None):
        if self._hint_job is not None:
            self.after_cancel(self._hint_job)
            self._hint_job = None
        if self._path_hint is not None:
            self._path_hint.destroy()
            self._path_hint = None

    def clipped(self, value, width, font):
        if not value or width < 12:
            return ""
        if font.measure(value) <= width:
            return value
        lo, hi = 0, len(value)
        while lo < hi:
            mid = (lo + hi + 1) // 2
            if font.measure(value[:mid] + "…") <= width:
                lo = mid
            else:
                hi = mid - 1
        return value[:lo] + "…"

    def labels(self, *_):
        if self.footer_left is None or self.footer_right is None:
            return
        left = self.footer_left.winfo_reqwidth() + 30
        right = self.winfo_width() - self.footer_right.winfo_reqwidth() - 26
        self.coords(self.status_line, left, self.winfo_height() - self.footer / 2)
        status = self.preparation[0] if self.preparation else self.status.get()
        if status in {"就绪", "监听中", "回放设备就绪", "录音尚未写入文件 · Ctrl+S 保存 MIDI"}:
            status = ""
        self.itemconfigure(self.status_line, text=self.clipped(status, right - left, self.text_font))

    def resize(self, event):
        size = (event.width, event.height)
        if self._size != size:
            self._size = size
            self.labels()
            self.draw_preparation()
            self.schedule_paint()

    def schedule_paint(self):
        if self._paint_job is None:
            self._paint_job = self.after(40, self.paint) if self._pieces else self.after_idle(self.paint)

    def paint(self):
        self._paint_job = None
        w, h = self._size
        if w < 130 or h < 260:
            return
        side = self.margin + 5
        top, bottom = self.board_top, h - self.footer - 3
        margins = ((0,0,w,top), (0,bottom,w,h-bottom), (0,top,side,bottom-top),
                   (w-side,top,side,bottom-top))
        for item, rect in zip(self.paper_margins, margins):
            if rect != self._pieces.get(item, (None,))[0]:
                x, y, width, height = rect
                image = paper_crop(self, self.paper, x, y, width, height)
                self.coords(item, x, y)
                self.itemconfigure(item, image=image)
                self._pieces[item] = rect, image

        m = self.margin
        left, right, top, bottom = m-4, w-m+4, self.board_top-7, h-self.footer+3
        cols, rows = (left, left+12, right-12, right), (top, top+12, bottom-12, bottom)
        src = self.skins["Panel", "normal"]
        edges = iter(self.glass_edges)
        for row in range(3):
            for col in range(3):
                if row == col == 1:
                    continue
                item = next(edges)
                width, height = cols[col+1]-cols[col], rows[row+1]-rows[row]
                self.coords(item, cols[col], rows[row])
                if (width, height) != self._pieces.get(item, (None,))[0]:
                    image = tk.PhotoImage(master=self, width=width, height=height)
                    self.tk.call(image, "copy", src, "-from", 12*col, 12*row, 12*col+12, 12*row+12,
                                 "-to", 0, 0, width, height)
                    self.itemconfigure(item, image=image)
                    self._pieces[item] = (width, height), image
