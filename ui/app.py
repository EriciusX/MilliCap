"""MilliCap: a desktop front end for main.py and the session tools.

  python -m ui.app        (or double click MilliCap.bat)

The recorder itself still runs as `main.py` in its own process, started with a
copy of params.yaml that carries the choices made here, so the GUI can never
slow down capture or input. It is stopped through a stop file (F4 still works).
"""
import json
import os
import queue
import re
import shutil
import subprocess
import sys
import threading
import time
from datetime import datetime
from pathlib import Path

import customtkinter as ctk
import yaml
from PIL import Image, ImageDraw

from ui.hotkey import GlobalHotkey
from ui.i18n import EN, LANGS, get_language, set_language, tr
from tools.session_io import session_dirs

ROOT = Path(__file__).resolve().parent.parent
RUN_DIR = ROOT / "ui" / ".run"
PREFS_PATH = ROOT / "ui" / "settings.json"
APP_TITLE = "MilliCap"
NO_WINDOW = 0x08000000 if os.name == "nt" else 0  # CREATE_NO_WINDOW

BG = "#0e1117"
SIDEBAR = "#131722"
CARD = "#1a1f2b"
CARD_HI = "#222838"
BORDER = "#2a3142"
TEXT = "#e6e9ef"
MUTED = "#8a93a6"
ACCENT = "#4c8dff"
ACCENT_HOVER = "#3a78e6"
GREEN = "#22c55e"
GREEN_HOVER = "#16a34a"
RED = "#ef4444"
RED_HOVER = "#dc2626"
AMBER = "#f59e0b"

FPS_CHOICES = ["10", "20", "30", "60"]
STOP_REASONS = {"user_stop": "手动停止", "normal_exit": "正常结束", "window_closed": "窗口已关闭",
                "device_detection_timeout": "未检测到输入设备", "screen_queue_full": "写入跟不上",
                "low_disk": "磁盘空间不足", "low_disk_space": "磁盘空间不足", "capture_closed": "画面中断",
                "watchdog_heartbeat_io_error": "状态文件写入失败", "interceptor_error": "键鼠采集出错",
                "input_process_died": "键鼠进程退出", "screen_io_error": "视频写入出错",
                "screen_capture_error": "截图出错", "screen_writer_dead": "视频写入停止",
                "clock_domain_mismatch": "时钟不一致", "parent_died": "录制器退出"}  # Chinese text = i18n keys


def stop_reason_text(reason):
    """Short label for a stop reason. Details after ':' (paths, OS messages) are left to the tooltip."""
    if not reason:
        return tr("未完成")
    key = str(reason).split(":", 1)[0]
    if key in STOP_REASONS:
        return tr(STOP_REASONS[key])
    return tr("出错停止") + ": " + elide_chars(key, 18)


def elide_chars(text, n):
    text = str(text)
    return text if len(text) <= n else text[: max(1, n - 1)] + "…"


def elide_px(text, fnt, width_px):
    """Longest prefix of text (plus "…") that fits width_px pixels in font fnt."""
    text = str(text)
    if width_px <= 0 or fnt.measure(text) <= width_px:
        return text
    lo, hi = 0, len(text)
    while lo < hi:
        mid = (lo + hi + 1) // 2
        if fnt.measure(text[:mid] + "…") <= width_px:
            lo = mid
        else:
            hi = mid - 1
    return text[:lo] + "…"


_DRIVER_OK = None


def interception_driver_ok():
    """Is the Interception driver installed and loaded? Checked once per run."""
    global _DRIVER_OK
    if _DRIVER_OK is None:
        try:
            from interceptions.factory import interception_driver_available
            _DRIVER_OK = interception_driver_available()
        except Exception:
            _DRIVER_OK = False
    return _DRIVER_OK


def encoder_works(encoder: str) -> bool:
    """Encode one tiny frame with ffmpeg: True when this encoder runs on this machine
    (h264_nvenc / hevc_nvenc need an NVIDIA card; ffmpeg lists them even without one)."""
    try:
        r = subprocess.run(["ffmpeg", "-hide_banner", "-loglevel", "error", "-f", "lavfi",
                            "-i", "color=c=black:s=320x240:d=0.1", "-frames:v", "1", "-c:v", encoder, "-f", "null", "-"],
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=15, creationflags=NO_WINDOW)
        return r.returncode == 0
    except Exception:
        return False


def monitor_of(target):
    """Monitor index when the target is a whole screen ("monitor:N"), else None (a window handle)."""
    if isinstance(target, str) and target.startswith("monitor:"):
        return int(target.split(":", 1)[1])
    return None


def target_args(target):
    """capture_tool arguments for the chosen window or screen."""
    m = monitor_of(target)
    return ["--monitor", str(m)] if m else ["--hwnd", str(target)]


def list_screens():
    """[("monitor:N", label)] for each connected monitor, listed before the windows."""
    from utils.display_info import list_monitors

    out = []
    for i, (x0, y0, x1, y1), primary in list_monitors():
        label = f"{tr('整个屏幕')} {i}  ·  {x1 - x0}×{y1 - y0}"
        if primary:
            label += "  " + tr("(主屏)")
        out.append((f"monitor:{i}", label))
    return out


def is_minimized(hwnd):
    if monitor_of(hwnd):
        return False
    try:
        import win32gui

        return bool(win32gui.IsIconic(hwnd))
    except Exception:
        return False


def bring_to_front(hwnd):
    """Switch to the recorded window (restoring it if minimized). Best effort: Windows may refuse."""
    if not sys.platform.startswith("win") or monitor_of(hwnd):
        return
    try:
        import win32con
        import win32gui

        if win32gui.IsIconic(hwnd):
            win32gui.ShowWindow(hwnd, win32con.SW_RESTORE)
        win32gui.SetForegroundWindow(hwnd)
    except Exception:
        pass


class WindowMenu(ctk.CTkOptionMenu):
    """Option menu that calls before_open() right before its list drops down (to refresh the windows)."""

    def __init__(self, *args, before_open=None, **kw):
        super().__init__(*args, **kw)
        self._before_open = before_open

    def _open_dropdown_menu(self):
        if self._before_open is not None:
            self._before_open()
        super()._open_dropdown_menu()


class Tooltip:
    """Shows the full text of something shortened while the pointer rests on it.

    There is no per-widget <Enter>/<Leave> handling: those events get lost when rows are
    redrawn, a dialog grabs the input, the window goes to the background or the pointer
    jumps onto another window, and a tip then stayed on screen. Instead one shared poll
    (every 150 ms) asks what is under the pointer and shows or hides the single tip window,
    so a tip can never outlive the pointer leaving its widget.
    """

    _texts = {}  # widget -> full text
    _tip = None  # (toplevel, label)
    _shown_for = None
    _root = None

    def __init__(self, widget, text):
        if text:
            Tooltip._texts[widget] = text
            Tooltip._ensure_poll(widget.winfo_toplevel())

    @classmethod
    def _ensure_poll(cls, root):
        if cls._root is None:
            cls._root = root
            root.after(150, cls._poll)

    @classmethod
    def _owner_at_pointer(cls):
        root = cls._root
        if not cls._app_in_front():
            return None
        x, y = root.winfo_pointerxy()
        w = root.winfo_containing(x, y)  # None when another program's window is under the pointer
        while w is not None:
            if w in cls._texts:
                if w.grab_current() not in (None, w.winfo_toplevel()):
                    return None  # a dialog holds the input
                return w
            w = getattr(w, "master", None)
        return None

    @classmethod
    def _app_in_front(cls):
        if os.name != "nt":
            return True
        try:
            import ctypes

            fg = ctypes.windll.user32.GetForegroundWindow()
            return fg == int(cls._root.wm_frame(), 16)
        except Exception:
            return True

    @classmethod
    def _poll(cls):
        root = cls._root
        try:
            if not root.winfo_exists():
                return
        except Exception:
            return
        for w in [w for w in cls._texts if not cls._alive(w)]:
            cls._texts.pop(w, None)
        try:
            owner = cls._owner_at_pointer()
        except Exception:
            owner = None
        if owner is None:
            cls._hide()
        elif owner is not cls._shown_for:
            cls._show(owner)
        root.after(150, cls._poll)

    @staticmethod
    def _alive(w):
        try:
            return bool(w.winfo_exists())
        except Exception:
            return False

    @classmethod
    def _show(cls, widget):
        import tkinter as tk

        if cls._tip is None:
            top = tk.Toplevel(cls._root)
            top.withdraw()
            top.overrideredirect(True)
            top.attributes("-topmost", True)
            lbl = tk.Label(top, bg=CARD_HI, fg=TEXT, font=("Microsoft YaHei UI", 10), justify="left",
                           wraplength=520, padx=8, pady=4, bd=1, relief="solid")
            lbl.pack()
            cls._tip = (top, lbl)
        top, lbl = cls._tip
        lbl.configure(text=cls._texts[widget])
        top.geometry(f"+{widget.winfo_rootx()}+{widget.winfo_rooty() + widget.winfo_height() + 4}")
        top.deiconify()
        top.lift()
        cls._shown_for = widget

    @classmethod
    def _hide(cls):
        if cls._tip is not None and cls._shown_for is not None:
            cls._tip[0].withdraw()
        cls._shown_for = None


OK_REASONS = ("user_stop", "normal_exit", "window_closed")
# Keys offered as the stop key: ones games rarely use. The stop key is never passed on to the game.
STOP_KEYS = {**{f"F{i}": f"f{i}" for i in range(1, 13)}, "Scroll Lock": "scrolllock", "Insert": "insert",
             "Home": "home", "End": "end", "Page Up": "pageup", "Page Down": "pagedown"}
# Start hotkey: "—" starts as soon as the recorder is up (no waiting).
START_KEYS = {"—": "", **STOP_KEYS}
ENCODERS = {"CPU · x264": "libx264", "GPU · NVENC": "h264_nvenc", "GPU · HEVC": "hevc_nvenc"}
INPUT_BACKENDS = {"Interception": "interception", "Raw Input": "rawinput"}
QUALITY = {"高画质": 18, "均衡": 23, "小文件": 28}  # CRF for x264, CQ for NVENC (i18n keys)
QUALITY_MIN, QUALITY_MAX = 14, 35  # slider range; lower = better quality, bigger files


def saved_quality(prefs):
    """Quality number from prefs; older prefs only stored the preset name (quality_key)."""
    try:
        return min(QUALITY_MAX, max(QUALITY_MIN, int(prefs["quality"])))
    except (KeyError, TypeError, ValueError):
        return QUALITY.get(prefs.get("quality_key"), QUALITY["高画质"])
SEGMENT_MINUTES = ["1", "5", "10", "30"]
EXPORT_SIZES = ["280x150", "320x180", "480x270", "640x360", "原始尺寸"]  # last one: i18n key, keep the size


def parse_size(text):
    """'256x144' (also 'X', '×', '*' or spaces) -> '256x144'; None if it is not a valid WxH."""
    m = re.fullmatch(r"\s*(\d{1,5})\s*[xX×*,]\s*(\d{1,5})\s*", text or "")
    if not m or int(m.group(1)) < 8 or int(m.group(2)) < 8:
        return None
    return f"{int(m.group(1))}x{int(m.group(2))}"


def font(size=13, weight="normal"):
    return ctk.CTkFont(family="Microsoft YaHei UI", size=size, weight=weight)


# Every translatable text is registered with a function that renders it in the current
# language, so a language switch updates the widgets in place (no rebuild: the preview,
# logs, selections and a running recording all stay as they are).
_TEXTS = {}


def bind_text(widget, render):
    """Show render() on the widget now and again after every language switch."""
    _TEXTS[widget] = render
    widget.configure(text=render())
    return widget


# Segmented buttons whose choices are translated: widget -> i18n keys of its choices.
_SEGS = {}


def tseg(master, keys, part_width=None, **kw):
    """CTkSegmentedButton with translated choices; seg_key() reads the choice as its key.
    part_width: fixed width of each choice, so a language switch does not move the dividers.
    (A CTkOptionMenu can be registered in _SEGS the same way.)"""
    w = ctk.CTkSegmentedButton(master, values=[tr(k) for k in keys], **kw)
    _SEGS[w] = list(keys)
    w._part_width = part_width
    _even_parts(w)
    return w


def _even_parts(widget):
    width = getattr(widget, "_part_width", None)
    if width:
        try:
            for b in widget._buttons_dict.values():  # CustomTkinter internals, best effort
                b.configure(width=width)
        except Exception:
            pass


def seg_key(widget):
    shown = widget.get()
    return next((k for k in _SEGS[widget] if shown in (k, EN.get(k, k))), None)


def retranslate():
    for widget, keys in list(_SEGS.items()):
        try:
            if not widget.winfo_exists():
                raise RuntimeError
            key = seg_key(widget)
            widget.configure(values=[tr(k) for k in keys])
            if key is not None:
                widget.set(tr(key))
            _even_parts(widget)
        except Exception:
            _SEGS.pop(widget, None)
    for widget, render in list(_TEXTS.items()):
        try:
            if widget.winfo_exists():
                widget.configure(text=render())
                continue
        except Exception:
            pass
        _TEXTS.pop(widget, None)  # destroyed (e.g. a session row that was redrawn)


def refresh_text(widget):
    widget.configure(text=_TEXTS[widget]())


def label(master, key, **kw):
    return bind_text(ctk.CTkLabel(master, text="", **kw), lambda: tr(key))


def load_prefs():
    try:
        return json.loads(PREFS_PATH.read_text(encoding="utf-8"))
    except Exception:
        return {}


def save_prefs(prefs):
    try:
        PREFS_PATH.write_text(json.dumps(prefs, ensure_ascii=False, indent=2), encoding="utf-8")
    except Exception:
        pass


def data_root(prefs) -> Path:
    """Where recordings go: the folder chosen in the app, else path.data_root from params.yaml."""
    if prefs.get("data_root"):
        return Path(prefs["data_root"]).resolve()
    try:
        p = read_base_params().get("path", {}).get("data_root", "./recordings/")
    except Exception:
        p = "./recordings/"
    return (ROOT / p).resolve()


def read_base_params():
    with (ROOT / "params.yaml").open("r", encoding="utf-8") as f:
        data = yaml.safe_load(f)
    return data if isinstance(data, dict) else {}


# Shell parts that own visible top-level windows but are never what anyone wants to record.
SHELL_EXES = {"textinputhost.exe", "shellexperiencehost.exe", "searchhost.exe", "searchapp.exe",
              "startmenuexperiencehost.exe", "lockapp.exe", "systemsettingsbroker.exe"}


def list_windows():
    """[(hwnd, label)] of the windows worth recording, like the Alt+Tab list: no cloaked windows
    (hidden system UI such as "Windows 输入体验" or a suspended Settings app), no tool or owned
    windows, nothing from the shell, not this app. The label adds the program name, so two
    windows with the same title can be told apart."""
    import ctypes
    from ctypes import wintypes

    import psutil
    import win32con
    import win32gui
    import win32process

    from screens.screen import enum_windows_callback

    found = []
    win32gui.EnumWindows(enum_windows_callback, found)
    out = []
    for hwnd, title in found:
        cloaked = wintypes.DWORD()
        ctypes.windll.dwmapi.DwmGetWindowAttribute(wintypes.HWND(hwnd), 14, ctypes.byref(cloaked), 4)  # DWMWA_CLOAKED
        if cloaked.value:
            continue
        if win32gui.GetWindowLong(hwnd, win32con.GWL_EXSTYLE) & win32con.WS_EX_TOOLWINDOW:
            continue
        if win32gui.GetWindow(hwnd, win32con.GW_OWNER):
            continue
        _, pid = win32process.GetWindowThreadProcessId(hwnd)
        if pid == os.getpid() or title == APP_TITLE:
            continue
        try:
            exe = psutil.Process(pid).name()
        except Exception:
            exe = ""
        if exe.lower() in SHELL_EXES:
            continue
        label = f"{title}  ·  {exe.rsplit('.', 1)[0]}" if exe else title
        out.append((hwnd, label))  # "(minimized)" is added to the shown name only, so saved crops still match
    return out


def run_tool(args, timeout=None):
    env = dict(os.environ, PYTHONIOENCODING="utf-8")
    p = subprocess.run([sys.executable, *args], cwd=ROOT, capture_output=True, text=True, encoding="utf-8",
                       errors="replace", timeout=timeout, creationflags=NO_WINDOW, env=env)
    return p.returncode, (p.stdout or "") + (p.stderr or "")


def fmt_duration(s):
    s = int(max(0, s))
    return f"{s // 3600:02d}:{s % 3600 // 60:02d}:{s % 60:02d}"


def dir_size_mb(path: Path):
    total = 0
    for p in path.rglob("*"):
        try:
            if p.is_file():
                total += p.stat().st_size
        except OSError:
            pass
    return total / 1e6


def move_to_trash(path: Path):
    """Send a file or folder to the Windows Recycle Bin (recoverable), not a permanent delete."""
    import ctypes
    from ctypes import wintypes

    class SHFILEOPSTRUCTW(ctypes.Structure):
        _fields_ = [("hwnd", wintypes.HWND), ("wFunc", wintypes.UINT), ("pFrom", wintypes.LPCWSTR),
                    ("pTo", wintypes.LPCWSTR), ("fFlags", ctypes.c_uint16), ("fAnyOperationsAborted", wintypes.BOOL),
                    ("hNameMappings", ctypes.c_void_p), ("lpszProgressTitle", wintypes.LPCWSTR)]

    FO_DELETE, FOF_SILENT, FOF_NOCONFIRMATION, FOF_ALLOWUNDO, FOF_NOERRORUI = 3, 0x4, 0x10, 0x40, 0x400
    op = SHFILEOPSTRUCTW(wFunc=FO_DELETE, pFrom=str(Path(path).resolve()) + "\0",
                         fFlags=FOF_ALLOWUNDO | FOF_NOCONFIRMATION | FOF_SILENT | FOF_NOERRORUI)
    rc = ctypes.windll.shell32.SHFileOperationW(ctypes.byref(op))
    if rc or op.fAnyOperationsAborted or Path(path).exists():
        raise OSError(f"SHFileOperation failed (code {rc})")


class Card(ctk.CTkFrame):
    def __init__(self, master, title_key=None, **kw):
        super().__init__(master, fg_color=CARD, corner_radius=14, border_width=1, border_color=BORDER, **kw)
        if title_key:
            label(self, title_key, font=font(14, "bold"), text_color=TEXT).pack(anchor="w", padx=18, pady=(14, 6))


class StatTile(ctk.CTkFrame):
    def __init__(self, master, label_key):
        super().__init__(master, fg_color=CARD_HI, corner_radius=10)
        # Label and value on one line keeps the tiles short, leaving room for the log below.
        # The value is packed first so a narrow window clips the label, never the number.
        self.value = ctk.CTkLabel(self, text="—", font=font(15, "bold"), text_color=TEXT)
        self.value.pack(side="right", padx=(0, 12), pady=6)
        label(self, label_key, font=font(12), text_color=MUTED).pack(side="left", padx=(12, 6), pady=6)

    def set(self, text):
        self.value.configure(text=text)


class LineCounter:
    """Counts lines of a growing JSONL file without rereading it."""

    def __init__(self, path: Path):
        self.path, self.pos, self.count = path, 0, 0

    def update(self):
        try:
            with self.path.open("rb") as f:
                f.seek(self.pos)
                chunk = f.read()
        except OSError:
            return self.count
        self.pos += len(chunk)
        self.count += chunk.count(b"\n")
        return self.count


class RecordPage(ctk.CTkFrame):
    def __init__(self, master, app):
        super().__init__(master, fg_color="transparent")
        self.app = app
        self.prefs = app.prefs
        self.windows = []
        self.hwnd = None
        self.window_title = None
        self.crop = None
        self.preview_img = None
        self.preview_size = None
        self.proc = None
        self.lines = queue.Queue()
        self.session_dir = None
        self.started_at = None
        self.cancelled = False
        self.counters = {}
        self.live_stats = {}  # last "[stats] {...}" line printed by the recorder
        self.stop_file = RUN_DIR / "stop.flag"

        # uniform: column widths follow the weights only, not the text inside (no reflow on a
        # language switch)
        self.grid_columnconfigure(0, weight=3, uniform="record_cols")
        self.grid_columnconfigure(1, weight=2, uniform="record_cols")
        self.grid_rowconfigure(2, weight=1)

        header = ctk.CTkFrame(self, fg_color="transparent")
        header.grid(row=0, column=0, columnspan=2, sticky="ew", pady=(0, 14))
        label(header, "录制", font=font(26, "bold"), text_color=TEXT, width=120, anchor="w").pack(side="left")
        self.status_pill = ctk.CTkLabel(header, text="", font=font(12, "bold"), text_color=GREEN,
                                        fg_color=CARD_HI, corner_radius=10, width=200, anchor="w")
        self.status_pill.pack(side="left", padx=14)
        self.set_status(lambda: tr("就绪"), GREEN)
        self.key_hint = ctk.CTkLabel(header, text="", font=font(12), text_color=MUTED)
        self.key_hint.pack(side="right")
        self.preview_msg = "选择一个窗口后显示预览"  # i18n key shown while there is no preview image

        # Settings take the whole right column, so they fit without scrolling; live status sits under
        # the target window.
        self._build_target_card().grid(row=1, column=0, sticky="nsew", padx=(0, 10))
        self._build_settings_card().grid(row=1, column=1, rowspan=2, sticky="nsew", padx=(10, 0))
        self._build_live_card().grid(row=2, column=0, sticky="nsew", padx=(0, 10), pady=(20, 0))

        self.pick_proc = None
        bind_text(self.key_hint, self._key_hint_text)
        bind_text(self.pick_btn, lambda: tr("框选中…") if self.pick_proc is not None else tr("框选…"))
        bind_text(self.preview, lambda: tr(self.preview_msg) if self.preview_img is None else "")
        self.hotkey = None
        self.hotkey_pressed = threading.Event()
        self._apply_hotkey()
        self.refresh_windows()
        self.after(200, self._poll)

    # --- layout -------------------------------------------------------
    def _build_target_card(self):
        card = Card(self, "目标窗口")
        row = ctk.CTkFrame(card, fg_color="transparent")
        row.pack(fill="x", padx=18)
        # The list is read again each time it is opened, so there is no Refresh button.
        self.window_menu = WindowMenu(row, values=[tr("(没有找到窗口)")], command=self.on_window_chosen,
                                      before_open=lambda: self.refresh_windows(reselect=False),
                                      font=font(13), dropdown_font=font(13), height=36, width=380,
                                      fg_color=CARD_HI, button_color=CARD_HI, button_hover_color=BORDER,
                                      dynamic_resizing=False)
        self.window_menu.pack(side="left", fill="x", expand=True)

        self.preview = ctk.CTkLabel(card, text="", font=font(13), text_color=MUTED,
                                    fg_color=BG, corner_radius=10, width=560, height=200)
        self.preview.pack(fill="both", expand=True, padx=18, pady=14)

        region = ctk.CTkFrame(card, fg_color="transparent")
        region.pack(fill="x", padx=18, pady=(0, 16))
        label(region, "录制区域", font=font(13), text_color=MUTED, width=64, anchor="w").pack(side="left")
        self.region_mode = ctk.CTkSegmentedButton(region, values=[tr("整个窗口"), tr("自定义区域")], font=font(13),
                                                  command=self.on_region_mode, selected_color=ACCENT,
                                                  selected_hover_color=ACCENT_HOVER, width=240,
                                                  dynamic_resizing=False)
        self.region_mode.pack(side="left", padx=12)
        self.region_mode.set(tr("整个窗口"))
        self._even_region_buttons()
        self.pick_btn = ctk.CTkButton(region, text="", width=104, font=font(13), fg_color=CARD_HI,
                                      hover_color=BORDER, command=self.pick_region)
        self.pick_btn.pack(side="left")
        self.region_label = ctk.CTkLabel(region, text="", font=font(12), text_color=MUTED)
        self.region_label.pack(side="left", padx=12)
        return card

    def _build_settings_card(self):
        card = Card(self, "录制设置")
        # Start/Stop stays pinned under the settings, which scroll if the window is short.
        self.start_btn = ctk.CTkButton(card, text="", height=54, corner_radius=12, font=font(18, "bold"),
                                       fg_color=GREEN, hover_color=GREEN_HOVER, command=self.toggle)
        self.start_btn.pack(fill="x", side="bottom", padx=18, pady=18)
        self.set_button(lambda: tr("开始录制"))
        body = ctk.CTkScrollableFrame(card, fg_color="transparent")
        body.pack(fill="both", expand=True, padx=(8, 4))
        p = self.prefs
        seg_kw = dict(font=font(13), selected_color=ACCENT, selected_hover_color=ACCENT_HOVER,
                      command=lambda _v: self._save_settings())
        menu_kw = dict(font=font(13), dropdown_font=font(13), fg_color=CARD_HI, button_color=CARD_HI,
                       button_hover_color=BORDER, command=lambda _v: self._save_settings())

        self._hints = []  # (info icon, i18n keys): the tooltip text follows the language

        def label_row(parent, label_key, hint_keys=()):
            """Field label with a small ⓘ whose tooltip holds the explanation (keeps the card short)."""
            top = ctk.CTkFrame(parent, fg_color="transparent")
            top.pack(fill="x")
            label(top, label_key, font=font(13), text_color=MUTED).pack(side="left")
            if hint_keys:
                info = ctk.CTkLabel(top, text="ⓘ", font=font(13), text_color=MUTED, width=18)
                info.pack(side="left", padx=(6, 0))
                self._hints.append((info, tuple(hint_keys)))
                Tooltip(info, "\n".join(tr(k) for k in hint_keys))
            return top

        def field(parent, label_key, widget_factory, hint_key=None):
            box = ctk.CTkFrame(parent, fg_color="transparent")
            box.pack(fill="x", padx=10, pady=(6, 2))
            hints = hint_key if isinstance(hint_key, tuple) else ((hint_key,) if hint_key else ())
            label_row(box, label_key, hints)
            w = widget_factory(box)
            w.pack(fill="x", pady=(4, 0))
            return w

        # --- basic ---
        self.fps = field(body, "帧率 (fps)", lambda m: ctk.CTkSegmentedButton(m, values=FPS_CHOICES, **seg_kw))
        self.fps.set(str(p.get("fps", "20")))
        self.encoder = field(body, "视频编码", lambda m: ctk.CTkSegmentedButton(m, values=list(ENCODERS), **seg_kw),
                             hint_key="有 NVIDIA 显卡时用 GPU，CPU 占用更低；HEVC 文件更小")
        self.encoder.set(p.get("encoder", "CPU · x264"))
        self.backend = field(body, "键鼠采集方式",
                             lambda m: ctk.CTkSegmentedButton(m, values=list(INPUT_BACKENDS), **seg_kw),
                             hint_key=("Raw Input 免驱动，但 Win11 下鼠标移动约 8 ms 一条；Interception 需驱动，1 ms 精度，可回放",)
                             + (() if interception_driver_ok() else ("未检测到 Interception 驱动：安装后重启电脑才能选",)))
        self.backend.set(p.get("input_backend") if p.get("input_backend") in INPUT_BACKENDS
                         else self._param_backend())
        self._apply_backend_availability()
        self._encoder_ok = {}  # GPU encoder name -> usable; filled by a background check (~1 s)
        threading.Thread(target=self._probe_encoders, daemon=True).start()
        # Start and stop key share one row.
        keys = ctk.CTkFrame(body, fg_color="transparent")
        keys.pack(fill="x", padx=10, pady=(6, 2))
        label_row(keys, "快捷键", ("选好窗口后，在游戏里按这个键就直接开始，不用回来点按钮。“—”为不用快捷键",
                                "按下即停止录制；这个键不会传给游戏，别选游戏里要用的键"))
        krow = ctk.CTkFrame(keys, fg_color="transparent")
        krow.pack(fill="x", pady=(4, 0))
        krow.grid_columnconfigure((1, 3), weight=1, uniform="keys")
        label(krow, "开始", font=font(12), text_color=MUTED).grid(row=0, column=0, padx=(0, 6))
        self.start_key = ctk.CTkOptionMenu(krow, values=list(START_KEYS), width=80, **menu_kw)
        self.start_key.grid(row=0, column=1, sticky="ew")
        label(krow, "停止", font=font(12), text_color=MUTED).grid(row=0, column=2, padx=(12, 6))
        self.stop_key = ctk.CTkOptionMenu(krow, values=list(STOP_KEYS), width=80, **menu_kw)
        self.stop_key.grid(row=0, column=3, sticky="ew")
        saved_key = p.get("stop_key", "F4")
        self.stop_key.set(saved_key if saved_key in STOP_KEYS else "F4")
        saved_start = p.get("start_key", "F3")
        self.start_key.set(saved_start if saved_start in START_KEYS else "F3")
        self.cursor = bind_text(ctk.CTkSwitch(body, text="", font=font(13), progress_color=ACCENT,
                                              command=self._save_settings), lambda: tr("录制鼠标指针"))
        self.cursor.pack(anchor="w", padx=10, pady=(10, 2))
        if p.get("cursor", True):
            self.cursor.select()

        # --- advanced (folded by default) ---
        self.adv_open = bool(p.get("advanced_open", False))
        self.adv_btn = bind_text(ctk.CTkButton(body, text="", anchor="w", height=30, font=font(13, "bold"),
                                               fg_color="transparent", hover_color=CARD_HI, text_color=TEXT,
                                               command=self._toggle_advanced),
                                 lambda: ("▾  " if self.adv_open else "▸  ") + tr("高级设置"))
        self.adv_btn.pack(fill="x", padx=4, pady=(8, 0))
        self.adv = ctk.CTkFrame(body, fg_color="transparent")
        # Quality: a slider over CRF/CQ (right = better = lower number) plus preset buttons that jump to it.
        qbox = ctk.CTkFrame(self.adv, fg_color="transparent")
        qbox.pack(fill="x", padx=10, pady=(6, 2))
        qtop = label_row(qbox, "画质", ("画质越高文件越大；“均衡”约省一半空间", "数值是 CRF/CQ：越小越清晰（范围 0–51，常用 14–35）"))
        self.quality_value = ctk.CTkLabel(qtop, text="", font=font(13, "bold"), text_color=TEXT)
        self.quality_value.pack(side="right")
        self.quality_slider = ctk.CTkSlider(qbox, from_=QUALITY_MAX, to=QUALITY_MIN,
                                            number_of_steps=QUALITY_MAX - QUALITY_MIN,
                                            button_color=ACCENT, button_hover_color=ACCENT_HOVER,
                                            progress_color=ACCENT, command=self._quality_slid)
        self.quality_slider.pack(fill="x", pady=(6, 0))
        self.quality = tseg(qbox, list(QUALITY)[::-1], part_width=110, font=font(13), selected_color=ACCENT,
                            selected_hover_color=ACCENT_HOVER, command=self._quality_preset)
        self.quality.pack(fill="x", pady=(6, 0))
        self._set_quality(saved_quality(p))
        self.segment = field(self.adv, "分段长度（分钟）",
                             lambda m: ctk.CTkOptionMenu(m, values=SEGMENT_MINUTES, **menu_kw),
                             hint_key="每段一个视频文件；中途崩溃最多只影响当前这一段")
        self.segment.set(str(p.get("segment_minutes", "5")) if str(p.get("segment_minutes", "5")) in SEGMENT_MINUTES
                         else "5")
        self.keep_repeat = bind_text(ctk.CTkSwitch(self.adv, text="", font=font(13), progress_color=ACCENT,
                                                   command=self._save_settings), lambda: tr("记录长按产生的重复按下"))
        self.keep_repeat.pack(anchor="w", padx=10, pady=(10, 0))
        self._hints.append((self.keep_repeat, ("带 repeat 标记，不影响训练标签；回放时用于复现长按",)))
        Tooltip(self.keep_repeat, tr("带 repeat 标记，不影响训练标签；回放时用于复现长按"))
        if p.get("keep_repeat", True):
            self.keep_repeat.select()
        out = ctk.CTkFrame(self.adv, fg_color="transparent")
        out.pack(fill="x", padx=10, pady=(10, 4))
        label(out, "保存位置", font=font(13), text_color=MUTED).pack(anchor="w")
        row = ctk.CTkFrame(out, fg_color="transparent")
        row.pack(fill="x", pady=(4, 0))
        self.browse_btn = bind_text(ctk.CTkButton(row, text="", width=84, height=30, font=font(12), fg_color=CARD_HI,
                                                  hover_color=BORDER, command=self._browse_data_root),
                                    lambda: tr("更改…"))
        self.browse_btn.pack(side="right")
        self.out_label = ctk.CTkLabel(row, text=str(self._data_root()), font=font(12), text_color=TEXT,
                                      wraplength=250, justify="left", anchor="w")
        self.out_label.pack(side="left", fill="x", expand=True)
        if self.adv_open:
            self.adv.pack(fill="x")
        return card

    def _probe_encoders(self):
        ok = {name: encoder_works(enc) for name, enc in ENCODERS.items() if enc.endswith("_nvenc")}
        self.after(0, lambda: self._apply_encoder_availability(ok))

    def _apply_encoder_availability(self, ok=None):
        """GPU encoders that failed the check are greyed out; a saved choice of one falls back to x264."""
        first = ok is not None
        if first:
            self._encoder_ok = ok
        if self.proc is not None:
            return  # recording: everything is locked; applied again when it ends
        bad = [name for name, good in self._encoder_ok.items() if not good]
        for name in bad:
            button = getattr(self.encoder, "_buttons_dict", {}).get(name)
            if button is not None:
                button.configure(state="disabled")
        if self.encoder.get() in bad:
            self.encoder.set("CPU · x264")
        if first and bad:
            self.log_line(tr("未检测到 NVIDIA 硬件编码，已停用 GPU 选项，使用 CPU · x264"))

    def _apply_backend_availability(self):
        """Without the Interception driver its choice is greyed out and Raw Input is used."""
        if interception_driver_ok():
            return
        button = getattr(self.backend, "_buttons_dict", {}).get("Interception")
        if button is not None:
            button.configure(state="disabled")
        if self.backend.get() == "Interception":
            self.backend.set("Raw Input")

    def _param_backend(self):
        try:
            b = read_base_params().get("input", {}).get("backend", "interception")
        except Exception:
            b = "interception"
        return next((k for k, v in INPUT_BACKENDS.items() if v == b), "Interception")

    def _toggle_advanced(self):
        self.adv_open = not self.adv_open
        if self.adv_open:
            self.adv.pack(fill="x")
        else:
            self.adv.pack_forget()
        refresh_text(self.adv_btn)
        self.prefs["advanced_open"] = self.adv_open
        save_prefs(self.prefs)

    def _browse_data_root(self):
        from tkinter import filedialog

        path = filedialog.askdirectory(parent=self, initialdir=str(self._data_root()), mustexist=False)
        if path:
            self.prefs["data_root"] = str(Path(path))
            save_prefs(self.prefs)
            self.out_label.configure(text=str(self._data_root()))
            self.app.sessions.refresh()

    def _build_live_card(self):
        card = Card(self, "实时状态")
        tiles = ctk.CTkFrame(card, fg_color="transparent")
        tiles.pack(fill="x", padx=18)
        self.tiles = {}
        for i, (key, label_key) in enumerate([("time", "时长"), ("frames", "帧数"), ("fps", "实际 fps"),
                                              ("mouse", "鼠标事件"), ("keys", "键盘事件"), ("disk", "可用磁盘")]):
            t = StatTile(tiles, label_key)  # 3 x 2: the live card shares its width with the settings column
            r, c = divmod(i, 3)
            t.grid(row=r, column=c, sticky="ew", padx=(0 if c == 0 else 10, 0), pady=(0 if r == 0 else 8, 0))
            tiles.grid_columnconfigure(c, weight=1, uniform="tiles")
            self.tiles[key] = t
        self.log = ctk.CTkTextbox(card, height=120, font=ctk.CTkFont(family="Consolas", size=12),
                                  fg_color=BG, text_color=MUTED, corner_radius=10, border_width=0)
        self.log.pack(fill="both", expand=True, padx=18, pady=(12, 16))
        self.log.configure(state="disabled")
        return card

    # --- helpers --------------------------------------------------------
    def _data_root(self):
        return data_root(self.prefs)

    def _set_quality(self, value):
        self.quality_slider.set(value)
        self.quality_value.configure(text=f"CRF {value}")
        key = next((k for k, v in QUALITY.items() if v == value), None)
        self.quality.set(tr(key) if key else "")  # off-preset value: no preset highlighted

    def _quality_value(self):
        return int(round(self.quality_slider.get()))

    def _quality_slid(self, _v):
        self._set_quality(self._quality_value())
        self._save_settings()

    def _quality_preset(self, _v):
        self._set_quality(QUALITY[seg_key(self.quality) or "高画质"])
        self._save_settings()

    def _save_settings(self):
        self.prefs.update({"fps": self.fps.get(), "encoder": self.encoder.get(), "cursor": bool(self.cursor.get()),
                           "stop_key": self.stop_key.get(), "start_key": self.start_key.get(),
                           "input_backend": self.backend.get(),
                           "quality": self._quality_value(), "segment_minutes": self.segment.get(),
                           "keep_repeat": bool(self.keep_repeat.get())})
        save_prefs(self.prefs)
        self._apply_hotkey()
        retranslate()  # the key hint and the Stop button show the chosen key

    def _apply_hotkey(self):
        """While the app is idle, the start key starts a recording from anywhere (e.g. from inside the game)."""
        key = START_KEYS.get(self.start_key.get(), "")
        if self.hotkey is not None and self.hotkey.key == key:
            return
        if self.hotkey is not None:
            self.hotkey.close()
            self.hotkey = None
        if key:
            self.hotkey = GlobalHotkey(key, self.hotkey_pressed.set)
            if self.hotkey.ok is False and sys.platform.startswith("win"):
                self.log_line(tr("{key} 已被其他程序占用，只能先点“开始录制”再按键").format(key=self.start_key.get()))

    def _locked_while_recording(self):
        return (self.window_menu, self.region_mode, self.pick_btn, self.fps, self.encoder, self.cursor, self.stop_key,
                self.start_key, self.backend, self.quality, self.quality_slider, self.segment, self.keep_repeat, self.browse_btn)

    def _key_hint_text(self):
        if START_KEYS.get(self.start_key.get()):
            return tr("按 {start} 开始、{key} 停止录制").format(start=self.start_key.get(), key=self.stop_key.get())
        return tr("录制中按 {key} 停止录制").format(key=self.stop_key.get())

    def set_button(self, render):
        bind_text(self.start_btn, render)

    def log_line(self, text):
        self.log.configure(state="normal")
        self.log.insert("end", text.rstrip() + "\n")
        self.log.see("end")
        self.log.configure(state="disabled")

    def set_status(self, render, color):
        """render: function returning the status text in the current language."""
        bind_text(self.status_pill, lambda: f"  ● {render()}  ")
        self.status_pill.configure(text_color=color)

    def _even_region_buttons(self):
        """Both halves of the region toggle the same width, whatever the text length."""
        try:
            for b in self.region_mode._buttons_dict.values():  # CustomTkinter internals, best effort
                b.configure(width=118)
        except Exception:
            pass

    def set_preview_msg(self, key):
        self.preview_msg = key
        self.preview.configure(text=tr(key))

    def on_language_changed(self):
        """Texts are updated by retranslate(); this fixes what is not plain text."""
        for widget, keys in self._hints:
            Tooltip._texts[widget] = "\n".join(tr(k) for k in keys)
        custom = self.crop is not None or self.pick_proc is not None
        self.region_mode.configure(values=[tr("整个窗口"), tr("自定义区域")])
        self.region_mode.set(tr("自定义区域") if custom else tr("整个窗口"))
        self._even_region_buttons()
        if self.hwnd is None:
            self.window_menu.set(tr("选择要录制的窗口…"))
        if not self.windows:
            self.window_menu.configure(values=[tr("(没有找到窗口)")])

    # --- window and region ------------------------------------------------
    def refresh_windows(self, reselect=True):
        """reselect: pick the last recorded window again (at start-up). Off when the menu is just opened."""
        try:
            self.windows = list_windows()
        except Exception as e:
            self.windows = []
            self.log_line(tr("列出窗口失败: {e}").format(e=e))
        self.windows = list_screens() + self.windows  # whole screens first
        # Shown: title cut to ~50 characters, program name kept. Matched and stored: the full label.
        self.window_display = {}
        for hwnd, full in self.windows:
            title, sep, exe = full.rpartition("  ·  ")
            shown = (elide_chars(title, 50) + sep + exe) if sep else elide_chars(full, 60)
            if is_minimized(hwnd):
                shown += "  " + tr("(已最小化)")
            while shown in self.window_display:  # keep shortened names unique
                shown += " "
            self.window_display[shown] = full
        titles = list(self.window_display) or [tr("(没有找到窗口)")]
        self.window_menu.configure(values=titles)
        if not reselect:
            return
        last = self.prefs.get("last_window")
        pick = next((d for d, full in self.window_display.items() if full == last), None)
        if pick:
            self.window_menu.set(pick)
            self.on_window_chosen(pick)
        elif self.hwnd is None:
            self.window_menu.set(tr("选择要录制的窗口…"))

    def on_window_chosen(self, shown):
        title = getattr(self, "window_display", {}).get(shown, shown)
        match = next(((h, t) for h, t in self.windows if t == title), None)
        if not match:
            return
        self.hwnd, self.window_title = match
        self.prefs["last_window"] = title
        save_prefs(self.prefs)
        saved = self.prefs.get("crops", {}).get(title)
        self.crop = tuple(saved) if saved else None
        self.region_mode.set(tr("自定义区域") if self.crop else tr("整个窗口"))
        self._update_region_label()
        self.load_preview()

    def _clear_preview(self):
        # CTkLabel.configure(image=None) leaves the old picture on the inner tk label; blank it there too.
        self.preview_img = None
        self.preview.configure(image=None)
        try:
            self.preview._label.configure(image="")
        except Exception:
            pass

    def load_preview(self):
        if self.hwnd is None:
            return
        if is_minimized(self.hwnd):  # a minimized window draws nothing to capture
            self._clear_preview()
            self.set_preview_msg("窗口已最小化，开始录制时会自动还原")
            return
        if self.preview_img is None:
            self.set_preview_msg("正在获取预览…")
        out = RUN_DIR / "preview.png"
        hwnd = self.hwnd

        def work():
            code, text = run_tool(["-m", "ui.capture_tool", "snapshot", *target_args(hwnd), "--out", str(out)],
                                  timeout=30)
            self.after(0, lambda: self._preview_done(code, text, out, hwnd))

        threading.Thread(target=work, daemon=True).start()

    def _preview_done(self, code, text, out, hwnd):
        if not self.winfo_exists():
            return
        if hwnd != self.hwnd:
            return
        if code != 0 or not out.exists():
            self._clear_preview()
            self.set_preview_msg("无法获取预览（窗口最小化了？）")
            return
        img = Image.open(out).convert("RGB")
        self.preview_img = img
        self.preview_size = img.size
        self._render_preview()

    def _render_preview(self):
        if self.preview_img is None:
            return
        img = self.preview_img.copy()
        if self.crop:
            x, y, w, h = self.crop
            shade = Image.new("RGBA", img.size, (0, 0, 0, 150))
            ImageDraw.Draw(shade).rectangle((x, y, x + w - 1, y + h - 1), fill=(0, 0, 0, 0))
            img = Image.alpha_composite(img.convert("RGBA"), shade)
            ImageDraw.Draw(img).rectangle((x, y, x + w - 1, y + h - 1), outline=(76, 141, 255, 255),
                                          width=max(2, img.size[0] // 300))
        box_w, box_h = 560, 300
        scale = min(box_w / img.size[0], box_h / img.size[1])
        size = (max(1, int(img.size[0] * scale)), max(1, int(img.size[1] * scale)))
        # Keep the previous image alive: the label still points at it until it is reconfigured.
        self._preview_imgs = (getattr(self, "_preview_imgs", ()) + (ctk.CTkImage(img, img, size=size),))[-2:]
        self.preview.configure(image=self._preview_imgs[-1], text="")

    def on_region_mode(self, value):
        if value == tr("整个窗口"):
            self._close_picker()  # a box selector that is still open is no longer wanted
            self.crop = None
            self._store_crop()
        elif not self.crop:
            self.pick_region()
        self._update_region_label()
        self._render_preview()

    def _close_picker(self):
        proc, self.pick_proc = self.pick_proc, None
        if proc is not None and proc.poll() is None:
            proc.terminate()
        self.pick_btn.configure(state="normal")
        refresh_text(self.pick_btn)

    def pick_region(self):
        if self.hwnd is None:
            self.log_line(tr("先选择一个窗口"))
            return
        if self.pick_proc is not None and self.pick_proc.poll() is None:
            return  # already open
        self.pick_btn.configure(state="disabled")
        args = [sys.executable, "-m", "ui.capture_tool", "select", *target_args(self.hwnd)]
        if self.crop:
            args += ["--crop", ",".join(str(v) for v in self.crop)]
        proc = subprocess.Popen(args, cwd=ROOT, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
                                encoding="utf-8", errors="replace", creationflags=NO_WINDOW,
                                env=dict(os.environ, PYTHONIOENCODING="utf-8"))
        self.pick_proc = proc
        refresh_text(self.pick_btn)

        def work():
            text = proc.communicate()[0] or ""
            self.after(0, lambda: self._pick_done(proc, proc.returncode, text))

        threading.Thread(target=work, daemon=True).start()

    def _pick_done(self, proc, code, text):
        if proc is not self.pick_proc:
            return  # closed on purpose (switched back to the whole window)
        self.pick_proc = None
        self.pick_btn.configure(state="normal")
        refresh_text(self.pick_btn)
        result = None
        for line in text.splitlines()[::-1]:
            if line.startswith("{"):
                try:
                    result = json.loads(line)
                except ValueError:
                    pass
                break
        if not result or "error" in result:
            self.log_line(tr("框选失败: {err}").format(err=(result or {}).get("error") or text.strip()[-300:]))
            return
        self.crop = tuple(result["crop"]) if result.get("crop") else None
        self.region_mode.set(tr("自定义区域") if self.crop else tr("整个窗口"))
        self._store_crop()
        self._update_region_label()
        self.load_preview()

    def _store_crop(self):
        crops = self.prefs.setdefault("crops", {})
        if self.window_title:
            if self.crop:
                crops[self.window_title] = list(self.crop)
            else:
                crops.pop(self.window_title, None)
        save_prefs(self.prefs)

    def _update_region_label(self):
        if self.crop:
            x, y, w, h = self.crop
            self.region_label.configure(text=f"x={x} y={y}   {w} × {h} px")
        else:
            self.region_label.configure(text="")

    # --- recording --------------------------------------------------------
    def toggle(self):
        if self.proc is None:
            self.start()
        else:
            self.stop()

    def start(self, from_hotkey=False):
        """Records right away. from_hotkey: the start key was pressed in the game (already in front).
        From the Start button the recorded window is brought to the front first."""
        if self.hwnd is None:
            self.log_line(tr("先选择要录制的窗口"))
            return
        try:
            params = read_base_params()
        except Exception as e:
            self.log_line(tr("读取 params.yaml 失败: {e}").format(e=e))
            return
        screen = params.setdefault("screen", {})
        monitor = monitor_of(self.hwnd)
        screen.update({"window_hwnd": None if monitor else int(self.hwnd), "monitor": monitor,
                       "window_title": "", "select_region": False,
                       "crop": list(self.crop) if self.crop else None, "fps": int(self.fps.get()),
                       "cursor_capture": bool(self.cursor.get())})
        params.setdefault("recording", {})["encoder"] = ENCODERS[self.encoder.get()]
        params.setdefault("watchdog", {})["heartbeat_interval_s"] = 1
        inp = params.setdefault("input", {})
        inp["stop_key"] = STOP_KEYS[self.stop_key.get()]
        inp["start_key"] = ""  # never armed: the app's own hotkey already starts a recording from the game
        inp["backend"] = INPUT_BACKENDS[self.backend.get()]
        inp["drop_key_repeat"] = not bool(self.keep_repeat.get())
        rec = params.setdefault("recording", {})
        rec["quality"] = self._quality_value()
        minutes = int(self.segment.get())
        rec["segment_frames"] = int(self.fps.get()) * 60 * minutes
        rec["segment_seconds"] = 60 * minutes
        params.setdefault("path", {})["data_root"] = str(self._data_root())
        RUN_DIR.mkdir(parents=True, exist_ok=True)
        run_params = RUN_DIR / "params_run.yaml"
        with run_params.open("w", encoding="utf-8") as f:
            yaml.safe_dump(params, f, allow_unicode=True, sort_keys=False)
        try:
            self.stop_file.unlink()
        except FileNotFoundError:
            pass

        # MILLICAP_STATS_STDOUT: the recorder prints its live stats as "[stats] {...}" lines, so the
        # app never opens heartbeat.json (that would block its atomic replace on Windows).
        env = dict(os.environ, PYTHONIOENCODING="utf-8", MILLICAP_STATS_STDOUT="1")
        if not from_hotkey:
            bring_to_front(self.hwnd)  # before the recorder starts, so a minimized window is restored first
        self.proc = subprocess.Popen(
            [sys.executable, "-u", "main.py", "--params", str(run_params), "--stop-file", str(self.stop_file)],
            cwd=ROOT, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL, text=True,
            encoding="utf-8", errors="replace", creationflags=NO_WINDOW, env=env)
        threading.Thread(target=self._read_output, args=(self.proc,), daemon=True).start()
        self.session_dir = None
        self.live_stats = {}
        self.counters = {}
        self.cancelled = False
        for t in self.tiles.values():
            t.set("—")
        self.log.configure(state="normal")
        self.log.delete("1.0", "end")
        self.log.configure(state="disabled")
        self.log_line(tr("开始录制: {title}").format(title=self.window_title))
        if inp["start_key"]:
            # Armed: main.py prints "Recording started" when the start key is pressed.
            self.started_at = None
            key = self.start_key.get()
            self.set_status(lambda: tr("等待 {key} 开始").format(key=key), AMBER)
            self.set_button(lambda: tr("取消（{key}）").format(key=self.stop_key.get()))
            self.start_btn.configure(fg_color=AMBER, hover_color=AMBER)
        else:
            self._recording_started()
        for w in self._locked_while_recording():
            w.configure(state="disabled")

    def _recording_started(self):
        self.started_at = time.perf_counter()
        self.set_status(lambda: tr("录制中"), RED)
        self.set_button(lambda: tr("停止录制（{key}）").format(key=self.stop_key.get()))
        self.start_btn.configure(fg_color=RED, hover_color=RED_HOVER)

    def stop(self):
        if self.proc is None:
            return
        self.stop_file.parent.mkdir(parents=True, exist_ok=True)
        self.stop_file.write_text("stop", encoding="utf-8")
        self.set_status(lambda: tr("正在停止…"), AMBER)
        self.start_btn.configure(state="disabled")
        self.set_button(lambda: tr("正在保存…"))

    def _read_output(self, proc):
        for line in proc.stdout:
            self.lines.put(line)
        proc.wait()
        self.lines.put(None)

    def _poll(self):
        if not self.winfo_exists():  # the page was rebuilt (language switch)
            return
        try:
            while True:
                line = self.lines.get_nowait()
                if line is None:
                    self._finished()
                    break
                if line.startswith("[stats] "):
                    try:
                        self.live_stats = json.loads(line[len("[stats] "):])
                    except ValueError:
                        pass
                    continue
                if line.startswith("Recording started"):
                    self._recording_started()
                elif line.startswith("Recording cancelled before start"):
                    self.cancelled = True
                if line.startswith("Session: "):
                    self.session_dir = Path(line[len("Session: "):].strip())
                    if not self.session_dir.is_absolute():
                        self.session_dir = ROOT / self.session_dir
                self.log_line(line)
        except queue.Empty:
            pass
        if self.hotkey_pressed.is_set():
            self.hotkey_pressed.clear()
            if self.proc is None:  # while recording, the recorder handles its own keys
                self.start(from_hotkey=True)
        if self.proc is not None:
            self._update_stats()
        try:
            free = shutil.disk_usage(self._data_root().anchor or str(ROOT)).free / 1e9
            self.tiles["disk"].set(f"{free:.0f} GB")
        except Exception:
            pass
        self.after(250, self._poll)

    def _update_stats(self):
        if self.started_at is not None:
            self.tiles["time"].set(fmt_duration(time.perf_counter() - self.started_at))
        sd = self.session_dir
        if sd is None:
            return
        hb = self.live_stats
        if hb:
            self.tiles["frames"].set(f"{hb.get('frames_written', 0):,}")
            self.tiles["fps"].set(f"{hb.get('recent_fps', hb.get('actual_fps', 0)):.1f}")
        for key, name in (("mouse", "mouse_log.jsonl"), ("keys", "keyboard_log.jsonl")):
            c = self.counters.get(key)
            if c is None:
                c = self.counters[key] = LineCounter(sd / "input" / name)
            self.tiles[key].set(f"{c.update():,}")

    def _finished(self):
        code = self.proc.returncode if self.proc else None
        self.proc = None
        self.started_at = None
        self.start_btn.configure(state="normal", fg_color=GREEN, hover_color=GREEN_HOVER)
        self.set_button(lambda: tr("开始录制"))
        for w in self._locked_while_recording():
            w.configure(state="normal")
        self._apply_backend_availability()  # unlocking enabled every choice again
        self._apply_encoder_availability()
        summary = None
        if self.session_dir is not None:
            try:
                summary = json.loads((self.session_dir / "session_summary.json").read_text(encoding="utf-8"))
            except Exception:
                pass
        if self.cancelled:
            self.set_status(lambda: tr("已取消"), GREEN)
            self.log_line(tr("未按开始键，已取消，没有保存任何内容"))
        elif summary:
            self.tiles["frames"].set(f"{summary.get('frames_written', 0):,}")
            self.tiles["mouse"].set(f"{summary.get('mouse_events', 0):,}")
            self.tiles["keys"].set(f"{summary.get('keyboard_events', 0):,}")
            self.tiles["time"].set(fmt_duration(summary.get("duration_s", 0)))
            reason = summary.get("stop_reason")
            ok = reason in OK_REASONS
            self.set_status(lambda: tr("已保存") if ok else tr("已停止: {label}").format(label=stop_reason_text(reason)),
                            GREEN if ok else AMBER)
            self.log_line(tr("录制结束（{label}），已保存到 {path}").format(label=stop_reason_text(reason),
                                                                     path=self.session_dir))
        else:
            self.set_status(lambda: tr("录制进程退出 (code {code})").format(code=code), RED)
        self.app.sessions.refresh()


class SessionsPage(ctk.CTkFrame):
    def __init__(self, master, app):
        super().__init__(master, fg_color="transparent")
        self.app = app
        self.busy = False
        header = ctk.CTkFrame(self, fg_color="transparent")
        header.pack(fill="x", pady=(0, 14))
        label(header, "会话", font=font(26, "bold"), text_color=TEXT, width=160, anchor="w").pack(side="left")
        bind_text(ctk.CTkButton(header, text="", width=90, font=font(13), fg_color=CARD_HI, hover_color=BORDER,
                                command=self.refresh), lambda: tr("刷新")).pack(side="right")
        bind_text(ctk.CTkButton(header, text="", width=120, font=font(13), fg_color=CARD_HI, hover_color=BORDER,
                                command=lambda: os.startfile(self._data_dir())),
                  lambda: tr("录制文件夹")).pack(side="right", padx=10)
        bind_text(ctk.CTkButton(header, text="", width=120, font=font(13), fg_color=CARD_HI, hover_color=BORDER,
                                command=self.open_exports), lambda: tr("导出文件夹")).pack(side="right")
        bind_text(ctk.CTkButton(header, text="", width=90, font=font(13), fg_color=CARD_HI, hover_color=BORDER,
                                command=lambda: CalibrationDialog(self, self.app)),
                  lambda: tr("校准")).pack(side="right", padx=10)
        self.list = ctk.CTkScrollableFrame(self, fg_color="transparent")
        self.list.pack(fill="both", expand=True)
        out = Card(self, "输出")
        out.pack(fill="x", pady=(14, 0))
        self.output = ctk.CTkTextbox(out, height=150, font=ctk.CTkFont(family="Consolas", size=12), fg_color=BG,
                                     text_color=MUTED, corner_radius=10)
        self.output.pack(fill="x", padx=18, pady=(0, 16))
        self.refresh()

    def _data_dir(self):
        root = data_root(self.app.prefs)
        root.mkdir(parents=True, exist_ok=True)
        return root

    def refresh(self):
        for w in self.list.winfo_children():
            w.destroy()
        sessions = session_dirs(self._data_dir())[::-1]  # newest first, all games
        if not sessions:
            ctk.CTkLabel(self.list, text=tr("还没有录制。去「录制」页开始第一段吧。"), font=font(14),
                         text_color=MUTED).pack(pady=40)
        for sd in sessions:
            self._row(sd)

    def _row(self, sd: Path):
        summary, meta = {}, {}
        try:
            summary = json.loads((sd / "session_summary.json").read_text(encoding="utf-8"))
        except Exception:
            pass
        try:
            meta = yaml.safe_load((sd / "session_meta.yaml").read_text(encoding="utf-8")) or {}
        except Exception:
            pass
        row = ctk.CTkFrame(self.list, fg_color=CARD, corner_radius=12, border_width=1, border_color=BORDER)
        row.pack(fill="x", pady=6, padx=2)
        # Two lines so nothing is squeezed: [date + status badge] on top, then the details (wrapped,
        # never cut) and the buttons below them, right-aligned.
        row.grid_columnconfigure(0, weight=1)
        try:
            # session_YYYYMMDD_HHMMSS (a few test builds appended the window title)
            when = datetime.strptime(sd.name[:22], "session_%Y%m%d_%H%M%S").strftime("%Y-%m-%d  %H:%M:%S")
        except ValueError:
            when = sd.name
        top = ctk.CTkFrame(row, fg_color="transparent")
        top.grid(row=0, column=0, columnspan=2, sticky="ew", padx=16, pady=(12, 0))
        ctk.CTkLabel(top, text=when, font=font(15, "bold"), text_color=TEXT, anchor="w").pack(side="left")
        reason = summary.get("stop_reason")
        ok = reason in OK_REASONS
        badge = ctk.CTkLabel(top, text=" " + stop_reason_text(reason) + " ", font=font(11, "bold"),
                             text_color=GREEN if ok else AMBER, fg_color=CARD_HI, corner_radius=8)
        badge.pack(side="left", padx=10)
        if reason and (":" in str(reason) or str(reason).split(":", 1)[0] not in STOP_REASONS):
            Tooltip(badge, str(reason))  # the full reason, e.g. the OS error message

        info = ctk.CTkFrame(row, fg_color="transparent")
        info.grid(row=1, column=0, sticky="ew", padx=16, pady=(2, 12))
        title = (meta.get("window_title") or "").strip()
        wrapped = []
        if title:
            lbl = ctk.CTkLabel(info, text=title, font=font(12), text_color=MUTED, anchor="w", justify="left")
            lbl.pack(anchor="w", fill="x")
            wrapped.append(lbl)
        if summary:
            crop = meta.get("crop")
            size = f"{crop[2]}×{crop[3]}" if crop else f"{meta.get('screen_width')}×{meta.get('screen_height')}"
            details = (f"{fmt_duration(summary.get('duration_s', 0))}   ·   {tr('{n:,} 帧').format(n=summary.get('frames_written', 0))}   ·   "
                       f"{size}   ·   {tr('鼠标 {m:,}   键盘 {k:,}').format(m=summary.get('mouse_events', 0), k=summary.get('keyboard_events', 0))}"
                       f"   ·   {dir_size_mb(sd):.0f} MB")
        else:
            details = tr("未完成或正在录制")
        lbl = ctk.CTkLabel(info, text=details, font=font(12), text_color=MUTED, anchor="w", justify="left")
        lbl.pack(anchor="w", fill="x", pady=(2, 0))
        wrapped.append(lbl)

        def rewrap(_e=None):
            width = max(120, info.winfo_width() - 4)
            for widget in wrapped:
                widget.configure(wraplength=width)

        info.bind("<Configure>", rewrap, add="+")

        btns = ctk.CTkFrame(row, fg_color="transparent")
        btns.grid(row=1, column=1, sticky="se", padx=14, pady=(0, 12))
        for text, cmd in ((tr("校验"), lambda: self.validate(sd)), (tr("打包"), lambda: self.pack(sd)),
                          (tr("导出"), lambda: self.export(sd)), (tr("打开"), lambda: os.startfile(sd)),
                          (tr("删除"), lambda: self.delete(sd))):
            primary = text == tr("导出")
            danger = text == tr("删除")
            ctk.CTkButton(btns, text=text, width=110 if primary else 72, height=32, font=font(12),
                          fg_color=ACCENT if primary else CARD_HI,
                          hover_color=ACCENT_HOVER if primary else BORDER,
                          text_color=RED if danger else None, command=cmd).pack(side="left", padx=3)

    def delete(self, sd: Path):
        rec = self.app.record
        if rec.proc is not None and (rec.session_dir is None or Path(rec.session_dir).resolve() == sd.resolve()):
            self._say(tr("正在录制，不能删除这个会话"))
            return
        from tkinter import messagebox
        derived = [p for p in self._derived(sd) if p.exists()]
        mb = dir_size_mb(sd) + sum(dir_size_mb(p) for p in derived)
        extra = ("\n\n" + tr("连同它的导出/打包：") + "\n" + "\n".join(str(p) for p in derived)) if derived else ""
        if not messagebox.askyesno(tr("删除"), tr("把 {name}（{mb:.0f} MB）移到回收站？").format(
                name=sd.name, mb=mb) + extra, icon="warning", parent=self):
            return
        for path in [sd] + derived:
            try:
                move_to_trash(path)
            except Exception as e:
                self._say(tr("删除失败: {err}").format(err=f"{path}: {e}"))
                continue
            self._say(tr("已移到回收站: {name}").format(name=path))
        self.refresh()

    def _derived(self, sd: Path):
        """Folders made from a session: its exports (now and in the old repo-level exports/) and its pack."""
        root = self._data_dir()
        rel = sd.parent.relative_to(root) if sd.parent != root and root in sd.parents else Path()
        return [root / "exports" / sd.name, ROOT / "exports" / sd.name, root / "packed" / rel / sd.name]

    def _say(self, text):
        self.output.insert("end", text.rstrip() + "\n")
        self.output.see("end")

    def open_exports(self):
        out = self._data_dir() / "exports"
        out.mkdir(parents=True, exist_ok=True)
        os.startfile(out)

    def _run(self, title, args, on_done=None, clear=True):
        if self.busy:
            self._say(tr("请等待当前任务完成"))
            return False
        self.busy = True
        if clear:
            self.output.delete("1.0", "end")
        else:
            self._say("")
        self._say(f"{title} …")

        def work():
            code, text = run_tool(args)
            self.after(0, lambda: (self._done(title, code, text), on_done and on_done(code)))

        threading.Thread(target=work, daemon=True).start()
        return True

    def _done(self, title, code, text):
        self.busy = False
        lines = [l for l in text.splitlines() if l.strip()]
        passed = sum(l.startswith("[PASS]") for l in lines)
        warned = sum(l.startswith("[WARN]") for l in lines)
        failed = sum(l.startswith("[FAIL]") for l in lines)
        for l in lines[-60:]:
            self._say(l)
        if passed or failed:  # a check report (validation); other tools only print the odd [WARN]
            self._say("\n" + tr("{title}: 通过 {p}   警告 {w}   失败 {f}").format(title=title, p=passed, w=warned, f=failed))
        else:
            self._say(f"\n{title}: " + (tr("完成") if code == 0 else tr("失败 (code {code})").format(code=code)))

    def validate(self, sd: Path):
        self._run(tr("校验 {name}").format(name=sd.name), ["-m", "tools.validate_session", "--session", str(sd)])

    def pack(self, sd: Path):
        root = self._data_dir()
        rel = sd.parent.relative_to(root) if sd.parent != root else Path()  # keep the game folder
        out = root / "packed" / rel
        self._run(tr("打包 {name} → packed/{name}").format(name=(rel / sd.name).as_posix()),
                  ["-m", "tools.pack_session", str(sd), "--out", str(out)])

    def export(self, sd: Path):
        if self.busy:
            self._say(tr("请等待当前任务完成"))
            return
        # Never calibrated on this computer: offer it once per run (the export still works without it).
        if not getattr(self, "_asked_calib", False) and not any((ROOT / "calibration").glob("calibration_report*.json")):
            self._asked_calib = True
            from tkinter import messagebox
            if messagebox.askyesno(tr("校准"), tr("还没有校准报告。现在去校准吗？\n\n选「否」会按显示器刷新率估算偏移，继续导出。"),
                                   parent=self):
                CalibrationDialog(self, self.app)
                return
        ExportDialog(self, sd, self.app.prefs, self._start_export)

    def _start_export(self, sd: Path, extra_args):
        out = self._data_dir() / "exports" / sd.name  # next to the recordings, wherever they are
        out.mkdir(parents=True, exist_ok=True)
        def done(code):
            if code == 0:
                self._say(tr("已导出到 {path}").format(path=out))
                # Check right away that no event was lost, duplicated or put in the wrong window (L1).
                self._run(tr("校验导出 {name}").format(name=sd.name),
                          ["-m", "tools.validate_session", "--session", str(sd), "--export", str(out), "--export-only"],
                          clear=False)

        self._run(tr("导出 {name} → exports/{name}").format(name=sd.name),
                  ["-m", "tools.export", "--session", str(sd), "--out", str(out), "--window", "next"] + extra_args,
                  on_done=done)


def _is_calibration_recording(sd: Path) -> bool:
    """A recording of the calibration window (its title is in session_meta.yaml)."""
    try:
        meta = yaml.safe_load((sd / "session_meta.yaml").read_text(encoding="utf-8")) or {}
    except Exception:
        return False
    return "MilliCap Calibration" in str(meta.get("window_title") or "")


def _calib_log_span(path: Path):
    """(first, last) QPC ns of a calibration log, or None (header time to the last row's time)."""
    try:
        with open(path, "rb") as f:
            first = json.loads(f.readline())
            f.seek(0, 2)
            f.seek(max(0, f.tell() - 8192))
            tail = f.read().decode("utf-8", "replace").splitlines()[1:]
        t0 = int(first.get("t_ns") or first.get("t_flip_ns") or 0)
        for line in reversed(tail):
            try:
                r = json.loads(line)
            except ValueError:
                continue
            t1 = int(r.get("t_flip_ns") or r.get("qpc_after_ns") or r.get("t_ns") or 0)
            if t0 and t1 > t0:
                return t0, t1
    except Exception:
        pass
    return None


def _session_span(sd: Path):
    """(start, end) QPC ns of a recording, from session_t0_ns and the summary's duration, or None."""
    try:
        meta = yaml.safe_load((sd / "session_meta.yaml").read_text(encoding="utf-8")) or {}
        summary = json.loads((sd / "session_summary.json").read_text(encoding="utf-8"))
        t0 = int(meta["session_t0_ns"])
        return t0, t0 + int(float(summary.get("duration_s", 0)) * 1e9)
    except Exception:
        return None


class CalibrationDialog(ctk.CTkToplevel):
    """Guided calibration: open the calibration window, record it, analyze (tools/calibration).
    The report becomes the default calibration report of the export dialog."""

    def __init__(self, page, app):
        super().__init__(page, fg_color=CARD)
        self.page, self.app = page, app
        # Kept on the page, so closing and reopening this dialog still knows the running window and its log.
        self.proc, self.log_path = getattr(page, "_calib", (None, None))
        self.title(tr("校准"))
        self.geometry("520x560")
        self.resizable(False, False)
        self.transient(page.winfo_toplevel())
        body = ctk.CTkFrame(self, fg_color="transparent")
        body.pack(fill="both", expand=True, padx=22, pady=18)

        def text(key, fnt=None, color=MUTED):
            return label(body, key, font=fnt or font(12), text_color=color, wraplength=470, justify="left",
                         anchor="w")

        text("测出这台电脑上输入和画面之间固定差几毫秒，导出时用它对齐。换显示器或刷新率后做一次即可。").pack(anchor="w", fill="x")
        text("1. 打开校准窗口", font(14, "bold"), TEXT).pack(anchor="w", pady=(16, 4))
        bind_text(ctk.CTkButton(body, text="", width=200, height=34, font=font(13), fg_color=ACCENT,
                                hover_color=ACCENT_HOVER, command=self.open_app),
                  lambda: tr("打开校准窗口")).pack(anchor="w")
        text("2. 录制它", font(14, "bold"), TEXT).pack(anchor="w", pady=(16, 4))
        text("回到「录制」页，选择「MilliCap Calibration」窗口，按 F3 开始。在校准窗口里点鼠标、按键（不要按住），"
             "1–3 分钟后按 F4 停止，再按 ESC 关闭校准窗口。").pack(anchor="w", fill="x")
        text("3. 分析", font(14, "bold"), TEXT).pack(anchor="w", pady=(16, 4))
        bind_text(ctk.CTkButton(body, text="", width=200, height=34, font=font(13), fg_color=ACCENT,
                                hover_color=ACCENT_HOVER, command=self.analyze),
                  lambda: tr("分析最新的录制")).pack(anchor="w")
        self.status = ctk.CTkLabel(body, text="", font=font(13), text_color=TEXT, wraplength=470, justify="left",
                                   anchor="w")
        self.status.pack(anchor="w", fill="x", pady=(14, 0))
        # Shown after a successful analysis: the report is kept in calibration/, the rest is only needed
        # to analyze again, so it can go to the Recycle Bin.
        self.cleanup_btn = bind_text(ctk.CTkButton(body, text="", width=260, height=32, font=font(12),
                                                   fg_color=CARD_HI, hover_color=BORDER, command=self.cleanup),
                                     lambda: tr("清理日志和录像（保留报告）"))
        self._analyzed = None  # (calib log, calibration session) of the last successful analysis
        bind_text(ctk.CTkButton(self, text="", width=110, height=36, font=font(13), fg_color=CARD_HI,
                                hover_color=BORDER, command=self.destroy),
                  lambda: tr("关闭")).pack(side="bottom", anchor="e", padx=22, pady=(0, 18))

    def _set(self, msg, color=TEXT):
        self.status.configure(text=msg, text_color=color)

    def cleanup(self):
        if not self._analyzed:
            return
        log, sd = self._analyzed
        failed = []
        for path in (log, sd):
            try:
                if Path(path).exists():
                    move_to_trash(Path(path))
            except Exception as e:
                failed.append(f"{Path(path).name}: {e}")
        if self.log_path and Path(self.log_path) == Path(log):
            self.proc, self.log_path = None, None
            self.page._calib = (None, None)
        self._analyzed = None
        self.cleanup_btn.pack_forget()
        self.page.refresh()
        if failed:
            self._set(tr("清理失败: {err}").format(err="; ".join(failed)), RED)
        else:
            self._set(tr("已把校准日志和录像移到回收站，报告保留在 calibration/。"), GREEN)

    def open_app(self):
        import importlib.util

        if importlib.util.find_spec("pygame") is None:
            self._set(tr("需要先安装 pygame：pip install pygame"), AMBER)
            return
        if self.proc is not None and self.proc.poll() is None:
            self._set(tr("校准窗口已经打开了"))
            return
        out_dir = ROOT / "calibration"
        out_dir.mkdir(parents=True, exist_ok=True)
        self.log_path = out_dir / f"calib_log_{datetime.now():%Y%m%d_%H%M%S}.jsonl"
        self.proc = subprocess.Popen([sys.executable, "-m", "tools.calibration.calib_app", "--out", str(self.log_path)],
                                     cwd=ROOT, env=dict(os.environ, PYTHONIOENCODING="utf-8"))
        self.page._calib = (self.proc, self.log_path)
        self._set(tr("已打开，日志写到 {path}").format(path=self.log_path))

    def analyze(self):
        if self.proc is not None and self.proc.poll() is None:
            self._set(tr("校准窗口还开着（{name}）。切到它按 ESC 关闭后再分析，日志才会写完。").format(
                name=self.log_path.name if self.log_path else "?"), AMBER)
            return
        logs = sorted((ROOT / "calibration").glob("calib_log_*.jsonl"), key=lambda p: p.stat().st_mtime, reverse=True)
        if not logs:
            self._set(tr("没找到校准日志，请先做第 1、2 步"), AMBER)
            return
        # Pair a recording with the log by time: both are stamped with the same QPC clock, so the recording
        # must overlap the time the calibration window was running. Newest recording first.
        spans = [(lg, _calib_log_span(lg)) for lg in logs]
        sessions = sorted((sd for sd in session_dirs(self.page._data_dir())
                           if (sd / "session_summary.json").exists() and _is_calibration_recording(sd)),
                          key=lambda p: (p / "session_summary.json").stat().st_mtime, reverse=True)
        sd = log = None
        for cand in sessions:
            rs = _session_span(cand)
            best = max(((min(rs[1], ls[1]) - max(rs[0], ls[0]), lg) for lg, ls in spans if rs and ls),
                       default=(0, None), key=lambda x: x[0])
            if best[0] > 0:
                sd, log = cand, best[1]
                break
        if sd is None:
            self._set(tr("没找到和校准日志时间对得上的校准录制，请重新做第 1、2 步"), AMBER)
            return
        self._set(tr("正在分析 {name} + {log} …").format(name=sd.name, log=log.name))

        def done(code):
            if not self.winfo_exists():
                return
            report = sd / "calibration_report.json"
            if code != 0 or not report.exists():
                self._set(tr("分析失败，详情见会话页下方的输出"), RED)
                return
            try:
                r = json.loads(report.read_text(encoding="utf-8"))
            except Exception:
                r = {}
            off = r.get("recommended_offset_ms")
            res = (r.get("alignment_residual_ms") or {}).get("std")
            # analyze_calibration also stored a copy in calibration/, where the export finds it by itself;
            # clear a hand-picked report so the export goes back to that automatic choice.
            self.app.prefs.setdefault("export", {})["calibration"] = ""
            save_prefs(self.app.prefs)
            self._analyzed = (log, sd)
            self.cleanup_btn.pack(anchor="w", pady=(10, 0))
            self._set(tr("偏移 {off}，残差 σ {res}。已存到 calibration/，导出会自动使用。").format(
                off=f"{off:+.2f} ms" if isinstance(off, (int, float)) else "?",
                res=f"{res:.2f} ms" if isinstance(res, (int, float)) else "?"), GREEN)

        if not self.page._run(tr("分析校准 {name}").format(name=sd.name),
                              ["-m", "tools.calibration.analyze_calibration", "--session", str(sd),
                               "--calib-log", str(log)], on_done=done):
            self._set(tr("请等待当前任务完成"), AMBER)


class ExportDialog(ctk.CTkToplevel):
    """Export options (tools/export.py: frames + raw input events), remembered in settings.json."""

    def __init__(self, master, sd: Path, prefs, on_export):
        super().__init__(master, fg_color=CARD)
        self.sd, self.prefs, self.on_export = sd, prefs, on_export
        e = dict(prefs.get("export", {}))
        self.title(f"{tr('导出')} · {sd.name}")
        self.geometry("480x690")
        self.resizable(False, False)
        self.transient(master.winfo_toplevel())
        seg_kw = dict(font=font(13), selected_color=ACCENT, selected_hover_color=ACCENT_HOVER)
        body = ctk.CTkFrame(self, fg_color="transparent")
        body.pack(fill="both", expand=True, padx=22, pady=(18, 0))

        def field(label_key, widget, hint_key=None):
            label(body, label_key, font=font(13), text_color=MUTED).pack(anchor="w", pady=(10, 0))
            widget.pack(in_=body, fill="x", pady=(6, 0))
            if hint_key:
                label(body, hint_key, font=font(11), text_color=MUTED, wraplength=430, justify="left", width=430,
                      height=34, anchor="nw").pack(anchor="w", pady=(4, 0))
            return widget

        # Offset: auto (the calibration report if one is chosen, else the refresh-rate estimate) or a number.
        row = ctk.CTkFrame(body, fg_color="transparent")
        self.offset_mode = tseg(row, ["自动", "手动"], part_width=88, width=180, dynamic_resizing=False,
                                command=lambda _v: self._offset_state(), **seg_kw)
        self.offset_mode.pack(side="left")
        self.offset_ms = ctk.CTkEntry(row, width=90, font=font(13), placeholder_text="-6.6")
        self.offset_ms.pack(side="left", padx=10)
        label(row, "毫秒", font=font(12), text_color=MUTED).pack(side="left")
        field("动作时间偏移 (offset)", row, "自动：用下面的校准报告；没有就按显示器刷新率估算")
        self.offset_mode.set(tr(e.get("offset_mode") or "自动"))
        if e.get("offset_ms") is not None:
            self.offset_ms.insert(0, str(e["offset_ms"]))
        crow = ctk.CTkFrame(body, fg_color="transparent")
        self.calib = e.get("calibration") or ""
        if self.calib and not Path(self.calib).exists():
            self.calib = ""  # the chosen report was deleted: back to the automatic choice
        self.calib_label = ctk.CTkLabel(crow, text="", font=font(12), text_color=TEXT, anchor="w", width=300)
        self.calib_label.pack(side="left", fill="x", expand=True)
        bind_text(ctk.CTkButton(crow, text="", width=84, height=30, font=font(12), fg_color=CARD_HI,
                                hover_color=BORDER, command=self._pick_calibration),
                  lambda: tr("选择…")).pack(side="right")
        bind_text(ctk.CTkButton(crow, text="", width=64, height=30, font=font(12), fg_color=CARD_HI,
                                hover_color=BORDER, command=self._auto_calibration),
                  lambda: tr("自动")).pack(side="right", padx=6)
        field("校准报告 (calibration_report.json)", crow)
        bind_text(self.calib_label, lambda: Path(self.calib).name if self.calib else tr("自动：calibration/ 里匹配的报告"))

        self.images = bind_text(ctk.CTkSwitch(body, text="", font=font(13), progress_color=ACCENT),
                                lambda: tr("同时导出画面 (PNG)"))
        self.images.pack(anchor="w", pady=(14, 0))
        if e.get("images", False):
            self.images.select()
        # Presets in the list, or type any WxH (e.g. 256x144).
        self.size = field("图像尺寸", ctk.CTkComboBox(body, values=[tr(v) for v in EXPORT_SIZES], font=font(13),
                                                  dropdown_font=font(13), fg_color=CARD_HI, button_color=CARD_HI,
                                                  button_hover_color=BORDER, border_color=BORDER),
                          "从列表选，或直接输入 宽x高（例如 256x144）")
        _SEGS[self.size] = list(EXPORT_SIZES)  # translated choices, re-labelled on a language switch
        size = e.get("size", "280x150")
        self.size.set(tr(size) if size in EXPORT_SIZES else (size if parse_size(size) else "280x150"))
        self.drop_dups = bind_text(ctk.CTkSwitch(body, text="", font=font(13), progress_color=ACCENT),
                                   lambda: tr("去掉画面没变化的重复帧"))
        self.drop_dups.pack(anchor="w", pady=(10, 0))
        if e.get("drop_duplicates", False):
            self.drop_dups.select()
        # input/focus_log.jsonl: frames while another window was in front have actions the game never saw
        self.skip_unfocused = bind_text(ctk.CTkSwitch(body, text="", font=font(13), progress_color=ACCENT),
                                        lambda: tr("跳过录制窗口不在前台时的帧"))
        self.skip_unfocused.pack(anchor="w", pady=(10, 0))
        if e.get("skip_unfocused", True):
            self.skip_unfocused.select()

        btns = ctk.CTkFrame(self, fg_color="transparent")
        btns.pack(fill="x", side="bottom", padx=22, pady=18)
        bind_text(ctk.CTkButton(btns, text="", width=200, height=40, font=font(14, "bold"), fg_color=ACCENT,
                                hover_color=ACCENT_HOVER, command=self._ok), lambda: tr("导出")).pack(side="right")
        bind_text(ctk.CTkButton(btns, text="", width=110, height=40, font=font(13), fg_color=CARD_HI,
                                hover_color=BORDER, command=self.destroy),
                  lambda: tr("取消")).pack(side="right", padx=10)
        self._offset_state()
        self.after(50, self.grab_set)

    def _offset_state(self):
        manual = seg_key(self.offset_mode) == "手动"
        self.offset_ms.configure(state="normal" if manual else "disabled")

    def _auto_calibration(self):
        self.calib = ""
        refresh_text(self.calib_label)

    def _pick_calibration(self):
        from tkinter import filedialog

        path = filedialog.askopenfilename(parent=self, title="calibration_report.json",
                                          filetypes=[("JSON", "*.json")], initialdir=str(self.sd))
        if path:
            self.calib = path
            refresh_text(self.calib_label)

    def build_args(self):
        """Export arguments for the chosen options, or None if the manual offset is not a number."""
        mode = seg_key(self.offset_mode)
        args = []
        offset = None
        if mode == "手动":
            try:
                offset = float(self.offset_ms.get())
            except ValueError:
                return None, None
            args += ["--offset-ms", f"{offset:g}"]
        elif self.calib:
            args += ["--calibration", self.calib]
        typed = self.size.get().strip()
        size_key = next((v for v in EXPORT_SIZES if typed in (v, EN.get(v, v))), None) or parse_size(typed)
        if size_key is None:
            if self.images.get():
                return None, "size"
            size_key = "280x150"  # images off: the size is not used, keep a valid default
        if self.images.get():
            args += ["--images", "--size", "" if size_key == "原始尺寸" else size_key]
        if self.drop_dups.get():
            args.append("--drop-duplicates")
        args.append("--skip-unfocused" if self.skip_unfocused.get() else "--no-skip-unfocused")
        saved = {"offset_mode": mode, "offset_ms": offset, "calibration": self.calib,
                 "images": bool(self.images.get()), "size": size_key,
                 "drop_duplicates": bool(self.drop_dups.get()),
                 "skip_unfocused": bool(self.skip_unfocused.get())}
        return args, saved

    def _ok(self):
        args, saved = self.build_args()
        if args is None:
            (self.size if saved == "size" else self.offset_ms).configure(border_color=RED)
            return
        self.prefs["export"] = saved
        save_prefs(self.prefs)
        self.destroy()
        self.on_export(self.sd, args)


class App(ctk.CTk):
    def __init__(self):
        ctk.set_appearance_mode("dark")
        ctk.set_default_color_theme("blue")
        super().__init__(fg_color=BG)
        self.title(APP_TITLE)
        self.geometry("1280x860")
        self.minsize(1100, 760)
        self.prefs = load_prefs()
        set_language(self.prefs.get("language", "en"))
        RUN_DIR.mkdir(parents=True, exist_ok=True)
        self._build()
        self.protocol("WM_DELETE_WINDOW", self.on_close)

    def _build(self):
        """Creates every widget; their texts are registered, so a language switch updates them in place."""
        self.grid_columnconfigure(1, weight=1)
        self.grid_rowconfigure(0, weight=1)
        side = ctk.CTkFrame(self, fg_color=SIDEBAR, corner_radius=0, width=220)
        side.grid(row=0, column=0, sticky="nsw")
        side.grid_propagate(False)
        brand = ctk.CTkFrame(side, fg_color="transparent")
        brand.pack(fill="x", padx=22, pady=(26, 30))
        ctk.CTkLabel(brand, text="◉", font=font(26, "bold"), text_color=ACCENT).pack(side="left")
        names = ctk.CTkFrame(brand, fg_color="transparent")
        names.pack(side="left", padx=10)
        ctk.CTkLabel(names, text="MilliCap", font=font(18, "bold"), text_color=TEXT).pack(anchor="w")
        ctk.CTkLabel(names, text="Recorder", font=font(12), text_color=MUTED).pack(anchor="w")

        content = ctk.CTkFrame(self, fg_color="transparent")
        content.grid(row=0, column=1, sticky="nsew", padx=28, pady=24)
        content.grid_columnconfigure(0, weight=1)
        content.grid_rowconfigure(0, weight=1)
        self.record = RecordPage(content, self)
        self.sessions = SessionsPage(content, self)
        self.pages = {"录制": self.record, "会话": self.sessions}
        self.nav = {}
        for name, icon in (("录制", "●"), ("会话", "▤")):
            b = ctk.CTkButton(side, text="", anchor="w", height=42, corner_radius=10,
                              font=font(14), fg_color="transparent", text_color=MUTED, hover_color=CARD,
                              command=lambda n=name: self.show(n))
            bind_text(b, lambda n=name, i=icon: f"  {i}   {tr(n)}")
            b.pack(fill="x", padx=14, pady=3)
            self.nav[name] = b

        checks = ctk.CTkFrame(side, fg_color="transparent")
        checks.pack(side="bottom", fill="x", padx=22, pady=22)
        for check_key, ok in (("ffmpeg", shutil.which("ffmpeg") is not None),
                              ("WGC 截图", self._has("windows_capture")), ("Interception", interception_driver_ok())):
            bind_text(ctk.CTkLabel(checks, text="", font=font(12), text_color=GREEN if ok else RED),
                      lambda k=check_key, ok=ok: f"{'●' if ok else '○'}  {tr(k)}").pack(anchor="w", pady=1)
        lang_box = ctk.CTkFrame(side, fg_color="transparent")
        lang_box.pack(side="bottom", fill="x", padx=22, pady=(0, 6))
        label(lang_box, "语言", font=font(12), text_color=MUTED).pack(anchor="w", pady=(0, 4))
        self.lang_menu = ctk.CTkSegmentedButton(lang_box, values=list(LANGS.values()), font=font(12),
                                                command=self.on_language, selected_color=ACCENT,
                                                selected_hover_color=ACCENT_HOVER)
        self.lang_menu.pack(fill="x")
        self.lang_menu.set(LANGS[get_language()])
        self.show("录制")

    @staticmethod
    def _has(module):
        import importlib.util

        return importlib.util.find_spec(module) is not None

    def on_language(self, value):
        lang = next((k for k, v in LANGS.items() if v == value), "en")
        if lang == get_language():
            return
        # Texts change in place: nothing is rebuilt, so this works during a recording too.
        self.prefs["language"] = lang
        save_prefs(self.prefs)
        set_language(lang)
        # Freeze painting while every text changes, then show the result in one repaint:
        # otherwise each widget redraws on its own and the window visibly tears.
        frozen = self._lock_painting(True)
        try:
            retranslate()
            self.record.on_language_changed()
            self.sessions.refresh()  # session rows are cheap to redraw
            self.update_idletasks()
        finally:
            if frozen:
                self._lock_painting(False)

    def _lock_painting(self, lock: bool) -> bool:
        """LockWindowUpdate on this window and all its child windows (each Tk widget is one)."""
        if os.name != "nt":
            return False
        try:
            import ctypes

            user32 = ctypes.windll.user32
            if lock:
                return bool(user32.LockWindowUpdate(int(self.wm_frame(), 16)))
            user32.LockWindowUpdate(0)
            RDW = 0x0001 | 0x0004 | 0x0080 | 0x0100 | 0x0400  # INVALIDATE|ERASE|ALLCHILDREN|UPDATENOW|FRAME
            user32.RedrawWindow(int(self.wm_frame(), 16), None, None, RDW)
            return True
        except Exception:
            return False

    def show(self, name):
        for n, page in self.pages.items():
            page.grid_forget()
            self.nav[n].configure(fg_color="transparent", text_color=MUTED)
        self.pages[name].grid(row=0, column=0, sticky="nsew")
        self.nav[name].configure(fg_color=CARD, text_color=TEXT)

    def on_close(self):
        self.record._close_picker()
        if self.record.proc is not None:
            self.record.stop()  # let the recorder finish its files before the window goes
            self.after(500, self._wait_close)
            return
        self.destroy()

    def _wait_close(self):
        if self.record.proc is not None and self.record.proc.poll() is None:
            self.after(500, self._wait_close)
        else:
            self.destroy()


def main():
    os.chdir(ROOT)
    App().mainloop()


if __name__ == "__main__":
    main()
