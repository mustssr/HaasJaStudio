# -*- coding: utf-8 -*-
"""Haas 字幕工坊 · 原生 tkinter 自绘桌面界面（WinUI 3 暗色风格，不依赖 Qt / WebView2）

- 左列：上「文件」/ 下「日志」；右列：整高「设置」+ 底部「开始生成 / 进度条」
- 调用 haas_transcribe.py 的流程（ffmpeg + VAD + speech.cpp，自动读取 GPU/CPU 设备）
- 仅使用 Python 标准库 tkinter / ctypes / zlib，PyInstaller 打包体积小、启动快
"""
import base64
import ctypes
import json
import math
import os
import queue
import struct
import sys
import threading
import time
import traceback
import zlib
import tkinter as tk
import tkinter.font as tkfont
from tkinter import filedialog, messagebox

if getattr(sys, "frozen", False):
    # 外层启动壳会把运行时缓存到用户目录，模型/语音引擎等外置资源始终相对外层 exe
    BASE_DIR = os.environ.get("HAAS_RESOURCE_DIR") or os.path.dirname(os.path.abspath(sys.executable))
    RES_DIR = getattr(sys, "_MEIPASS", os.path.dirname(os.path.abspath(sys.executable)))
else:
    BASE_DIR = os.path.dirname(os.path.abspath(__file__))
    RES_DIR = BASE_DIR
if not getattr(sys, "frozen", False) and BASE_DIR not in sys.path:
    sys.path.insert(0, BASE_DIR)

import haas_transcribe as ht  # noqa: E402
from haas_i18n import T  # noqa: E402

APP_VERSION = "v1.0"
MASK_HARDWARE = False  # --mask-hardware：隐藏真实显卡/CPU 型号，用于截图与演示
WINDOW_TITLE = T("Haas 字幕工坊 · Haas-ja-v1.5 本地字幕 / 歌词生成",
                 "Haas Subtitle Studio · Haas-ja-v1.5 Local Subtitle / Lyrics Generator")
ICON_PATH = os.path.join(RES_DIR, "gui", "assets", "icon.ico")
ASSET_DIR = os.path.join(RES_DIR, "gui", "assets")

VIDEO_EXTS = {"mp4", "mkv", "avi", "mov", "webm", "flv", "wmv", "ts", "m4v"}

VAD_ITEMS = [
    ("whisper", "Whisper-VAD ASMR (TransWithAI ONNX)"),
    ("energy", T("能量切段（最快，无需模型）", "Energy split (fastest, no model)")),
    ("silero", "Silero-VAD (v6.3)"),
    ("none", T("不切段（整段识别，≤30s）", "No split (whole clip, ≤30s)")),
]
VAD_HINTS = {
    "whisper": T("Whisper-base 语音检测模型找发声区间后合并切段；对低语/耳语/ASMR/歌曲更准",
                 "Uses a Whisper-base speech detector to find voiced regions and merge them into segments; more accurate for whispers, ASMR and songs"),
    "energy": T("在目标秒数附近取能量最低点直接切开；最快，适合纯语音长音频",
                "Splits at the lowest-energy point near the target duration; fastest, good for long speech-only audio"),
    "silero": T("Silero-VAD v6.3（speech.cpp 加载模型）检测语音区间后合并",
                "Detects voiced regions with Silero-VAD v6.3 (loaded by speech.cpp) and merges them"),
    "none": T("整段一次性识别，仅建议 30 秒以内的短音频",
              "Recognizes the whole clip in one pass; recommended only for clips under 30 seconds"),
}
# 默认值来自同目录 vad_config.toml（haas_transcribe.reload_defaults 负责读取与校验）
LEGACY_CHUNK_SEC = 20

# ---------------------------------------------------------------- 配色（对应原 Qt QSS）
BG = "#1C1C1C"
CARD = "#2A2A2A"
BORDER = "#3A3A3A"
HLINE = "#3D3D3D"
TEXT = "#F3F3F3"
TEXT2 = "#C5C5C5"
MUTED = "#9A9A9A"
HINT = "#7F7F7F"
ACCENT = "#60CDFF"
ACCENT_HOVER = "#7AD7FF"
ACCENT_PRESS = "#4AB8EA"
ACCENT_FG = "#00263D"
FIELD_BG = "#1F1F1F"
FIELD_BORDER = "#4A4A4A"
FIELD_HOVER = "#636363"

# ---------------------------------------------------------------- 全局状态
EVENTS = queue.Queue()
_DROP_PATHS = []
_DROP_LOCK = threading.Lock()
HISTORY = []
HISTORY_LOCK = threading.Lock()
_RUNNING = False
_TESTING = False
_SINGLE_MUTEX = None


def _classify(msg):
    if msg.startswith(("[错误]", "[Error]", "[Err]")) or "错误" in msg[:10] or "failed" in msg[:24].lower():
        return "err"
    if msg.startswith(("[警告]", "[Warning]", "[Warn]")) or "回退" in msg or "跳过" in msg or msg.startswith(("Fallback", "Skipped")):
        return "warn"
    if msg.startswith(("完成", "全部完成", "字幕/歌词")) or msg.startswith(("Done", "All done", "Subtitle", "Progress:")):
        return "ok"
    return ""


def _hook_log(msg, logfile=None):
    with HISTORY_LOCK:
        HISTORY.append(msg)
        if len(HISTORY) > 2000:
            del HISTORY[:500]
    EVENTS.put(("log", msg, _classify(msg)))
    try:
        print(msg, flush=True)
    except Exception:
        pass


def get_system_dpi():
    try:
        dpi = int(ctypes.windll.user32.GetDpiForSystem())
        if dpi > 0:
            return dpi
    except Exception:
        pass
    try:
        hdc = ctypes.windll.user32.GetDC(0)
        dpi = int(ctypes.windll.gdi32.GetDeviceCaps(hdc, 88))
        ctypes.windll.user32.ReleaseDC(0, hdc)
        if dpi > 0:
            return dpi
    except Exception:
        pass
    return 96


def acquire_single_instance():
    """只允许一个实例；已有窗口则激活它并返回 False"""
    global _SINGLE_MUTEX
    if os.name != "nt":
        return True
    try:
        from ctypes import wintypes
        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        k32.CreateMutexW.restype = wintypes.HANDLE
        k32.CreateMutexW.argtypes = (ctypes.c_void_p, ctypes.c_bool, wintypes.LPCWSTR)
        h = k32.CreateMutexW(None, False, "Local\\HaasSubtitleStudio_SingleInstance_v1")
        err = ctypes.get_last_error()
        if not h:
            return True
        if err == 183:  # ERROR_ALREADY_EXISTS
            u = ctypes.windll.user32
            u.FindWindowW.restype = ctypes.c_void_p
            u.FindWindowW.argtypes = [ctypes.c_wchar_p, ctypes.c_wchar_p]
            u.ShowWindow.argtypes = [ctypes.c_void_p, ctypes.c_int]
            u.SetForegroundWindow.argtypes = [ctypes.c_void_p]
            for _ in range(80):
                hwnd = u.FindWindowW(None, WINDOW_TITLE)
                if hwnd:
                    u.ShowWindow(hwnd, 9)  # SW_RESTORE
                    u.SetForegroundWindow(hwnd)
                    break
                time.sleep(0.1)
            return False
        _SINGLE_MUTEX = h
        return True
    except Exception:
        return True


def _png_rgba(width, height, rows):
    """把 RGBA 像素行编码成 PNG 字节（仅标准库，供 Tk PhotoImage 直接加载）。"""
    raw = bytearray()
    for row in rows:
        raw.append(0)
        for r, g, b, a in row:
            raw.extend((r, g, b, a))

    def chunk(tag, data):
        return (struct.pack(">I", len(data)) + tag + data
                + struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF))

    return (b"\x89PNG\r\n\x1a\n"
            + chunk(b"IHDR", struct.pack(">IIBBBBB", width, height, 8, 6, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(bytes(raw), 6))
            + chunk(b"IEND", b""))


def _parent_bg(parent):
    try:
        return parent.cget("bg")
    except Exception:
        return BG


# ---------------------------------------------------------------- 完成提示音
def _make_tap_wav():
    """内置合成一声很轻、干脆的敲击声（只响一下，约 50ms），不依赖外部音频文件。"""
    sr = 44100
    dur = 0.052
    n = int(sr * dur)
    frames = bytearray()
    for i in range(n):
        t = i / sr
        # 极快起音 + 快速衰减：干净利落，不拖尾
        env = (1.0 - math.exp(-t / 0.00035)) * math.exp(-t / 0.0065)
        if t > dur - 0.006:
            env *= max(0.0, (dur - t) / 0.006)
        body = (0.50 * math.sin(2.0 * math.pi * 520.0 * t)
                + 0.26 * math.sin(2.0 * math.pi * 1040.0 * t + 0.40)
                + 0.14 * math.sin(2.0 * math.pi * 260.0 * t))
        click = 0.22 * math.sin(2.0 * math.pi * 2300.0 * t) * math.exp(-t / 0.0012)
        v = (body * env + click * env) * 0.16
        s = int(max(-1.0, min(1.0, v)) * 32767)
        frames += struct.pack("<h", s)
    data = bytes(frames)
    hdr = (b"RIFF" + struct.pack("<I", 36 + len(data)) + b"WAVEfmt "
           + struct.pack("<IHHIIHH", 16, 1, 1, sr, sr * 2, 2, 16)
           + b"data" + struct.pack("<I", len(data)))
    return hdr + data


_NOTIFY_TAP_WAV = _make_tap_wav()


def _play_notify_tap():
    """后台播放一声很轻的敲打提醒；PlaySound 内存播放需同步调用，故放到 90ms 小线程里。"""
    if os.name != "nt":
        return
    def _play():
        try:
            import winsound
            winsound.PlaySound(_NOTIFY_TAP_WAV, winsound.SND_MEMORY | winsound.SND_NODEFAULT)
        except Exception:
            pass
    try:
        threading.Thread(target=_play, daemon=True).start()
    except Exception:
        pass


# ---------------------------------------------------------------- 任务栏角标
class _GUID(ctypes.Structure):
    _fields_ = [("Data1", ctypes.c_uint32), ("Data2", ctypes.c_uint16),
                ("Data3", ctypes.c_uint16), ("Data4", ctypes.c_ubyte * 8)]


def _make_guid(text):
    import uuid
    u = uuid.UUID(text)
    g = _GUID()
    g.Data1, g.Data2, g.Data3 = u.fields[0], u.fields[1], u.fields[2]
    for i, b in enumerate(u.bytes[8:]):
        g.Data4[i] = b
    return g


def _blend_bgra(buf, size, x, y, r, g, b, alpha):
    if alpha <= 0.0 or x < 0 or y < 0 or x >= size or y >= size:
        return
    i = (y * size + x) * 4
    da = buf[i + 3] / 255.0
    oa = alpha + da * (1.0 - alpha)
    if oa <= 0.0:
        return
    buf[i] = max(0, min(255, int((b * alpha + buf[i] * da * (1.0 - alpha)) / oa)))
    buf[i + 1] = max(0, min(255, int((g * alpha + buf[i + 1] * da * (1.0 - alpha)) / oa)))
    buf[i + 2] = max(0, min(255, int((r * alpha + buf[i + 2] * da * (1.0 - alpha)) / oa)))
    buf[i + 3] = max(0, min(255, int(round(oa * 255))))


def _shape_cov(x, y, inside):
    """4x4 超采样求像素覆盖率，让 32px 小角标边缘平滑。"""
    n = 0
    for sy in (0.125, 0.375, 0.625, 0.875):
        for sx in (0.125, 0.375, 0.625, 0.875):
            if inside(x + sx, y + sy):
                n += 1
    return n / 16.0


def _build_taskbar_badge_icon(kind):
    """生成任务栏叠加图标：成功=一个小绿点；失败=一个内含白色叹号的小红点。"""
    if os.name != "nt":
        return None
    size = 32
    buf = bytearray(size * size * 4)
    if kind == "ok":
        color = (55, 214, 98)
    else:
        color = (255, 69, 58)
    dots = ((16.0, 16.0),)
    radius = 11.5
    for cx, cy in dots:
        for y in range(max(0, int(cy - radius - 1)), min(size, int(cy + radius + 2))):
            for x in range(max(0, int(cx - radius - 1)), min(size, int(cx + radius + 2))):
                cov = _shape_cov(x, y, lambda sx, sy, _cx=cx, _cy=cy, _r=radius:
                                 (sx - _cx) ** 2 + (sy - _cy) ** 2 <= _r * _r)
                if cov > 0:
                    _blend_bgra(buf, size, x, y, color[0], color[1], color[2], cov)
        if kind != "ok":
            w = radius * 0.34
            top = cy - radius * 0.55
            bot = cy + radius * 0.08
            dot_y = cy + radius * 0.42
            dot_r = radius * 0.22
            for y in range(max(0, int(top - 1)), min(size, int(dot_y + dot_r + 1))):
                for x in range(max(0, int(cx - w - 1)), min(size, int(cx + w + 2))):
                    def _inside_excl(sx, sy, _cx=cx, _w=w, _top=top, _bot=bot, _dy=dot_y, _dr=dot_r):
                        if abs(sx - _cx) <= _w / 2.0 and _top <= sy <= _bot:
                            return True
                        if (sx - _cx) ** 2 + (sy - _dy) ** 2 <= _dr * _dr:
                            return True
                        return False
                    cov = _shape_cov(x, y, _inside_excl)
                    if cov > 0:
                        _blend_bgra(buf, size, x, y, 255, 255, 255, cov)

    gdi32 = ctypes.windll.gdi32
    user32 = ctypes.windll.user32

    class BITMAPINFOHEADER(ctypes.Structure):
        _fields_ = [("biSize", ctypes.c_uint32), ("biWidth", ctypes.c_int32),
                    ("biHeight", ctypes.c_int32), ("biPlanes", ctypes.c_uint16),
                    ("biBitCount", ctypes.c_uint16), ("biCompression", ctypes.c_uint32),
                    ("biSizeImage", ctypes.c_uint32), ("biXPelsPerMeter", ctypes.c_int32),
                    ("biYPelsPerMeter", ctypes.c_int32), ("biClrUsed", ctypes.c_uint32),
                    ("biClrImportant", ctypes.c_uint32)]

    class BITMAPINFO(ctypes.Structure):
        _fields_ = [("bmiHeader", BITMAPINFOHEADER), ("bmiColors", ctypes.c_uint32 * 3)]

    class ICONINFO(ctypes.Structure):
        _fields_ = [("fIcon", ctypes.c_int), ("xHotspot", ctypes.c_uint32),
                    ("yHotspot", ctypes.c_uint32), ("hbmMask", ctypes.c_void_p),
                    ("hbmColor", ctypes.c_void_p)]

    bmi = BITMAPINFO()
    bmi.bmiHeader.biSize = ctypes.sizeof(BITMAPINFOHEADER)
    bmi.bmiHeader.biWidth = size
    bmi.bmiHeader.biHeight = -size
    bmi.bmiHeader.biPlanes = 1
    bmi.bmiHeader.biBitCount = 32
    bmi.bmiHeader.biCompression = 0
    bits = ctypes.c_void_p()
    try:
        gdi32.CreateDIBSection.argtypes = [ctypes.c_void_p, ctypes.POINTER(BITMAPINFO),
                                           ctypes.c_uint, ctypes.POINTER(ctypes.c_void_p),
                                           ctypes.c_void_p, ctypes.c_uint]
        gdi32.CreateDIBSection.restype = ctypes.c_void_p
        hbm = gdi32.CreateDIBSection(None, ctypes.byref(bmi), 0, ctypes.byref(bits), None, 0)
        if not hbm:
            return None
        ctypes.memmove(bits, bytes(buf), len(buf))
        gdi32.CreateBitmap.argtypes = [ctypes.c_int, ctypes.c_int, ctypes.c_uint, ctypes.c_uint, ctypes.c_void_p]
        gdi32.CreateBitmap.restype = ctypes.c_void_p
        stride = ((size + 15) // 16) * 2
        mask_bits = (ctypes.c_ubyte * (stride * size))()
        hbm_mask = gdi32.CreateBitmap(size, size, 1, 1, ctypes.cast(mask_bits, ctypes.c_void_p))
        gdi32.DeleteObject.argtypes = [ctypes.c_void_p]
        user32.CreateIconIndirect.argtypes = [ctypes.POINTER(ICONINFO)]
        user32.CreateIconIndirect.restype = ctypes.c_void_p
        ii = ICONINFO(1, 0, 0, hbm_mask, hbm)
        hicon = user32.CreateIconIndirect(ctypes.byref(ii))
        gdi32.DeleteObject(ctypes.c_void_p(hbm))
        if hbm_mask:
            gdi32.DeleteObject(ctypes.c_void_p(hbm_mask))
        return int(hicon) if hicon else None
    except Exception:
        return None


class TaskbarOverlay:
    """通过 ITaskbarList3::SetOverlayIcon 给任务栏按钮叠加自绘角标。"""

    def __init__(self):
        self._obj = None
        self._hr_init = None
        self._set_overlay = None
        self._release = None
        self._hicon = None
        if os.name != "nt":
            return
        try:
            ole32 = ctypes.windll.ole32
            try:
                ole32.CoInitializeEx(None, 2)  # COINIT_APARTMENTTHREADED
            except Exception:
                pass
            clsid = _make_guid("56FDF344-FD6D-11D0-958A-006097C9A090")
            iid = _make_guid("EA1AFB91-9E28-4B86-90E9-9E9F8A5EEFAF")
            obj = ctypes.c_void_p()
            ole32.CoCreateInstance.argtypes = [ctypes.POINTER(_GUID), ctypes.c_void_p, ctypes.c_uint32,
                                               ctypes.POINTER(_GUID), ctypes.POINTER(ctypes.c_void_p)]
            ole32.CoCreateInstance.restype = ctypes.c_long
            hr = ole32.CoCreateInstance(ctypes.byref(clsid), None, 1, ctypes.byref(iid), ctypes.byref(obj))
            if hr != 0 or not obj.value:
                return
            vtable = ctypes.cast(ctypes.cast(obj, ctypes.POINTER(ctypes.c_void_p))[0],
                                 ctypes.POINTER(ctypes.c_void_p))
            HRESULT = ctypes.c_long
            self._hr_init = ctypes.WINFUNCTYPE(HRESULT, ctypes.c_void_p)(vtable[3])
            self._set_overlay = ctypes.WINFUNCTYPE(HRESULT, ctypes.c_void_p, ctypes.c_void_p,
                                                   ctypes.c_void_p, ctypes.c_wchar_p)(vtable[18])
            self._release = ctypes.WINFUNCTYPE(ctypes.c_ulong, ctypes.c_void_p)(vtable[2])
            if self._hr_init(obj) != 0:
                try:
                    self._release(obj)
                except Exception:
                    pass
                return
            self._obj = obj
        except Exception:
            self._obj = None

    def show(self, hwnd, kind):
        if not self._obj or not self._set_overlay or not hwnd:
            return False
        hicon = _build_taskbar_badge_icon(kind)
        if not hicon:
            return False
        desc = T("任务完成", "Task completed") if kind == "ok" else T("任务有错误", "Task failed")
        try:
            hr = self._set_overlay(self._obj, ctypes.c_void_p(hwnd), ctypes.c_void_p(hicon), desc)
        except Exception:
            hr = -1
        if hr != 0:
            try:
                ctypes.windll.user32.DestroyIcon(ctypes.c_void_p(hicon))
            except Exception:
                pass
            return False
        old = self._hicon
        self._hicon = hicon
        if old:
            try:
                ctypes.windll.user32.DestroyIcon(ctypes.c_void_p(old))
            except Exception:
                pass
        return True

    def clear(self, hwnd):
        if self._obj and self._set_overlay:
            try:
                self._set_overlay(self._obj, ctypes.c_void_p(hwnd or 0), None, None)
            except Exception:
                pass
        if self._hicon:
            try:
                ctypes.windll.user32.DestroyIcon(ctypes.c_void_p(self._hicon))
            except Exception:
                pass
            self._hicon = None

    def close(self, hwnd):
        self.clear(hwnd)
        if self._obj and self._release:
            try:
                self._release(self._obj)
            except Exception:
                pass
        self._obj = None


class Tooltip:
    """暗色悬浮提示。"""

    def __init__(self, widget, app, text):
        self.widget = widget
        self.app = app
        self.text = text
        self._after = None
        self._tip = None
        widget.bind("<Enter>", self._schedule, add="+")
        widget.bind("<Leave>", self._hide, add="+")
        widget.bind("<Button-1>", self._hide, add="+")

    def _schedule(self, _e=None):
        self._cancel()
        self._after = self.widget.after(450, self._show)

    def _cancel(self):
        if self._after:
            try:
                self.widget.after_cancel(self._after)
            except Exception:
                pass
            self._after = None

    def _show(self):
        if self._tip is not None:
            return
        try:
            x = self.widget.winfo_rootx() + self.app.px(8)
            y = self.widget.winfo_rooty() + self.widget.winfo_height() + self.app.px(6)
            tip = tk.Toplevel(self.widget)
            tip.overrideredirect(True)
            tip.configure(bg="#4A4A4A")
            lbl = tk.Label(tip, text=self.text, bg="#2E2E2E", fg="#E8E8E8",
                           font=self.app.font(11), justify="left",
                           padx=self.app.px(8), pady=self.app.px(4), wraplength=self.app.px(320))
            lbl.pack(padx=1, pady=1)
            tip.update_idletasks()
            sw = self.widget.winfo_screenwidth()
            w = tip.winfo_reqwidth()
            if x + w > sw - self.app.px(8):
                x = max(self.app.px(8), sw - w - self.app.px(8))
            tip.geometry(f"+{x}+{y}")
            self._tip = tip
        except Exception:
            self._tip = None

    def _hide(self, _e=None):
        self._cancel()
        if self._tip is not None:
            try:
                self._tip.destroy()
            except Exception:
                pass
            self._tip = None


# ---------------------------------------------------------------- 自绘控件
class FlatButton(tk.Canvas):
    """圆角扁平按钮：primary / subtle / ghost / chip / seg / remove。"""

    def __init__(self, parent, app, text, command=None, kind="subtle",
                 width=None, height=None, checkable=False, checked=False, fill_x=False):
        self.app = app
        self.text = text
        self.command = command
        self.kind = kind
        self.checkable = checkable
        self._checked = bool(checked)
        self._enabled = True
        self._hover = False
        self._press = False
        self.fill_x = fill_x
        self._bg = _parent_bg(parent)
        default_h = {"primary": 38, "subtle": 28, "secondary": 28, "ghost": 28,
                     "chip": 26, "seg": 26, "remove": 24}.get(kind, 28)
        self._h_logical = height or default_h
        self.font_norm = app.font(12, "normal")
        self.font_bold = app.font(12, "bold")
        if kind == "primary":
            self.font_norm = app.font(14, "bold")
            self.font_bold = self.font_norm
        self._font = self.font_bold if (kind == "primary" or checked) else self.font_norm
        self._padx = {"ghost": 8, "chip": 11, "seg": 9, "remove": 0}.get(kind, 10)
        self._fixed_w = app.px(width) if width is not None else None
        self._ch = app.px(self._h_logical)
        self._cw = self._fixed_w if self._fixed_w is not None else app.px(40)
        if self._fixed_w is None and not fill_x:
            self._cw = max(self._cw, self._natural_width())
        super().__init__(parent, width=app.px(60) if fill_x else self._cw,
                         height=self._ch, bg=self._bg, highlightthickness=0, bd=0,
                         cursor="hand2")
        self.bind("<Configure>", self._on_conf)
        self.bind("<Enter>", self._on_enter)
        self.bind("<Leave>", self._on_leave)
        self.bind("<Button-1>", self._on_press)
        self.bind("<ButtonRelease-1>", self._on_release)
        self._draw()

    def _natural_width(self):
        f = tkfont.Font(font=self.font_bold)
        tw = f.measure(self.text) if self.text else 0
        return tw + self.app.px(self._padx) * 2

    def _on_conf(self, e):
        if self.fill_x or self._fixed_w is None:
            if e.width > 1 and e.width != self._cw:
                self._cw = e.width
                self._draw()

    def _colors(self):
        kind = self.kind
        if kind == "primary":
            if not self._enabled:
                return "#3D5563", "#3D5563", "#8FA5B2", 7, 0
            if self._press:
                return ACCENT_PRESS, ACCENT_PRESS, ACCENT_FG, 7, 0
            if self._hover:
                return ACCENT_HOVER, ACCENT_HOVER, ACCENT_FG, 7, 0
            return ACCENT, ACCENT, ACCENT_FG, 7, 0
        if kind == "subtle" or kind == "secondary":
            if not self._enabled:
                return "#2E2E2E", "#3A3A3A", "#777777", 5, 1
            if self._press:
                return "#303030", "#5A5A5A", TEXT, 5, 1
            if self._hover:
                return "#3E3E3E", "#5A5A5A", TEXT, 5, 1
            return "#353535", "#4A4A4A", TEXT, 5, 1
        if kind == "ghost":
            if not self._enabled:
                return self._bg, "", "#666666", 5, 0
            if self._press:
                return "#2E2E2E", "", TEXT, 5, 0
            if self._hover:
                return "#363636", "", TEXT, 5, 0
            return self._bg, "", TEXT2, 5, 0
        if kind == "chip":
            if not self._enabled:
                return "#262626", "#3A3A3A", "#666666", 13, 1
            if self._checked:
                f = ACCENT_HOVER if self._hover else ACCENT
                return f, f, ACCENT_FG, 13, 0
            if self._press:
                return "#2E2E2E", "#6A6A6A", TEXT, 13, 1
            if self._hover:
                return "#3A3A3A", "#6A6A6A", TEXT, 13, 1
            return "#333333", "#4A4A4A", TEXT2, 13, 1
        if kind == "seg":
            if not self._enabled:
                return self._bg, "", "#666666", 5, 0
            if self._checked:
                f = ACCENT_HOVER if self._hover else ACCENT
                return f, "", ACCENT_FG, 5, 0
            if self._press:
                return "#2A2A2A", "", TEXT, 5, 0
            if self._hover:
                return "#2E2E2E", "", TEXT, 5, 0
            return self._bg, "", TEXT2, 5, 0
        if kind == "remove":
            if self._hover and self._enabled:
                return "#4A2D31", "", "#FF99A4", 5, 0
            return self._bg, "", MUTED, 5, 0
        return "#353535", "#4A4A4A", TEXT, 5, 1

    def _draw(self):
        try:
            self.delete("all")
            fill, outline, fg, radius, ow = self._colors()
            w, h = self._cw, self._ch
            if fill != self._bg or outline:
                self.app.rr(self, 0, 0, w, h, self.app.px(radius), fill, outline,
                            max(1, self.app.px(ow)) if outline else 0)
            font = self.font_bold if (self.kind == "primary" or self._checked) else self.font_norm
            self.create_text(w / 2, h / 2, text=self.text, font=font, fill=fg, anchor="center")
        except tk.TclError:
            pass

    def set_enabled(self, flag):
        flag = bool(flag)
        if self._enabled == flag:
            return
        self._enabled = flag
        try:
            self.configure(cursor="hand2" if flag else "arrow")
        except tk.TclError:
            pass
        if not flag:
            self._hover = self._press = False
        self._draw()

    def is_enabled(self):
        return self._enabled

    def set_checked(self, flag):
        self._checked = bool(flag)
        self._draw()

    def is_checked(self):
        return self._checked

    def set_text(self, text):
        self.text = text
        if self._fixed_w is None and not self.fill_x:
            nw = self._natural_width()
            if nw != self._cw:
                self._cw = nw
                try:
                    self.configure(width=nw)
                except tk.TclError:
                    pass
        self._draw()

    def _on_enter(self, _e):
        if self._enabled:
            self._hover = True
            self._draw()

    def _on_leave(self, _e):
        self._hover = False
        self._press = False
        self._draw()

    def _on_press(self, _e):
        if self._enabled:
            self._press = True
            self._draw()

    def _on_release(self, e):
        if not self._enabled:
            return
        was = self._press
        self._press = False
        inside = -2 <= e.x <= self.winfo_width() + 2 and -2 <= e.y <= self.winfo_height() + 2
        if was and inside:
            if self.checkable:
                self._checked = not self._checked
            self._draw()
            if callable(self.command):
                self.command()
        else:
            self._draw()


class WinCheck(tk.Frame):
    """WinUI 风格复选框（圆角方块 + 勾选图标）。"""

    def __init__(self, parent, app, text, variable, command=None, bg=CARD, fg=TEXT2, size=15):
        super().__init__(parent, bg=bg)
        self.app = app
        self.var = variable
        self.command = command
        self.bg = bg
        self.fg = fg
        self._enabled = True
        self._hover = False
        self._size = app.px(size)
        self.canvas = tk.Canvas(self, width=self._size, height=self._size, bg=bg,
                                highlightthickness=0, bd=0, cursor="hand2")
        self.canvas.pack(side="left")
        self.label = tk.Label(self, text=text, bg=bg, fg=fg, font=app.font(12), cursor="hand2")
        self.label.pack(side="left", padx=(app.px(7), 0))
        for w in (self.canvas, self.label):
            w.bind("<Button-1>", self._toggle)
            w.bind("<Enter>", self._on_enter)
            w.bind("<Leave>", self._on_leave)
        self._trace = variable.trace_add("write", lambda *_: self._draw())
        self._draw()

    def _toggle(self, _e=None):
        if not self._enabled:
            return
        self.var.set(not self.var.get())
        if callable(self.command):
            self.command()

    def get(self):
        return bool(self.var.get())

    def set(self, v):
        self.var.set(bool(v))

    def set_enabled(self, flag):
        flag = bool(flag)
        if self._enabled == flag:
            return
        self._enabled = flag
        cursor = "hand2" if flag else "arrow"
        self.canvas.configure(cursor=cursor)
        self.label.configure(cursor=cursor, fg=self.fg if flag else "#666666")
        if not flag:
            self._hover = False
        self._draw()

    def _on_enter(self, _e):
        if self._enabled:
            self._hover = True
            self._draw()

    def _on_leave(self, _e):
        self._hover = False
        self._draw()

    def _draw(self):
        try:
            c = self.canvas
            c.delete("all")
            s = self._size
            checked = bool(self.var.get())
            if not self._enabled:
                fill, outline = "#262626", "#3A3A3A"
            elif checked:
                fill = ACCENT_HOVER if self._hover else ACCENT
                outline = fill
            else:
                fill = FIELD_BG
                outline = ACCENT if self._hover else "#5A5A5A"
            self.app.rr(c, 0, 0, s, s, self.app.px(3), fill, outline, max(1, self.app.px(1)))
            if checked and self._enabled:
                lw = max(2, self.app.px(1.8))
                c.create_line(s * 0.24, s * 0.52, s * 0.43, s * 0.71, s * 0.77, s * 0.31,
                              fill=ACCENT_FG, width=lw, capstyle="round", joinstyle="round")
        except tk.TclError:
            pass


class Pill(tk.Canvas):
    """圆角徽标 / 胶囊标签。"""

    def __init__(self, parent, app, text, bg="#2B2B2B", fg=TEXT2, border="#3A3A3A",
                 height=24, font_size=11.5, bold=False, padx=10, radius=None, command=None):
        self.app = app
        self.text = text
        self.c_bg, self.c_fg, self.c_border = bg, fg, border
        self.font = app.font(font_size, "bold" if bold else "normal")
        self.h = app.px(height)
        self.padx = app.px(padx)
        self.radius = app.px(radius) if radius is not None else self.h // 2
        self._bg = _parent_bg(parent)
        self.command = command
        self._hover = False
        self._cw = self._calc_w()
        super().__init__(parent, width=self._cw, height=self.h, bg=self._bg,
                         highlightthickness=0, bd=0, cursor="hand2" if command else "arrow")
        if command:
            self.bind("<Button-1>", lambda _e: command())
            self.bind("<Enter>", lambda _e: (setattr(self, "_hover", True), self._draw()))
            self.bind("<Leave>", lambda _e: (setattr(self, "_hover", False), self._draw()))
        self._draw()

    def _calc_w(self):
        f = tkfont.Font(font=self.font)
        return f.measure(self.text) + self.padx * 2

    def set_text(self, text):
        if text == self.text:
            return
        self.text = text
        self._cw = self._calc_w()
        try:
            self.configure(width=self._cw)
        except tk.TclError:
            pass
        self._draw()

    def _draw(self):
        try:
            self.delete("all")
            ow = max(1, self.app.px(1)) if self.c_border else 0
            self.app.rr(self, 0, 0, self._cw, self.h, self.radius, self.c_bg, self.c_border, ow)
            self.create_text(self._cw / 2, self.h / 2, text=self.text, font=self.font,
                             fill=self.c_fg, anchor="center")
        except tk.TclError:
            pass


class Segmented(tk.Canvas):
    """WinUI 风格分段选择器。"""

    def __init__(self, parent, app, options, variable, command=None, bg=CARD, height=30):
        self.app = app
        self.options = options
        self.var = variable
        self.command = command
        self.bg = bg
        self._enabled = True
        self._hover_idx = -1
        self.f_norm = app.font(12)
        self.f_bold = app.font(12, "bold")
        p = app.px
        f1 = tkfont.Font(font=self.f_norm)
        f2 = tkfont.Font(font=self.f_bold)
        self._seg_w = [max(f1.measure(t), f2.measure(t)) + p(24) for t, _ in options]
        self._seg_h = p(height)
        w = sum(self._seg_w)
        super().__init__(parent, width=w, height=self._seg_h, bg=bg,
                         highlightthickness=0, bd=0, cursor="hand2")
        self.bind("<Button-1>", self._on_click)
        self.bind("<Motion>", self._on_motion)
        self.bind("<Leave>", self._on_leave)
        self._trace = variable.trace_add("write", lambda *_: self._draw())
        self._draw()

    def _value_at(self, x):
        acc = 0
        for i, w in enumerate(self._seg_w):
            acc += w
            if x < acc:
                return i
        return len(self._seg_w) - 1

    def _on_click(self, e):
        if not self._enabled:
            return
        idx = self._value_at(e.x)
        if idx < 0:
            return
        val = self.options[idx][1]
        if self.var.get() != val:
            self.var.set(val)
        if callable(self.command):
            self.command()

    def _on_motion(self, e):
        if not self._enabled:
            return
        idx = self._value_at(e.x)
        if idx != self._hover_idx:
            self._hover_idx = idx
            self._draw()

    def _on_leave(self, _e):
        self._hover_idx = -1
        self._draw()

    def set_enabled(self, flag):
        flag = bool(flag)
        if self._enabled == flag:
            return
        self._enabled = flag
        self.configure(cursor="hand2" if flag else "arrow")
        if not flag:
            self._hover_idx = -1
        self._draw()

    def _draw(self):
        try:
            self.delete("all")
            p = self.app.px
            w, h = sum(self._seg_w), self._seg_h
            outline = "#3A3A3A"
            self.app.rr(self, 0, 0, w, h, p(7), "#1F1F1F", outline, max(1, p(1)))
            cur = self.var.get()
            x = 0
            for i, (text, val) in enumerate(self.options):
                sw = self._seg_w[i]
                active = (val == cur)
                if active:
                    fill = ACCENT if self._enabled else "#3D5563"
                    self.app.rr(self, x + p(2), p(2), sw - 2 * p(2), h - 2 * p(2), p(5),
                                fill, "", 0)
                elif i == self._hover_idx and self._enabled:
                    self.app.rr(self, x + p(2), p(2), sw - 2 * p(2), h - 2 * p(2), p(5),
                                "#2E2E2E", "", 0)
                fg = ACCENT_FG if active and self._enabled else ("#8FA5B2" if active else ("#666666" if not self._enabled else (TEXT if i == self._hover_idx else TEXT2)))
                self.create_text(x + sw / 2, h / 2, text=text,
                                 font=self.f_bold if active else self.f_norm,
                                 fill=fg, anchor="center")
                x += sw
        except tk.TclError:
            pass


class ComboEx(tk.Canvas):
    """暗色下拉选择框（Canvas 自绘 + 自定义弹出列表）。"""

    def __init__(self, parent, app, items, value=None, command=None, bg=CARD):
        self.app = app
        self.items = list(items)
        self.value = value if value is not None else (self.items[0][0] if self.items else "")
        self.command = command
        self.bg = bg
        self._enabled = True
        self._hover = False
        self._focused = False
        self._cw = app.px(280)
        self._ch = app.px(30)
        self._popup = None
        self._popup_canvas = None
        self._popup_hover = -1
        self.font = app.font(12.5)
        super().__init__(parent, height=self._ch, bg=bg, highlightthickness=0, bd=0,
                         cursor="hand2", takefocus=1)
        self.bind("<Configure>", self._on_conf)
        self.bind("<Enter>", self._on_enter)
        self.bind("<Leave>", self._on_leave)
        self.bind("<Button-1>", self._on_click)
        self._draw()

    def _on_conf(self, e):
        if e.width > 1:
            self._cw = e.width
            self._draw()

    def _display(self):
        for v, t in self.items:
            if v == self.value:
                return t
        return self.value

    def get(self):
        return self.value

    def is_enabled(self):
        return bool(self._enabled)

    def set_value(self, v):
        if any(k == v for k, _ in self.items):
            self.value = v
            self._draw()

    def set_items(self, items, value=None):
        self.items = list(items)
        ids = [k for k, _ in self.items]
        if value in ids:
            self.value = value
        elif self.value not in ids:
            self.value = ids[0] if ids else ""
        self._draw()

    def set_enabled(self, flag):
        flag = bool(flag)
        if self._enabled == flag:
            return
        self._enabled = flag
        self.configure(cursor="hand2" if flag else "arrow")
        if not flag:
            self._close_popup()
        self._draw()

    def _on_enter(self, _e):
        if self._enabled:
            self._hover = True
            self._draw()

    def _on_leave(self, _e):
        self._hover = False
        self._draw()

    def _draw(self):
        try:
            self.delete("all")
            w, h = self.winfo_width() or self._cw, self._ch
            if w < 4:
                w = self._cw
            if not self._enabled:
                fill, border, fg = "#262626", "#3A3A3A", "#777777"
            else:
                fill = FIELD_BG
                border = ACCENT if (self._focused or self._popup is not None) else (FIELD_HOVER if self._hover else FIELD_BORDER)
                fg = TEXT
            self.app.rr(self, 0, 0, w, h, self.app.px(5), fill, border, max(1, self.app.px(1)))
            txt = self._display()
            maxw = max(10, w - self.app.px(32))
            f = tkfont.Font(font=self.font)
            if f.measure(txt) > maxw:
                while len(txt) > 4 and f.measure(txt + "…") > maxw:
                    txt = txt[:-1]
                txt = txt + "…"
            self.create_text(self.app.px(9), h / 2, text=txt, font=self.font, fill=fg, anchor="w")
            cx = w - self.app.px(14)
            cy = h / 2 - self.app.px(1)
            col = "#666666" if not self._enabled else MUTED
            d = self.app.px(3.5)
            self.create_line(cx - d, cy - d * 0.6, cx, cy + d * 0.6, cx + d, cy - d * 0.6,
                             fill=col, width=max(1, self.app.px(1.4)), capstyle="round", joinstyle="round")
        except tk.TclError:
            pass

    def _on_click(self, _e=None):
        if not self._enabled:
            return
        if self._popup is not None:
            self._close_popup()
            return
        self._open_popup()

    def _open_popup(self):
        self.focus_set()
        try:
            self._popup = tk.Toplevel(self.winfo_toplevel())
            self._popup.overrideredirect(True)
            self._popup.configure(bg="#4A4A4A")
            w = max(self.winfo_width(), self.app.px(160))
            rowh = self.app.px(32)
            pad = self.app.px(4)
            h = rowh * len(self.items) + 2 * pad
            c = tk.Canvas(self._popup, width=w, height=h, bg="#262626", highlightthickness=0,
                          bd=0, cursor="hand2")
            c.pack(padx=1, pady=1)
            x = self.winfo_rootx()
            y = self.winfo_rooty() + self.winfo_height() + self.app.px(3)
            sw, sh = self.winfo_screenwidth(), self.winfo_screenheight()
            if x + w > sw - self.app.px(8):
                x = max(self.app.px(8), sw - w - self.app.px(8))
            if y + h > sh - self.app.px(30):
                y = self.winfo_rooty() - h - self.app.px(3)
            self._popup.geometry(f"{w + 2}x{h + 2}+{x}+{y}")
            self._popup_canvas = c
            self._popup_hover = self._index_of(self.value)
            self._popup_geom = (w, rowh, pad)
            self._popup.bind("<Escape>", lambda _e: self._close_popup())
            self._popup.bind("<Return>", lambda _e: self._choose_hover())
            self._popup.bind("<Up>", lambda _e: self._move_hover(-1))
            self._popup.bind("<Down>", lambda _e: self._move_hover(1))
            c.bind("<Motion>", self._popup_motion)
            c.bind("<Button-1>", self._popup_click)
            c.bind("<MouseWheel>", lambda _e: "break")
            self._draw_popup()
            self._popup.update_idletasks()
            self._popup.grab_set()
            self._popup.focus_force()
            self._draw()
        except Exception:
            self._close_popup()

    def _index_of(self, val):
        for i, (k, _t) in enumerate(self.items):
            if k == val:
                return i
        return 0

    def _draw_popup(self):
        c = self._popup_canvas
        if c is None:
            return
        try:
            c.delete("all")
            w, rowh, pad = self._popup_geom
            p = self.app.px
            for i, (key, text) in enumerate(self.items):
                y = pad + i * rowh
                sel = key == self.value
                hov = i == self._popup_hover
                if hov:
                    self.app.rr(c, p(4), y + p(1), w - 2 * p(4), rowh - 2 * p(1), p(5),
                                "#1F3345", "", 0)
                fg = ACCENT if (sel or hov) else TEXT2
                c.create_text(p(10), y + rowh / 2, text=text,
                              font=self.app.font(12, "bold" if sel else "normal"),
                              fill=fg, anchor="w")
        except tk.TclError:
            pass

    def _popup_motion(self, e):
        if getattr(self, "_popup_geom", None) is None:
            return
        w, rowh, pad = self._popup_geom
        idx = int((e.y - pad) // rowh)
        if 0 <= idx < len(self.items):
            if idx != self._popup_hover:
                self._popup_hover = idx
                self._draw_popup()
        else:
            if self._popup_hover != -1:
                self._popup_hover = -1
                self._draw_popup()

    def _popup_click(self, e):
        if getattr(self, "_popup_geom", None) is None:
            self._close_popup()
            return
        w, rowh, pad = self._popup_geom
        if e.x < 0 or e.y < 0 or e.x > w or e.y > 2 * pad + rowh * len(self.items):
            self._close_popup()
            return
        idx = int((e.y - pad) // rowh)
        if 0 <= idx < len(self.items):
            self._select_index(idx)
        else:
            self._close_popup()

    def _select_index(self, idx):
        key = self.items[idx][0]
        changed = key != self.value
        self.value = key
        self._close_popup()
        self._draw()
        if changed and callable(self.command):
            self.command()

    def _move_hover(self, d):
        n = len(self.items)
        if not n:
            return
        self._popup_hover = max(0, min(n - 1, (self._popup_hover if self._popup_hover >= 0 else 0) + d))
        self._draw_popup()

    def _choose_hover(self):
        if self._popup_hover is not None and 0 <= self._popup_hover < len(self.items):
            self._select_index(self._popup_hover)

    def _close_popup(self):
        if self._popup is not None:
            try:
                self._popup.grab_release()
            except Exception:
                pass
            try:
                self._popup.destroy()
            except Exception:
                pass
        self._popup = None
        self._popup_canvas = None
        self._popup_geom = None
        self._draw()


class TextField(tk.Canvas):
    """暗色圆角输入框（支持占位提示、聚焦高亮）。"""

    def __init__(self, parent, app, placeholder="", command=None, bg=CARD, height=30):
        self.app = app
        self.command = command
        self._placeholder = placeholder
        self._showing_ph = False
        self._syncing = False
        self._enabled = True
        self._focused = False
        self.bg = bg
        self._ch = app.px(height)
        self._cw = app.px(200)
        self.var = tk.StringVar()
        super().__init__(parent, height=self._ch, bg=bg, highlightthickness=0, bd=0)
        self.entry = tk.Entry(self, textvariable=self.var, relief="flat", bd=0,
                              highlightthickness=0, bg=FIELD_BG, fg=TEXT,
                              insertbackground=TEXT, insertwidth=max(1, app.px(1)),
                              selectbackground="#2C5873", selectforeground=TEXT,
                              font=app.font(12.5), disabledbackground="#262626",
                              disabledforeground="#777777")
        self._win = self.create_window(app.px(8), self._ch / 2, anchor="w", window=self.entry,
                                       width=app.px(180), height=app.px(22))
        self.var.trace_add("write", self._on_var)
        self.bind("<Configure>", self._on_conf)
        self.bind("<Button-1>", self._on_click)
        self.entry.bind("<FocusIn>", self._on_focus_in)
        self.entry.bind("<FocusOut>", self._on_focus_out)
        self._apply_placeholder()
        self._draw()

    def _on_conf(self, e):
        self._cw = e.width
        self.coords(self._win, self.app.px(8), self._ch / 2)
        self.itemconfigure(self._win, width=max(self.app.px(20), e.width - self.app.px(16)))
        self._draw()

    def _on_click(self, _e):
        if self._enabled:
            self.entry.focus_set()

    def _apply_placeholder(self):
        if not self._placeholder:
            return
        txt = self.var.get()
        if not self._focused and txt == "" and not self._showing_ph:
            self._showing_ph = True
            self._syncing = True
            self.var.set(self._placeholder)
            self._syncing = False
            try:
                self.entry.configure(fg="#6F6F6F")
            except tk.TclError:
                pass
        elif (self._focused or txt != "") and self._showing_ph:
            self._showing_ph = False

    def _on_focus_in(self, _e):
        self._focused = True
        if self._showing_ph:
            self._syncing = True
            self.var.set("")
            self._syncing = False
            self._showing_ph = False
        try:
            self.entry.configure(fg=TEXT)
        except tk.TclError:
            pass
        self._draw()

    def _on_focus_out(self, _e):
        self._focused = False
        if self.var.get() == "":
            self._apply_placeholder()
        self._draw()

    def _on_var(self, *_):
        if self._syncing:
            return
        if self._showing_ph:
            return
        if callable(self.command):
            self.command()

    def get_text(self):
        if self._showing_ph:
            return ""
        return self.var.get()

    def set_text(self, t):
        t = t or ""
        self._syncing = True
        self._showing_ph = False
        self.var.set(t)
        self._syncing = False
        try:
            self.entry.configure(fg=TEXT)
        except tk.TclError:
            pass
        self._apply_placeholder()
        self._draw()

    def set_enabled(self, flag):
        flag = bool(flag)
        self._enabled = flag
        try:
            self.entry.configure(state="normal" if flag else "disabled",
                                 cursor="xterm" if flag else "arrow")
        except tk.TclError:
            pass
        self._draw()

    def _draw(self):
        try:
            self.delete("bg")
            w = self.winfo_width() if self.winfo_width() > 1 else self._cw
            h = self._ch
            if not self._enabled:
                fill, border = "#262626", "#3A3A3A"
            else:
                fill = FIELD_BG
                border = ACCENT if self._focused else FIELD_BORDER
            self.app.rr(self, 0, 0, w, h, self.app.px(5), fill, border,
                        max(1, self.app.px(1)), tags=("bg",))
            self.tag_lower("bg")
            if not self._enabled:
                self.itemconfigure(self._win, state="normal")
                self.entry.configure(bg="#262626")
            else:
                self.entry.configure(bg=FIELD_BG)
        except tk.TclError:
            pass


class NumberField(tk.Canvas):
    """带上下箭头的暗色数字输入框（阈值 / 毫秒 / 秒数 / 字数）。"""

    def __init__(self, parent, app, value, minv, maxv, step, decimals=0,
                 command=None, bg=CARD, height=30):
        self.app = app
        self.minv, self.maxv, self.step, self.decimals = minv, maxv, step, decimals
        self.command = command
        self.bg = bg
        self._enabled = True
        self._focused = False
        self._syncing = False
        self._arrow_hover = 0
        self._ch = app.px(height)
        self._cw = app.px(120)
        self._value = self._clamp(value)
        self.var = tk.StringVar(value=self._fmt(self._value))
        super().__init__(parent, height=self._ch, bg=bg, highlightthickness=0, bd=0)
        self.entry = tk.Entry(self, textvariable=self.var, relief="flat", bd=0,
                              highlightthickness=0, bg=FIELD_BG, fg=TEXT,
                              insertbackground=TEXT, insertwidth=max(1, app.px(1)),
                              selectbackground="#2C5873", selectforeground=TEXT,
                              font=app.font(12.5), disabledbackground="#262626",
                              disabledforeground="#777777")
        self._win = self.create_window(app.px(8), self._ch / 2, anchor="w", window=self.entry,
                                       width=app.px(80), height=app.px(22))
        self.var.trace_add("write", self._on_var)
        self.bind("<Configure>", self._on_conf)
        self.bind("<Motion>", self._on_motion)
        self.bind("<Leave>", self._on_leave_arrow)
        self.bind("<Button-1>", self._on_click)
        self.entry.bind("<FocusIn>", self._on_focus_in)
        self.entry.bind("<FocusOut>", self._on_focus_out)
        self.entry.bind("<Return>", lambda _e: self._commit())
        self.entry.bind("<Up>", lambda _e: (self._step(1), "break")[1])
        self.entry.bind("<Down>", lambda _e: (self._step(-1), "break")[1])
        self._draw()

    def _clamp(self, v):
        v = max(self.minv, min(self.maxv, float(v)))
        if self.decimals <= 0:
            return int(round(v))
        return round(v, self.decimals)

    def _fmt(self, v):
        if self.decimals <= 0:
            return str(int(round(float(v))))
        return f"{float(v):.{self.decimals}f}"

    def get(self):
        return self._value

    def is_enabled(self):
        return bool(self._enabled)

    def set_value(self, v):
        nv = self._clamp(v)
        self._value = nv
        self._syncing = True
        self.var.set(self._fmt(nv))
        self._syncing = False
        self._draw()

    def _parse(self, txt):
        try:
            v = float(txt.strip())
        except Exception:
            return None
        if v != v:
            return None
        return v

    def _on_var(self, *_):
        if self._syncing:
            return
        v = self._parse(self.var.get())
        if v is None or v < self.minv or v > self.maxv:
            return
        nv = self._clamp(v)
        if nv != self._value:
            self._value = nv
            if callable(self.command):
                self.command()

    def _commit(self):
        v = self._parse(self.var.get())
        if v is None:
            v = self._value
        nv = self._clamp(v)
        changed = nv != self._value
        self._value = nv
        txt = self._fmt(nv)
        if self.var.get() != txt:
            self._syncing = True
            self.var.set(txt)
            self._syncing = False
        self._draw()
        if changed and callable(self.command):
            self.command()

    def _step(self, d):
        if not self._enabled:
            return
        self._commit_quiet()
        nv = self._clamp(self._value + d * self.step)
        if nv != self._value:
            self._value = nv
            self._syncing = True
            self.var.set(self._fmt(nv))
            self._syncing = False
            self._draw()
            if callable(self.command):
                self.command()

    def _commit_quiet(self):
        v = self._parse(self.var.get())
        if v is not None:
            self._value = self._clamp(v)

    def _on_focus_in(self, _e):
        self._focused = True
        self._draw()

    def _on_focus_out(self, _e):
        self._focused = False
        self._commit()
        self._draw()

    def _in_arrow(self, x):
        w = self.winfo_width() if self.winfo_width() > 1 else self._cw
        return x >= w - self.app.px(22)

    def _on_motion(self, e):
        if not self._enabled:
            return
        new = 0
        if self._in_arrow(e.x):
            new = 1 if e.y < self._ch / 2 else -1
        if new != self._arrow_hover:
            self._arrow_hover = new
            self._draw()

    def _on_leave_arrow(self, _e):
        if self._arrow_hover:
            self._arrow_hover = 0
            self._draw()

    def _on_click(self, e):
        if not self._enabled:
            return
        if self._in_arrow(e.x):
            self._step(1 if e.y < self._ch / 2 else -1)
        else:
            self.entry.focus_set()

    def set_enabled(self, flag):
        flag = bool(flag)
        self._enabled = flag
        try:
            self.entry.configure(state="normal" if flag else "disabled",
                                 cursor="xterm" if flag else "arrow")
        except tk.TclError:
            pass
        if not flag:
            self._arrow_hover = 0
        self._draw()

    def _on_conf(self, e):
        self._cw = e.width
        self.coords(self._win, self.app.px(8), self._ch / 2)
        self.itemconfigure(self._win, width=max(self.app.px(20), e.width - self.app.px(28)))
        self._draw()

    def _draw(self):
        try:
            self.delete("bg")
            w = self.winfo_width() if self.winfo_width() > 1 else self._cw
            h = self._ch
            if not self._enabled:
                fill, border = "#262626", "#3A3A3A"
            else:
                fill = FIELD_BG
                border = ACCENT if self._focused else FIELD_BORDER
            self.app.rr(self, 0, 0, w, h, self.app.px(5), fill, border,
                        max(1, self.app.px(1)), tags=("bg",))
            cx = w - self.app.px(11)
            col_base = "#666666" if not self._enabled else MUTED
            for direction, yc in ((1, h * 0.30), (-1, h * 0.70)):
                hov = self._enabled and self._arrow_hover == direction
                if hov:
                    self.app.rr(self, cx - self.app.px(8), yc - self.app.px(8),
                                self.app.px(16), self.app.px(16), self.app.px(3), "#2E2E2E", "", 0,
                                tags=("bg",))
                col = ACCENT if hov else col_base
                d = self.app.px(3.5)
                if direction == 1:
                    self.create_line(cx - d, yc + d * 0.55, cx, yc - d * 0.55, cx + d, yc + d * 0.55,
                                     fill=col, width=max(1, self.app.px(1.4)),
                                     capstyle="round", joinstyle="round", tags=("bg",))
                else:
                    self.create_line(cx - d, yc - d * 0.55, cx, yc + d * 0.55, cx + d, yc - d * 0.55,
                                     fill=col, width=max(1, self.app.px(1.4)),
                                     capstyle="round", joinstyle="round", tags=("bg",))
            try:
                self.entry.configure(bg=fill)
            except tk.TclError:
                pass
            self.lift(self._win)
        except tk.TclError:
            pass


class DropZone(tk.Canvas):
    """虚线风格拖放区。"""

    def __init__(self, parent, app, text1, text2, command=None, bg=CARD, height=54):
        self.app = app
        self.text1 = text1
        self.text2 = text2
        self.command = command
        self.bg = bg
        self._enabled = True
        self._hover = False
        self._drag = False
        self._ch = app.px(height)
        super().__init__(parent, height=self._ch, bg=bg, highlightthickness=0, bd=0, cursor="hand2")
        self.bind("<Configure>", lambda _e: self._draw())
        self.bind("<Enter>", self._on_enter)
        self.bind("<Leave>", self._on_leave)
        self.bind("<Button-1>", self._on_click)
        self._draw()

    def set_enabled(self, flag):
        self._enabled = bool(flag)
        self.configure(cursor="hand2" if flag else "arrow")
        if not flag:
            self._hover = False
        self._draw()

    def flash_drag(self):
        self._drag = True
        self._draw()
        self.after(650, self._clear_drag)

    def _clear_drag(self):
        self._drag = False
        self._draw()

    def _on_click(self, _e):
        if self._enabled and callable(self.command):
            self.command()

    def _on_enter(self, _e):
        if self._enabled:
            self._hover = True
            self._draw()

    def _on_leave(self, _e):
        self._hover = False
        self._draw()

    def _draw(self):
        try:
            self.delete("all")
            w = max(10, self.winfo_width())
            h = self._ch
            if self._drag:
                fill, outline = "#263544", ACCENT
            elif self._hover:
                fill, outline = "#2D2D2D", "#6A6A6A"
            else:
                fill, outline = "#2B2B2B", "#4E4E4E"
            self.app.rr(self, 0, 0, w, h, self.app.px(8), fill, outline, max(1, self.app.px(1)))
            self.create_text(w / 2, h * 0.36, text=self.text1, font=self.app.font(12.5),
                             fill=TEXT2, anchor="center")
            self.create_text(w / 2, h * 0.72, text=self.text2, font=self.app.font(10.5),
                             fill=HINT, anchor="center")
        except tk.TclError:
            pass


class RoundedCard(tk.Canvas):
    """圆角卡片容器（内部放 tk.Frame inner）。"""

    def __init__(self, parent, app, card_bg=CARD, border=BORDER, radius=10, padding=6, stretch=False):
        self.app = app
        self.card_bg = card_bg
        self.border = border
        self.pad = app.px(padding)
        self.radius = app.px(radius)
        self.stretch = stretch
        self._bg_item = None
        self._last_wh = (0, 0)
        self._fit_job = None
        outer_bg = _parent_bg(parent)
        super().__init__(parent, width=app.px(1), height=app.px(4), bg=outer_bg,
                         highlightthickness=0, bd=0)
        self.inner = tk.Frame(self, bg=card_bg)
        self._win = self.create_window(self.pad, self.pad, anchor="nw", window=self.inner)
        self.bind("<Configure>", self._on_canvas_conf)
        if not stretch:
            self.inner.bind("<Configure>", self._on_inner_conf)

    def _draw_bg(self, w, h):
        if (w, h) == self._last_wh:
            return
        self._last_wh = (w, h)
        self.delete("cardbg")
        if w > 2 and h > 2:
            self.app.rr(self, 0, 0, w, h, self.radius, self.card_bg, self.border,
                        max(1, self.app.px(1)), tags=("cardbg",))
            self.tag_lower("cardbg")

    def _on_canvas_conf(self, e):
        self._draw_bg(e.width, e.height)
        self.coords(self._win, self.pad, self.pad)
        iw = max(1, e.width - 2 * self.pad)
        if self.stretch:
            ih = max(1, e.height - 2 * self.pad)
            self.itemconfigure(self._win, width=iw, height=ih)
        else:
            self.itemconfigure(self._win, width=iw)

    def _on_inner_conf(self, _e):
        if self._fit_job is None and not self.stretch:
            self._fit_job = self.after_idle(self.fit)

    def fit(self):
        self._fit_job = None
        if self.stretch:
            return
        try:
            # 不在这里嵌套 update_idletasks：初始布局时它会让 configure 反复触发整窗重排
            need = self.inner.winfo_reqheight() + 2 * self.pad
            if abs(int(self.cget("height")) - need) > 1:
                self.configure(height=need)
        except tk.TclError:
            pass


class SlimScrollbar(tk.Canvas):
    """细滚动条（暗色圆角滑块，可拖动）。"""

    def __init__(self, parent, app, command, bg=CARD, width=8):
        self.app = app
        self.command = command
        self.bg = bg
        self._first = 0.0
        self._last = 1.0
        self._drawn_state = None
        self._hover = False
        self._drag = False
        self._drag_y = 0
        self._drag_first = 0.0
        self._cw = app.px(width)
        super().__init__(parent, width=self._cw, bg=bg, highlightthickness=0, bd=0, cursor="arrow")
        self.bind("<Configure>", lambda _e: self._draw(force=True))
        self.bind("<Enter>", lambda _e: (setattr(self, "_hover", True), self._draw(force=True)))
        self.bind("<Leave>", lambda _e: (setattr(self, "_hover", False), self._draw(force=True)))
        self.bind("<Button-1>", self._on_press)
        self.bind("<B1-Motion>", self._on_drag)
        self.bind("<ButtonRelease-1>", self._on_release)

    def set(self, first, last):
        try:
            f, l = float(first), float(last)
        except Exception:
            return
        if abs(f - self._first) < 1e-4 and abs(l - self._last) < 1e-4:
            return
        self._first, self._last = f, l
        self._draw()

    def _draw(self, force=False):
        try:
            h = max(1, self.winfo_height())
            state = (round(self._first, 4), round(self._last, 4), h, self._hover, self._drag)
            if not force and state == self._drawn_state:
                return
            self._drawn_state = state
            self.delete("all")
            if self._last - self._first >= 0.999:
                return
            w = self._cw
            y1 = int(self._first * h)
            y2 = max(y1 + self.app.px(24), int(self._last * h))
            y2 = min(h, y2)
            col = "#6E6E6E" if (self._hover or self._drag) else "#4B4B4B"
            pad = self.app.px(2)
            self.app.rr(self, 0, y1 + pad, w, max(2, y2 - y1 - 2 * pad),
                        w // 2, col, "", 0)
        except tk.TclError:
            pass

    def _on_press(self, e):
        if self._last - self._first >= 0.999:
            return
        h = max(1, self.winfo_height())
        y1, y2 = self._first * h, self._last * h
        if y1 <= e.y <= y2:
            self._drag = True
            self._drag_y = e.y
            self._drag_first = self._first
        else:
            delta = (self._last - self._first) * (0.85 if e.y < y1 else -0.85)
            self.command("moveto", max(0.0, min(1.0, self._first + delta)))

    def _on_drag(self, e):
        if not self._drag:
            return
        h = max(1, self.winfo_height())
        rng = max(0.001, self._last - self._first)
        dy = (e.y - self._drag_y) / h
        self.command("moveto", max(0.0, min(1.0 - rng, self._drag_first + dy)))

    def _on_release(self, _e):
        self._drag = False
        self._draw()


class ScrollArea(tk.Frame):
    """Canvas 裁剪 + place 内部 Frame + 细滚动条。
    不用 Canvas 内嵌 window item：Tk 在选项控件多时窗口项布局非常慢，place 子 Frame 同样被
    Canvas 边界裁剪且启动布局快一个数量级。"""

    def __init__(self, parent, app, bg=CARD):
        super().__init__(parent, bg=bg)
        self.app = app
        self.canvas = tk.Canvas(self, bg=bg, highlightthickness=0, bd=0,
                                width=app.px(1), height=app.px(1))
        self.scrollbar = SlimScrollbar(self, app, self._on_scrollbar, bg=bg)
        self.scrollbar.pack(side="right", fill="y", padx=(app.px(4), 0))
        self.canvas.pack(side="left", fill="both", expand=True)
        self.inner = tk.Frame(self.canvas, bg=bg)
        self._inner_win = self.inner.place(x=0, y=0, width=1)
        self._offset = 0.0
        self._last_conf = (0, 0)
        self.canvas.bind("<Configure>", self._on_canvas_conf)
        self.inner.bind("<Configure>", self._on_inner_conf)

    def _on_canvas_conf(self, e):
        if (e.width, e.height) != self._last_conf:
            self._last_conf = (e.width, e.height)
            try:
                self.inner.place_configure(width=max(1, e.width))
            except tk.TclError:
                pass
        self._update_scrollregion()

    def _on_inner_conf(self, _e):
        self._update_scrollregion()

    def _max_offset(self):
        try:
            return max(0.0, float(self.inner.winfo_reqheight() - self.canvas.winfo_height()))
        except tk.TclError:
            return 0.0

    def _set_offset(self, y):
        y = max(0.0, min(self._max_offset(), float(y)))
        if abs(y - self._offset) >= 0.5:
            self._offset = y
            try:
                self.inner.place_configure(y=-int(round(self._offset)))
            except tk.TclError:
                pass
        self._sync_scrollbar()

    def _sync_scrollbar(self):
        try:
            ch = max(1, self.canvas.winfo_height())
            th = max(1, self.inner.winfo_reqheight())
        except tk.TclError:
            return
        self.scrollbar.set(self._offset / th, min(1.0, (self._offset + ch) / th))

    def _update_scrollregion(self):
        # 内容或窗口尺寸变化后，重新夹紧滚动位置并同步滚动条
        self._set_offset(self._offset)

    def _on_scrollbar(self, *args):
        if not args:
            return
        cmd = args[0]
        try:
            if cmd == "moveto":
                self._set_offset(float(args[1]) * max(1, self.inner.winfo_reqheight()))
            elif cmd == "scroll":
                amount = int(args[1])
                what = args[2] if len(args) > 2 else "units"
                step = self.app.px(20) if what == "units" else max(1, self.canvas.winfo_height() - self.app.px(20))
                self._set_offset(self._offset + amount * step)
            elif cmd == "yview":
                pass
        except Exception:
            pass

    def scroll_units(self, n):
        self._set_offset(self._offset + float(n) * self.app.px(20))


class ProgressBar(tk.Canvas):
    def __init__(self, parent, app, bg=CARD, height=6):
        self.app = app
        self.bg = bg
        self._ch = app.px(height)
        self._value = 0
        self._indeterminate = False
        self._anim_pos = 0
        self._anim_job = None
        super().__init__(parent, height=self._ch, bg=bg, highlightthickness=0, bd=0)
        self.bind("<Configure>", lambda _e: self._draw())
        self._draw()

    def set_value(self, v):
        self.set_indeterminate(False)
        self._value = max(0, min(100, int(v)))
        self._draw()

    def set_indeterminate(self, flag):
        flag = bool(flag)
        if flag == self._indeterminate:
            return
        self._indeterminate = flag
        if flag:
            self._anim_pos = 0
            self._tick_anim()
        else:
            if self._anim_job is not None:
                try:
                    self.after_cancel(self._anim_job)
                except tk.TclError:
                    pass
                self._anim_job = None
            self._draw()

    def _tick_anim(self):
        self._anim_job = None
        if not self._indeterminate:
            return
        self._anim_pos = (self._anim_pos + 7) % 100
        self._draw()
        try:
            self._anim_job = self.after(55, self._tick_anim)
        except tk.TclError:
            pass

    def _draw(self):
        try:
            self.delete("all")
            w = max(2, self.winfo_width())
            h = self._ch
            r = self.app.px(3)
            self.app.rr(self, 0, 0, w, h, r, "#3D3D3D", "", 0)
            if self._indeterminate:
                seg_w = max(self.app.px(24), int(w * 0.28))
                x = int((w + seg_w) * self._anim_pos / 100.0) - seg_w
                x0, x1 = max(0, x), min(w, x + seg_w)
                if x1 > x0:
                    self.app.rr(self, x0, 0, x1, h, min(r, max(1, (x1 - x0) // 2)), ACCENT, "", 0)
            elif self._value > 0:
                fw = max(self.app.px(2), int(w * self._value / 100.0))
                self.app.rr(self, 0, 0, fw, h, min(r, max(1, fw // 2)), ACCENT, "", 0)
        except tk.TclError:
            pass


# ---------------------------------------------------------------- 主窗口
class HaasApp(tk.Tk):
    def __init__(self):
        super().__init__()
        ht.log = _hook_log
        self.files = []
        self.row_widgets = {}
        self.fmt_btns = {}
        self._vad_syncing = False
        self.focusRefPaths = []
        self._wrap_labels = []
        self.vad_params_cache = {k: dict(v) for k, v in ht.VAD_DEFAULTS.items()}
        self._rr_cache = {}
        self._font_cache = {}
        self._char_w_cache = {}
        self._wrap_cache = {}
        self._rewrap_job = None
        self._popup_close = None
        self._drag_hwnd = None
        self._taskbar_overlay = None
        self._taskbar_badge_kind = None
        self._old_wndproc = None
        self._wndproc_cb = None
        self._hicons = None
        self._log_empty = True
        self.speech_devices = self._display_devices(ht.list_speech_devices())
        self.device_items = [(d["id"], d["label"]) for d in self.speech_devices]
        self.device_chips = {d["id"]: d["chip"] for d in self.speech_devices}
        self.default_device = ht.default_speech_device()

        self.dpi = get_system_dpi()
        self.scale = max(1.0, min(4.0, self.dpi / 96.0))
        self._hint_width = self.px(312)
        fams = set(tkfont.families(self))
        self.ui_family = "Microsoft YaHei UI" if "Microsoft YaHei UI" in fams else (
            "Microsoft YaHei" if "Microsoft YaHei" in fams else "Segoe UI")
        self.mono_family = "Cascadia Mono" if "Cascadia Mono" in fams else (
            "Consolas" if "Consolas" in fams else self.ui_family)
        self.icon_family = "Segoe UI Symbol"

        self.configure(bg=BG)
        self.title(WINDOW_TITLE)
        self._set_window_icon()
        scr_w, scr_h = self.winfo_screenwidth(), self.winfo_screenheight()
        w = min(self.px(1140), max(self.px(900), scr_w - self.px(32)))
        h = min(self.px(730), max(self.px(620), scr_h - self.px(72)))
        x = max(0, (scr_w - w) // 2)
        y = max(0, (scr_h - h) // 2)
        self.geometry(f"{w}x{h}+{x}+{y}")
        self.minsize(min(self.px(960), w), min(self.px(640), h))
        self.protocol("WM_DELETE_WINDOW", self._on_close)
        self._build_ui()
        self._load_settings()
        for _w in getattr(ht, "DEFAULTS_CONFIG_WARNINGS", []):
            self._append_log(T("[警告] ", "[Warning] ") + _w, "warn")
        self._sync_ui()
        self._refresh_statuses()
        self.bind_all("<MouseWheel>", self._on_root_wheel, add="+")
        self.after(60, self._after_show_setup)
        self.after(160, self._refresh_devices_async)
        self.after(180, self._deferred_layout)
        self.after(900, self._apply_titlebar_dark)
        self.bind("<FocusIn>", lambda _e: self.after_idle(self._apply_titlebar_dark), add="+")
        self.after(90, self._poll_events)

    # ---------- 基础工具
    def px(self, value):
        return int(round(value * self.scale))

    def font(self, px_size, weight="normal"):
        return (self.ui_family, -max(1, self.px(px_size)), weight)

    def mono_font(self, px_size, weight="normal"):
        return (self.mono_family, -max(1, self.px(px_size)), weight)

    @staticmethod
    def _hex_rgb(color):
        c = color.lstrip("#")
        if len(c) == 3:
            c = "".join(ch * 2 for ch in c)
        return int(c[0:2], 16), int(c[2:4], 16), int(c[4:6], 16)

    def rr_corners(self, radius, ow, fill, outline):
        """抗锯齿圆角 4 角 RGBA 精灵（4x4 子采样，纯标准库）。"""
        key = (radius, ow, fill, outline)
        cached = self._rr_cache.get(key)
        if cached is not None:
            return cached
        R = radius
        fr, fg, fb = self._hex_rgb(fill)
        if ow > 0 and outline:
            orr, org, orb = self._hex_rgb(outline)
            outer_r = float(R)
            inner_r = float(max(0, R - ow))
        else:
            orr, org, orb = fr, fg, fb
            outer_r = float(R)
            inner_r = -1.0
        subs = (0.125, 0.375, 0.625, 0.875) if R <= 14 else (0.25, 0.75)
        nsub = len(subs) * len(subs)
        tl = []
        for py in range(R):
            row = []
            for px in range(R):
                n_outer = 0
                n_inner = 0
                for sy in subs:
                    dy = (py + sy) - R
                    for sx in subs:
                        dx = (px + sx) - R
                        d2 = dx * dx + dy * dy
                        if d2 <= outer_r * outer_r:
                            n_outer += 1
                            if inner_r >= 0:
                                if (px + sx) >= ow and (py + sy) >= ow and d2 <= inner_r * inner_r:
                                    n_inner += 1
                cov = n_outer / float(nsub)
                if cov <= 0.0:
                    row.append((0, 0, 0, 0))
                    continue
                a = int(round(cov * 255))
                if outer_r and n_inner:
                    fi = n_inner / float(nsub)
                    fo = (n_outer - n_inner) / float(nsub)
                    r = (fr * fi + orr * fo) / cov
                    g = (fg * fi + org * fo) / cov
                    b = (fb * fi + orb * fo) / cov
                elif inner_r >= 0 and ow > 0:
                    r, g, b = orr, org, orb
                else:
                    r, g, b = fr, fg, fb
                row.append((int(round(r)), int(round(g)), int(round(b)), a))
            tl.append(row)
        tr = [row[::-1] for row in tl]
        bl = tl[::-1]
        br = [row[::-1] for row in tl[::-1]]
        photos = []
        for grid in (tl, tr, bl, br):
            png = _png_rgba(R, R, grid)
            photos.append(tk.PhotoImage(master=self, data=base64.b64encode(png)))
        result = tuple(photos)
        self._rr_cache[key] = result
        return result

    def rr(self, canvas, x, y, w, h, radius, fill, outline="", ow=0, tags=()):
        """在 Canvas 上画抗锯齿圆角矩形（角精灵 + 矩形拼接）。"""
        x, y, w, h, radius = int(round(x)), int(round(y)), int(round(w)), int(round(h)), int(round(radius))
        ow = int(round(ow)) if outline else 0
        if w <= 0 or h <= 0:
            return
        R = min(radius, w // 2, h // 2)
        if ow and ow * 2 >= min(w, h):
            ow = 0
        if R <= 1:
            canvas.create_rectangle(x, y, x + w - 1, y + h - 1,
                                    fill=(outline if ow else fill), outline="", tags=tags)
            return
        imgs = self.rr_corners(R, ow, fill, outline if ow else "")
        xe, ye = x + w, y + h
        if ow:
            canvas.create_rectangle(x + R, y, xe - R, ye, fill=outline, outline="", tags=tags)
            canvas.create_rectangle(x, y + R, xe, ye - R, fill=outline, outline="", tags=tags)
            canvas.create_rectangle(x + R, y + ow, xe - R, ye - ow, fill=fill, outline="", tags=tags)
            canvas.create_rectangle(x + ow, y + R, xe - ow, ye - R, fill=fill, outline="", tags=tags)
        else:
            canvas.create_rectangle(x + R, y, xe - R, ye, fill=fill, outline="", tags=tags)
            canvas.create_rectangle(x, y + R, xe, ye - R, fill=fill, outline="", tags=tags)
        for img, cx, cy in (
            (imgs[0], x, y), (imgs[1], x + w - R, y),
            (imgs[2], x, y + h - R), (imgs[3], x + w - R, y + h - R),
        ):
            canvas.create_image(cx, cy, anchor="nw", image=img, tags=tags)

    # ---------- 原生窗口图标 / 暗色标题栏 / 拖放
    def _set_window_icon(self):
        try:
            if os.path.isfile(ICON_PATH):
                self.iconbitmap(default=ICON_PATH)
        except Exception:
            pass
        try:
            p = os.path.join(ASSET_DIR, "icon64.png")
            if os.path.isfile(p):
                self._icon_photo = tk.PhotoImage(master=self, file=p)
                self.iconphoto(True, self._icon_photo)
        except Exception:
            self._icon_photo = None

    def _after_show_setup(self):
        self._apply_native_icons()
        self._setup_drop_target()
        self._apply_titlebar_dark()

    def _deferred_layout(self):
        try:
            self.run_card.fit()
            self._apply_titlebar_dark()
        except Exception:
            pass

    def _refresh_devices_async(self):
        """先用上次缓存设备秒开界面，再后台刷新 speech.exe devices（硬件变化时自动更新）。"""
        def work():
            try:
                devs = ht.list_speech_devices(fresh=True)
                EVENTS.put(("devices", devs))
            except Exception:
                pass
        threading.Thread(target=work, daemon=True).start()

    def _display_devices(self, devs):
        if not MASK_HARDWARE:
            return devs
        out = []
        for d in devs:
            d = dict(d)
            if d.get("kind") == "gpu":
                d["name"] = d["short"] = d["capacity"] = "GPU"
                d["label"] = f"{d['id']} · GPU"
                d["chip"] = "Vulkan + DirectML"
            out.append(d)
        return out

    def _apply_devices(self, devs):
        devs = self._display_devices(devs)
        if not devs or devs == self.speech_devices:
            return
        cur = self.deviceSelect.get() or self.default_device
        self.speech_devices = devs
        self.device_items = [(d["id"], d["label"]) for d in devs]
        self.device_chips = {d["id"]: d["chip"] for d in devs}
        self.default_device = ht.default_speech_device()
        target = cur if any(d["id"] == cur for d in devs) else self.default_device
        self.deviceSelect.set_items(self.device_items, target)
        self._sync_ui()

    def _apply_titlebar_dark(self):
        if os.name != "nt":
            return
        try:
            user32 = ctypes.windll.user32
            user32.FindWindowW.restype = ctypes.c_void_p
            user32.FindWindowW.argtypes = [ctypes.c_wchar_p, ctypes.c_wchar_p]
            hwnd = user32.FindWindowW(None, WINDOW_TITLE)
            if not hwnd:
                frame = self.wm_frame()
                hwnd = int(frame, 16) if isinstance(frame, str) else int(frame)
            if not hwnd:
                return
            dwm = ctypes.windll.dwmapi
            dwm.DwmSetWindowAttribute.argtypes = [ctypes.c_void_p, ctypes.c_uint, ctypes.c_void_p, ctypes.c_uint]
            dwm.DwmSetWindowAttribute.restype = ctypes.c_long
            val = ctypes.c_int(1)
            dwm.DwmSetWindowAttribute(hwnd, 20, ctypes.byref(val), ctypes.sizeof(val))
            dwm.DwmSetWindowAttribute(hwnd, 19, ctypes.byref(val), ctypes.sizeof(val))
            # Win11：显式指定标题栏底色/文字色/边框色，避免系统强调色（蓝色）覆盖暗色标题栏
            try:
                caption = ctypes.c_uint(0x002A2A2A)   # COLORREF 0x00BBGGRR -> #2A2A2A
                textc = ctypes.c_uint(0x00F3F3F3)     # #F3F3F3
                border = ctypes.c_uint(0x003A3A3A)    # #3A3A3A
                dwm.DwmSetWindowAttribute(hwnd, 35, ctypes.byref(caption), ctypes.sizeof(caption))
                dwm.DwmSetWindowAttribute(hwnd, 36, ctypes.byref(textc), ctypes.sizeof(textc))
                dwm.DwmSetWindowAttribute(hwnd, 34, ctypes.byref(border), ctypes.sizeof(border))
            except Exception:
                pass
            rv = ctypes.c_int(2)
            dwm.DwmSetWindowAttribute(hwnd, 33, ctypes.byref(rv), ctypes.sizeof(rv))
        except Exception:
            pass

    def _apply_native_icons(self):
        """WM_SETICON 按当前 DPI 加载清晰大/小图标，并设置暗色标题栏。"""
        try:
            if not os.path.isfile(ICON_PATH):
                return
            frame = self.wm_frame()
            hwnd = int(frame, 16) if isinstance(frame, str) else int(frame)
            if not hwnd:
                return
            self._apply_titlebar_dark()
            user32 = ctypes.windll.user32
            user32.LoadImageW.restype = ctypes.c_void_p
            user32.LoadImageW.argtypes = [ctypes.c_void_p, ctypes.c_wchar_p, ctypes.c_uint,
                                          ctypes.c_int, ctypes.c_int, ctypes.c_uint]
            user32.SendMessageW.restype = ctypes.c_void_p
            user32.SendMessageW.argtypes = [ctypes.c_void_p, ctypes.c_uint, ctypes.c_size_t, ctypes.c_void_p]
            try:
                fn = user32.GetSystemMetricsForDpi
                fn.argtypes = [ctypes.c_int, ctypes.c_uint]
                fn.restype = ctypes.c_int
                big = fn(11, self.dpi) or 64
                small = fn(49, self.dpi) or 32
            except Exception:
                big, small = max(64, 32 * int(self.scale)), max(32, 16 * int(self.scale))
            hbig = user32.LoadImageW(None, ICON_PATH, 1, big, big, 0x0010)
            hsmall = user32.LoadImageW(None, ICON_PATH, 1, small, small, 0x0010)
            if not hbig and not hsmall:
                return
            if hbig:
                user32.SendMessageW(hwnd, 0x0080, 1, hbig)
                user32.SendMessageW(hwnd, 0x0080, 2, hbig)
            if hsmall:
                user32.SendMessageW(hwnd, 0x0080, 0, hsmall)
            try:
                user32.SetClassLongPtrW.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_void_p]
                user32.SetClassLongPtrW.restype = ctypes.c_void_p
                if hbig:
                    user32.SetClassLongPtrW(hwnd, -14, hbig)
                if hsmall:
                    user32.SetClassLongPtrW(hwnd, -34, hsmall)
            except Exception:
                pass
            self._hicons = (hbig, hsmall)
        except Exception:
            pass

    def _setup_drop_target(self):
        """原生 WM_DROPFILES 拖放：整窗支持从资源管理器拖入文件/文件夹。"""
        if os.name != "nt":
            return
        try:
            user32 = ctypes.windll.user32
            shell32 = ctypes.windll.shell32
            frame = self.wm_frame()
            hwnd = int(frame, 16) if isinstance(frame, str) else int(frame)
            if not hwnd:
                return
            shell32.DragAcceptFiles.argtypes = [ctypes.c_void_p, ctypes.c_bool]
            shell32.DragAcceptFiles(ctypes.c_void_p(hwnd), True)
            LRESULT = ctypes.c_ssize_t
            WNDPROC = ctypes.WINFUNCTYPE(LRESULT, ctypes.c_void_p, ctypes.c_uint,
                                         ctypes.c_uint64, ctypes.c_ssize_t)
            user32.SetWindowLongPtrW.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_void_p]
            user32.SetWindowLongPtrW.restype = ctypes.c_void_p
            user32.CallWindowProcW.argtypes = [ctypes.c_void_p, ctypes.c_void_p, ctypes.c_uint,
                                               ctypes.c_uint64, ctypes.c_ssize_t]
            user32.CallWindowProcW.restype = LRESULT
            shell32.DragQueryFileW.argtypes = [ctypes.c_void_p, ctypes.c_uint, ctypes.c_void_p, ctypes.c_uint]
            shell32.DragQueryFileW.restype = ctypes.c_uint
            shell32.DragFinish.argtypes = [ctypes.c_void_p]

            def _wndproc(h, msg, wp, lp):
                if msg == 0x0233:  # WM_DROPFILES
                    paths = []
                    try:
                        hdrop = ctypes.c_void_p(wp)
                        cnt = shell32.DragQueryFileW(hdrop, 0xFFFFFFFF, None, 0)
                        for i in range(cnt):
                            n = shell32.DragQueryFileW(hdrop, i, None, 0)
                            buf = ctypes.create_unicode_buffer(n + 1)
                            shell32.DragQueryFileW(hdrop, i, ctypes.cast(buf, ctypes.c_void_p), n + 1)
                            if buf.value:
                                paths.append(buf.value)
                        shell32.DragFinish(hdrop)
                    except Exception:
                        pass
                    if paths:
                        # 注意：WNDPROC 在 Tk mainloop 释放 GIL 的回调中执行，
                        # 这里只入队，绝不能调用任何 Tk/Tcl API（否则会触发 PyEval_RestoreThread 崩溃）
                        with _DROP_LOCK:
                            _DROP_PATHS.extend(paths)
                    return 0
                return user32.CallWindowProcW(self._old_wndproc, h, msg, wp, lp)

            self._wndproc_cb = WNDPROC(_wndproc)
            old = user32.SetWindowLongPtrW(ctypes.c_void_p(hwnd), -4,
                                           ctypes.cast(self._wndproc_cb, ctypes.c_void_p))
            self._old_wndproc = old
            self._drag_hwnd = hwnd
        except Exception:
            pass

    def _handle_drop(self, paths):
        try:
            self.dropZone.flash_drag()
        except Exception:
            pass
        self.add_paths(paths)

    def _is_descendant(self, widget, ancestor):
        try:
            w = widget
            while w is not None:
                if w == ancestor:
                    return True
                w = w.master
        except Exception:
            return False
        return False

    def _on_root_wheel(self, e):
        try:
            w = self.winfo_containing(e.x_root, e.y_root)
        except Exception:
            w = None
        if w is not None and self._is_descendant(w, self.file_scroll.canvas):
            self.file_scroll.scroll_units(-3 if e.delta > 0 else 3)
            return "break"
        if w is not None and self._is_descendant(w, self.opts_scroll.canvas):
            self.opts_scroll.scroll_units(-3 if e.delta > 0 else 3)
            return "break"
        return None

    # ---------- UI 构建
    def _hline(self, parent, side="top"):
        ln = tk.Frame(parent, bg=HLINE, height=max(1, self.px(1)))
        ln.pack(side=side, fill="x")
        return ln

    def _label(self, parent, text, size=11.5, color=MUTED, bold=False, bg=CARD):
        return tk.Label(parent, text=text, bg=bg, fg=color,
                        font=self.font(size, "bold" if bold else "normal"), anchor="w")

    def _hint(self, parent, text="", bg=CARD):
        lb = tk.Label(parent, text="", bg=bg, fg=HINT, font=self.font(11),
                      anchor="w", justify="left")
        lb._font_spec = self.font(11)
        lb._raw_text = text
        lb._hint_like = True
        self._wrap_labels.append(lb)
        if text:
            lb.configure(text=self._wrap_text(text, lb._font_spec, self._hint_width))
        return lb

    def _tkfont(self, spec):
        f = self._font_cache.get(spec)
        if f is None:
            f = tkfont.Font(font=spec)
            self._font_cache[spec] = f
        return f

    def _wrap_text(self, text, font, max_px):
        """按像素宽度换行，兼容无空格中文/日文（避免 Tk 只在空格处断行）。"""
        if not text:
            return ""
        key = (text, font, max_px)
        hit = self._wrap_cache.get(key)
        if hit is not None:
            return hit
        f = self._tkfont(font)
        cw = self._char_w_cache.setdefault(font, {})
        def w_of(s):
            total = 0
            for c in s:
                w = cw.get(c)
                if w is None:
                    w = f.measure(c)
                    cw[c] = w
                total += w
            return total
        lines = []
        cur = ""
        cur_w = 0
        for ch in text:
            if ch == "\n":
                lines.append(cur)
                cur = ""
                cur_w = 0
                continue
            w = cw.get(ch)
            if w is None:
                w = f.measure(ch)
                cw[ch] = w
            if not cur or cur_w + w <= max_px:
                cur += ch
                cur_w += w
                continue
            # 尽量不拆开英文/数字单词
            if (ch.isascii() and (ch.isalnum() or ch in "._-/+")) and cur and (cur[-1].isascii() and (cur[-1].isalnum() or cur[-1] in "._-/+")):
                idx = max(cur.rfind(" "), cur.rfind("·"), cur.rfind("（"))
                if idx > len(cur) // 2:
                    lines.append(cur[:idx].rstrip())
                    cur = cur[idx:].lstrip() + ch
                    cur_w = w_of(cur)
                    continue
            lines.append(cur.rstrip())
            cur = ch.lstrip()
            cur_w = w_of(cur)
        if cur or not lines:
            lines.append(cur)
        out = "\n".join(lines)
        if len(self._wrap_cache) > 512:
            self._wrap_cache.clear()
        self._wrap_cache[key] = out
        return out

    def _set_hint_text(self, label, text):
        label._raw_text = text
        try:
            fs = getattr(label, "_font_spec", self.font(11))
            label.configure(text=self._wrap_text(text, fs, self._hint_width))
        except tk.TclError:
            pass

    def _rewrap_hints(self):
        for lbl in list(self._wrap_labels):
            try:
                raw = getattr(lbl, "_raw_text", "")
                fs = getattr(lbl, "_font_spec", self.font(11))
                lbl.configure(text=self._wrap_text(raw, fs, self._hint_width))
                lbl.configure(wraplength=0)
            except tk.TclError:
                pass

    def _collapsible(self, parent, title, bottom=11):
        """默认折叠的分组：返回内部 body，点击标题行展开/收起。"""
        p = self.px
        wrap = tk.Frame(parent, bg=CARD)
        wrap.pack(fill="x", pady=(0, p(bottom)))
        hdr = tk.Frame(wrap, bg=CARD, cursor="hand2")
        hdr.pack(fill="x")
        arrow = tk.Label(hdr, text="▸", bg=CARD, fg=TEXT2, font=self.font(11.5, "bold"),
                         width=2, anchor="w", cursor="hand2")
        arrow.pack(side="left")
        lab = tk.Label(hdr, text=title, bg=CARD, fg=TEXT, font=self.font(11.5, "bold"),
                       anchor="w", cursor="hand2")
        lab.pack(side="left", fill="x", expand=True)
        body = tk.Frame(wrap, bg=CARD)
        state = {"open": False}

        def toggle(_e=None):
            state["open"] = not state["open"]
            if state["open"]:
                body.pack(fill="x", pady=(p(6), 0))
                arrow.configure(text="▾", fg=ACCENT)
            else:
                body.pack_forget()
                arrow.configure(text="▸", fg=TEXT2)
            self.after_idle(lambda: self.opts_scroll._update_scrollregion())

        for w in (hdr, arrow, lab):
            w.bind("<Button-1>", toggle)
        def hover(on):
            if not state["open"]:
                lab.configure(fg=ACCENT if on else TEXT)
        hdr.bind("<Enter>", lambda _e: hover(True))
        hdr.bind("<Leave>", lambda _e: hover(False))
        return body

    def _build_ui(self):
        p = self.px
        outer = tk.Frame(self, bg=BG)
        outer.pack(fill="both", expand=True, padx=p(20), pady=(p(12), p(14)))

        # ---- 顶栏
        header = tk.Frame(outer, bg=BG)
        header.pack(fill="x", pady=(0, p(10)))
        logo_lbl = tk.Label(header, bg=BG)
        try:
            icon_p = os.path.join(ASSET_DIR, "icon512.png")
            if not os.path.isfile(icon_p):
                icon_p = os.path.join(ASSET_DIR, "icon256.png")
            if os.path.isfile(icon_p):
                raw = tk.PhotoImage(master=self, file=icon_p)
                target = max(1, self.px(44))
                factor = max(1, int(round(raw.width() / float(target))))
                self._logo_img = raw.subsample(factor, factor) if factor > 1 else raw
                logo_lbl.configure(image=self._logo_img)
        except Exception:
            pass
        logo_lbl.pack(side="left", padx=(0, p(10)))
        tv = tk.Frame(header, bg=BG)
        tv.pack(side="left")
        tr = tk.Frame(tv, bg=BG)
        tr.pack(anchor="w")
        tk.Label(tr, text=T("Haas 字幕工坊", "Haas Subtitle Studio"), bg=BG, fg=TEXT,
                 font=self.font(20, "bold")).pack(side="left")
        Pill(tr, self, T("Haas-ja-v1.5 · 日语识别", "Haas-ja-v1.5 · Japanese ASR"), bg="#1F3345", fg=ACCENT, border="#2C5873",
             height=22, font_size=11, padx=10).pack(side="left", padx=(p(8), 0))
        Pill(tr, self, APP_VERSION, bg="#2B2B2B", fg=TEXT2, border="#3A3A3A",
             height=22, font_size=10.5, padx=8).pack(side="left", padx=(p(6), 0))
        tk.Label(tv, text=T("音频 / 视频 → SRT 字幕 · LRC 歌词　·　本地离线推理",
                            "Audio / Video → SRT subtitles · LRC lyrics　·　Local offline inference"),
                 bg=BG, fg=MUTED, font=self.font(11.5)).pack(anchor="w", pady=(p(2), 0))
        _default_chip = self.device_chips.get(self.default_device, self.default_device)
        self.chipDev = Pill(header, self, "✦  " + _default_chip, bg="#2B2B2B", fg=TEXT2,
                            border="#3A3A3A", height=26, font_size=11.5, padx=11, radius=13)
        self.chipDev.pack(side="right", padx=(p(8), 0))
        self.chipLang = Pill(header, self, T("●  日本語 ja · 固定日语输出", "●  日本語 ja · Japanese output only"),
                             bg="#2B2B2B", fg=TEXT2,
                             border="#3A3A3A", height=26, font_size=11.5, padx=11, radius=13)
        self.chipLang.pack(side="right")

        # ---- 主体
        body = tk.Frame(outer, bg=BG)
        body.pack(fill="both", expand=True)
        left = tk.Frame(body, bg=BG)
        left.pack(side="left", fill="both", expand=True)
        right = tk.Frame(body, bg=BG, width=p(360))
        right.pack(side="right", fill="y", padx=(p(10), 0))
        right.pack_propagate(False)
        left.grid_rowconfigure(0, weight=155)
        left.grid_rowconfigure(1, weight=100)
        left.grid_columnconfigure(0, weight=1)

        # ---- 左上：文件
        files_card = RoundedCard(left, self, padding=6, stretch=True)
        self.files_card = files_card
        files_card.grid(row=0, column=0, sticky="nsew", pady=(0, p(10)))
        fin = files_card.inner
        fh = tk.Frame(fin, bg=CARD)
        fh.pack(fill="x", padx=p(6), pady=(p(2), p(3)))
        self._label(fh, T("文件", "Files"), size=13.5, color=TEXT, bold=True).pack(side="left")
        self.badge = Pill(fh, self, "0", bg="#1F3345", fg=ACCENT, border="", height=18,
                          font_size=11, bold=True, padx=7, radius=9)
        self.badge.pack(side="left", padx=(p(6), 0))
        self.btnClear = FlatButton(fh, self, T("清空", "Clear"), self.clear_files, kind="ghost", height=28)
        self.btnClear.pack(side="right", padx=(p(4), 0))
        self.btnAddFolder = FlatButton(fh, self, T("添加文件夹", "Add Folder"), self.pick_folder, kind="subtle", height=28)
        self.btnAddFolder.pack(side="right", padx=(p(4), 0))
        self.btnAddFiles = FlatButton(fh, self, T("添加文件", "Add Files"), self.pick_files, kind="subtle", height=28)
        self.btnAddFiles.pack(side="right")
        self._hline(fin)
        dz_wrap = tk.Frame(fin, bg=CARD)
        dz_wrap.pack(fill="x", padx=p(4), pady=(p(2), p(2)))
        self.dropZone = DropZone(
            dz_wrap, self,
            T("点击选择文件，或把音视频拖到这里", "Click to choose files, or drag audio / video here"),
            T("支持 mp3 · wav · flac · m4a · aac · ogg · opus · wma · mp4 · mkv · avi · mov · webm · flv · wmv · ts",
              "Supports mp3 · wav · flac · m4a · aac · ogg · opus · wma · mp4 · mkv · avi · mov · webm · flv · wmv · ts"),
            command=self.pick_files, bg=CARD, height=54)
        self.dropZone.pack(fill="x")
        # 底部固定区先按 bottom 打包，剩余空间再留给文件列表，避免高 DPI 下输出目录/底部被挤出卡片
        foot = tk.Frame(fin, bg=CARD)
        foot.pack(side="bottom", fill="x", padx=p(6), pady=(p(4), p(3)))
        self.btnOpenOut = FlatButton(foot, self, T("打开输出目录", "Open Output Folder"), self.open_output_dir,
                                     kind="ghost", height=28)
        self.btnOpenOut.pack(side="left")
        tk.Label(foot, text=T("已存在的字幕默认跳过；勾选“覆盖已有”可重新生成",
                              "Existing subtitles are skipped; tick “Overwrite” to regenerate"),
                 bg=CARD, fg=HINT, font=self.font(11)).pack(side="right")
        self._hline(fin, side="bottom")
        out_row = tk.Frame(fin, bg=CARD)
        out_row.pack(side="bottom", fill="x", padx=p(6), pady=(p(4), p(4)))
        self._label(out_row, T("输出目录", "Output Folder"), size=11.5).pack(side="left", padx=(0, p(8)))
        self.chkOverwrite = WinCheck(out_row, self, T("覆盖已有", "Overwrite"), tk.BooleanVar(value=False),
                                     command=lambda: self._on_change(), bg=CARD, fg=TEXT2)
        self.chkOverwrite.pack(side="right", padx=(p(8), 0))
        self.btnPickOut = FlatButton(out_row, self, T("选择…", "Browse…"), self.pick_output_dir,
                                     kind="subtle", height=28)
        self.btnPickOut.pack(side="right", padx=(p(6), 0))
        self.outField = TextField(out_row, self, placeholder=T("留空 = 输出到源文件旁", "Empty = save next to source"),
                                  command=lambda: self._on_change(save=False), bg=CARD, height=30)
        self.outField.pack(side="left", fill="x", expand=True)
        self._hline(fin, side="bottom")
        self.file_scroll = ScrollArea(fin, self, bg=CARD)
        self.file_scroll.pack(fill="both", expand=True)
        self.file_inner = self.file_scroll.inner

        # ---- 左下：日志
        log_card = RoundedCard(left, self, padding=6, stretch=True)
        self.log_card = log_card
        log_card.grid(row=1, column=0, sticky="nsew")
        lin = log_card.inner
        lh = tk.Frame(lin, bg=CARD)
        lh.pack(fill="x", padx=p(6), pady=(p(2), p(3)))
        self._label(lh, T("日志", "Log"), size=13.5, color=TEXT, bold=True).pack(side="left")
        self.btnClearLog = FlatButton(lh, self, T("清空", "Clear"), self._clear_log, kind="ghost", height=28)
        self.btnClearLog.pack(side="right")
        self._hline(lin)
        log_wrap = tk.Frame(lin, bg=CARD)
        log_wrap.pack(fill="both", expand=True)
        self.logText = tk.Text(log_wrap, bg="#232323", fg=TEXT2, relief="flat", bd=0,
                               highlightthickness=0, wrap="word", height=1, width=1,
                               padx=p(10), pady=p(6), insertwidth=0,
                               selectbackground="#2C5873", selectforeground=TEXT,
                               font=self.mono_font(11.5), state="disabled")
        self.logScroll = SlimScrollbar(log_wrap, self, self.logText.yview, bg=CARD, width=8)
        self.logScroll.pack(side="right", fill="y")
        self.logText.pack(side="left", fill="both", expand=True)
        self.logText.configure(yscrollcommand=self.logScroll.set)
        self.logText.tag_configure("ts", foreground="#7F7F7F")
        self.logText.tag_configure("plain", foreground=TEXT2)
        self.logText.tag_configure("err", foreground="#FF99A4")
        self.logText.tag_configure("warn", foreground="#FFB95C")
        self.logText.tag_configure("ok", foreground="#8CD9A8")
        self.logText.tag_configure("placeholder", foreground="#666666")
        self.logText.bind("<MouseWheel>", self._on_log_wheel)
        self.logText.bind("<Button-1>", self._focus_log, add="+")
        self._show_log_placeholder()

        # ---- 右列：设置 + 运行
        run_card = RoundedCard(right, self, padding=8, stretch=False)
        self.run_card = run_card
        run_card.pack(side="bottom", fill="x", pady=(p(10), 0))
        rinner = tk.Frame(run_card.inner, bg=CARD)
        rinner.pack(fill="x", padx=p(6), pady=p(2))
        self.btnStart = FlatButton(rinner, self, T("▶  开始生成", "▶  Start"), self.start_work, kind="primary",
                                   height=38, fill_x=True)
        self.btnStart.pack(fill="x")
        self.statusMain = tk.Label(rinner, text=T("就绪 · 添加文件后点击“开始生成”", "Ready · add files and click “Start”"), bg=CARD,
                                   fg=TEXT2, font=self.font(11.5), anchor="w", justify="left")
        self.statusMain.pack(fill="x", pady=(p(7), p(6)))
        self.progress = ProgressBar(rinner, self, bg=CARD, height=6)
        self.progress.pack(fill="x")
        self._stage_current = None

        opts_card = RoundedCard(right, self, padding=6, stretch=True)
        self.opts_card = opts_card
        opts_card.pack(side="top", fill="both", expand=True)
        oin = opts_card.inner
        oh = tk.Frame(oin, bg=CARD)
        oh.pack(fill="x", padx=p(6), pady=(p(2), p(3)))
        self._label(oh, T("设置", "Settings"), size=13.5, color=TEXT, bold=True).pack(side="left")
        self._hline(oin)
        self.opts_scroll = ScrollArea(oin, self, bg=CARD)
        self.opts_scroll.pack(fill="both", expand=True)
        ob_frame = tk.Frame(self.opts_scroll.inner, bg=CARD)
        ob_frame.pack(fill="x", padx=(p(6), p(10)), pady=(p(6), p(8)))
        ob_frame.bind("<Configure>", self._on_opts_body_conf)
        ob = ob_frame

        def section_gap(widget, bottom=11, top=0):
            widget.pack(fill="x", pady=(p(top), p(bottom)))
            return widget

        self._label(ob, T("输出格式", "Output Formats")).pack(anchor="w", pady=(0, p(4)))
        fmt_row = tk.Frame(ob, bg=CARD)
        fmt_row.pack(fill="x", pady=(0, p(11)))
        for key, text, default in [("srt", T("SRT 字幕", "SRT"), True), ("lrc", T("LRC 歌词", "LRC"), True),
                                   ("vtt", "VTT", False), ("json", "JSON tokens", False)]:
            b = FlatButton(fmt_row, self, text, command=lambda: self._on_change(),
                           kind="chip", checkable=True, checked=default, height=26)
            b.pack(side="left", padx=(0, p(5)))
            self.fmt_btns[key] = b

        self._label(ob, T("识别风格", "Transcript Style")).pack(anchor="w", pady=(0, p(4)))
        self.mode_var = tk.StringVar(value="verbatim")
        self.modeSeg = Segmented(ob, self, [(T("verbatim 原话", "verbatim"), "verbatim"), (T("intended 整理", "intended"), "intended")],
                                 self.mode_var, command=lambda: self._on_change(), bg=CARD, height=30)
        self.modeSeg.pack(anchor="w")
        self.modeHint = self._hint(ob, "")
        self.modeHint.pack(fill="x", pady=(p(4), p(11)))

        self._label(ob, T("切段方式  VAD", "Segmentation  VAD")).pack(anchor="w", pady=(0, p(4)))
        self.vadSelect = ComboEx(ob, self, VAD_ITEMS, value="whisper",
                                 command=self._on_vad_changed, bg=CARD)
        self.vadSelect.pack(fill="x", pady=(0, p(4)))
        self.vadHint = self._hint(ob, "")
        self.vadHint.pack(fill="x", pady=(0, p(8)))

        vpg = tk.Frame(ob, bg=CARD)
        vpg.pack(fill="x", pady=(0, p(8)))
        vpg.grid_columnconfigure(0, weight=1, uniform="vadcol")
        vpg.grid_columnconfigure(1, weight=1, uniform="vadcol")
        self._label(vpg, T("阈值 (0.10~0.90)", "Threshold (0.10-0.90)")).grid(row=0, column=0, sticky="w", pady=(0, p(3)), padx=(0, p(4)))
        self._label(vpg, T("最短语音 (ms)", "Min Speech (ms)")).grid(row=0, column=1, sticky="w", pady=(0, p(3)), padx=(p(4), 0))
        self._wd = ht.VAD_DEFAULTS.get("whisper", {"threshold": 0.5, "min_speech": 300, "min_silence": 100, "pad": 200})
        self.vadThreshold = NumberField(vpg, self, self._wd["threshold"], 0.10, 0.90, 0.05, decimals=2,
                                        command=self._on_vad_param_change, bg=CARD, height=30)
        self.vadThreshold.grid(row=1, column=0, sticky="ew", padx=(0, p(4)))
        self.vadMinSpeech = NumberField(vpg, self, self._wd["min_speech"], 0, 5000, 10, decimals=0,
                                        command=self._on_vad_param_change, bg=CARD, height=30)
        self.vadMinSpeech.grid(row=1, column=1, sticky="ew", padx=(p(4), 0))
        self._label(vpg, T("最短静音 (ms)", "Min Silence (ms)")).grid(row=2, column=0, sticky="w", pady=(p(7), p(3)), padx=(0, p(4)))
        self._label(vpg, T("前后补边 (ms)", "Padding (ms)")).grid(row=2, column=1, sticky="w", pady=(p(7), p(3)), padx=(p(4), 0))
        self.vadMinSilence = NumberField(vpg, self, self._wd["min_silence"], 0, 5000, 10, decimals=0,
                                         command=self._on_vad_param_change, bg=CARD, height=30)
        self.vadMinSilence.grid(row=3, column=0, sticky="ew", padx=(0, p(4)))
        self.vadPad = NumberField(vpg, self, self._wd["pad"], 0, 2000, 10, decimals=0,
                                  command=self._on_vad_param_change, bg=CARD, height=30)
        self.vadPad.grid(row=3, column=1, sticky="ew", padx=(p(4), 0))

        vbtn_row = tk.Frame(ob, bg=CARD)
        vbtn_row.pack(fill="x", pady=(0, p(5)))
        self.btnVadReset = FlatButton(vbtn_row, self, T("重置默认", "Reset Defaults"), self.reset_vad_defaults,
                                      kind="subtle", height=28)
        self.btnVadReset.pack(side="left", padx=(0, p(5)))
        self.btnVadTest = FlatButton(vbtn_row, self, T("测试 VAD", "Test VAD"), self.test_vad, kind="subtle", height=28)
        self.btnVadTest.pack(side="left")
        _tip3 = Tooltip(self.btnVadReset, self, T(
            f"重新读取同目录 {ht.DEFAULTS_CONFIG_NAME}，把 VAD 参数、每段秒数、单行字数恢复为配置文件里的默认值",
            f"Re-read {ht.DEFAULTS_CONFIG_NAME} from the app folder and restore VAD parameters, segment length and line length to its defaults"))
        _tip4 = Tooltip(self.btnVadTest, self, T(
            "用当前参数只测试列表第 1 个文件的 VAD 语音区间检测（不做语音识别）",
            "Test VAD voice-region detection on the first listed file with current settings (no speech recognition)"))
        self.vadDefaultsHint = self._hint(ob, "")
        self.vadDefaultsHint.pack(fill="x", pady=(0, p(11)))

        cg = tk.Frame(ob, bg=CARD)
        cg.pack(fill="x", pady=(0, p(11)))
        cg.grid_columnconfigure(0, weight=1, uniform="chcol")
        cg.grid_columnconfigure(1, weight=1, uniform="chcol")
        self._label(cg, T("每段秒数", "Segment (s)")).grid(row=0, column=0, sticky="w", pady=(0, p(3)), padx=(0, p(5)))
        self._label(cg, T("单行字数", "Max chars/line")).grid(row=0, column=1, sticky="w", pady=(0, p(3)), padx=(p(5), 0))
        self.chunk = NumberField(cg, self, ht.DEFAULT_CHUNK_SEC, 8, 28, 1, decimals=0,
                                 command=lambda: self._on_change(), bg=CARD, height=30)
        self.chunk.grid(row=1, column=0, sticky="ew", padx=(0, p(5)))
        self.maxChars = NumberField(cg, self, ht.DEFAULT_MAX_CHARS, 10, 40, 1, decimals=0,
                                    command=lambda: self._on_change(), bg=CARD, height=30)
        self.maxChars.grid(row=1, column=1, sticky="ew", padx=(p(5), 0))

        self._label(ob, T("推理设备", "Inference Device")).pack(anchor="w", pady=(0, p(4)))
        self.deviceSelect = ComboEx(ob, self, self.device_items, value=self.default_device,
                                    command=lambda: self._sync_ui(), bg=CARD)
        self.deviceSelect.pack(fill="x", pady=(0, p(6)))

        # 说话人 Focus（ReDimNet2-B6 声纹锁人）——默认折叠，放在设置区最下面
        fb = self._collapsible(ob, T("说话人 Focus  ReDimNet2-B6", "Speaker Focus  ReDimNet2-B6"))
        self.focusEnabledVar = tk.BooleanVar(value=False)
        self.chkFocus = WinCheck(
            fb, self, T("启用 Focus 声纹锁人", "Enable Focus voice lock"),
            self.focusEnabledVar, command=self._on_focus_changed, bg=CARD, fg=TEXT2)
        self.chkFocus.pack(anchor="w", pady=(0, p(5)))
        frow = tk.Frame(fb, bg=CARD)
        frow.pack(fill="x", pady=(0, p(4)))
        self.btnFocusRef = FlatButton(frow, self, T("选择参考…", "Select Ref…"), self.pick_focus_ref,
                                      kind="subtle", height=28)
        self.btnFocusRef.pack(side="left", padx=(0, p(6)))
        self.focusRefLabel = tk.Label(frow, text=T("未选择参考音频", "No reference audio selected"), bg=CARD, fg=HINT,
                                      font=self.font(10.5), anchor="w")
        self.focusRefLabel.pack(side="left", fill="x", expand=True)
        self.focusMergeVar = tk.BooleanVar(value=True)
        self.chkFocusMerge = WinCheck(
            fb, self, T("合并为一条轨（关闭则按角色分轨）", "Merge tracks (off = split per role)"),
            self.focusMergeVar, command=lambda: self._on_change(), bg=CARD, fg=TEXT2)
        self.chkFocusMerge.pack(anchor="w", pady=(p(3), p(5)))
        self.focusHint = self._hint(fb, T(
            "可一次选择多个参考音频（每个文件对应一个角色，文件名即角色名），每个参考需为目标说话人 0.5～60 秒干净独白，未选择时无法开始。默认合并为一条字幕/歌词轨；关闭“合并”后按角色分别输出（如 原文件名_角色名.srt）",
            "Select one or more reference clips at once (one file per role; the file name becomes the role name). Each clip must be 0.5–60 s of clean monologue from that speaker; Start is blocked until a reference is chosen. Tracks are merged into one subtitle/lyric file by default; turn Merge off to write separate files per role (e.g. input_role.srt)"))
        self.focusHint.pack(fill="x", pady=(0, p(2)))

        # 双耳分轨识别——默认折叠
        sb = self._collapsible(ob, T("双耳分轨识别", "Binaural Split"))
        self.stereoSplitVar = tk.BooleanVar(value=False)
        self.chkStereo = WinCheck(
            sb, self, T("启用双耳分轨（自动判断独立左右声道）", "Enable binaural split (auto-detect L/R)"),
            self.stereoSplitVar, command=lambda: self._on_change(), bg=CARD, fg=TEXT2)
        self.chkStereo.pack(anchor="w", pady=(0, p(4)))
        self.stereoHint = self._hint(sb, T(
            "先分析 50ms 帧 L/R 能量与相关性：判为独立双耳语音才分轨分别识别，否则自动按左右平均混音；最终仍合并为一个字幕/歌词文件",
            "Analyzes 50 ms L/R energy and correlation: only independent binaural speech is split and recognized per channel, otherwise it is mixed as the left/right average; results are merged into one subtitle/lyrics file"))
        self.stereoHint.pack(fill="x", pady=(0, p(2)))

        # 底部运行状态换行宽度
        rinner.bind("<Configure>", lambda e: self.statusMain.configure(wraplength=max(p(100), e.width - p(2))))

    def _on_opts_body_conf(self, e):
        # 右侧额外留出安全边距，避免提示文字贴到或钻到滚动条下面
        new_w = max(self.px(120), e.width - self.px(14))
        if abs(new_w - self._hint_width) < 2:
            return
        self._hint_width = new_w
        if self._rewrap_job is None:
            self._rewrap_job = self.after_idle(self._do_rewrap_hints)

    def _do_rewrap_hints(self):
        self._rewrap_job = None
        self._rewrap_hints()

    # ---------- 日志
    def _show_log_placeholder(self):
        self.logText.configure(state="normal")
        self.logText.delete("1.0", "end")
        self.logText.insert("end", T("暂无日志\n", "No logs yet\n"), "placeholder")
        self.logText.configure(state="disabled")
        self._log_empty = True

    def _clear_log(self):
        self._show_log_placeholder()

    def _focus_log(self, _e=None):
        pass

    def _on_log_wheel(self, e):
        self.logText.yview_scroll(-3 if e.delta > 0 else 3, "units")
        return "break"

    def _append_log(self, msg, level=""):
        try:
            self.logText.configure(state="normal")
            if self._log_empty:
                self.logText.delete("1.0", "end")
                self._log_empty = False
            ts = time.strftime("%H:%M:%S")
            self.logText.insert("end", f"[{ts}] ", ("ts",))
            tag = level if level in ("err", "warn", "ok") else "plain"
            self.logText.insert("end", msg + "\n", (tag,))
            lines = int(self.logText.index("end-1c").split(".")[0])
            if lines > 4000:
                self.logText.delete("1.0", f"{lines - 3990}.0")
            self.logText.configure(state="disabled")
            self.logText.see("end")
        except tk.TclError:
            pass

    def _native_hwnd(self):
        try:
            frame = self.wm_frame()
            return int(frame, 16) if isinstance(frame, str) else int(frame)
        except Exception:
            return 0

    def _is_app_foreground(self):
        """当前前台窗口是否属于 Haas 字幕工坊（含本进程的弹窗/对话框）。"""
        if os.name != "nt":
            return False
        try:
            user32 = ctypes.windll.user32
            user32.GetForegroundWindow.restype = ctypes.c_void_p
            user32.GetWindowThreadProcessId.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_ulong)]
            user32.GetWindowThreadProcessId.restype = ctypes.c_ulong
            fg = user32.GetForegroundWindow()
            if not fg:
                return False
            pid = ctypes.c_ulong(0)
            user32.GetWindowThreadProcessId(ctypes.c_void_p(fg), ctypes.byref(pid))
            return int(pid.value) == os.getpid()
        except Exception:
            return False

    def _show_taskbar_badge(self, kind):
        if os.name != "nt":
            return
        hwnd = self._native_hwnd()
        if not hwnd:
            return
        self._taskbar_badge_kind = kind
        try:
            if self._taskbar_overlay is None:
                self._taskbar_overlay = TaskbarOverlay()
            self._taskbar_overlay.show(hwnd, kind)
        except Exception:
            pass

    def _clear_taskbar_badge(self):
        self._taskbar_badge_kind = None
        if os.name != "nt":
            return
        try:
            if self._taskbar_overlay is not None:
                hwnd = self._native_hwnd()
                if hwnd:
                    self._taskbar_overlay.clear(hwnd)
        except Exception:
            pass

    def _on_close(self):
        global _RUNNING, _TESTING
        if _RUNNING or _TESTING:
            if not messagebox.askyesno(T("Haas 字幕工坊", "Haas Subtitle Studio"),
                                       T("任务正在运行，确定退出吗？", "A task is running. Exit anyway?"), parent=self):
                return
        try:
            self._clear_taskbar_badge()
            if self._taskbar_overlay is not None:
                self._taskbar_overlay.close(self._native_hwnd())
                self._taskbar_overlay = None
        except Exception:
            pass
        try:
            self._save_settings()
        except Exception:
            pass
        try:
            self.destroy()
        except Exception:
            pass

    # ---------- 状态/设置
    def _on_change(self, save=True):
        self._sync_ui()
        if save:
            self._save_settings()

    def _apply_vad_params(self, params):
        self._vad_syncing = True
        try:
            self.vadThreshold.set_value(float(params.get("threshold", 0.5)))
            self.vadMinSpeech.set_value(int(params.get("min_speech", 300)))
            self.vadMinSilence.set_value(int(params.get("min_silence", 100)))
            self.vadPad.set_value(int(params.get("pad", 200)))
        finally:
            self._vad_syncing = False

    def _current_vad_params(self):
        return {
            "threshold": round(float(self.vadThreshold.get()), 2),
            "min_speech": int(self.vadMinSpeech.get()),
            "min_silence": int(self.vadMinSilence.get()),
            "pad": int(self.vadPad.get()),
        }

    def _on_vad_changed(self):
        if self._vad_syncing:
            return
        vad = self.vadSelect.get() or "whisper"
        if vad in ht.VAD_DEFAULTS:
            params = self.vad_params_cache.get(vad, ht.VAD_DEFAULTS[vad])
            self._apply_vad_params(params)
        self._sync_ui()
        self._save_settings()

    def _on_vad_param_change(self):
        if self._vad_syncing:
            return
        vad = self.vadSelect.get() or "whisper"
        if vad in ht.VAD_DEFAULTS:
            self.vad_params_cache[vad] = self._current_vad_params()
            self._save_settings()

    def reset_vad_defaults(self):
        global _RUNNING, _TESTING
        if _RUNNING or _TESTING:
            return
        # “重置默认”以同目录 vad_config.toml 为准：每次点击都重新读取文件，
        # 界面的临时修改只存在 gui.json，不会写回配置文件。
        warnings = ht.reload_defaults()
        self.vad_params_cache = {k: dict(v) for k, v in ht.VAD_DEFAULTS.items()}
        self.chunk.set_value(ht.DEFAULT_CHUNK_SEC)
        self.maxChars.set_value(ht.DEFAULT_MAX_CHARS)
        vad = self.vadSelect.get() or "whisper"
        params = None
        if vad in ht.VAD_DEFAULTS:
            params = dict(ht.VAD_DEFAULTS[vad])
            self._apply_vad_params(params)
        self._sync_ui()
        self._save_settings()
        common = T(f"每段 {ht.DEFAULT_CHUNK_SEC}s / 单行 {ht.DEFAULT_MAX_CHARS} 字",
                   f"segment {ht.DEFAULT_CHUNK_SEC}s / {ht.DEFAULT_MAX_CHARS} chars per line")
        notify = getattr(ht, "NOTIFY_DEFAULTS", {})
        remind = T(
            f"提示音{'开' if notify.get('sound', True) else '关'} / 角标{'开' if notify.get('badge', True) else '关'}",
            f"sound {'on' if notify.get('sound', True) else 'off'} / badge {'on' if notify.get('badge', True) else 'off'}")
        if params is not None:
            name = "Whisper-VAD ASMR" if vad == "whisper" else "Silero-VAD"
            msg = T(
                f"已重新读取 {ht.DEFAULTS_CONFIG_NAME} 并重置 {name}: 阈值 {params['threshold']:.2f} / 最短语音 {params['min_speech']}ms / "
                f"最短静音 {params['min_silence']}ms / 前后补边 {params['pad']}ms；{common}；{remind}",
                f"Re-read {ht.DEFAULTS_CONFIG_NAME} and reset {name}: threshold {params['threshold']:.2f} / min speech {params['min_speech']}ms / "
                f"min silence {params['min_silence']}ms / padding {params['pad']}ms; {common}; {remind}")
            status = T(f"已按 {ht.DEFAULTS_CONFIG_NAME} 重置默认参数",
                       f"Defaults reset from {ht.DEFAULTS_CONFIG_NAME}")
        else:
            msg = T(
                f"已重新读取 {ht.DEFAULTS_CONFIG_NAME} 并重置切段默认参数: {common}；{remind}",
                f"Re-read {ht.DEFAULTS_CONFIG_NAME} and reset segmentation defaults: {common}; {remind}")
            status = T("已按配置文件重置切段默认参数", "Segmentation defaults reset from config file")
        self._append_log(msg, "")
        for w in warnings:
            self._append_log(T("[警告] ", "[Warning] ") + w, "warn")
        self.statusMain.configure(text=status)

    def _sync_ui(self):
        global _RUNNING, _TESTING
        busy = _RUNNING or _TESTING
        mode = self.mode_var.get()
        self._set_hint_text(self.modeHint,
            T("整理成通顺句子，去掉语气词与重复；适合歌词、字幕",
              "Rewrites into natural sentences, removing fillers and repetitions; good for lyrics and subtitles") if mode == "intended"
            else T("保留语气词/重复与口语原貌；适合逐字记录",
                   "Keeps fillers, repetitions and original spoken wording; good for verbatim transcripts"))
        focus_on = bool(self.focusEnabledVar.get())
        self.btnFocusRef.set_enabled(not busy)
        self.focusRefLabel.configure(
            text=self._focus_ref_display(),
            fg=(TEXT2 if focus_on and self.focusRefPaths else HINT))
        vad = self.vadSelect.get() or "whisper"
        self._set_hint_text(self.vadHint, VAD_HINTS.get(vad, ""))
        active = vad in ht.VAD_DEFAULTS
        editable = active and not busy
        for w in (self.vadThreshold, self.vadMinSpeech, self.vadMinSilence, self.vadPad,
                  self.btnVadTest):
            w.set_enabled(editable)
        self.btnVadReset.set_enabled(not busy)
        if vad == "whisper":
            d = ht.VAD_DEFAULTS["whisper"]
            self._set_hint_text(self.vadDefaultsHint, T(
                f"默认读取 {ht.DEFAULTS_CONFIG_NAME}：阈值 {d['threshold']:.2f} · 最短语音 {d['min_speech']}ms · "
                f"最短静音 {d['min_silence']}ms · 补边 {d['pad']}ms",
                f"Defaults from {ht.DEFAULTS_CONFIG_NAME}: threshold {d['threshold']:.2f} · min speech {d['min_speech']}ms · "
                f"min silence {d['min_silence']}ms · padding {d['pad']}ms"))
        elif vad == "silero":
            d = ht.VAD_DEFAULTS["silero"]
            self._set_hint_text(self.vadDefaultsHint, T(
                f"默认读取 {ht.DEFAULTS_CONFIG_NAME}：阈值 {d['threshold']:.2f} · 最短语音 {d['min_speech']}ms · "
                f"最短静音 {d['min_silence']}ms · 补边 {d['pad']}ms",
                f"Defaults from {ht.DEFAULTS_CONFIG_NAME}: threshold {d['threshold']:.2f} · min speech {d['min_speech']}ms · "
                f"min silence {d['min_silence']}ms · padding {d['pad']}ms"))
        else:
            self._set_hint_text(self.vadDefaultsHint, T(
                "能量切段 / 不切段 不使用 VAD 参数；可切换到 Whisper-VAD 或 Silero-VAD 填写并测试",
                "Energy / No split do not use VAD parameters; switch to Whisper-VAD or Silero-VAD to edit and test them"))
        dev = self.deviceSelect.get() or self.default_device
        self.chipDev.set_text("✦  " + self.device_chips.get(dev, dev))

    def _settings_path(self):
        return os.path.join(os.environ.get("LOCALAPPDATA", BASE_DIR), "HaasSubtitleStudio", "gui.json")

    def _save_settings(self):
        try:
            vad = self.vadSelect.get() or "whisper"
            if vad in ht.VAD_DEFAULTS and not self._vad_syncing:
                self.vad_params_cache[vad] = self._current_vad_params()
            d = {
                "settings_version": 2,
                "formats": [k for k, b in self.fmt_btns.items() if b.is_checked()],
                "mode": self.mode_var.get(),
                "vad": vad,
                "vad_params": {k: dict(v) for k, v in self.vad_params_cache.items()},
                "chunk": self.chunk.get(),
                "max_chars": self.maxChars.get(),
                "device": self.deviceSelect.get(),
                "out_dir": self.outField.get_text().strip(),
                "overwrite": self.chkOverwrite.get(),
                "focus_enabled": bool(self.focusEnabledVar.get()),
                "focus_refs": list(self.focusRefPaths),
                "focus_merge": bool(self.focusMergeVar.get()),
                "stereo_split": bool(self.stereoSplitVar.get()),
            }
            p = self._settings_path()
            os.makedirs(os.path.dirname(p), exist_ok=True)
            with open(p, "w", encoding="utf-8") as f:
                json.dump(d, f, ensure_ascii=False)
        except Exception:
            pass

    def _load_settings(self):
        try:
            p = self._settings_path()
            if os.path.isfile(p):
                with open(p, encoding="utf-8") as f:
                    d = json.load(f)
            else:
                d = {}
            self._vad_syncing = True
            try:
                fmts = d.get("formats")
                if isinstance(fmts, list):
                    for k, b in self.fmt_btns.items():
                        b.set_checked(k in fmts)
                    if not any(b.is_checked() for b in self.fmt_btns.values()):
                        self.fmt_btns["srt"].set_checked(True)
                        self.fmt_btns["lrc"].set_checked(True)
                if d.get("mode") in ("verbatim", "intended"):
                    self.mode_var.set(d["mode"])
                loaded_vp = d.get("vad_params")
                if isinstance(loaded_vp, dict):
                    for k in ht.VAD_DEFAULTS:
                        src = loaded_vp.get(k)
                        if isinstance(src, dict):
                            defp = ht.VAD_DEFAULTS[k]
                            self.vad_params_cache[k] = {
                                "threshold": max(0.10, min(0.90, float(src.get("threshold", defp["threshold"])))),
                                "min_speech": max(0, min(5000, int(src.get("min_speech", defp["min_speech"])))),
                                "min_silence": max(0, min(5000, int(src.get("min_silence", defp["min_silence"])))),
                                "pad": max(0, min(2000, int(src.get("pad", defp["pad"])))),
                            }
                elif isinstance(d.get("vad_threshold"), int):
                    old_vad = d.get("vad") if d.get("vad") in ht.VAD_DEFAULTS else "whisper"
                    self.vad_params_cache[old_vad]["threshold"] = max(0.10, min(0.90, d["vad_threshold"] / 100.0))
                if d.get("vad"):
                    self.vadSelect.set_value(d["vad"])
                if d.get("device"):
                    self.deviceSelect.set_value(d["device"])
                active_vad = self.vadSelect.get() or "whisper"
                if active_vad in ht.VAD_DEFAULTS:
                    self._apply_vad_params(self.vad_params_cache[active_vad])
                if isinstance(d.get("chunk"), int):
                    self.chunk.set_value(d["chunk"])
                old_max_chars = d.get("max_chars")
                if d.get("settings_version", 1) < 2 and old_max_chars == 22 and d.get("chunk") == LEGACY_CHUNK_SEC:
                    old_max_chars = ht.DEFAULT_MAX_CHARS
                if isinstance(old_max_chars, int):
                    self.maxChars.set_value(old_max_chars)
                if isinstance(d.get("out_dir"), str):
                    self.outField.set_text(d["out_dir"])
                self.chkOverwrite.set(bool(d.get("overwrite")))
                self.focusEnabledVar.set(bool(d.get("focus_enabled", False)))
                refs = d.get("focus_refs")
                if isinstance(refs, list):
                    self.focusRefPaths = [str(r).strip() for r in refs if isinstance(r, str) and r.strip()]
                else:
                    ref = d.get("focus_ref")
                    if isinstance(ref, str) and ref.strip():
                        self.focusRefPaths = [ref.strip()]
                self.focusMergeVar.set(bool(d.get("focus_merge", True)))
                self.stereoSplitVar.set(bool(d.get("stereo_split", False)))
            finally:
                self._vad_syncing = False
        except Exception:
            pass

    # ---------- 文件列表
    def add_paths(self, paths):
        global _RUNNING, _TESTING
        if _RUNNING or _TESTING:
            return
        try:
            collected = ht.collect_inputs([str(p_) for p_ in paths if p_])
        except Exception:
            collected = [str(p_) for p_ in paths if p_ and os.path.isfile(str(p_))]
        added = 0
        existing = {os.path.normcase(f["path"]) for f in self.files}
        for p_ in collected:
            key = os.path.normcase(os.path.abspath(p_))
            if key in existing:
                continue
            existing.add(key)
            base = os.path.basename(p_)
            ext = os.path.splitext(base)[1].lower().lstrip(".")
            self.files.append({"path": p_, "name": base, "dir": os.path.dirname(p_),
                               "isVideo": ext in VIDEO_EXTS, "status": ""})
            added += 1
        if added:
            self._render_files()

    def _ellipsize(self, text, max_px, font):
        f = tkfont.Font(font=font)
        if f.measure(text) <= max_px:
            return text
        ell = "…"
        while len(text) > 2 and f.measure(text + ell) > max_px:
            text = text[:-1]
        return text + ell

    def _render_files(self):
        p = self.px
        for child in self.file_inner.winfo_children():
            child.destroy()
        self.row_widgets = {}
        self.badge.set_text(str(len(self.files)))
        try:
            fw = self.file_scroll.canvas.winfo_width()
        except Exception:
            fw = 0
        if fw < p(100):
            fw = p(660)
        max_name_w = max(p(120), fw - p(200))
        max_path_w = max(p(100), fw - p(170))
        if not self.files:
            tk.Label(self.file_inner, text=T("还没有文件 · 点击上方「添加文件」或直接把音视频拖进来",
                                             "No files yet · click “Add Files” above or drag audio / video here"),
                     bg=CARD, fg=HINT, font=self.font(11.5)).pack(pady=p(22), anchor="center")
            self.file_inner.update_idletasks()
            self.file_scroll._update_scrollregion()
            return
        for f in self.files:
            row = tk.Frame(self.file_inner, bg=CARD, height=p(52))
            row.pack(fill="x", padx=p(6), pady=p(1))
            row.pack_propagate(False)
            ico_bg = "#2E2A44" if f["isVideo"] else "#1F3345"
            ico_fg = "#C0B3FF" if f["isVideo"] else ACCENT
            ico = tk.Canvas(row, width=p(28), height=p(28), bg=CARD, highlightthickness=0, bd=0)
            ico.pack(side="left", padx=(p(6), p(8)))
            self.rr(ico, 0, 0, p(28), p(28), p(6), ico_bg, "", 0)
            ico.create_text(p(14), p(14), text="▶" if f["isVideo"] else "♪",
                            font=self.font(13 if f["isVideo"] else 14, "bold"), fill=ico_fg, anchor="center")
            rm = FlatButton(row, self, "✕", lambda p_=f["path"]: self.remove_file(p_),
                            kind="remove", width=24, height=24)
            rm.pack(side="right", padx=(p(4), p(4)))
            st_c = tk.Canvas(row, width=p(58), height=p(20), bg=CARD, highlightthickness=0, bd=0)
            st_c.pack(side="right", padx=(p(4), 0))
            info = tk.Frame(row, bg=CARD)
            info.pack(side="left", fill="both", expand=True)
            nm_txt = self._ellipsize(f["name"], max_name_w, self.font(12.5))
            pth_txt = self._ellipsize(f["dir"], max_path_w, self.font(10.5))
            nm = tk.Label(info, text=nm_txt, bg=CARD, fg=TEXT, font=self.font(12.5), anchor="w")
            nm.pack(fill="x", anchor="w", pady=(p(6), 0))
            pth = tk.Label(info, text=pth_txt, bg=CARD, fg=HINT, font=self.font(10.5), anchor="w")
            pth.pack(fill="x", anchor="w")
            self.row_widgets[os.path.normcase(f["path"])] = {"status": st_c, "row": row}
        self._refresh_statuses()
        self.file_inner.update_idletasks()
        self.file_scroll._update_scrollregion()

    def _draw_status_pill(self, canvas, status):
        p = self.px
        styles = {
            "ok": (T("已生成", "Done"), "#1F3327", "#8CD9A8"),
            "skip": (T("已存在", "Exists"), "#1F3327", "#8CD9A8"),
            "fail": (T("失败", "Failed"), "#3B2427", "#FF99A4"),
            "busy": (T("识别中…", "Running…"), "#1F3345", ACCENT),
        }
        if not status or status not in styles:
            canvas.delete("all")
            return
        text, bg, fg = styles[status]
        canvas.delete("all")
        f = tkfont.Font(font=self.font(10.5))
        w = f.measure(text) + p(14)
        self.rr(canvas, 0, p(1), w, p(18), p(8), bg, "", 0)
        canvas.create_text(p(7), p(10), text=text, font=self.font(10.5), fill=fg, anchor="w")

    def _set_status(self, path, st):
        for f in self.files:
            if os.path.normcase(f["path"]) == os.path.normcase(path):
                f["status"] = st
        self._refresh_statuses()

    def _refresh_statuses(self):
        for f in self.files:
            entry = self.row_widgets.get(os.path.normcase(f["path"]))
            if not entry:
                continue
            self._draw_status_pill(entry["status"], f["status"])

    def remove_file(self, path):
        global _RUNNING, _TESTING
        if _RUNNING or _TESTING:
            return
        self.files = [f for f in self.files if os.path.normcase(f["path"]) != os.path.normcase(path)]
        self._render_files()

    def clear_files(self):
        global _RUNNING, _TESTING
        if _RUNNING or _TESTING:
            return
        self.files = []
        self._render_files()

    # ---------- 文件对话框
    def pick_files(self):
        global _RUNNING, _TESTING
        if _RUNNING or _TESTING:
            return
        exts = " ".join("*" + x for x in sorted(ht.AUDIO_EXTS))
        res = filedialog.askopenfilenames(parent=self, title=T("选择音视频文件", "Select Audio / Video Files"),
                                          filetypes=[(T("音视频文件", "Audio / Video Files"), exts), (T("所有文件", "All Files"), "*.*")])
        if res:
            self.add_paths(list(res))

    def pick_folder(self):
        global _RUNNING, _TESTING
        if _RUNNING or _TESTING:
            return
        d = filedialog.askdirectory(parent=self, title=T("选择文件夹（递归查找音视频）", "Select Folder (scan audio / video recursively)"))
        if d:
            self.add_paths([d])

    def pick_output_dir(self):
        global _RUNNING, _TESTING
        if _RUNNING or _TESTING:
            return
        d = filedialog.askdirectory(parent=self, title=T("选择输出目录", "Select Output Folder"))
        if d:
            self.outField.set_text(d)
            self._on_change()

    def _on_focus_changed(self):
        self._sync_ui()
        self._save_settings()

    def _focus_ref_display(self):
        if not self.focusRefPaths:
            return T("未选择参考音频", "No reference audio selected")
        names = ht.focus_speaker_names(self.focusRefPaths)
        if len(names) == 1:
            text = names[0]
        else:
            text = T(f"{len(names)} 个角色: ", f"{len(names)} roles: ") + ", ".join(names)
        return text if len(text) <= 24 else text[:22] + "…"

    def pick_focus_ref(self):
        global _RUNNING, _TESTING
        if _RUNNING or _TESTING:
            return
        exts = " ".join("*" + x for x in sorted(ht.AUDIO_EXTS))
        kw = {}
        if self.focusRefPaths and os.path.isdir(os.path.dirname(self.focusRefPaths[0])):
            kw["initialdir"] = os.path.dirname(self.focusRefPaths[0])
        res = filedialog.askopenfilenames(
            parent=self,
            title=T("选择角色参考独白（可多选，每个文件一个角色；每个 0.5～60 秒仅一人说话）",
                    "Select reference monologues (multi-select; one file per role; 0.5–60 s, one speaker each)"),
            filetypes=[(T("音视频文件", "Audio / Video Files"), exts), (T("所有文件", "All Files"), "*.*")], **kw)
        if res:
            self.focusRefPaths = [str(x) for x in res if str(x).strip()]
            self.focusEnabledVar.set(True)
            names = ht.focus_speaker_names(self.focusRefPaths)
            self._append_log(T(f"已选择 Focus 参考音频（{len(names)} 个角色）: {', '.join(names)}",
                               f"Focus reference audio selected ({len(names)} role(s)): {', '.join(names)}"))
            self._sync_ui()
            self._save_settings()

    def open_output_dir(self):
        d = self.outField.get_text().strip()
        if not d and self.files:
            d = os.path.dirname(self.files[0]["path"])
        if not d:
            self.statusMain.configure(text=T("还没有输出目录：请先设置输出目录或添加文件",
                                             "No output folder yet: set one or add files first"))
            return
        if not os.path.isdir(d):
            self.statusMain.configure(text=T(f"输出目录不存在: {d}", f"Output folder does not exist: {d}"))
            return
        try:
            os.startfile(d)  # noqa: S606
        except Exception as e:
            self.statusMain.configure(text=T(f"无法打开目录: {e}", f"Cannot open folder: {e}"))

    # ---------- 事件泵
    def _reset_stage_bars(self):
        self._stage_current = None
        if not hasattr(self, "progress"):
            return
        self.progress.set_indeterminate(False)
        self.progress.set_value(0)

    def _set_stage_bar(self, key, pct, detail=""):
        if not hasattr(self, "progress"):
            return
        if self._stage_current != key:
            self._stage_current = key
            self.progress.set_indeterminate(False)
            self.progress.set_value(0)
        if pct is None:
            self.progress.set_indeterminate(True)
            return
        v = int(max(0, min(100, round(float(pct)))))
        self.progress.set_indeterminate(False)
        self.progress.set_value(v)

    def _poll_events(self):
        # 任务栏角标：配置关闭 badge 时清除；程序不在前台时保留，切回 Haas 窗口后立即清除
        notify = getattr(ht, "NOTIFY_DEFAULTS", {})
        badge_enabled = bool(notify.get("badge", True))
        if self._taskbar_badge_kind is not None and ((not badge_enabled) or self._is_app_foreground()):
            self._clear_taskbar_badge()
        drops = []
        with _DROP_LOCK:
            if _DROP_PATHS:
                drops = _DROP_PATHS[:]
                _DROP_PATHS.clear()
        if drops:
            try:
                self._handle_drop(drops)
            except Exception:
                pass
        try:
            while True:
                ev = EVENTS.get_nowait()
                kind = ev[0]
                if kind == "log":
                    self._append_log(ev[1], ev[2])
                elif kind == "devices":
                    self._apply_devices(ev[1])
                elif kind == "status":
                    self._set_status(ev[1], ev[2])
                elif kind == "stage_reset":
                    self._reset_stage_bars()
                elif kind == "progress":
                    _, done, total, text = ev
                    self.statusMain.configure(text=text)
                elif kind == "stage_progress":
                    _, idx, total_files, key, pct, detail, name = ev
                    self._set_stage_bar(key, pct, detail)
                    title = ht.STAGE_TITLES.get(key, key)
                    parts = title.split(" ", 1)
                    if len(parts) == 2 and "/" in parts[0]:
                        stage = f"({parts[0]}) {parts[1]}"
                    elif "/" in title:
                        stage = f"({title})"
                    else:
                        stage = title
                    if pct is None:
                        status = T(f"{stage} 检测中 · {name}", f"{stage} detecting · {name}")
                    else:
                        pv = int(max(0, min(100, round(float(pct)))))
                        status = f"{stage} {pv}% · {name}"
                    self.statusMain.configure(text=status)
                elif kind == "done":
                    _, ok, fail = ev
                    self._set_running(False)
                    self.statusMain.configure(text=T(f"全部完成: 成功 {ok} 个, 失败 {fail} 个",
                                                     f"All done: {ok} succeeded, {fail} failed"))
                    # 提醒由 vad_config.toml 的 [notify] 控制：sound=提示音，badge=小绿点/小红点
                    notify = getattr(ht, "NOTIFY_DEFAULTS", {})
                    badge_enabled = bool(notify.get("badge", True))
                    sound_enabled = bool(notify.get("sound", True))
                    if (not badge_enabled) or self._is_app_foreground():
                        self._clear_taskbar_badge()
                    else:
                        self._show_taskbar_badge("err" if fail > 0 else "ok")
                    if sound_enabled:
                        _play_notify_tap()
                elif kind == "test_done":
                    _, res = ev
                    self._set_testing(False)
                    if res.get("ok"):
                        self.statusMain.configure(
                            text=T(f"VAD 测试完成: {res['regions']} 个语音区间，覆盖 {res['coverage']:.1f}%，耗时 {res['elapsed']:.2f}s",
                                   f"VAD test done: {res['regions']} regions, {res['coverage']:.1f}% coverage, {res['elapsed']:.2f}s"))
                    else:
                        self.statusMain.configure(text=T(f"VAD 测试失败: {res.get('error', '')}",
                                                         f"VAD test failed: {res.get('error', '')}"))
        except queue.Empty:
            pass
        try:
            self.after(90, self._poll_events)
        except tk.TclError:
            pass

    def _update_controls(self):
        global _RUNNING, _TESTING
        busy = _RUNNING or _TESTING
        self.btnStart.set_enabled(not busy)
        self.btnStart.set_text(T("正在生成…", "Generating…") if _RUNNING else T("▶  开始生成", "▶  Start"))
        self.btnVadTest.set_text(T("测试中…", "Testing…") if _TESTING else T("测试 VAD", "Test VAD"))
        for w in (self.btnAddFiles, self.btnAddFolder, self.btnClear, self.btnPickOut,
                  self.vadSelect, self.deviceSelect,
                  self.chunk, self.maxChars, self.chkOverwrite, self.outField,
                  self.modeSeg, self.chkFocus, self.chkStereo,
                  *self.fmt_btns.values()):
            w.set_enabled(not busy)
        self.dropZone.set_enabled(not busy)
        self._sync_ui()

    def _set_running(self, v):
        global _RUNNING
        _RUNNING = v
        self._update_controls()

    def _set_testing(self, v):
        global _TESTING
        _TESTING = v
        self._update_controls()

    # ---------- 开始
    def collect_opts(self):
        formats = [k for k, b in self.fmt_btns.items() if b.is_checked()]
        vp = self._current_vad_params()
        return {
            "files": [f["path"] for f in self.files],
            "formats": formats,
            "mode": self.mode_var.get(),
            "vad": self.vadSelect.get() or "whisper",
            "vad_threshold": vp["threshold"],
            "vad_min_speech": vp["min_speech"],
            "vad_min_silence": vp["min_silence"],
            "vad_pad": vp["pad"],
            "chunk": self.chunk.get(),
            "max_chars": self.maxChars.get(),
            "device": self.deviceSelect.get() or self.default_device,
            "out_dir": self.outField.get_text().strip() or None,
            "overwrite": self.chkOverwrite.get(),
            "focus_enabled": bool(self.focusEnabledVar.get()),
            "focus_refs": list(self.focusRefPaths),
            "focus_merge": bool(self.focusMergeVar.get()),
            "stereo_split": bool(self.stereoSplitVar.get()),
        }

    def start_work(self):
        global _RUNNING, _TESTING
        if _RUNNING or _TESTING:
            return
        o = self.collect_opts()
        if not o["files"]:
            self.statusMain.configure(text=T("请先添加音频或视频文件", "Add audio or video files first"))
            return
        if not o["formats"]:
            self.statusMain.configure(text=T("请至少选择一种输出格式", "Select at least one output format"))
            return
        if not os.path.isfile(ht.SPEECH_EXE):
            self.statusMain.configure(text=T(f"找不到 {ht.SPEECH_EXE}", f"Not found: {ht.SPEECH_EXE}"))
            return
        model_path = ht.DEFAULT_MODEL
        if not os.path.isfile(model_path):
            self.statusMain.configure(text=T(f"找不到模型 {model_path}（请确认 models 目录下的 Q8_0 模型存在）",
                                             f"Model not found: {model_path} (make sure the Q8_0 model exists in the models folder)"))
            return
        focus_refs = list(o["focus_refs"])
        if o["focus_enabled"]:
            if not focus_refs:
                msg = T("已启用 Focus：请展开“说话人 Focus”并点击“选择参考…”选择参考音频（每个角色一个 0.5～60 秒干净独白）",
                        "Focus is enabled: expand “Speaker Focus” and click “Select Ref…” to choose reference audio (one 0.5–60 s clean monologue per role)")
                self.statusMain.configure(text=msg)
                self._append_log(T("[提示] ", "[Info] ") + msg, "warn")
                return
            missing = [r for r in focus_refs if not os.path.isfile(r)]
            if missing:
                msg = T(f"Focus 参考音频不存在，请重新选择: {missing[0]}",
                        f"Focus reference audio not found; please select it again: {missing[0]}")
                self.statusMain.configure(text=msg)
                self._append_log(T("[警告] ", "[Warning] ") + msg, "warn")
                return
        vad = o["vad"]
        if vad == "whisper" and not os.path.isfile(ht.WHISPER_VAD_MODEL):
            self._append_log(T("[警告] 找不到 Whisper-VAD 模型，将回退为能量切段",
                               "[Warning] Whisper-VAD model not found, falling back to energy split"), "warn")
            vad = "energy"
        out_dir = o["out_dir"]
        if out_dir:
            try:
                os.makedirs(out_dir, exist_ok=True)
            except Exception as e:
                self.statusMain.configure(text=T(f"无法创建输出目录: {e}", f"Cannot create output folder: {e}"))
                return
        from types import SimpleNamespace
        args = SimpleNamespace(
            model=model_path, device=o["device"], mode=o["mode"], formats=",".join(o["formats"]),
            output_dir=out_dir, overwrite=o["overwrite"], chunk=float(o["chunk"]),
            max_chars=int(o["max_chars"]), vad=vad, vad_threshold=float(o["vad_threshold"]),
            vad_min_speech=int(o["vad_min_speech"]), vad_min_silence=int(o["vad_min_silence"]),
            vad_pad=int(o["vad_pad"]), vad_threads=0, speech_arg=[],
            focus_enabled=bool(o["focus_enabled"]),
            focus_refs=focus_refs,
            focus_merge=bool(o["focus_merge"]),
            focus_voiceprints=None,
            focus_voiceprint=None,
            stereo_split=bool(o["stereo_split"]),
        )
        self._save_settings()
        self._clear_taskbar_badge()
        self._set_running(True)
        self._reset_stage_bars()
        self.statusMain.configure(text=T(f"开始处理 {len(o['files'])} 个文件…",
                                         f"Processing {len(o['files'])} file(s)…"))
        for f in self.files:
            f["status"] = ""
        self._refresh_statuses()
        threading.Thread(target=self._worker, args=(o["files"], args), daemon=True).start()

    def test_vad(self):
        global _RUNNING, _TESTING
        if _RUNNING or _TESTING:
            return
        if not self.files:
            self.statusMain.configure(text=T("请先添加音频或视频文件，再点击“测试 VAD”",
                                             "Add audio or video files first, then click “Test VAD”"))
            return
        o = self.collect_opts()
        vad = o["vad"]
        if vad not in ht.VAD_DEFAULTS:
            self.statusMain.configure(text=T("当前切段方式不使用 VAD；请选择 Whisper-VAD 或 Silero-VAD",
                                             "Current segmentation mode does not use VAD; choose Whisper-VAD or Silero-VAD"))
            return
        if vad == "whisper" and not os.path.isfile(ht.WHISPER_VAD_MODEL):
            self.statusMain.configure(text=T(f"找不到 Whisper-VAD 模型: {ht.WHISPER_VAD_MODEL}",
                                             f"Whisper-VAD model not found: {ht.WHISPER_VAD_MODEL}"))
            return
        if vad == "silero" and not os.path.isfile(ht.SILERO_VAD_MODEL):
            self.statusMain.configure(text=T(f"找不到 Silero-VAD 模型: {ht.SILERO_VAD_MODEL}",
                                             f"Silero-VAD model not found: {ht.SILERO_VAD_MODEL}"))
            return
        src = self.files[0]["path"]
        self._save_settings()
        self._set_testing(True)
        self._reset_stage_bars()
        self.statusMain.configure(text=T(f"正在测试 VAD（{vad}）: {os.path.basename(src)} …",
                                         f"Testing VAD ({vad}): {os.path.basename(src)} …"))
        threading.Thread(target=self._test_vad_worker, args=(src, o), daemon=True).start()

    def _test_vad_worker(self, src, o):
        name = "Whisper-VAD ASMR" if o["vad"] == "whisper" else "Silero-VAD"
        EVENTS.put(("log", T(
            f"===== VAD 参数测试 | {name} | 阈值={o['vad_threshold']:.2f} | 最短语音={o['vad_min_speech']}ms | "
            f"最短静音={o['vad_min_silence']}ms | 补边={o['vad_pad']}ms | 文件={os.path.basename(src)} =====",
            f"===== VAD Parameter Test | {name} | threshold={o['vad_threshold']:.2f} | min speech={o['vad_min_speech']}ms | "
            f"min silence={o['vad_min_silence']}ms | padding={o['vad_pad']}ms | file={os.path.basename(src)} ====="), ""))
        try:
            res = ht.test_vad_file(
                src, o["vad"], threshold=float(o["vad_threshold"]),
                min_speech_ms=int(o["vad_min_speech"]), min_silence_ms=int(o["vad_min_silence"]),
                speech_pad_ms=int(o["vad_pad"]), chunk=float(o["chunk"]), vad_threads=0,
                logfile=None, device=o["device"])
        except Exception as e:
            _hook_log(T(f"[错误] VAD 测试异常: {e}", f"[Error] VAD test exception: {e}"))
            for tb in traceback.format_exc().splitlines()[-5:]:
                _hook_log("  " + tb)
            res = {"ok": False, "error": str(e)}
        EVENTS.put(("test_done", res))

    def _worker(self, files, args):
        focus_on = bool(getattr(args, "focus_enabled", False))
        focus_refs = list(getattr(args, "focus_refs", []) or [])
        stereo_on = bool(getattr(args, "stereo_split", False))
        focus_label = (T("关", "Off") if not focus_on else
                       T(f"开（手动参考，{len(focus_refs)} 个角色，{'合轨' if args.focus_merge else '分轨'}）",
                         f"On (manual, {len(focus_refs)} role(s), {'merged' if args.focus_merge else 'split tracks'})"))
        EVENTS.put(("log", T(
            f"===== Haas-ja-v1.5 日语字幕/歌词生成 | {args.device} | model={os.path.basename(args.model)} | mode={args.mode} | "
            f"vad={args.vad} (阈值={args.vad_threshold:.2f}, 最短语音={args.vad_min_speech}ms, 最短静音={args.vad_min_silence}ms, 补边={args.vad_pad}ms) | "
            f"Focus={focus_label} | 双耳分轨={'开' if stereo_on else '关'} | "
            f"格式={args.formats} =====",
            f"===== Haas-ja-v1.5 Japanese Subtitle / Lyrics | {args.device} | model={os.path.basename(args.model)} | mode={args.mode} | "
            f"vad={args.vad} (threshold={args.vad_threshold:.2f}, min speech={args.vad_min_speech}ms, min silence={args.vad_min_silence}ms, padding={args.vad_pad}ms) | "
            f"Focus={focus_label} | Binaural split={'On' if stereo_on else 'Off'} | "
            f"formats={args.formats} ====="), ""))
        if focus_on:
            if not focus_refs or any(not os.path.isfile(r) for r in focus_refs):
                _hook_log(T("[错误] 已启用 Focus，但没有可用的参考音频（请重新选择参考文件）",
                            "[Error] Focus is enabled but no valid reference audio was selected (please select the reference files again)"))
                for src in files:
                    EVENTS.put(("status", src, "fail"))
                EVENTS.put(("done", 0, len(files)))
                return
            names = ht.focus_speaker_names(focus_refs)
            specs = []
            for si, (sname, ref) in enumerate(zip(names, focus_refs), 1):
                EVENTS.put(("progress", 0, len(files),
                            T(f"正在生成角色 {si}/{len(names)} 声纹: {sname}",
                              f"Generating voiceprint for role {si}/{len(names)}: {sname}")))
                _hook_log(T(f"准备 Focus 角色 {si}/{len(names)}: {sname}",
                            f"Preparing Focus role {si}/{len(names)}: {sname}"))
                try:
                    vp = ht.ensure_focus_voiceprint(
                        ref, args.model, log_cb=_hook_log, device=args.device)
                except Exception as e:
                    _hook_log(T(f"[错误] Focus 角色 {sname} 声纹生成失败: {e}",
                                f"[Error] Focus role {sname} voiceprint generation failed: {e}"))
                    for src in files:
                        EVENTS.put(("status", src, "fail"))
                    EVENTS.put(("done", 0, len(files)))
                    return
                specs.append((sname, vp))
            args.focus_voiceprints = specs
            args.focus_voiceprint = None
        ok = fail = 0
        for idx, src in enumerate(files):
            EVENTS.put(("stage_reset",))
            EVENTS.put(("status", src, "busy"))
            EVENTS.put(("progress", idx, len(files), T(f"({idx + 1}/{len(files)}) 正在处理: {os.path.basename(src)}",
                                                     f"({idx + 1}/{len(files)}) Processing: {os.path.basename(src)}")))
            with HISTORY_LOCK:
                before = len(HISTORY)
            ht.STAGE_CB = (lambda key, pct, detail, _i=idx, _n=len(files), _name=os.path.basename(src):
                           EVENTS.put(("stage_progress", _i, _n, key, pct, detail, _name)))
            ht.PROGRESS_CB = None
            try:
                res = ht.process_one(src, args, None)
            except Exception as e:
                _hook_log(T(f"[错误] {os.path.basename(src)}: {e}", f"[Error] {os.path.basename(src)}: {e}"))
                for tb in traceback.format_exc().splitlines()[-6:]:
                    _hook_log("  " + tb)
                res = False
            finally:
                ht.STAGE_CB = None
                ht.PROGRESS_CB = None
            with HISTORY_LOCK:
                new_msgs = HISTORY[before:]
            if res:
                st = "skip" if any(m.startswith(("跳过", "Skipped")) for m in new_msgs) else "ok"
                ok += 1
            else:
                st = "fail"
                fail += 1
            EVENTS.put(("status", src, st))
            EVENTS.put(("progress", idx + 1, len(files), T(f"({idx + 1}/{len(files)}) 完成", f"({idx + 1}/{len(files)}) Done")))
            EVENTS.put(("log", T(f"进度: {idx + 1}/{len(files)} 完成 ({'成功' if st in ('ok', 'skip') else '失败'})",
                                 f"Progress: {idx + 1}/{len(files)} done ({'OK' if st in ('ok', 'skip') else 'Failed'})"),
                        "ok" if st in ("ok", "skip") else "err"))
        EVENTS.put(("done", ok, fail))


def main():
    global MASK_HARDWARE
    if "--mask-hardware" in sys.argv:
        MASK_HARDWARE = True
        sys.argv.remove("--mask-hardware")
    # CLI 模式放在单实例检查前：GUI 开着也可以跑 --cli 批量
    if len(sys.argv) > 1 and sys.argv[1] == "--cli":
        sys.argv = [sys.argv[0]] + sys.argv[2:]
        ht.main()
        return
    if not acquire_single_instance():
        return
    if os.name == "nt":
        try:
            ctypes.windll.shcore.SetProcessDpiAwareness(1)
        except Exception:
            try:
                ctypes.windll.user32.SetProcessDPIAware()
            except Exception:
                pass
        try:
            ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID("Haas.SubtitleStudio.Tk.1")
        except Exception:
            pass
    app = HaasApp()
    app.mainloop()


if __name__ == "__main__":
    main()
