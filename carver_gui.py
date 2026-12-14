#!/usr/bin/env python3
"""Curabit: simple window for file_carver.py (Tkinter, no browser involved).

Shows a block map of the source during the scan, lists the recovered files
with thumbnails, and exports the list to an Excel workbook (.xlsx).

Run with:
    python carver_gui.py

Thumbnails need Pillow (pip install pillow); everything else works without it.
"""

from __future__ import annotations

import argparse
import json
import os
import queue
import re
import subprocess
import sys
import threading
import time
import tkinter as tk
import zipfile
from collections import Counter
from datetime import datetime
from pathlib import Path
from tkinter import filedialog, messagebox, ttk
from typing import Callable, Dict, List, Optional, Set, Tuple
from xml.sax.saxutils import escape

import file_carver as fc

try:
    from PIL import Image, ImageTk
except ImportError:
    Image = ImageTk = None

COLUMNS, ROWS = 80, 16
PROBE = 64 * fc.KIB  # Granularity used to decide whether there is data.
_EMPTY_PATTERNS = (bytes(PROBE), b"\xff" * PROBE)
STATE_NAME = "scan.json"
THUMBNAIL = 40
THUMBNAIL_KINDS = ("jpg", "png", "gif")

UNREAD, EMPTY, DATA, RECOVERED = range(4)
STATES = {
    UNREAD: "Not read",
    EMPTY: "Empty",
    DATA: "Has data",
    RECOVERED: "Has recovered files",
}

APP_NAME = "Curabit"
ICON = Path(__file__).resolve().with_name("curabit.ico")
ICON_PNG = ICON.with_suffix(".png")
SETTINGS = Path.home() / ".curabit.json"

# Colors drawn by the program itself; the light theme leaves the rest to the
# native look of the system.
COLORS = {
    "light": {"outline": "#c3c9d0", "notice": "#a34700",
              UNREAD: "#e3e6ea", EMPTY: "#ffffff",
              DATA: "#5b8def", RECOVERED: "#1f9d55"},
    "dark": {"outline": "#4a515b", "notice": "#ffb066",
             UNREAD: "#3a4048", EMPTY: "#15181c",
             DATA: "#5b8def", RECOVERED: "#2fbf71",
             "background": "#1f2328", "field": "#15181c", "button": "#30363d",
             "hover": "#3d444d", "text": "#e6e9ed", "muted": "#7d8590",
             "border": "#444c56", "selection": "#1f5fbf"},
}


def human_size(size: float) -> str:
    """Formats bytes for reading: 1536 -> '1.5 KB'."""
    if size < 1024:
        return f"{size:.0f} B"
    for unit in ("KB", "MB", "GB"):
        size /= 1024
        if size < 1024:
            return f"{size:.1f} {unit}"
    return f"{size / 1024:.1f} TB"


def plural(count: int, noun: str) -> str:
    return f"{count} {noun}" + ("" if count == 1 else "s")


# ---------------------------------------------------------------------------
# Block map
# ---------------------------------------------------------------------------

class BlockMap:
    """Summarises the source in a fixed number of blocks.

    "Empty" means only zeros or only 0xFF. A block that "has data" may hold
    current files as well as remains of deleted ones.
    """

    def __init__(self, size: int, cells: int = COLUMNS * ROWS):
        self.size = size
        self.cell_size = max(512, -(-size // cells))
        self.count = -(-size // self.cell_size)
        self.seen = [0] * self.count
        self.filled = [0] * self.count
        self.files = [0] * self.count

    def add(self, start: int, end: int, chunk: bytes) -> Set[int]:
        """Records a scanned range; returns the blocks that changed."""
        changed = set()
        pos = start
        data_end = start + len(chunk)
        while pos < end:
            cell = pos // self.cell_size
            if cell >= self.count:
                break
            stop = min(end, (cell + 1) * self.cell_size)
            if pos < data_end:
                stop = min(stop, data_end, pos + PROBE)
                piece = chunk[pos - start:stop - start]
                has_data = not any(piece == p[:len(piece)] for p in _EMPTY_PATTERNS)
            else:
                has_data = True  # Skipped range: it belongs to a file.
            self.seen[cell] += stop - pos
            if has_data:
                self.filled[cell] += stop - pos
            changed.add(cell)
            pos = stop
        return changed

    def add_file(self, offset: int, size: int) -> Set[int]:
        """Marks the blocks taken by a recovered file."""
        last = min((offset + max(size, 1) - 1) // self.cell_size, self.count - 1)
        cells = set(range(offset // self.cell_size, last + 1))
        for cell in cells:
            self.files[cell] += 1
        return cells

    def state(self, cell: int) -> int:
        if self.files[cell]:
            return RECOVERED
        if not self.seen[cell]:
            return UNREAD
        return DATA if self.filled[cell] else EMPTY

    def describe(self, cell: int) -> str:
        begin = cell * self.cell_size
        text = (f"Block {cell + 1} of {self.count}  |  {human_size(begin)} to "
                f"{human_size(min(begin + self.cell_size, self.size))}  |  "
                f"{STATES[self.state(cell)]}")
        if self.seen[cell]:
            text += f"  |  {self.filled[cell] / self.seen[cell]:.0%} used"
        if self.files[cell]:
            text += f"  |  {plural(self.files[cell], 'file')}"
        return text


# ---------------------------------------------------------------------------
# Saved scans
# ---------------------------------------------------------------------------

def save_state(folder: Path, block_map: BlockMap, notice: str) -> None:
    """Stores what the CSV report lacks to show the scan again later."""
    state = {"size": block_map.size, "seen": block_map.seen,
             "filled": block_map.filled, "notice": notice}
    (folder / STATE_NAME).write_text(json.dumps(state), encoding="utf-8")


def load_scan(folder: Path) -> Tuple[List[fc.RecoveredFile], Optional[BlockMap], str]:
    """Reads an earlier scan as (files, block map, notice).

    The map is None for scans made from the command line, which do not save it.
    """
    items = fc.load_report(folder)
    try:
        state = json.loads((folder / STATE_NAME).read_text(encoding="utf-8"))
        block_map = BlockMap(int(state["size"]))
        for name in ("seen", "filled"):
            values = [int(v) for v in state[name]]
            if len(values) != block_map.count:
                raise ValueError("wrong number of blocks")
            setattr(block_map, name, values)
        notice = str(state["notice"])
    except (OSError, ValueError, KeyError, TypeError):
        return items, None, ""
    for item in items:
        block_map.add_file(item.offset, item.size)
    return items, block_map, notice


def find_duplicates(items: List[fc.RecoveredFile]) -> Set[int]:
    """Indexes of the files whose content already appeared earlier."""
    seen: Set[str] = set()
    repeated = set()
    for index, item in enumerate(items):
        if item.sha256 in seen:
            repeated.add(index)
        seen.add(item.sha256)
    return repeated


# ---------------------------------------------------------------------------
# Spreadsheet
# ---------------------------------------------------------------------------

_INVALID_XML = re.compile("[\x00-\x08\x0b\x0c\x0e-\x1f\ud800-\udfff\ufffe\uffff]")


def _sheet_xml(rows: List[tuple], widths: Tuple[int, ...]) -> str:
    """Builds a worksheet; the first row is a bold, frozen header."""
    out = ['<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
           '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
           '<sheetViews><sheetView workbookViewId="0"><pane ySplit="1" topLeftCell="A2" '
           'activePane="bottomLeft" state="frozen"/></sheetView></sheetViews><cols>']
    out += [f'<col min="{i}" max="{i}" width="{w}" customWidth="1"/>'
            for i, w in enumerate(widths, 1)]
    out.append("</cols><sheetData>")
    for r, row in enumerate(rows, 1):
        out.append(f'<row r="{r}">')
        style = ' s="1"' if r == 1 else ""
        for c, value in enumerate(row):
            ref = f"{chr(65 + c)}{r}"
            if isinstance(value, int):
                out.append(f'<c r="{ref}"{style}><v>{value}</v></c>')
            else:
                text = escape(_INVALID_XML.sub("", str(value)))
                out.append(f'<c r="{ref}"{style} t="inlineStr"><is><t>{text}</t></is></c>')
        out.append("</row>")
    out.append("</sheetData></worksheet>")
    return "".join(out)


def export_xlsx(path: Path, items: List[fc.RecoveredFile]) -> None:
    """Writes the list as .xlsx using only the standard library."""
    repeated = find_duplicates(items)
    files = [("File", "Original name", "Type", "Size (bytes)", "Size", "Origin",
              "Status", "Duplicate", "Disk offset", "SHA-256")]
    files += [(i.path, i.original_name, i.kind.upper(), i.size, human_size(i.size),
               i.origin or "unknown", i.status, "yes" if n in repeated else "no",
               i.offset, i.sha256) for n, i in enumerate(items)]
    counts, sizes = Counter(), Counter()
    for item in items:
        counts[item.kind] += 1
        sizes[item.kind] += item.size
    summary = [("Type", "Files", "Total (bytes)")]
    summary += [(k.upper(), counts[k], sizes[k]) for k in sorted(counts)]
    summary.append(("TOTAL", len(items), sum(sizes.values())))

    head = '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
    main_ns = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
    office = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
    package = "http://schemas.openxmlformats.org/package/2006"
    kind = "application/vnd.openxmlformats-officedocument.spreadsheetml."
    parts = {
        "[Content_Types].xml":
            f'{head}<Types xmlns="{package}/content-types">'
            '<Default Extension="rels" ContentType="application/'
            'vnd.openxmlformats-package.relationships+xml"/>'
            f'<Override PartName="/xl/workbook.xml" ContentType="{kind}sheet.main+xml"/>'
            f'<Override PartName="/xl/styles.xml" ContentType="{kind}styles+xml"/>'
            '<Override PartName="/xl/worksheets/sheet1.xml" '
            f'ContentType="{kind}worksheet+xml"/>'
            '<Override PartName="/xl/worksheets/sheet2.xml" '
            f'ContentType="{kind}worksheet+xml"/></Types>',
        "_rels/.rels":
            f'{head}<Relationships xmlns="{package}/relationships"><Relationship '
            f'Id="rId1" Type="{office}/officeDocument" Target="xl/workbook.xml"/>'
            "</Relationships>",
        "xl/workbook.xml":
            f'{head}<workbook xmlns="{main_ns}" xmlns:r="{office}"><sheets>'
            '<sheet name="Recovered" sheetId="1" r:id="rId1"/>'
            '<sheet name="Summary" sheetId="2" r:id="rId2"/></sheets></workbook>',
        "xl/_rels/workbook.xml.rels":
            f'{head}<Relationships xmlns="{package}/relationships">'
            f'<Relationship Id="rId1" Type="{office}/worksheet" Target="worksheets/sheet1.xml"/>'
            f'<Relationship Id="rId2" Type="{office}/worksheet" Target="worksheets/sheet2.xml"/>'
            f'<Relationship Id="rId3" Type="{office}/styles" Target="styles.xml"/>'
            "</Relationships>",
        "xl/styles.xml":
            f'{head}<styleSheet xmlns="{main_ns}">'
            '<fonts count="2"><font><sz val="11"/><name val="Calibri"/></font>'
            '<font><b/><sz val="11"/><name val="Calibri"/></font></fonts>'
            '<fills count="2"><fill><patternFill patternType="none"/></fill>'
            '<fill><patternFill patternType="gray125"/></fill></fills>'
            '<borders count="1"><border/></borders>'
            '<cellStyleXfs count="1"><xf/></cellStyleXfs>'
            '<cellXfs count="2"><xf xfId="0"/>'
            '<xf xfId="0" fontId="1" applyFont="1"/></cellXfs>'
            '<cellStyles count="1"><cellStyle name="Normal" xfId="0" builtinId="0"/>'
            "</cellStyles></styleSheet>",
        "xl/worksheets/sheet1.xml":
            _sheet_xml(files, (32, 40, 8, 14, 12, 12, 28, 10, 16, 68)),
        "xl/worksheets/sheet2.xml": _sheet_xml(summary, (12, 12, 16)),
    }
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as archive:
        for name, content in parts.items():
            archive.writestr(name, content)


# ---------------------------------------------------------------------------
# Operating system
# ---------------------------------------------------------------------------

def list_drives() -> List[Tuple[str, str]]:
    """Windows drives as (description, path), removable ones first."""
    if os.name != "nt":
        return []
    import ctypes
    kernel32 = ctypes.windll.kernel32
    kernel32.SetErrorMode(1)  # An empty card reader must not open a dialog.
    drives = []
    mask = kernel32.GetLogicalDrives()
    for i in range(26):
        letter = chr(65 + i)
        root = f"{letter}:\\"
        kind = kernel32.GetDriveTypeW(ctypes.c_wchar_p(root)) if mask >> i & 1 else 0
        if kind not in (2, 3):  # Removable or fixed.
            continue
        label = ctypes.create_unicode_buffer(261)
        total = ctypes.c_ulonglong()
        kernel32.GetVolumeInformationW(
            ctypes.c_wchar_p(root), label, 261, None, None, None, None, 0)
        kernel32.GetDiskFreeSpaceExW(
            ctypes.c_wchar_p(root), None, ctypes.byref(total), None)
        size = human_size(total.value) if total.value else "unknown size"
        text = (f"{letter}:  {label.value or 'no name'}  ({size}, "
                f"{'removable' if kind == 2 else 'fixed disk'})")
        drives.append((kind, text, f"\\\\.\\{letter}:"))
    return [(text, path) for _, text, path in sorted(drives)]


def is_admin() -> bool:
    if os.name != "nt":
        return os.geteuid() == 0
    import ctypes
    return bool(ctypes.windll.shell32.IsUserAnAdmin())


def relaunch_command(arguments: List[str]) -> Tuple[Path, str, Path]:
    """Program, command line and folder needed to open this window again."""
    if getattr(sys, "frozen", False):  # Curabit.exe, built with PyInstaller.
        program = Path(sys.executable)
        return program, subprocess.list2cmdline(arguments), program.parent
    python = Path(sys.executable).with_name("pythonw.exe")
    if not python.exists():
        python = Path(sys.executable)
    script = Path(__file__).resolve()
    return python, subprocess.list2cmdline([str(script), *arguments]), script.parent


def relaunch_as_admin(arguments: List[str]) -> bool:
    """Reopens this window asking Windows for elevation (UAC)."""
    import ctypes
    program, command, folder = relaunch_command(arguments)
    # The new Curabit.exe must unpack its own files: the ones used by this
    # process are deleted when it closes.
    os.environ["PYINSTALLER_RESET_ENVIRONMENT"] = "1"
    shell = ctypes.windll.shell32.ShellExecuteW
    return shell(None, "runas", str(program), command, str(folder), 1) > 32


def system_theme() -> str:
    """"dark" when Windows is set to use dark apps; "light" otherwise."""
    try:
        import winreg
        with winreg.OpenKey(
                winreg.HKEY_CURRENT_USER,
                r"Software\Microsoft\Windows\CurrentVersion\Themes\Personalize") as key:
            light, _ = winreg.QueryValueEx(key, "AppsUseLightTheme")
    except (ImportError, OSError):
        return "light"
    return "light" if light else "dark"


def load_theme() -> str:
    """Theme chosen earlier or, the first time, the one used by the system."""
    try:
        theme = json.loads(SETTINGS.read_text(encoding="utf-8"))["theme"]
        if theme in ("light", "dark"):
            return theme
    except (OSError, ValueError, KeyError, TypeError):
        pass
    return system_theme()


def save_theme(theme: str) -> None:
    try:
        SETTINGS.write_text(json.dumps({"theme": theme}), encoding="utf-8")
    except OSError:
        pass  # The choice is only a convenience: it lasts until closing.


def open_path(path: Path) -> None:
    """Opens a file or folder in its default program."""
    if os.name == "nt":
        os.startfile(path)
    else:
        subprocess.Popen(["open" if sys.platform == "darwin" else "xdg-open", str(path)])


# ---------------------------------------------------------------------------
# Window
# ---------------------------------------------------------------------------

class Cancelled(Exception):
    """Interruption requested by the user."""


class App(tk.Tk):
    """Main window.

    Scans and thumbnails run in other threads, which never touch widgets: they
    post (kind, value, value) events that `_poll` applies.
    """

    def __init__(self, options: Optional[argparse.Namespace] = None):
        super().__init__()
        self.title(APP_NAME)
        self._set_icon()
        self.geometry("1060x820")
        self.minsize(900, 640)
        self.events: queue.Queue = queue.Queue()
        self.thumbnail_jobs: queue.Queue = queue.Queue()
        self.cancel = threading.Event()
        self.worker: Optional[threading.Thread] = None
        self.on_finished: Optional[Callable[[str, Optional[str]], None]] = None
        self.map: Optional[BlockMap] = None
        self.items: List[fc.RecoveredFile] = []
        self.repeated: Set[int] = set()
        self.hashes: Set[str] = set()
        self.thumbnails: Dict[int, object] = {}
        self.listing = 0  # Identifies the current list, to drop late thumbnails.
        self.output: Optional[Path] = None
        self.started = 0.0
        self.closing = False
        self.drives = dict(list_drives())
        self.native_theme = ttk.Style(self).theme_use()
        self.native_background = self.cget("background")
        self.dark = tk.BooleanVar(value=load_theme() == "dark")
        self._build()
        self._apply_theme()
        self.protocol("WM_DELETE_WINDOW", self.on_close)
        if Image is not None:
            threading.Thread(target=self._make_thumbnails, daemon=True).start()
        self.after(100, self._poll)
        if options:
            self._apply(options)

    def _apply(self, options: argparse.Namespace) -> None:
        """Fills in the choices given on the command line."""
        if options.theme:
            self.dark.set(options.theme == "dark")
            self._apply_theme()
        if options.source:
            shown = next((text for text, path in self.drives.items()
                          if path == options.source), options.source)
            self.source.set(shown)
        if options.destination:
            self.destination.set(options.destination)
        if options.max_size:
            self.max_size.set(options.max_size)
        if options.types:
            chosen = options.types.split(",")
            for name, var in self.types.items():
                var.set(name in chosen)
        if options.start == "scan":
            self.after(300, self.start)
        elif options.start == "image":
            self.after(300, self.create_image)

    # -- Appearance --------------------------------------------------------

    def _set_icon(self) -> None:
        try:
            if os.name == "nt":
                self.iconbitmap(default=str(ICON))
            else:
                self.icon_image = tk.PhotoImage(master=self, file=str(ICON_PNG))
                self.iconphoto(True, self.icon_image)
        except tk.TclError:
            pass  # Missing icon file: keep the default one.

    def toggle_theme(self) -> None:
        self._apply_theme()
        save_theme(self._theme())

    def _theme(self) -> str:
        return "dark" if self.dark.get() else "light"

    def _apply_theme(self) -> None:
        """Colors the whole window according to the chosen theme."""
        self.colors = colors = COLORS[self._theme()]
        style = ttk.Style(self)
        if self.dark.get():
            # The native Windows theme ignores colors; "clam" accepts them.
            style.theme_use("clam")
            self._style_dark(style, colors)
        else:
            style.theme_use(self.native_theme)
        style.configure("Files.Treeview", rowheight=THUMBNAIL + 4)
        background = colors.get("background", self.native_background)
        self.configure(background=background)
        self.canvas.configure(background=background)
        self.notice.configure(foreground=colors["notice"])
        for state, swatch in self.swatches.items():
            swatch.configure(background=colors[state],
                             highlightbackground=colors["outline"])
        for box in (self.source_box, self.size_box, self.filter_box):
            self._color_dropdown(box, colors)
        self._color_title_bar()
        self.draw_map()

    @staticmethod
    def _style_dark(style: ttk.Style, c: Dict) -> None:
        style.configure(
            ".", background=c["background"], foreground=c["text"],
            fieldbackground=c["field"], insertcolor=c["text"],
            bordercolor=c["border"], lightcolor=c["background"],
            darkcolor=c["background"], troughcolor=c["field"],
            arrowcolor=c["text"], focuscolor=c["muted"],
            selectbackground=c["selection"], selectforeground="#ffffff")
        style.map(".", background=[("disabled", c["background"])],
                  foreground=[("disabled", c["muted"])])
        style.configure("TButton", background=c["button"], lightcolor=c["button"],
                        darkcolor=c["button"])
        style.map("TButton", background=[("disabled", c["background"]),
                                         ("active", c["hover"])])
        style.configure("TCheckbutton", indicatorbackground=c["field"],
                        indicatorforeground=c["text"],
                        upperbordercolor=c["muted"], lowerbordercolor=c["muted"])
        style.map("TCheckbutton", background=[("active", c["background"])],
                  indicatorbackground=[("selected", c["selection"])])
        style.configure("TCombobox", background=c["button"])
        style.map("TCombobox", background=[("active", c["hover"])],
                  fieldbackground=[("readonly", c["field"])],
                  foreground=[("readonly", c["text"])],
                  selectbackground=[("readonly", c["field"])],
                  selectforeground=[("readonly", c["text"])])
        style.map("TEntry", bordercolor=[("focus", c["selection"])])
        style.configure("TScrollbar", background=c["button"])
        style.map("TScrollbar", background=[("disabled", c["background"]),
                                            ("active", c["hover"])])
        style.configure("TProgressbar", background=c[DATA], lightcolor=c[DATA],
                        darkcolor=c[DATA])
        style.configure("Treeview", background=c["field"])
        style.map("Treeview", background=[("selected", c["selection"])],
                  foreground=[("selected", "#ffffff")])
        style.configure("Treeview.Heading", background=c["button"],
                        lightcolor=c["button"], darkcolor=c["button"])
        style.map("Treeview.Heading", background=[("active", c["hover"])])

    def _color_dropdown(self, box: ttk.Combobox, colors: Dict) -> None:
        """Colors the list of a combobox, which is not a themed widget."""
        listbox = self.tk.call("ttk::combobox::PopdownWindow", box) + ".f.l"
        self.tk.call(
            listbox, "configure",
            "-background", colors.get("field", "SystemWindow" if os.name == "nt" else "white"),
            "-foreground", colors.get("text", "SystemWindowText" if os.name == "nt" else "black"))

    def _color_title_bar(self) -> None:
        """Asks Windows 10/11 for a title bar matching the theme."""
        if os.name != "nt":
            return
        import ctypes
        self.update_idletasks()
        window = ctypes.windll.user32.GetParent(self.winfo_id())
        value = ctypes.c_int(self.dark.get())
        try:
            ctypes.windll.dwmapi.DwmSetWindowAttribute(  # USE_IMMERSIVE_DARK_MODE
                ctypes.c_void_p(window), 20, ctypes.byref(value), ctypes.sizeof(value))
            # Windows 10 only repaints the bar when its active state changes.
            send = ctypes.windll.user32.SendMessageW
            active = ctypes.windll.user32.GetForegroundWindow() == window
            for state in (not active, active):  # WM_NCACTIVATE
                send(ctypes.c_void_p(window), 0x86, int(state), 0)
        except (AttributeError, OSError):
            pass

    # -- Layout ------------------------------------------------------------

    def _build(self) -> None:
        pad = {"padx": 4, "pady": 3}
        form = ttk.Frame(self, padding=(10, 8, 10, 0))
        form.pack(fill="x")
        form.columnconfigure(1, weight=1)

        self.source = tk.StringVar(value=next(iter(self.drives), ""))
        ttk.Label(form, text="Source:").grid(row=0, column=0, sticky="w", **pad)
        self.source_box = ttk.Combobox(form, textvariable=self.source,
                                       values=list(self.drives))
        self.source_box.grid(row=0, column=1, sticky="ew", **pad)
        ttk.Button(form, text="Refresh", command=self.refresh_drives).grid(
            row=0, column=2, sticky="ew", **pad)
        ttk.Button(form, text="Open image...", command=self.pick_image).grid(
            row=0, column=3, sticky="ew", **pad)
        ttk.Checkbutton(form, text="Dark theme", variable=self.dark,
                        command=self.toggle_theme).grid(
            row=0, column=4, sticky="w", padx=(10, 4))

        self.destination = tk.StringVar()
        ttk.Label(form, text="Save to:").grid(row=1, column=0, sticky="w", **pad)
        ttk.Entry(form, textvariable=self.destination).grid(
            row=1, column=1, columnspan=2, sticky="ew", **pad)
        ttk.Button(form, text="Choose...", command=self.pick_destination).grid(
            row=1, column=3, sticky="ew", **pad)

        options = ttk.Frame(form)
        options.grid(row=2, column=0, columnspan=5, sticky="ew", **pad)
        ttk.Label(options, text="Types:").pack(side="left", padx=(0, 6))
        self.types: Dict[str, tk.BooleanVar] = {}
        for name in fc.available_types():
            self.types[name] = tk.BooleanVar(value=True)
            ttk.Checkbutton(options, text=name.upper(),
                            variable=self.types[name]).pack(side="left", padx=2)
        self.max_size = tk.StringVar(value="50M")
        self.size_box = ttk.Combobox(options, textvariable=self.max_size, width=6,
                                     values=("50M", "200M", "1G", "4G"))
        self.size_box.pack(side="right")
        ttk.Label(options, text="Max file size:").pack(side="right", padx=6)

        actions = ttk.Frame(self, padding=(10, 4))
        actions.pack(fill="x")
        self.start_button = ttk.Button(actions, text="Start scan", command=self.start)
        self.stop_button = ttk.Button(actions, text="Stop", command=self.cancel.set,
                                      state="disabled")
        self.image_button = ttk.Button(actions, text="Create image...",
                                       command=self.create_image)
        self.load_button = ttk.Button(actions, text="Open previous scan...",
                                      command=self.open_previous)
        for button in (self.start_button, self.stop_button, self.image_button,
                       self.load_button):
            button.pack(side="left", padx=4)
        self.progress_text = ttk.Label(actions, text="", width=34, anchor="e")
        self.progress_text.pack(side="right")
        self.progress = ttk.Progressbar(actions, maximum=1000)
        self.progress.pack(side="left", fill="x", expand=True, padx=8)

        blocks = ttk.LabelFrame(self, text="Blocks", padding=6)
        blocks.pack(fill="x", padx=10, pady=4)
        self.canvas = tk.Canvas(blocks, height=200, highlightthickness=0)
        self.canvas.pack(fill="x")
        self.canvas.bind("<Configure>", lambda _e: self.draw_map())
        self.canvas.bind("<Motion>", self.on_hover)
        self.canvas.bind("<Leave>", lambda _e: self.block_info.config(text=self.hint))
        legend = ttk.Frame(blocks)
        legend.pack(fill="x", pady=(6, 0))
        self.swatches: Dict[int, tk.Frame] = {}
        for state, label in STATES.items():
            self.swatches[state] = tk.Frame(legend, width=14, height=14,
                                            highlightthickness=1)
            self.swatches[state].pack(side="left")
            ttk.Label(legend, text=label).pack(side="left", padx=(4, 14))
        self.hint = "Point at a block to see its details."
        self.block_info = ttk.Label(blocks, text=self.hint)
        self.block_info.pack(anchor="w", pady=(4, 0))

        # The footer is packed before the table so the table never squeezes it.
        footer = ttk.Frame(self, padding=(10, 4, 10, 10))
        footer.pack(side="bottom", fill="x")
        self.export_button = ttk.Button(footer, text="Export spreadsheet...",
                                        command=self.export, state="disabled")
        self.export_button.pack(side="right", padx=4)
        self.folder_button = ttk.Button(footer, text="Open folder",
                                        command=self.open_folder, state="disabled")
        self.folder_button.pack(side="right", padx=4)
        self.status = ttk.Label(footer, text="Choose the source and where to save.")
        self.status.pack(side="left", fill="x", expand=True)
        self.notice = ttk.Label(self, padding=(12, 2))
        self.notice.pack(side="bottom", fill="x")
        self.notice.bind("<Configure>", lambda e: self.notice.config(
            wraplength=e.width - 24))

        self._build_table()

    def _build_table(self) -> None:
        results = ttk.LabelFrame(
            self, text="Recovered files (double-click to open)", padding=6)
        results.pack(fill="both", expand=True, padx=10, pady=4)
        filters = ttk.Frame(results)
        filters.pack(fill="x", pady=(0, 4))
        ttk.Label(filters, text="Show:").pack(side="left")
        self.kind_filter = tk.StringVar(value="All")
        self.filter_box = ttk.Combobox(filters, textvariable=self.kind_filter,
                                       values=("All",), width=8, state="readonly")
        self.filter_box.pack(side="left", padx=6)
        self.filter_box.bind("<<ComboboxSelected>>", lambda _e: self.fill_table())
        self.hide_repeated = tk.BooleanVar(value=False)
        ttk.Checkbutton(filters, text="Hide duplicates", variable=self.hide_repeated,
                        command=self.fill_table).pack(side="left", padx=6)
        self.shown_text = ttk.Label(filters)
        self.shown_text.pack(side="right")

        columns = (("name", "Name", 330, "w"), ("type", "Type", 60, "center"),
                   ("size", "Size", 80, "e"), ("origin", "Origin", 80, "center"),
                   ("status", "Status", 190, "w"), ("block", "Block", 60, "e"),
                   ("offset", "Disk offset", 120, "e"))
        self.table = ttk.Treeview(results, columns=[c[0] for c in columns],
                                  show="tree headings", height=4,
                                  style="Files.Treeview")
        self.table.column("#0", width=THUMBNAIL + 30, stretch=False)
        for key, title, width, anchor in columns:
            self.table.heading(key, text=title)
            self.table.column(key, width=width, anchor=anchor)
        scroll = ttk.Scrollbar(results, command=self.table.yview)
        self.table.configure(yscrollcommand=scroll.set)
        scroll.pack(side="right", fill="y")
        self.table.pack(side="left", fill="both", expand=True)
        self.table.bind("<Double-1>", self.open_selected)

    # -- Block map ---------------------------------------------------------

    def _geometry(self) -> Tuple[float, float]:
        return self.canvas.winfo_width() / COLUMNS, self.canvas.winfo_height() / ROWS

    def draw_map(self) -> None:
        """Redraws every block (new map or new window width)."""
        self.canvas.delete("all")
        width, height = self._geometry()
        for cell in range(self.map.count if self.map else COLUMNS * ROWS):
            row, column = divmod(cell, COLUMNS)
            x, y = column * width, row * height
            self.canvas.create_rectangle(
                x + 1, y + 1, x + width - 1, y + height - 1, outline=self.colors["outline"],
                fill=self._color(cell), tags=f"c{cell}")

    def _color(self, cell: int) -> str:
        return self.colors[self.map.state(cell) if self.map else UNREAD]

    def on_hover(self, event) -> None:
        width, height = self._geometry()
        column, row = int(event.x // width), int(event.y // height)
        cell = row * COLUMNS + column
        inside = self.map and 0 <= column < COLUMNS and 0 <= cell < self.map.count
        self.block_info.config(text=self.map.describe(cell) if inside else self.hint)

    # -- Choices -----------------------------------------------------------

    def refresh_drives(self) -> None:
        self.drives = dict(list_drives())
        self.source_box["values"] = list(self.drives)

    def pick_image(self) -> None:
        path = filedialog.askopenfilename(
            title="Disk image",
            filetypes=[("Disk images", "*.img *.dd *.iso *.raw *.bin"),
                       ("All files", "*.*")])
        if path:
            self.source.set(path)

    def pick_destination(self) -> None:
        path = filedialog.askdirectory(title="Where to save (on another disk)")
        if path:
            self.destination.set(path)

    def _source_path(self) -> str:
        return self.drives.get(self.source.get(), self.source.get().strip())

    def _selected_types(self) -> List[str]:
        return [name for name, var in self.types.items() if var.get()]

    # -- Background work ---------------------------------------------------

    def _ensure_admin(self, action: str) -> bool:
        """Offers to reopen as Administrator, keeping the current choices."""
        source = self._source_path()
        if not source.startswith("\\\\.\\") or is_admin():
            return True
        if messagebox.askyesno(
                "Permission required",
                "Windows only lets Administrators read a drive directly.\n\n"
                "Reopen as Administrator? Your choices will be kept."):
            arguments = ["--source", source, "--max-size", self.max_size.get(),
                         "--types", ",".join(self._selected_types()),
                         "--theme", self._theme(), "--start", action]
            if self.destination.get().strip():
                arguments += ["--destination", self.destination.get().strip()]
            if relaunch_as_admin(arguments):
                self.destroy()
        return False

    def _destination_is_safe(self, source: str, destination: Path) -> bool:
        """Asks the user when the program cannot tell the disks apart."""
        return fc.output_is_on_source(source, destination) is not None or (
            messagebox.askyesno(
                "Confirm the destination",
                "Could not confirm that the destination is on another disk. "
                "Writing to the source itself destroys the deleted data.\n\n"
                "Is the destination on another disk?", icon="warning", default="no"))

    def _run(self, reader: fc.SourceReader, job: Callable, message: str,
             on_finished: Callable[[str, Optional[str]], None]) -> None:
        """Runs `job(on_block)` in another thread, showing its progress."""
        self.map = block_map = BlockMap(reader.size)
        self.draw_map()
        self.cancel.clear()
        self.started = time.monotonic()
        self.on_finished = on_finished
        self.notice.config(text="")
        self.status.config(text=message)
        self._set_running(True)

        def on_block(start: int, end: int, chunk: bytes) -> None:
            self.events.put(("cells", block_map.add(start, end, chunk), end))
            if self.cancel.is_set():
                raise Cancelled

        def work() -> None:
            outcome, error = "Done", None
            try:
                with reader:
                    job(on_block)
            except Cancelled:
                outcome = "Stopped"
            except Exception as exc:  # Any failure has to reach the window.
                outcome, error = "Stopped by an error", str(exc) or repr(exc)
            self.events.put(("end", outcome, error))

        self.worker = threading.Thread(target=work, daemon=True)
        self.worker.start()

    def _poll(self) -> None:
        """Applies the events posted by the other threads."""
        dirty: Set[int] = set()
        position = None
        end = None
        while end is None:
            try:
                kind, first, second = self.events.get_nowait()
            except queue.Empty:
                break
            if kind == "cells":
                dirty |= first
                position = second
            elif kind == "file":
                dirty |= first
                self._add_item(second)
            elif kind == "thumbnail":
                self._show_thumbnail(*first, second)
            else:
                end = (first, second)
        for cell in dirty:
            self.canvas.itemconfigure(f"c{cell}", fill=self._color(cell))
        if position is not None:
            self._show_progress(position)
        if end is not None:
            self._set_running(False)
            self.on_finished(*end)
            if self.closing:
                self.destroy()
                return
            if end[1]:
                messagebox.showerror("Stopped by an error", end[1])
        self.after(100, self._poll)

    def _show_progress(self, position: int) -> None:
        ratio = min(position / self.map.size, 1.0)
        elapsed = time.monotonic() - self.started
        left = int(elapsed / ratio - elapsed)
        self.progress["value"] = ratio * 1000
        self.progress_text.config(
            text=f"{ratio:.0%}  -  {human_size(position / max(elapsed, 0.001))}/s  -  "
                 f"{left // 60}m{left % 60:02d}s left")

    def _set_running(self, running: bool) -> None:
        for button in (self.start_button, self.image_button, self.load_button):
            button.config(state="disabled" if running else "normal")
        self.stop_button.config(state="normal" if running else "disabled")
        self.folder_button.config(state="normal" if self.output else "disabled")
        self.export_button.config(
            state="normal" if self.items and not running else "disabled")
        if running:
            self.progress["value"] = 0
            self.progress_text.config(text="")

    # -- Scan --------------------------------------------------------------

    def start(self) -> None:
        source = self._source_path()
        types = self._selected_types()
        destination = self.destination.get().strip()
        if not source or not destination or not types:
            messagebox.showwarning(
                "Missing information",
                "Choose the source, where to save and at least one type.")
            return
        if not self._ensure_admin("scan"):
            return

        output = Path(destination) / f"recovered_{datetime.now():%Y%m%d_%H%M%S}"
        max_text = self.max_size.get()
        reader = None
        try:
            max_size = fc.parse_size(max_text)
            reader = self._open_source(source)
            if not self._destination_is_safe(source, output):
                reader.close()
                return
            fc.prepare_output(source, output)
        except (fc.CarverError, OSError, argparse.ArgumentTypeError) as exc:
            if reader:
                reader.close()
            messagebox.showerror("Could not start", str(exc))
            return

        self.output = output
        self._clear_items()
        carvers: List[fc.FileCarver] = []

        def job(on_block) -> None:
            def on_recovered(item: fc.RecoveredFile) -> None:
                self.events.put(
                    ("file", block_map.add_file(item.offset, item.size), item))

            block_map = self.map
            carvers.append(fc.FileCarver(
                reader, output, types, max_size=max_size, show_progress=False,
                on_block=on_block, on_recovered=on_recovered))
            carvers[0].run()

        def finished(outcome: str, _error: Optional[str]) -> None:
            notice = self._scan_notice(carvers[0], max_text) if carvers else ""
            self.notice.config(text=notice)
            self.status.config(text=f"{outcome}. {self._summary()}")
            try:
                save_state(output, self.map, notice)
            except OSError as exc:
                self.status.config(text=f"{outcome}, but the block map could not "
                                        f"be saved: {exc}")

        self._run(reader, job, "Scanning...", finished)

    @staticmethod
    def _open_source(source: str) -> fc.SourceReader:
        reader = fc.SourceReader(source)
        if not reader.size:
            reader.close()
            raise fc.CarverError("The source is empty or does not report its size.")
        return reader

    @staticmethod
    def _scan_notice(carver: fc.FileCarver, max_text: str) -> str:
        """Explains what was left out, and what can be done about it."""
        counts = carver.discarded
        parts = []
        if counts[fc.TOO_BIG]:
            parts.append(
                f"{plural(counts[fc.TOO_BIG], 'possible file')} larger than the "
                f"{max_text} limit not saved: increase \"Max file size\" and scan "
                "again to recover.")
        if counts[fc.NO_FOOTER]:
            parts.append(f"{counts[fc.NO_FOOTER]} discarded because the end was not "
                         f"found within {max_text}.")
        if counts[fc.BROKEN]:
            parts.append(f"{counts[fc.BROKEN]} discarded as overwritten or fragmented.")
        if carver.reader.bad_bytes:
            parts.append(f"Bad sectors: {human_size(carver.reader.bad_bytes)} could "
                         "not be read.")
        return " ".join(parts)

    # -- Disk image --------------------------------------------------------

    def create_image(self) -> None:
        source = self._source_path()
        if not source:
            messagebox.showwarning("Missing information", "Choose the source.")
            return
        if not self._ensure_admin("image"):
            return
        chosen = filedialog.asksaveasfilename(
            title="Create disk image (on another disk)", defaultextension=".img",
            initialdir=self.destination.get().strip() or None,
            initialfile=f"disk_{datetime.now():%Y%m%d_%H%M%S}.img",
            filetypes=[("Disk image", "*.img")], confirmoverwrite=False)
        if not chosen:
            return
        target = Path(chosen)
        try:
            reader = self._open_source(source)
        except fc.CarverError as exc:
            messagebox.showerror("Could not start", str(exc))
            return
        if not self._destination_is_safe(source, target.parent):
            reader.close()
            return

        self.output = None  # The map stops matching the files listed before.
        self._clear_items()

        def job(on_block) -> None:
            fc.create_image(reader, target, show_progress=False, on_block=on_block)

        def finished(outcome: str, _error: Optional[str]) -> None:
            if outcome != "Done":
                self.status.config(text=f"{outcome}. The incomplete image was deleted.")
                return
            self.source.set(str(target))
            self.status.config(
                text="Image created and selected as the source. You can unplug the "
                     "drive and start the scan.")
            if reader.bad_bytes:
                self.notice.config(text=f"Bad sectors: {human_size(reader.bad_bytes)} "
                                        "could not be read and became zeros.")

        self._run(reader, job, "Creating image...", finished)

    # -- Earlier scans -----------------------------------------------------

    def open_previous(self) -> None:
        chosen = filedialog.askdirectory(
            title=f"Folder of an earlier scan (with {fc.LOG_NAME})",
            initialdir=self.destination.get().strip() or None)
        if chosen:
            self.show_scan(Path(chosen))

    def show_scan(self, folder: Path) -> None:
        try:
            items, block_map, notice = load_scan(folder)
        except fc.CarverError as exc:
            messagebox.showerror("Could not open the scan", str(exc))
            return
        self.output = folder
        self._clear_items()
        self.map = block_map
        self.draw_map()
        for item in items:
            self._add_item(item)
        self.notice.config(
            text=notice if block_map else "This scan has no saved block map.")
        self.status.config(text=f"{folder}: {self._summary()}")
        self._set_running(False)
        self.progress["value"] = 0
        self.progress_text.config(text="")

    # -- List of files -----------------------------------------------------

    def _clear_items(self) -> None:
        self.listing += 1
        self.items = []
        self.repeated = set()
        self.hashes = set()
        self.thumbnails = {}
        self.kind_filter.set("All")
        self.filter_box["values"] = ("All",)
        self.fill_table()

    def _add_item(self, item: fc.RecoveredFile) -> None:
        index = len(self.items)
        self.items.append(item)
        if item.sha256 in self.hashes:
            self.repeated.add(index)
        self.hashes.add(item.sha256)
        kind = item.kind.upper()
        if kind not in self.filter_box["values"]:
            kinds = {*self.filter_box["values"], kind} - {"All"}
            self.filter_box["values"] = ("All", *sorted(kinds))
        if item.kind in THUMBNAIL_KINDS and Image is not None:
            self.thumbnail_jobs.put((self.listing, index, self.output / item.path))
        self._add_row(index)
        self.shown_text.config(text=self._shown())
        if self.worker and self.worker.is_alive():
            self.status.config(text=self._summary())

    def _is_visible(self, index: int) -> bool:
        return (self.kind_filter.get() in ("All", self.items[index].kind.upper())
                and not (self.hide_repeated.get() and index in self.repeated))

    def _add_row(self, index: int) -> None:
        if not self._is_visible(index):
            return
        item = self.items[index]
        status = item.status + (" (duplicate)" if index in self.repeated else "")
        block = item.offset // self.map.cell_size + 1 if self.map else ""
        # The row id is the index in self.items, used when opening the file.
        self.table.insert(
            "", "end", iid=str(index), image=self.thumbnails.get(index, ""),
            values=(item.original_name or item.path, item.kind.upper(),
                    human_size(item.size), item.origin or "unknown", status, block,
                    item.offset))

    def fill_table(self) -> None:
        """Rebuilds the list according to the filters."""
        self.table.delete(*self.table.get_children())
        for index in range(len(self.items)):
            self._add_row(index)
        self.shown_text.config(text=self._shown())

    def _shown(self) -> str:
        if not self.items:
            return ""
        text = f"{len(self.table.get_children())} of {plural(len(self.items), 'file')} shown"
        if self.repeated:
            text += f", {plural(len(self.repeated), 'duplicate')}"
        return text

    def _summary(self) -> str:
        counts = Counter(i.kind.upper() for i in self.items)
        detail = ", ".join(f"{k}: {n}" for k, n in sorted(counts.items()))
        return (f"{plural(len(self.items), 'file')} recovered"
                + (f" ({detail})" if detail else ""))

    def _make_thumbnails(self) -> None:
        """Thread that decodes images; the files are untrusted, so any may fail."""
        while True:
            listing, index, path = self.thumbnail_jobs.get()
            if listing != self.listing:
                continue
            try:
                with Image.open(path) as image:
                    image.thumbnail((THUMBNAIL, THUMBNAIL))
                    small = image.convert("RGBA")
            except Exception:
                continue  # No thumbnail: the row stays without a picture.
            self.events.put(("thumbnail", (listing, index), small))

    def _show_thumbnail(self, listing: int, index: int, image) -> None:
        if listing != self.listing:
            return
        self.thumbnails[index] = photo = ImageTk.PhotoImage(image, master=self)
        if self.table.exists(str(index)):
            self.table.item(str(index), image=photo)

    # -- Results -----------------------------------------------------------

    def open_folder(self) -> None:
        self._open(self.output)

    def open_selected(self, event) -> None:
        row = self.table.identify_row(event.y)
        if row:
            self._open(self.output / self.items[int(row)].path)

    def _open(self, path: Path) -> None:
        try:
            open_path(path)
        except OSError as exc:
            messagebox.showerror("Could not open", str(exc))

    def export(self) -> None:
        path = filedialog.asksaveasfilename(
            title="Export spreadsheet", defaultextension=".xlsx",
            initialdir=str(self.output), initialfile="recovered_files.xlsx",
            filetypes=[("Excel workbook", "*.xlsx")])
        if not path:
            return
        try:
            export_xlsx(Path(path), self.items)
        except OSError as exc:
            messagebox.showerror(
                "Could not export",
                f"{exc}\n\nIf the spreadsheet is open in Excel, close it.")
            return
        if messagebox.askyesno("Spreadsheet exported", f"Saved to:\n{path}\n\nOpen it now?"):
            self._open(Path(path))

    def on_close(self) -> None:
        if self.worker and self.worker.is_alive():
            if messagebox.askyesno("Work in progress", "Stop and close?"):
                self.closing = True
                self.cancel.set()
                if not self.worker.is_alive():  # It ended during the question.
                    self.destroy()
            return
        self.destroy()


def parse_arguments(argv: Optional[List[str]] = None) -> argparse.Namespace:
    """Initial choices, used when the window reopens as Administrator."""
    parser = argparse.ArgumentParser(description="Curabit file recovery window")
    parser.add_argument("--source")
    parser.add_argument("--destination")
    parser.add_argument("--types", help="separated by commas")
    parser.add_argument("--max-size")
    parser.add_argument("--theme", choices=("light", "dark"))
    parser.add_argument("--start", choices=("scan", "image"),
                        help="action to start right away")
    return parser.parse_args(argv)


def main() -> None:
    options = parse_arguments()
    if os.name == "nt":
        import ctypes
        try:  # Without its own id, the taskbar would show Python's icon.
            ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID(APP_NAME)
        except (AttributeError, OSError):
            pass
        try:  # Sharp text on displays scaled above 100%.
            ctypes.windll.shcore.SetProcessDpiAwareness(1)
        except (AttributeError, OSError):
            pass
    App(options).mainloop()


if __name__ == "__main__":
    main()
