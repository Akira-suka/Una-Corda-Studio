"""Keyboard bindings and their in-app reference for the piano editor."""
from functools import partial
import tkinter as tk
from tkinter import ttk


def command_groups(app):
    move = app.nudge_selected
    return {
        "修音": [
            ("一屏多显示 / 少显示 5 个琴键", [
                ("Ctrl+plus", partial(app.roll.step_key_count, 5)),
                ("Ctrl+minus", partial(app.roll.step_key_count, -5))]),
            ("复制选中的音符、踏板点或时间区间", [("Ctrl+C", app.copy_selected)]),
            ("剪切选中内容，剪切时间区间会让后段前移", [("Ctrl+X", partial(app.copy_selected, True))]),
            ("在光标处粘贴，粘贴时间区间会让后段后移", [("Ctrl+V", app.paste_event)]),
            ("紧接所选音符末尾复制，踏板点向后复制 100 ms", [("Ctrl+D", partial(app.paste_event, True))]),
            ("删除选中内容，删除时间区间会让后段前移", [("Delete", app.remove), ("BackSpace", app.remove)]),
            ("向左或向右移动 100 ms", [("Shift+Left", partial(move, seconds=-.1)), ("Shift+Right", partial(move, seconds=.1))]),
            ("升降 1 个半音；踏板深度加减 1", [("Up", partial(move, steps=1)), ("Down", partial(move, steps=-1))]),
            ("升降 1 个八度；踏板深度加减 10", [("Shift+Up", partial(move, steps=12)), ("Shift+Down", partial(move, steps=-12))]),
            ("音符力度加减 1", [("Ctrl+Up", partial(move, velocity=1)), ("Ctrl+Down", partial(move, velocity=-1))]),
            ("撤销", [("Ctrl+Z", partial(app.history, False))]),
            ("重做", [("Ctrl+Y", partial(app.history, True)), ("Ctrl+Shift+Z", partial(app.history, True))]),
        ],
        "时间区间": [
            ("按起止时间裁剪，支持秒数或 分:秒", [("Ctrl+Shift+T", app.roll.timeline.trim_dialog)]),
            ("调整选中区间的播放速度", [("Ctrl+Shift+R", app.roll.timeline.speed_dialog)]),
        ],
        "播放与文件": [
            ("播放、暂停、继续回放 / 停止录制", [("Space", app.toggle_transport)]),
            ("编辑页回放或未选中事件时跳转 5 秒，停播时微移所选事件 10 ms",
             [("Left", partial(app.step_editor, -1)), ("Right", partial(app.step_editor, 1))]),
            ("开始录音", [("F12", app.record)]),
            ("停止播放或录音", [("Escape", app.stop_transport)]),
            ("回到曲首", [("Home", partial(app.seek, 0., follow=True))]),
            ("新建演奏", [("Ctrl+N", app.new)]),
            ("打开 MIDI", [("Ctrl+O", app.open)]),
            ("保存 MIDI", [("Ctrl+S", app.save)]),
            ("MIDI 另存为", [("Ctrl+Shift+S", partial(app.save, True))]),
            ("导出音频", [("Ctrl+E", app.export)]),
            ("打开快捷键说明", [("F1", app.show_shortcuts)]),
        ],
    }


MOUSE_ACTIONS = [
    ("拖入一个 .mid 或 .midi 文件", "打开文件并进入修音卷帘"),
    ("单击标尺 / 双击标尺", "清除选区并定位 / 回到曲首"),
    ("单击音符 / 踏板点", "显示参数，输入新值后按回车应用"),
    ("从卷帘空白处拖动 / Ctrl + 拖框", "框选碰到的音符 / 追加一组音符"),
    ("Shift 或 Ctrl + 单击音符", "增减单个音符"),
    ("Shift + 拖动标尺或音符网格", "选时间区间；Esc 取消本次拖动"),
    ("单击卷帘左侧琴键", "在当前播放头处插入 0.5 秒的音符"),
    ("双击空白网格", "添加音符"),
    ("拖动音符 / 右边缘", "移动音符 / 改变时长"),
    ("拖动力度点", "修改音符力度"),
    ("双击踏板区 / 拖动节点", "添加踏板点 / 修改时间与深度"),
    ("右键卷帘 / 右键事件", "撤销、重做 / 删除该音符或踏板点"),
    ("滚轮 / Shift + 滚轮", "上下移动音域 / 水平滚动"),
    ("Ctrl + 滚轮", "以鼠标为中心缩放时间轴"),
    ("Ctrl + Shift + 滚轮", "调整一屏显示的琴键数量"),
]

KEY_LABELS = {"Left": "←", "Right": "→", "Up": "↑", "Down": "↓",
              "Space": "空格", "Escape": "Esc", "BackSpace": "退格", "plus": "+", "minus": "−"}
VIEW_KEY_ALIASES = {
    "Ctrl+plus": ("<Control-equal>", "<Control-Shift-equal>", "<Control-KP_Add>"),
    "Ctrl+minus": ("<Control-KP_Subtract>",),
}
TEXT_WIDGETS = {"Entry", "TEntry", "Spinbox", "TSpinbox", "TCombobox", "Text"}
GLOBAL_KEYS = {"Ctrl+N", "Ctrl+O", "Ctrl+S", "Ctrl+Shift+S", "Ctrl+E", "F1"}


def install(app):
    groups = command_groups(app)
    for group, rows in groups.items():
        for _, bindings in rows:
            for keys, callback in bindings:
                parts = keys.split("+")
                key = parts[-1]
                if (len(key) == 1 and "Shift" not in parts) or key == "Space":
                    key = key.lower()
                sequence = "<" + "-".join(["Control" if p == "Ctrl" else p for p in parts[:-1]] + [key]) + ">"

                def run(event, action=callback, chord=keys, edit=(group in ("修音", "时间区间"))):
                    widget = event.widget
                    if app.busy or app.shutdown or widget.winfo_toplevel() != app.root:
                        return
                    if app.root.tk.call("grab", "current", app.root):
                        return
                    if chord not in GLOBAL_KEYS and widget.winfo_class() in TEXT_WIDGETS:
                        return
                    if edit:
                        if app.workspace != "edit":
                            return
                        if not app.editable:
                            copy_range = chord == "Ctrl+C" and app.roll.timeline.selection is not None
                            if not app.playing or not (copy_range or chord in VIEW_KEY_ALIASES):
                                return
                    action()
                    return "break"

                app.root.bind(sequence, run)
                for alias in VIEW_KEY_ALIASES.get(keys, ()):
                    app.root.bind(alias, run)
                if keys == "Space":
                    # Button and Menubutton handle Space before the toplevel
                    # bindtag. Keep closed toolbar menus on the transport key.
                    pending = list(app.root.winfo_children())
                    while pending:
                        child = pending.pop()
                        pending.extend(child.winfo_children())
                        if child.winfo_class() in {"Button", "TButton", "Menubutton", "TMenubutton"}:
                            child.bind(sequence, run)
    return groups


def populate_reference(book, groups, colors, font, mono):
    """Build compact groups from the same command list used to register keys."""
    panel, text, muted, accent = colors
    style = ttk.Style(book)
    skins = book.nametowidget(".")._paper_skins
    if "paper.shortcutTab" not in style.element_names():
        style.element_create("paper.shortcutTab", "image", skins["Quiet", "normal"],
                             ("selected", skins["Selected", "normal"]), ("active", skins["Glass", "active"]),
                             border=(10, 9, 10, 11), sticky="nswe")
    style.layout("Shortcuts.TNotebook.Tab", [
        ("paper.shortcutTab", {"sticky": "nswe", "children": [
            ("Notebook.padding", {"sticky": "nswe", "children": [("Notebook.label", {"sticky": ""})]})
        ]})])
    style.configure("Shortcuts.TNotebook", background=panel, borderwidth=0, tabmargins=(0, 0, 0, 6),
                    bordercolor=panel, lightcolor=panel, darkcolor=panel, relief="flat")
    style.configure("Shortcuts.TNotebook.Tab", padding=(13, 5), background=panel, foreground=muted,
                    borderwidth=0, font=(font, 10), focuscolor="#acb5c1")
    style.map("Shortcuts.TNotebook.Tab", foreground=[("selected", accent), ("active", text)],
              background=[("selected", "#e3e7ea"), ("active", "#ede9df")])
    book.configure(style="Shortcuts.TNotebook")
    tables = {}
    for group, rows in groups.items():
        table = []
        for action, bindings in rows:
            keys = "  /  ".join("+".join(KEY_LABELS.get(k, k) for k in seq.split("+")) for seq, _ in bindings)
            table.append((keys, action))
        tables[group] = table
    tables["鼠标"] = MOUSE_ACTIONS
    tables["时间区间"].extend([
        ("Shift + 拖动标尺或音符网格", "选中经过的时间，不限音高"),
        ("拖动标尺上的区间端点", "调整区间边界"),
        ("拖动标尺或播放头", "预览目标时间，松开后跳转"),
        ("右键时间选区", "复制、变速或裁剪，支持一步撤销编辑"),
        ("单击标尺", "清除时间选区，并把光标移到这里"),
        ("Ctrl+C / Ctrl+X / Delete", "复制区间 / 剪切区间 / 删除区间并前移后段"),
        ("Ctrl+V", "在光标处插入已复制的片段"),
    ])
    for group, rows in tables.items():
        page = tk.Frame(book, bg=panel, padx=5, pady=6)
        book.add(page, text=group)
        for row, (keys, action) in enumerate(rows):
            key_label = tk.Label(page, text=keys, bg="#eeeae1", fg=accent, anchor="w", bd=0, padx=6,
                                 font=(mono if group != "鼠标" else font, 10))
            key_label.grid(row=row, column=0, sticky="w", padx=(0, 20), pady=3)
            action_label = tk.Label(page, text=action, bg=panel, fg=text, anchor="w", bd=0, font=(font, 10))
            action_label.grid(row=row, column=1, sticky="w")
