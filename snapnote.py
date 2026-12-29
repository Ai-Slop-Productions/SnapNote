"""SnapNote: hold Ctrl+Shift and drag over any part of the screen, type a note,
press Enter, and the screenshot plus note land in your Claude or Codex chat.

Run:  pythonw snapnote.py          (runs with an icon next to the clock; right-click it to quit)
      python snapnote.py --check   (prints what it can see, shows nothing)
      python snapnote.py --install (makes the SnapNote shortcut in the Start menu and here)
"""

import array
import base64
import bisect
import ctypes
import functools
import ctypes.wintypes as wt
import io
import json
import math
import os
import queue
import shutil
import re
import struct
import subprocess
import tempfile
import sys
import threading
import time
import traceback
import urllib.error
import urllib.parse
import urllib.request
import uuid
import wave
import winreg
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path


def _set_dpi_aware():
    # Must happen before Tk starts, so mouse, screenshot and window all use real pixels.
    u = ctypes.windll.user32
    try:
        if u.SetProcessDpiAwarenessContext(ctypes.c_void_p(-4)):  # per-monitor v2
            return
    except AttributeError:
        pass
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(2)
    except Exception:
        u.SetProcessDPIAware()


_set_dpi_aware()

import tkinter as tk  # noqa: E402
import tkinter.font as tkfont  # noqa: E402
from PIL import Image, ImageChops, ImageDraw, ImageStat, ImageEnhance, ImageFilter, ImageFont, ImageGrab, ImageTk  # noqa: E402

VERSION = "1.0.0"
INSTALLED = bool(getattr(sys, "frozen", False))  # the installed SnapNote.exe, not the Python file
HERE = Path(__file__).resolve().parent  # what comes with SnapNote
PROGRAM = Path(sys.executable if INSTALLED else __file__).resolve()
# Your own things. Installed: your user folder, so an update or uninstall never touches them. Python file: next to it, as always.
DATA = Path(os.environ.get("LOCALAPPDATA") or Path.home()) / "SnapNote" if INSTALLED else HERE
DATA.mkdir(parents=True, exist_ok=True)
CONFIG_PATH = DATA / "config.json"
ICON_ON = HERE / "icons" / "snapnote.ico"
ICON_PAUSED = HERE / "icons" / "snapnote-paused.ico"
ICON_WAITING = HERE / "icons" / "snapnote-waiting.ico"
STARTUP_LINK = Path(os.environ.get("APPDATA", str(HERE))) / "Microsoft" / "Windows" / "Start Menu" / "Programs" / "Startup" / "SnapNote.lnk"
STARTED = time.time()  # a newer snapnote.py than this means a restart picks up changes

if sys.stdout is None:  # started without a console window (pythonw / the shortcut): keep messages in a file
    sys.stdout = sys.stderr = open(DATA / "snapnote.log", "a", encoding="utf-8", buffering=1)

# ---------------------------------------------------------------- Win32 plumbing

user32 = ctypes.WinDLL("user32", use_last_error=True)
kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
shell32 = ctypes.WinDLL("shell32", use_last_error=True)
shcore = ctypes.WinDLL("shcore")
gdi32 = ctypes.WinDLL("gdi32")
winmm = ctypes.WinDLL("winmm")

LRESULT = ctypes.c_ssize_t
HOOKPROC = ctypes.WINFUNCTYPE(LRESULT, ctypes.c_int, wt.WPARAM, wt.LPARAM)
WNDENUMPROC = ctypes.WINFUNCTYPE(wt.BOOL, wt.HWND, wt.LPARAM)
WNDPROC = ctypes.WINFUNCTYPE(LRESULT, wt.HWND, wt.UINT, wt.WPARAM, wt.LPARAM)


class WNDCLASSW(ctypes.Structure):
    _fields_ = [("style", wt.UINT), ("lpfnWndProc", WNDPROC), ("cbClsExtra", ctypes.c_int),
                ("cbWndExtra", ctypes.c_int), ("hInstance", wt.HINSTANCE), ("hIcon", wt.HICON),
                ("hCursor", wt.HANDLE), ("hbrBackground", wt.HBRUSH), ("lpszMenuName", wt.LPCWSTR),
                ("lpszClassName", wt.LPCWSTR)]


class GUID(ctypes.Structure):
    _fields_ = [("a", wt.DWORD), ("b", wt.WORD), ("c", wt.WORD), ("d", ctypes.c_ubyte * 8)]


class NOTIFYICONDATAW(ctypes.Structure):
    _fields_ = [("cbSize", wt.DWORD), ("hWnd", wt.HWND), ("uID", wt.UINT), ("uFlags", wt.UINT),
                ("uCallbackMessage", wt.UINT), ("hIcon", wt.HICON), ("szTip", ctypes.c_wchar * 128),
                ("dwState", wt.DWORD), ("dwStateMask", wt.DWORD), ("szInfo", ctypes.c_wchar * 256),
                ("uVersion", wt.UINT), ("szInfoTitle", ctypes.c_wchar * 64), ("dwInfoFlags", wt.DWORD),
                ("guidItem", GUID), ("hBalloonIcon", wt.HICON)]


class MSLLHOOKSTRUCT(ctypes.Structure):
    _fields_ = [("pt", wt.POINT), ("mouseData", wt.DWORD), ("flags", wt.DWORD),
                ("time", wt.DWORD), ("dwExtraInfo", ctypes.c_size_t)]


class KBDLLHOOKSTRUCT(ctypes.Structure):
    _fields_ = [("vkCode", wt.DWORD), ("scanCode", wt.DWORD), ("flags", wt.DWORD),
                ("time", wt.DWORD), ("dwExtraInfo", ctypes.c_size_t)]


class MONITORINFO(ctypes.Structure):
    _fields_ = [("cbSize", wt.DWORD), ("rcMonitor", wt.RECT), ("rcWork", wt.RECT), ("dwFlags", wt.DWORD)]


def _sig(dll, name, args, res=None):
    fn = getattr(dll, name)
    fn.argtypes = args
    if res is not None:
        fn.restype = res


_sig(user32, "SetWindowsHookExW", [ctypes.c_int, HOOKPROC, wt.HINSTANCE, wt.DWORD], wt.HHOOK)
_sig(user32, "CallNextHookEx", [wt.HHOOK, ctypes.c_int, wt.WPARAM, wt.LPARAM], LRESULT)
_sig(user32, "GetMessageW", [ctypes.POINTER(wt.MSG), wt.HWND, wt.UINT, wt.UINT], wt.BOOL)
_sig(user32, "GetAsyncKeyState", [ctypes.c_int], ctypes.c_short)
_sig(user32, "GetForegroundWindow", [], wt.HWND)
_sig(user32, "SetForegroundWindow", [wt.HWND], wt.BOOL)
_sig(user32, "BringWindowToTop", [wt.HWND], wt.BOOL)
_sig(user32, "GetAncestor", [wt.HWND, wt.UINT], wt.HWND)
_sig(user32, "GetWindow", [wt.HWND, wt.UINT], wt.HWND)
_sig(user32, "GetWindowThreadProcessId", [wt.HWND, ctypes.POINTER(wt.DWORD)], wt.DWORD)
_sig(user32, "GetWindowTextW", [wt.HWND, wt.LPWSTR, ctypes.c_int], ctypes.c_int)
_sig(user32, "GetWindowTextLengthW", [wt.HWND], ctypes.c_int)
_sig(user32, "IsWindow", [wt.HWND], wt.BOOL)
_sig(user32, "IsWindowVisible", [wt.HWND], wt.BOOL)
_sig(user32, "IsIconic", [wt.HWND], wt.BOOL)
_sig(user32, "ShowWindow", [wt.HWND, ctypes.c_int], wt.BOOL)
_sig(user32, "AttachThreadInput", [wt.DWORD, wt.DWORD, wt.BOOL], wt.BOOL)
_sig(user32, "EnumWindows", [WNDENUMPROC, wt.LPARAM], wt.BOOL)
_sig(user32, "MonitorFromPoint", [wt.POINT, wt.DWORD], wt.HMONITOR)
_sig(user32, "GetMonitorInfoW", [wt.HMONITOR, ctypes.POINTER(MONITORINFO)], wt.BOOL)
_sig(user32, "keybd_event", [wt.BYTE, wt.BYTE, wt.DWORD, ctypes.c_size_t])
_sig(user32, "mouse_event", [wt.DWORD, wt.DWORD, wt.DWORD, wt.DWORD, ctypes.c_size_t])
_sig(user32, "OpenClipboard", [wt.HWND], wt.BOOL)
_sig(user32, "CloseClipboard", [], wt.BOOL)
_sig(user32, "EmptyClipboard", [], wt.BOOL)
_sig(user32, "SetClipboardData", [wt.UINT, wt.HANDLE], wt.HANDLE)
_sig(user32, "GetClipboardData", [wt.UINT], wt.HANDLE)
_sig(user32, "IsClipboardFormatAvailable", [wt.UINT], wt.BOOL)
_sig(user32, "RegisterClipboardFormatW", [wt.LPCWSTR], wt.UINT)
_sig(kernel32, "GetModuleHandleW", [wt.LPCWSTR], wt.HMODULE)
_sig(kernel32, "GetCurrentThreadId", [], wt.DWORD)
_sig(kernel32, "GetTickCount", [], wt.DWORD)
_sig(kernel32, "GlobalAlloc", [wt.UINT, ctypes.c_size_t], wt.HGLOBAL)
_sig(kernel32, "GlobalLock", [wt.HGLOBAL], ctypes.c_void_p)
_sig(kernel32, "GlobalUnlock", [wt.HGLOBAL], wt.BOOL)
_sig(kernel32, "GlobalFree", [wt.HGLOBAL], wt.HGLOBAL)
_sig(kernel32, "OpenProcess", [wt.DWORD, wt.BOOL, wt.DWORD], wt.HANDLE)
_sig(kernel32, "CloseHandle", [wt.HANDLE], wt.BOOL)
_sig(kernel32, "QueryFullProcessImageNameW", [wt.HANDLE, wt.DWORD, wt.LPWSTR, ctypes.POINTER(wt.DWORD)], wt.BOOL)
_sig(kernel32, "CreateMutexW", [ctypes.c_void_p, wt.BOOL, wt.LPCWSTR], wt.HANDLE)
_sig(user32, "RegisterClassW", [ctypes.POINTER(WNDCLASSW)], wt.ATOM)
_sig(user32, "CreateWindowExW", [wt.DWORD, wt.LPCWSTR, wt.LPCWSTR, wt.DWORD, ctypes.c_int, ctypes.c_int,
                                 ctypes.c_int, ctypes.c_int, wt.HWND, wt.HMENU, wt.HINSTANCE, ctypes.c_void_p], wt.HWND)
_sig(user32, "DefWindowProcW", [wt.HWND, wt.UINT, wt.WPARAM, wt.LPARAM], LRESULT)
_sig(user32, "FindWindowW", [wt.LPCWSTR, wt.LPCWSTR], wt.HWND)
_sig(user32, "PostMessageW", [wt.HWND, wt.UINT, wt.WPARAM, wt.LPARAM], wt.BOOL)
_sig(user32, "RegisterWindowMessageW", [wt.LPCWSTR], wt.UINT)
_sig(user32, "LoadImageW", [wt.HINSTANCE, wt.LPCWSTR, wt.UINT, ctypes.c_int, ctypes.c_int, wt.UINT], wt.HANDLE)
_sig(user32, "CreatePopupMenu", [], wt.HMENU)
_sig(user32, "AppendMenuW", [wt.HMENU, wt.UINT, ctypes.c_size_t, wt.LPCWSTR], wt.BOOL)
_sig(user32, "TrackPopupMenu", [wt.HMENU, wt.UINT, ctypes.c_int, ctypes.c_int, ctypes.c_int, wt.HWND,
                                ctypes.c_void_p], ctypes.c_int)
_sig(user32, "DestroyMenu", [wt.HMENU], wt.BOOL)
_sig(user32, "GetCursorPos", [ctypes.POINTER(wt.POINT)], wt.BOOL)
_sig(user32, "SetWindowDisplayAffinity", [wt.HWND, wt.DWORD], wt.BOOL)
_sig(user32, "AllowSetForegroundWindow", [wt.DWORD], wt.BOOL)
_sig(user32, "GetWindowRect", [wt.HWND, ctypes.POINTER(wt.RECT)], wt.BOOL)
_sig(user32, "GetDC", [wt.HWND], wt.HDC)
_sig(user32, "DrawIconEx", [wt.HDC, ctypes.c_int, ctypes.c_int, wt.HICON, ctypes.c_int, ctypes.c_int, wt.UINT,
                            wt.HBRUSH, wt.UINT], wt.BOOL)
_sig(user32, "DestroyIcon", [wt.HICON], wt.BOOL)
_sig(user32, "PrivateExtractIconsW", [wt.LPCWSTR, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.POINTER(wt.HICON),
                                      ctypes.POINTER(wt.UINT), wt.UINT, wt.UINT], wt.UINT)
_sig(shell32, "ExtractIconExW", [wt.LPCWSTR, ctypes.c_int, ctypes.POINTER(wt.HICON), ctypes.POINTER(wt.HICON), wt.UINT],
     wt.UINT)
_sig(gdi32, "CreateDIBSection", [wt.HDC, ctypes.c_void_p, wt.UINT, ctypes.POINTER(ctypes.c_void_p), wt.HANDLE,
                                 wt.DWORD], wt.HBITMAP)
_sig(user32, "ReleaseDC", [wt.HWND, wt.HDC], ctypes.c_int)
_sig(gdi32, "CreateCompatibleDC", [wt.HDC], wt.HDC)
_sig(gdi32, "CreateCompatibleBitmap", [wt.HDC, ctypes.c_int, ctypes.c_int], wt.HBITMAP)
_sig(gdi32, "SelectObject", [wt.HDC, wt.HGDIOBJ], wt.HGDIOBJ)
_sig(gdi32, "BitBlt", [wt.HDC, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int, wt.HDC, ctypes.c_int,
                       ctypes.c_int, wt.DWORD], wt.BOOL)
_sig(gdi32, "GetDIBits", [wt.HDC, wt.HBITMAP, wt.UINT, wt.UINT, ctypes.c_void_p, ctypes.c_void_p, wt.UINT],
     ctypes.c_int)
_sig(gdi32, "DeleteObject", [wt.HGDIOBJ], wt.BOOL)
_sig(gdi32, "DeleteDC", [wt.HDC], wt.BOOL)
_sig(user32, "GetWindowLongPtrW", [wt.HWND, ctypes.c_int], ctypes.c_ssize_t)
_sig(user32, "SetWindowLongPtrW", [wt.HWND, ctypes.c_int, ctypes.c_ssize_t], ctypes.c_ssize_t)
_sig(user32, "RedrawWindow", [wt.HWND, ctypes.c_void_p, ctypes.c_void_p, wt.UINT], wt.BOOL)
_sig(shell32, "Shell_NotifyIconW", [wt.DWORD, ctypes.POINTER(NOTIFYICONDATAW)], wt.BOOL)
_sig(shcore, "GetDpiForMonitor", [wt.HMONITOR, ctypes.c_int, ctypes.POINTER(wt.UINT), ctypes.POINTER(wt.UINT)],
     ctypes.c_long)

WH_KEYBOARD_LL, WH_MOUSE_LL = 13, 14
WM_KEYDOWN, WM_KEYUP, WM_SYSKEYDOWN, WM_SYSKEYUP = 0x100, 0x101, 0x104, 0x105
VK_ESCAPE = 0x1B
WM_MOUSEMOVE, WM_LBUTTONDOWN, WM_LBUTTONUP = 0x200, 0x201, 0x202
LLMHF_INJECTED = 0x1
MOUSEEVENTF_LEFTDOWN, MOUSEEVENTF_LEFTUP = 0x2, 0x4
KEYEVENTF_KEYUP = 0x2
VK = {"shift": 0x10, "ctrl": 0x11, "alt": 0x12}
VK_RETURN, VK_CONTROL, VK_MENU, VK_SHIFT, VK_LWIN, VK_RWIN, VK_V = 0x0D, 0x11, 0x12, 0x10, 0x5B, 0x5C, 0x56
GA_ROOT = 2
VK_UNASSIGNED = 0xE8  # a key code no program uses
TIMER_KEYS = {"ctrl": (0xA2, 0xA3, VK_CONTROL), "shift": (0xA0, 0xA1, VK_SHIFT), "alt": (0xA4, 0xA5, VK_MENU)}  # left, right, either
TIMER_MODIFIERS = {k for codes in TIMER_KEYS.values() for k in codes}
MOUSE_PRESSES = {0x201: 0x01, 0x204: 0x02, 0x207: 0x04, 0x20B: 0x05}  # left, right, middle, side button down -> its key code
MOUSE_RELEASES = {0x202: 0x01, 0x205: 0x02, 0x208: 0x04, 0x20C: 0x05}  # (side button 2: 0x06)
MOUSE_BUTTONS = (0x01, 0x02, 0x04, 0x05, 0x06)
GWL_EXSTYLE, WS_EX_LAYERED = -20, 0x80000
GW_OWNER = 4
CF_UNICODETEXT, CF_DIB = 13, 8
GMEM_MOVEABLE = 0x2
PROCESS_QUERY_LIMITED_INFORMATION = 0x1000


def key_down(vk):
    return bool(user32.GetAsyncKeyState(vk) & 0x8000)


def tick():
    """Windows' clock in ms, the same one that stamps every key event."""
    return kernel32.GetTickCount()


def trace(text):
    """A timed line in snapnote.log, to find out afterwards what happened."""
    print(time.strftime("%Y-%m-%d %H:%M:%S"), text)


def full_speed():
    """Windows 11 may slow down programs without a window in front (to save power); not this one: a snap has to be there at once."""
    state = (wt.ULONG * 3)(1, 0x1 | 0x4, 0)  # version; processor speed + timer; both: do not slow down
    kernel32.GetCurrentProcess.restype = wt.HANDLE
    kernel32.SetProcessInformation.argtypes = [wt.HANDLE, ctypes.c_int, ctypes.c_void_p, wt.DWORD]
    return bool(kernel32.SetProcessInformation(kernel32.GetCurrentProcess(), 4, state, ctypes.sizeof(state)))


def virtual_screen():
    g = user32.GetSystemMetrics
    return g(76), g(77), g(78), g(79)  # left, top, width, height of all monitors together


def work_area(x, y):
    mon = user32.MonitorFromPoint(wt.POINT(int(x), int(y)), 2)  # nearest monitor
    info = MONITORINFO()
    info.cbSize = ctypes.sizeof(info)
    user32.GetMonitorInfoW(mon, ctypes.byref(info))
    r = info.rcWork
    return r.left, r.top, r.right, r.bottom


def monitor_scale(x, y):
    """The Windows zoom ("Scale") of the monitor at x, y: 1.0 = 100 %, 1.25 = 125 %."""
    mon = user32.MonitorFromPoint(wt.POINT(int(x), int(y)), 2)
    dpi_x, dpi_y = wt.UINT(), wt.UINT()
    if shcore.GetDpiForMonitor(mon, 0, ctypes.byref(dpi_x), ctypes.byref(dpi_y)) == 0:
        return dpi_x.value / 96
    return 1.0


def root_hwnd(widget):
    return user32.GetAncestor(widget.winfo_id(), GA_ROOT)


def window_title(hwnd):
    n = user32.GetWindowTextLengthW(hwnd)
    buf = ctypes.create_unicode_buffer(n + 1)
    user32.GetWindowTextW(hwnd, buf, n + 1)
    return buf.value


def window_exe_path(hwnd):
    pid = wt.DWORD()
    user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
    h = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid.value)
    if not h:
        return ""
    try:
        buf = ctypes.create_unicode_buffer(1024)
        size = wt.DWORD(1024)
        if kernel32.QueryFullProcessImageNameW(h, 0, buf, ctypes.byref(size)):
            return buf.value
        return ""
    finally:
        kernel32.CloseHandle(h)


def force_foreground(hwnd):
    """Bring our own window forward even though Windows guards focus changes."""
    if user32.GetForegroundWindow() == hwnd:
        return True
    me = kernel32.GetCurrentThreadId()
    fg = user32.GetForegroundWindow()
    fg_thread = user32.GetWindowThreadProcessId(fg, None) if fg else 0
    attached = bool(fg_thread and fg_thread != me and user32.AttachThreadInput(me, fg_thread, True))
    user32.BringWindowToTop(hwnd)
    user32.SetForegroundWindow(hwnd)
    if attached:
        user32.AttachThreadInput(me, fg_thread, False)
    if user32.GetForegroundWindow() != hwnd:
        # A key tap counts as fresh input, which lets Windows hand over focus. Not Alt: in Claude
        # (and many apps) Alt alone opens the menu bar, and the paste then lands in the menu.
        user32.keybd_event(VK_UNASSIGNED, 0, 0, 0)
        user32.SetForegroundWindow(hwnd)
        user32.keybd_event(VK_UNASSIGNED, 0, KEYEVENTF_KEYUP, 0)
    return user32.GetForegroundWindow() == hwnd


class BITMAPINFOHEADER(ctypes.Structure):
    _fields_ = [("biSize", wt.DWORD), ("biWidth", wt.LONG), ("biHeight", wt.LONG), ("biPlanes", wt.WORD),
                ("biBitCount", wt.WORD), ("biCompression", wt.DWORD), ("biSizeImage", wt.DWORD),
                ("biXPelsPerMeter", wt.LONG), ("biYPelsPerMeter", wt.LONG), ("biClrUsed", wt.DWORD),
                ("biClrImportant", wt.DWORD)]


def grab_area_raw(x, y, w, h):
    """Copy just one area of the screen as raw BGRX bytes (fast; the mouse watcher keeps running)."""
    screen = user32.GetDC(None)
    mem = gdi32.CreateCompatibleDC(screen)
    bmp = gdi32.CreateCompatibleBitmap(screen, w, h)
    old = gdi32.SelectObject(mem, bmp)
    try:
        gdi32.BitBlt(mem, 0, 0, w, h, screen, x, y, 0x00CC0020)  # SRCCOPY
        info = BITMAPINFOHEADER(biSize=40, biWidth=w, biHeight=-h, biPlanes=1, biBitCount=32)  # top-down
        buf = ctypes.create_string_buffer(w * h * 4)
        gdi32.GetDIBits(mem, bmp, 0, h, buf, ctypes.byref(info), 0)
        return buf.raw
    finally:
        gdi32.SelectObject(mem, old)
        gdi32.DeleteObject(bmp)
        gdi32.DeleteDC(mem)
        user32.ReleaseDC(None, screen)


def grab_area(x, y, w, h):
    return Image.frombuffer("RGB", (w, h), grab_area_raw(x, y, w, h), "raw", "BGRX", 0, 1)


def find_ffmpeg():
    """ffmpeg (the free video tool) makes the .mp4. winget puts it in its own folder."""
    found = shutil.which("ffmpeg")
    if found:
        return found
    base = Path(os.environ.get("LOCALAPPDATA", "")) / "Microsoft" / "WinGet"
    for p in [base / "Links" / "ffmpeg.exe", *base.glob("Packages/*FFmpeg*/*/bin/ffmpeg.exe")]:
        if p.exists():
            return str(p)
    return None


class Recorder(threading.Thread):
    """Records one screen area straight into an .mp4 video: ffmpeg compresses the frames as they come."""

    def __init__(self, box, video, ffmpeg):
        super().__init__(daemon=True)
        x, y, w, h = box
        w, h = w - w % 2, h - h % 2  # video wants even sizes
        self.box, self.video, self.ffmpeg = (x, y, w, h), video, ffmpeg
        self.frames, self.smalls = 0, []  # small grey copies, to find the moments where things change
        self.stop_flag = threading.Event()
        self.started = time.time()
        self.proc = subprocess.Popen(
            [ffmpeg, "-y", "-loglevel", "error", "-f", "rawvideo", "-pix_fmt", "bgr0", "-s", f"{w}x{h}",
             "-r", str(RECORD_FPS), "-i", "-", "-c:v", "libx264", "-preset", "veryfast", "-crf", "23",
             "-pix_fmt", "yuv420p", "-movflags", "+faststart", str(video)],
            stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
            creationflags=0x08000000)  # no console window
        self.error = ""

    def run(self):
        x, y, w, h = self.box
        step = 1 / RECORD_FPS
        next_t = time.perf_counter()
        try:
            while not self.stop_flag.is_set() and self.frames < RECORD_FPS * RECORD_MAX_S:
                raw = grab_area_raw(x, y, w, h)
                self.proc.stdin.write(raw)
                self.frames += 1
                self.smalls.append(Image.frombuffer("RGB", (w, h), raw, "raw", "BGRX", 0, 1)
                                   .resize((64, 36), Image.NEAREST).convert("L"))
                next_t += step
                time.sleep(max(0.0, next_t - time.perf_counter()))
        except OSError as e:  # ffmpeg stopped early
            self.error = str(e)

    def finish(self):
        """Stop recording and let ffmpeg finish the file. True when the video is ready."""
        self.stop_flag.set()
        self.join(3)
        try:
            self.proc.stdin.close()
        except OSError:
            pass
        try:
            self.proc.wait(60)
        except subprocess.TimeoutExpired:
            self.proc.kill()
        err = self.proc.stderr.read().decode("utf-8", "ignore").strip()
        self.error = self.error or err
        return self.proc.returncode == 0 and self.video.exists() and self.frames > 0

    def seconds(self):
        return self.frames / RECORD_FPS


def make_storyboard(video, frames, smalls, label_font, ffmpeg):
    """One picture with the key moments of a recording, in order, each marked with its time.
    Returns (picture, tiles): tiles say where each frame sits in the picture, with the full-size frame."""
    if frames == 0:
        return None, []
    change = [0.0] + [ImageStat.Stat(ImageChops.difference(smalls[i], smalls[i - 1])).mean[0]
                      for i in range(1, len(smalls))]
    picks = {0, frames - 1}
    spacing = max(2, frames // (STORYBOARD_TILES * 2))
    for i in sorted(range(1, frames - 1), key=lambda i: -change[i]):  # the biggest changes first
        if len(picks) >= STORYBOARD_TILES:
            break
        if change[i] > 0.5 and all(abs(i - j) >= spacing for j in picks):
            picks.add(i)
    if len(picks) < min(4, frames):  # little movement: spread a few moments evenly instead
        picks |= {round(i * (frames - 1) / 3) for i in range(4)}
    picks = sorted(picks)
    # Take exactly those frames out of the video in one go.
    tmp = Path(tempfile.mkdtemp(prefix="snapnote_board_"))
    try:
        select = "+".join(f"eq(n\\,{i})" for i in picks)
        subprocess.run([ffmpeg, "-loglevel", "error", "-i", str(video), "-vf", f"select='{select}'",
                        "-fps_mode", "vfr", str(tmp / "tile_%03d.png")], creationflags=0x08000000, timeout=120)
        tiles = [Image.open(p).convert("RGB") for p in sorted(tmp.glob("tile_*.png"))]
    finally:
        pass
    if not tiles:
        return None, []
    picks = picks[:len(tiles)]
    cols = 1 if len(tiles) == 1 else 2 if len(tiles) <= 4 else 3
    rows = math.ceil(len(tiles) / cols)
    w, h = tiles[0].size
    tw = min(w, 1800 // cols)
    th = round(h * tw / w)
    gap = 10
    board = Image.new("RGB", (cols * tw + (cols + 1) * gap, rows * th + (rows + 1) * gap), (28, 28, 28))
    d = ImageDraw.Draw(board)
    layout = []
    for n, (i, tile) in enumerate(zip(picks, tiles)):
        x = gap + (n % cols) * (tw + gap)
        y = gap + (n // cols) * (th + gap)
        board.paste(tile.resize((tw, th), Image.LANCZOS), (x, y))
        layout.append(dict(box=(x, y, x + tw, y + th), n=n + 1, seconds=i / RECORD_FPS, image=tile))
        label = f"{n + 1}  ·  {i / RECORD_FPS:.1f} s"
        lw = d.textlength(label, font=label_font)
        d.rounded_rectangle((x + 8, y + 8, x + 8 + lw + 18, y + 8 + label_font.size + 14), radius=6, fill=(0, 0, 0))
        d.text((x + 17, y + 15), label, font=label_font, fill="white")
    shutil.rmtree(tmp, ignore_errors=True)
    return board, layout


def recording_line(rec):
    """What goes into your note, so a coding chat can open the video and split it into frames."""
    if rec.get("file"):
        return (f"Video (attached): {rec['file']} ({rec['seconds']:.1f} s, {RECORD_FPS} frames per second). "
                f"The picture shows key moments in order; split the video into frames to see everything.")
    return f"Recording frames: {rec.get('folder')} ({rec.get('frames')} frames)."  # (older recordings)


def window_title_at(x, y):
    """The title of the topmost real window (not ours) under screen point x, y; '' if none.
    Only the first part: "Garden Planner - Profile - Mozilla Firefox" -> the page name."""
    me, found = os.getpid(), []

    def each(hwnd, _):
        if not user32.IsWindowVisible(hwnd) or user32.IsIconic(hwnd) or user32.GetWindowTextLengthW(hwnd) == 0:
            return True
        pid = wt.DWORD()
        user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        if pid.value == me:
            return True
        cloaked = ctypes.c_int(0)  # windows on other virtual desktops or hidden by Windows itself
        ctypes.windll.dwmapi.DwmGetWindowAttribute(wt.HWND(hwnd), 14, ctypes.byref(cloaked), ctypes.sizeof(cloaked))
        r = wt.RECT()
        if cloaked.value or not user32.GetWindowRect(hwnd, ctypes.byref(r)):
            return True
        if r.left <= x < r.right and r.top <= y < r.bottom:
            found.append(window_title(hwnd))
            return False
        return True

    user32.EnumWindows(WNDENUMPROC(each), 0)  # top to bottom
    title = found[0] if found else ""
    return re.split(r" [-—–|] ", title)[0].strip()


def make_plain_window(hwnd):
    """Switch off the see-through ("layered") mode; Tk leaves it on, and it makes every redraw slow."""
    style = user32.GetWindowLongPtrW(hwnd, GWL_EXSTYLE)
    if style & WS_EX_LAYERED:
        user32.SetWindowLongPtrW(hwnd, GWL_EXSTYLE, style & ~WS_EX_LAYERED)
        user32.RedrawWindow(hwnd, None, None, 0x1 | 0x4 | 0x80)  # invalidate, erase, all children


def activate(hwnd, timeout=1.0):
    if user32.IsIconic(hwnd):
        user32.ShowWindow(hwnd, 9)  # restore
    force_foreground(hwnd)
    end = time.time() + timeout
    while time.time() < end:
        if user32.GetForegroundWindow() == hwnd:
            return True
        time.sleep(0.02)
    return False


def same_process(a, b):
    """Two windows of one program (e.g. an app's own pop-up in front of its main window)."""
    pa, pb = wt.DWORD(), wt.DWORD()
    user32.GetWindowThreadProcessId(a, ctypes.byref(pa))
    user32.GetWindowThreadProcessId(b, ctypes.byref(pb))
    return pa.value == pb.value


def wait_keys_released(vks, timeout=1.5):
    end = time.time() + timeout
    while time.time() < end and any(key_down(v) for v in vks):
        time.sleep(0.02)


def tap(*vks):
    for v in vks:
        user32.keybd_event(v, 0, 0, 0)
    for v in reversed(vks):
        user32.keybd_event(v, 0, KEYEVENTF_KEYUP, 0)


def menu_mask():
    """A tap of a key no program uses, sent when Alt is let go after our Ctrl+Shift+Alt. Claude (and other Electron apps)
    open their menu bar when Alt goes up with no other key since Alt went down; Ctrl+Shift+Alt with Alt let go first does
    exactly that. Sent from the keyboard watcher, this tap reaches the app just BEFORE the Alt release it reacts to
    (measured 2026-11-30), so the app sees a key in between and keeps its menu shut. (AutoHotkey does the same.)"""
    user32.keybd_event(VK_UNASSIGNED, 0, 0, 0)
    user32.keybd_event(VK_UNASSIGNED, 0, KEYEVENTF_KEYUP, 0)


# ---------------------------------------------------------------- clipboard

PNG_FORMAT = user32.RegisterClipboardFormatW("PNG")


class Clipboard:
    def __init__(self, owner):
        self.owner = owner

    def __enter__(self):
        for _ in range(20):
            if user32.OpenClipboard(self.owner):
                return self
            time.sleep(0.03)
        raise RuntimeError("Clipboard is busy (another program holds it).")

    def __exit__(self, *exc):
        user32.CloseClipboard()

    @staticmethod
    def put(fmt, data):
        h = kernel32.GlobalAlloc(GMEM_MOVEABLE, len(data))
        p = kernel32.GlobalLock(h)
        ctypes.memmove(p, data, len(data))
        kernel32.GlobalUnlock(h)
        if not user32.SetClipboardData(fmt, h):
            kernel32.GlobalFree(h)


def clipboard_get_text(owner):
    with Clipboard(owner):
        if not user32.IsClipboardFormatAvailable(CF_UNICODETEXT):
            return None
        h = user32.GetClipboardData(CF_UNICODETEXT)
        p = kernel32.GlobalLock(h)
        try:
            return ctypes.wstring_at(p) if p else None
        finally:
            kernel32.GlobalUnlock(h)


def clipboard_set_text(owner, text):
    with Clipboard(owner):
        user32.EmptyClipboard()
        Clipboard.put(CF_UNICODETEXT, (text + "\0").encode("utf-16-le"))


def clipboard_set_files(owner, paths):
    """Put files on the clipboard the way Explorer's Copy does, so Ctrl+V attaches them."""
    with Clipboard(owner):
        user32.EmptyClipboard()
        _put_files(paths)


def _put_files(paths):
    names = "".join(str(p) + "\0" for p in paths) + "\0"
    data = struct.pack("<IiiII", 20, 0, 0, 0, 1) + names.encode("utf-16-le")  # DROPFILES, wide names
    Clipboard.put(15, data)  # CF_HDROP
    Clipboard.put(user32.RegisterClipboardFormatW("Preferred DropEffect"), struct.pack("<I", 1))  # copy


def clipboard_set_image(owner, img, file=None):
    """The picture; with file (the same picture on disk) it can also be pasted on the desktop or in a folder."""
    bmp, png = io.BytesIO(), io.BytesIO()
    img.convert("RGB").save(bmp, "BMP")
    img.save(png, "PNG")
    with Clipboard(owner):
        user32.EmptyClipboard()
        Clipboard.put(CF_DIB, bmp.getvalue()[14:])  # a DIB is a .bmp without its 14-byte file header
        Clipboard.put(PNG_FORMAT, png.getvalue())
        if file:
            _put_files([file])


# ---------------------------------------------------------------- mouse hook

class InputHook(threading.Thread):
    """Watches the mouse everywhere. Hold-key + drag is ours; everything else passes through.

    A hold-key + click without dragging is handed back to the app, so a plain click
    keeps working. While a capture is open, Esc is ours too: it cancels, wherever the
    keyboard happens to be, instead of reaching the app underneath.
    Ctrl+Shift+Alt pressed together and let go starts the timer (the keys still reach the app)."""

    def __init__(self, events, hold_keys, drag_px, capture_open):
        super().__init__(daemon=True)
        self.events, self.hold_keys, self.drag_px = events, hold_keys, drag_px
        self.capture_open = capture_open
        self.state = None  # None, "pressed" or "dragging"
        self.anchor = (0, 0)
        self.paused = False
        self.combo = None  # Ctrl+Shift+Alt: None, "armed" (all three down), "spoiled" (a click or another key came too), "fired"
        self.down = {}  # keys and mouse buttons that are down (from the watcher's own events): key -> when it went down

    def run(self):
        # Keep references to both callbacks or Windows calls freed memory.
        self._mouse_proc = HOOKPROC(self._mouse_callback)
        self._key_proc = HOOKPROC(self._key_callback)
        module = kernel32.GetModuleHandleW(None)
        mouse = user32.SetWindowsHookExW(WH_MOUSE_LL, self._mouse_proc, module, 0)
        if not mouse:
            self.events.put(("error", f"Could not watch the mouse (Windows error {ctypes.get_last_error()})."))
            return
        if not user32.SetWindowsHookExW(WH_KEYBOARD_LL, self._key_proc, module, 0):
            print(f"Esc only works inside the bubble (Windows error {ctypes.get_last_error()}).")
        msg = wt.MSG()
        while user32.GetMessageW(ctypes.byref(msg), None, 0, 0) > 0:
            pass

    def _mouse_callback(self, code, wparam, lparam):
        try:
            if code == 0 and self._handle(wparam, lparam):
                return 1  # swallow the event
        except Exception:
            traceback.print_exc()
        return user32.CallNextHookEx(None, code, wparam, lparam)

    def _key_callback(self, code, wparam, lparam):
        try:
            if code == 0:
                info = ctypes.cast(lparam, ctypes.POINTER(KBDLLHOOKSTRUCT)).contents
                self._timer_keys(info.vkCode, wparam in (WM_KEYDOWN, WM_SYSKEYDOWN), info.scanCode, info.time)
                if info.vkCode == VK_ESCAPE and (self.state == "dragging" or self.capture_open()):
                    if wparam in (WM_KEYDOWN, WM_SYSKEYDOWN):
                        self.events.put(("cancel",))
                    return 1  # Esc belongs to the capture, not to the app underneath
        except Exception:
            traceback.print_exc()
        return user32.CallNextHookEx(None, code, wparam, lparam)

    def _timer_keys(self, vk, down, scan=0, stamp=None):
        """Ctrl+Shift+Alt (2026-11-30): when all three were down together and the first one is let go, the timer
        starts. Not when a mouse button or another key came along: Ctrl+Shift+drag stays a normal snap, and other programs'
        Ctrl+Shift+Alt+key shortcuts do not start it. The keys are never swallowed.
        Which keys are down is kept from the watcher's own key events, in their order. Asking Windows ("is Ctrl down?")
        missed real presses on the real screen: when the watcher runs late, Windows' answer is already ahead of it."""
        if vk == VK_UNASSIGNED or (vk == 0xA2 and scan & 0x200):  # our own menu_mask tap; the Left Ctrl that AltGr
            return                                                 # (right Alt on this keyboard) makes up by itself
        now = time.monotonic()
        if down:
            self.down.setdefault(vk, now)  # (a held key repeats: keep when it went down)
        else:
            self.down.pop(vk, None)
        on_time = stamp is not None and (tick() - stamp) & 0xFFFFFFFF < 100  # (this key event is fresh: no others waiting)
        for k, t in list(self.down.items()):  # a key let go where the watcher could not see it (Ctrl+Alt+Del, a Windows
            if on_time and k != vk and now - t > 0.3 and not key_down(k):  # prompt): forget it. Only when on time:
                del self.down[k]                                           # running late, Windows' answer is ahead
        held = [any(k in self.down for k in codes) for codes in TIMER_KEYS.values()]
        modifier = vk in TIMER_MODIFIERS
        if self.combo is None:
            if down and all(held):  # all three down now: the timer, unless something else is going on
                busy = (not modifier or self.paused or self.state is not None
                        or any(k not in TIMER_MODIFIERS for k in self.down)  # a mouse button or a letter held too
                        or any(key_down(b) for b in MOUSE_BUTTONS))
                self.combo = "spoiled" if busy else "armed"  # (spoiled stays until all three are let go: a held key's
            return                                         # repeats after a drag cannot start it)
        if not down and vk in TIMER_KEYS["alt"]:
            menu_mask()  # (it reaches the app before this Alt release: the app underneath does not open its menu bar)
        if self.combo == "armed":
            if down and not modifier:
                self.combo = "spoiled"  # Ctrl+Shift+Alt+another key: someone else's shortcut
            elif not all(held):
                if down:  # (out of step: a key was let go where we could not see it)
                    self.combo = "spoiled"
                else:
                    self.combo = "fired"  # the first of the three let go
                    self.events.put(("timer",))
        if not any(held):
            self.combo = None  # all let go: ready for the next time

    def _handle(self, msg, lparam):
        info = ctypes.cast(lparam, ctypes.POINTER(MSLLHOOKSTRUCT)).contents
        if msg in MOUSE_PRESSES or msg in MOUSE_RELEASES:  # (for Ctrl+Shift+Alt: is a mouse button down?)
            button = (MOUSE_PRESSES.get(msg) or MOUSE_RELEASES[msg]) + (info.mouseData >> 16 == 2 and msg in (0x20B, 0x20C))
            if msg in MOUSE_PRESSES:
                self.down.setdefault(button, time.monotonic())
                if self.combo == "armed":
                    self.combo = "spoiled"  # Ctrl+Shift+Alt and then a click or drag: that is a normal snap, not the timer
            else:
                self.down.pop(button, None)
        if info.flags & LLMHF_INJECTED:
            return False
        x, y = info.pt.x, info.pt.y
        if msg == WM_LBUTTONDOWN:
            if self.capture_open() and any(key_down(VK[k]) for k in self.hold_keys):  # (check for adding)
                trace(f"add-check: click while the bar is open; held: "
                      f"{', '.join(k for k in self.hold_keys if key_down(VK[k])) or 'none'}; paused={self.paused}")
            if not self.paused and all(key_down(VK[k]) for k in self.hold_keys):
                self.state, self.anchor = "pressed", (x, y)
                return True
            return False
        if msg == WM_MOUSEMOVE:
            if self.state == "pressed" and max(abs(x - self.anchor[0]), abs(y - self.anchor[1])) >= self.drag_px:
                self.state = "dragging"
                self.events.put(("start", *self.anchor, x, y))
            elif self.state == "dragging":
                self.events.put(("move", x, y))
            return False
        if msg == WM_LBUTTONUP and self.state:
            was, self.state = self.state, None
            self.events.put(("up", x, y) if was == "dragging" else ("click", x, y))
            return True
        return False


# ---------------------------------------------------------------- which chat to send to

class Targets:
    """Every app you can send to, and which of its windows you used last."""

    def __init__(self, rules):
        self.rules = rules
        self.hidden = set()  # apps you took out of the row (menu by the clock)
        self.last = {}  # rule name -> (hwnd, time seen in front)
        self._cache = {}  # hwnd -> list of rule names
        self._front = None

    def match(self, hwnd):
        if hwnd in self._cache:
            return self._cache[hwnd]
        path = window_exe_path(hwnd)
        exe = path.rsplit("\\", 1)[-1].lower()
        names = []
        for r in self.rules:
            if exe not in [e.lower() for e in r.get("app_exe", [])]:
                continue
            need = r.get("app_path_contains")
            if need and not any(n.lower() in path.lower() for n in need):
                continue
            names.append(r["name"])
        self._cache[hwnd] = names
        return names

    def track(self, own_hwnds):
        fg = user32.GetForegroundWindow()
        if not fg or fg in own_hwnds:
            return
        fg = user32.GetAncestor(fg, GA_ROOT) or fg
        for name in self.match(fg):
            self.last[name] = (fg, time.time())

    def _find_open(self, name):
        found = []

        def each(hwnd, _):
            if (user32.IsWindowVisible(hwnd) and not user32.GetWindow(hwnd, GW_OWNER)
                    and user32.GetWindowTextLengthW(hwnd) > 0 and name in self.match(hwnd)):
                found.append(hwnd)
                return False
            return True

        user32.EnumWindows(WNDENUMPROC(each), 0)
        return found[0] if found else None

    def choices(self, every_app=False):
        """All apps in a fixed order, so the row always looks the same: [(rule, hwnd), ...]. hwnd None = closed.
        A chat app without its own entry joins while it is open (e.g. Teams)."""
        out = []
        for r in self.rules:
            if r["name"] in self.hidden and not every_app:
                continue
            hwnd, _ = self.last.get(r["name"], (None, 0))
            if not hwnd or not user32.IsWindow(hwnd):
                hwnd = self._find_open(r["name"])
            out.append((r, hwnd))
        known = {e.lower() for r in self.rules for e in r.get("app_exe", [])}
        for w in windows_of({k: v for k, v in CHAT_APP_EXES.items() if k not in known}):
            name = w["project"]
            if not any(r["name"] == name for r, _ in out) and (every_app or name not in self.hidden):
                out.append((dict(name=name, kind="window", color="#5865F2",
                                 app_exe=[window_exe_path(w["hwnd"]).rsplit("\\", 1)[-1]]), w["hwnd"]))
        return out

    def default_choice(self, choices):
        """Which app a new capture starts on: the chat app you used last (never a guess at WhatsApp and the like)."""
        best, when = 0, -1.0
        for i, (r, hwnd) in enumerate(choices):
            if r.get("kind") == "links" and hwnd:
                seen = self.last.get(r["name"], (None, 0))[1]
                if seen > when:
                    best, when = i, seen
        return best


# ---------------------------------------------------------------- the overlay

FONTS = Path(os.environ.get("WINDIR", r"C:\Windows")) / "Fonts"
GLYPH_SEND, GLYPH_CHEVRON, GLYPH_HISTORY, GLYPH_ADD, GLYPH_RECORD = "\uE724", "\uE70D", "\uE81C", "\uE710", "\uE7C8"
GLYPH_CLOSE = "\uE711"  # from Segoe Fluent Icons, Windows 11's own icon font
GLYPH_MINIMIZE, GLYPH_WINDOW_CLOSE = "\uE921", "\uE8BB"  # the thin window-corner kind
GLYPH_SEARCH, GLYPH_MIC = "\uE721", "\uE720"
# Said at the end of a dictated note, these send it (the words themselves are taken out first).
SEND_WORDS = re.compile(r"[\s,.;:!?]*\b(send it|send this|send now|verstuur( het| maar)?)\b"
                        r"(?:[\s,.;:!?]+(?:thank you|thanks|dank je(?: wel)?|bedankt))?[\s.!?]*$", re.I)  # (a thank-you after it: still sends)
LENS_UPLOAD = "https://lens.google.com/v3/upload"
BING_UPLOAD = "https://www.bing.com/images/search?view=detailv2&iss=sbiupload&FORM=SBIHMP&sbisrc=ImgDropper&idpbck=1"
TINEYE_UPLOAD = "https://tineye.com/api/v1/result_json/"
YANDEX_UPLOAD = "https://yandex.com/images/search?rpt=imageview&format=json"
BROWSER_AGENT = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/130.0 Safari/537.36"
SEARCH_ENGINES = {  # what the Image search list shows, in this order
    "lens": dict(title="Google Lens", words=True, detail="Your picture, and your note as the search words"),
    "tineye": dict(title="TinEye", words=False, detail="Where this exact picture is used online (picture only)"),
    "bing": dict(title="Bing", words=False, detail="Similar pictures and pages (picture only)"),
    "yandex": dict(title="Yandex", words=True, detail="Similar pictures and pages; your note as the search words")}  # Google image search: takes a picture sent from a web page
MESSAGE = "#FFB4A8"
DIM = [v * 21 // 100 for v in range(256)] * 3  # how dark the screen goes behind your picture (as it has always been:
# until 2026-11-09 a 42% dim was darkened again by our own layer by mistake, and he liked how that looked)
GLYPH_UP, GLYPH_PEN, GLYPH_STOP = "\uE74A", "\uE70F", "\uE71A"
GLYPH_TIMER = "\uE916"  # a stopwatch
TIMER_SECONDS = 5  # the timer counts down from this (2026-11-30: "from 5")
FREEZE_DIM = [v // 2 for v in range(256)] * 3  # the frozen screen while you pick the part you want
PEN_COLORS = ["#000000", "#FFFFFF", "#E81123", "#FFB900", "#16C60C", "#0078D4", "#8764B8", "#F7630C"]
RECENT = 6  # how many recent sends the History panel in the bubble shows
RECORD_FPS, RECORD_MAX_S = 15, 300  # recording: frames per second, longest recording (5 minutes)
STORYBOARD_TILES = 9  # key moments shown in the storyboard picture
MAX_COLLAPSED = 6  # the note box grows up to this many lines, then offers "Show more"
MAX_EXPANDED = 16  # ... and after "Show more" up to this many (then it scrolls)
PEN_SIZES = [2, 4, 8]  # thin, medium, thick (px at 100 % zoom)
TEXT_SIZES = [16, 24, 36]  # text on the picture, for those same three sizes
MARKER_WIDTH = 5  # the highlighter is this many times wider than the pen
MARKER_ALPHA = [v * 110 // 255 for v in range(256)]  # how strongly it colors what is under it
EDIT_TOOLS = [("pen", "\uE70F", "Pen"), ("marker", "\uE7E6", "Highlighter"), ("arrow", "\uE72A", "Arrow"), ("box", "\uE739", "Box"),
              ("text", "\uE8D2", "Text"), ("crop", "\uE7A8", "Crop"), ("erase", "\uE75C", "Eraser"),
              ("undo", "\uE7A7", "Undo (Ctrl+Z)"), ("redo", "\uE7A6", "Redo (Ctrl+Y)")]
TOOL_SAYS = {"pen": "Pen: draw on the picture.", "marker": "Highlighter: drag over what you want to point out.",
             "arrow": "Arrow: drag from where it starts to what it points at.", "box": "Box: drag around something.",
             "text": "Text: click on the picture and type. Enter finishes it.",
             "crop": "Crop: drag over the part you want to keep.", "erase": "Eraser: click or drag over a mark to remove it."}
BUTTON_SAYS = {"add": "Add another screenshot", "timer": "Timer: 5 seconds", "hist": "Recent sends", "rec": "Record a video",
               "mic": "Talk instead of type", "micpick": "Choose microphone", "chip": "Choose where it goes", "send": "Send (Enter)",
               "minimize": "Keep for later", "close": "Close (Esc)"}
HOLE = "#FF00FE"  # a color Windows draws as fully see-through on the drag layer
WDA_EXCLUDEFROMCAPTURE = 0x11


def clamp(v, lo, hi):
    return max(lo, min(v, hi))


LOOK = {"look": "auto", "accent": "blue"}  # from Settings in the menu by the clock
ACCENTS = {"blue": ("#7C9BFF", "#3F63E6"), "coral": ("#F0916B", "#CC5C36"),  # (on dark, on light)
           "green": ("#5CC99A", "#1F8A5C"), "violet": ("#B197FC", "#7350D8")}


def current_look():
    """SnapNote's own colors: warm neutrals, soft edges, one accent color. Follows Windows' light or dark unless you chose."""
    import winreg
    light = True
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER,
                            r"Software\Microsoft\Windows\CurrentVersion\Themes\Personalize") as k:
            light = bool(winreg.QueryValueEx(k, "AppsUseLightTheme")[0])
    except OSError:
        pass
    if LOOK["look"] != "auto":
        light = LOOK["look"] == "light"
    on_dark, on_light = ACCENTS.get(LOOK["accent"], ACCENTS["blue"])
    if light:
        return dict(light=True, layer="#FBFAF6", raised="#FFFFFF", hover="#F3F1EA", stroke="#E4E1D8", text="#22211D",
                    muted="#7A776E", icon="#55534C", faint="#CFCCC3", field="#FBFAF6", field_stroke="#E4E1D8", chip="#EFEDE6", shadow=55,
                    accent=on_light, on_accent="#FFFFFF")
    return dict(light=False, layer="#242422", raised="#2C2C29", hover="#343431", stroke="#3B3B37", text="#F4F2EC",
                muted="#9D9B93", icon="#CFCDC5", faint="#56564F", field="#242422", field_stroke="#3B3B37", chip="#343431", shadow=135,
                accent=on_dark, on_accent="#14141A")


_fonts = {}
BAR_FONTS = {"SegUIVar.ttf": (12, 12.5, 13, 15), "seguisb.ttf": (11, 12.5, 14, 15),
             "SegoeIcons.ttf": (8, 9, 10, 11, 12.5, 13, 14, 15, 16, 17)}  # the letters the bar uses (see App.warm_bar)


def font(name, size):
    key = (name, max(1, round(size)))
    if key not in _fonts:
        try:
            _fonts[key] = ImageFont.truetype(str(FONTS / name), key[1])
        except OSError:
            _fonts[key] = ImageFont.load_default(key[1])
    return _fonts[key]


_icons = {}


def app_icon(exe_path, light, size=32):
    """The app's own logo at exactly this size, or None if it has none. Apps ship a version drawn by hand for each small
    size; that is sharper than any shrinking, so it is used when there is one (the logos looked pixelated)."""
    key = (exe_path, light, size)
    if key not in _icons:
        _icons[key] = None
        p = Path(exe_path) if exe_path else None
        root = next((d for d in ([p, *p.parents] if p else []) if (d / "AppxManifest.xml").exists()), None)
        if root:
            # The package description names its small logo (Claude/Codex: Square44x44Logo, WhatsApp: AppList).
            manifest = (root / "AppxManifest.xml").read_text(encoding="utf-8", errors="ignore")
            named = re.search(r'Square44x44Logo="([^"]+)"', manifest)
            files = []
            if named:
                logo = root / named.group(1).replace("\\", "/")
                files = list(logo.parent.glob(logo.stem + "*.png"))
            files = files or [f for folder in ("assets", "Images") for f in (root / folder).glob("Square44x44Logo*.png")]
            want = "_altform-lightunplated" if light else "_altform-unplated"
            pick = [f for f in files if want in f.name] or [f for f in files if "scale-" in f.name] or files
            if pick:
                sized = sorted((Image.open(f).size[0], f.name, f) for f in pick)
                best = next((e for e in sized if e[0] >= size), sized[-1])  # exactly this size, else the next larger
                im = Image.open(best[2]).convert("RGBA")
                _icons[key] = im if im.size == (size, size) else shrink(im, (size, size))
        if _icons[key] is None and exe_path:  # an ordinary program (e.g. Firefox): its own .exe icon
            _icons[key] = exe_icon(exe_path, size)
    return _icons[key]


def rule_icon(rule, hwnd, light, size=32):
    """An app's logo for the row: from where it is installed, or from its open window."""
    path = rule.get("icon_path") or (window_exe_path(hwnd) if hwnd else None)
    return app_icon(path, light, size) if path else None


def exe_icon(exe_path, size=32):
    """The icon inside a program file at this size (Windows picks the matching one), with see-through corners."""
    big = wt.HICON()
    ids = wt.UINT()
    got = user32.PrivateExtractIconsW(exe_path, 0, size, size, ctypes.byref(big), ctypes.byref(ids), 1, 0)
    if got in (0, 0xFFFFFFFF) or not big:
        if shell32.ExtractIconExW(exe_path, 0, ctypes.byref(big), None, 1) < 1 or not big:
            return None
    screen = user32.GetDC(None)
    mem = gdi32.CreateCompatibleDC(screen)
    try:
        info = BITMAPINFOHEADER(biSize=40, biWidth=size, biHeight=-size, biPlanes=1, biBitCount=32)
        bits = ctypes.c_void_p()
        dib = gdi32.CreateDIBSection(mem, ctypes.byref(info), 0, ctypes.byref(bits), None, 0)
        old = gdi32.SelectObject(mem, dib)
        user32.DrawIconEx(mem, 0, 0, big, size, size, 0, None, 3)  # DI_NORMAL
        img = Image.frombuffer("RGBA", (size, size), ctypes.string_at(bits, size * size * 4), "raw", "BGRA", 0, 1).copy()
        gdi32.SelectObject(mem, old)
        gdi32.DeleteObject(dib)
        if img.getextrema()[3][1] == 0:  # an old-style icon without see-through information
            img.putalpha(255)
        return img
    finally:
        gdi32.DeleteDC(mem)
        user32.ReleaseDC(None, screen)
        user32.DestroyIcon(big)


def remove_hole_color(img):
    """Nudge any pixel that happens to be exactly the see-through color, so it cannot show as a hole."""
    r, g, b = img.split()
    hit = ImageChops.multiply(ImageChops.multiply(r.point(lambda v: 255 * (v == 255)), g.point(lambda v: 255 * (v == 0))),
                              b.point(lambda v: 255 * (v == 254)))
    if hit.getbbox():
        img.paste((255, 0, 253), (0, 0), hit)
    return img


def _mid(a, b):
    return ((a[0] + b[0]) / 2, (a[1] + b[1]) / 2)


def _curve(a, c, b):
    """Points along a soft curve from a to b, pulled toward c."""
    n = max(2, int(math.dist(a, c) + math.dist(c, b)) // 2)
    return [((1 - t) ** 2 * a[0] + 2 * (1 - t) * t * c[0] + t * t * b[0],
             (1 - t) ** 2 * a[1] + 2 * (1 - t) * t * c[1] + t * t * b[1]) for t in (i / n for i in range(1, n + 1))]


def smooth_path(pts):
    """Round a pen line through the mouse points instead of zig-zagging between them."""
    if len(pts) < 3:
        return list(pts)
    out = [pts[0]]
    for i in range(1, len(pts) - 1):
        a = pts[0] if i == 1 else _mid(pts[i - 1], pts[i])
        out += _curve(a, pts[i], _mid(pts[i], pts[i + 1]))
    out.append(pts[-1])
    return out


def draw_ink(d, pts, color, width):
    """One piece of pen line with round ends (on a large drawing that is shrunk afterwards)."""
    r = width / 2
    if len(pts) > 1:
        d.line(pts, fill=color, width=max(1, round(width)), joint="curve")
    for x, y in (pts[0], pts[-1]):
        d.ellipse((x - r, y - r, x + r, y + r), fill=color)


def shrink(im, size):
    """Scale a see-through drawing down without dark fringes: this gives the soft edges."""
    return im.convert("RGBa").resize(size, Image.LANCZOS).convert("RGBA")


def draw_arrow(d, a, b, color, width, f):
    """A line with a solid head at b."""
    dist = max(math.dist(a, b), 1)
    ux, uy = (b[0] - a[0]) / dist, (b[1] - a[1]) / dist
    head = min(width * 2.5 + 8 * f, dist)
    side = head * 0.55
    neck = (b[0] - ux * head, b[1] - uy * head)
    draw_ink(d, [a, (b[0] - ux * head * 0.8, b[1] - uy * head * 0.8)], color, width)
    d.polygon([b, (neck[0] - uy * side, neck[1] + ux * side), (neck[0] + uy * side, neck[1] - ux * side)], fill=color)


def draw_mark(d, mark, f, ox=0, oy=0):
    """One mark on a large drawing: f = drawing pixels per screenshot pixel. A mark is (points, kind, color, width);
    kind None = pen, "marker", "arrow", "box" or ("text", words), where width is the size of the letters."""
    points, kind, color, width = mark
    pts = [(x * f - ox, y * f - oy) for x, y in points]
    w = width * f
    if kind == "arrow":
        draw_arrow(d, pts[0], pts[-1], color, w, f)
    elif kind == "box":
        x0, x1 = sorted((pts[0][0], pts[-1][0]))
        y0, y1 = sorted((pts[0][1], pts[-1][1]))
        d.rounded_rectangle((x0, y0, x1, y1), radius=min(4 * w, (x1 - x0) / 2, (y1 - y0) / 2), outline=color, width=max(1, round(w)))
    elif isinstance(kind, tuple):
        bright = sum(int(color[i:i + 2], 16) for i in (1, 3, 5)) > 380
        d.text(pts[0], kind[1], font=font("seguisb.ttf", w), fill=color, anchor="la", stroke_width=max(1, round(w / 14)),
               stroke_fill="#000000" if bright else "#FFFFFF")  # so it reads on any picture
    else:
        draw_ink(d, smooth_path(pts), color, w)


def mark_bounds(mark, scale):
    """The area a mark covers, in display pixels."""
    points, kind, _, width = mark
    xs, ys = [x * scale for x, _ in points], [y * scale for _, y in points]
    if isinstance(kind, tuple):
        size = width * scale
        return int(xs[0] - 6), int(ys[0] - 6), int(xs[0] + font("seguisb.ttf", size).getlength(kind[1]) + size), int(ys[0] + size * 1.6)
    pad = width * scale * 2.5 + 16
    return int(min(xs) - pad), int(min(ys) - pad), int(max(xs) + pad) + 1, int(max(ys) + pad) + 1


def mark_hit(mark, p, tol):
    """Is this point (in screenshot pixels) on this mark? For the eraser."""
    points, kind, _, width = mark
    if isinstance(kind, tuple):
        x, y = points[0]
        return (x - tol <= p[0] <= x + font("seguisb.ttf", width).getlength(kind[1]) + tol
                and y - tol <= p[1] <= y + width * 1.5 + tol)
    if kind == "box":
        x0, x1 = sorted((points[0][0], points[-1][0]))
        y0, y1 = sorted((points[0][1], points[-1][1]))
        reach = width / 2 + tol
        outer = x0 - reach <= p[0] <= x1 + reach and y0 - reach <= p[1] <= y1 + reach
        inner = x0 + reach < p[0] < x1 - reach and y0 + reach < p[1] < y1 - reach
        return outer and not inner
    reach = width / 2 + tol
    if len(points) == 1:
        return math.dist(points[0], p) <= reach
    for a, b in zip(points, points[1:]):
        dx, dy = b[0] - a[0], b[1] - a[1]
        t = clamp(((p[0] - a[0]) * dx + (p[1] - a[1]) * dy) / max(dx * dx + dy * dy, 1e-6), 0, 1)
        if math.dist((a[0] + t * dx, a[1] + t * dy), p) <= reach:
            return True
    return False


def ink_layer(size, strokes, scale, ss=2):
    """All your marks as one see-through picture of `size`, drawn ss times larger then shrunk."""
    w_, h_ = size
    layer = Image.new("RGBA", size, (0, 0, 0, 0))
    if not strokes:
        return layer
    bounds = [mark_bounds(m, scale) for m in strokes]
    x0, y0 = max(0, min(b[0] for b in bounds)), max(0, min(b[1] for b in bounds))
    x1, y1 = min(w_, max(b[2] for b in bounds)), min(h_, max(b[3] for b in bounds))
    if x1 <= x0 or y1 <= y0:
        return layer
    hi = Image.new("RGBA", ((x1 - x0) * ss, (y1 - y0) * ss), (0, 0, 0, 0))
    markers = [m for m in strokes if m[1] == "marker"]
    if markers:  # the highlighter goes under everything else, see-through
        tint = Image.new("RGBA", hi.size, (0, 0, 0, 0))
        d = ImageDraw.Draw(tint)
        for m in markers:
            draw_mark(d, m, scale * ss, x0 * ss, y0 * ss)
        tint.putalpha(tint.getchannel("A").point(MARKER_ALPHA))
        hi.alpha_composite(tint)
    d = ImageDraw.Draw(hi)
    for m in strokes:
        if m[1] != "marker":
            draw_mark(d, m, scale * ss, x0 * ss, y0 * ss)
    layer.paste(shrink(hi, (x1 - x0, y1 - y0)), (x0, y0))
    return layer


def soften_spot(scene, box, pad=40):
    """The area you snapped, at its old place, goes out of focus: a sharp copy behind the preview looked cluttered
    (2026-11-04). Only this spot: the whole screen would cost 75 ms on every snap."""
    W, H = scene.size
    x0, y0, x1, y1 = max(0, int(box[0]) - pad), max(0, int(box[1]) - pad), min(W, int(box[2]) + pad), min(H, int(box[3]) + pad)
    w, h = x1 - x0, y1 - y0
    if w < 32 or h < 32:
        return
    spot = scene.crop((x0, y0, x1, y1)).reduce(16).filter(ImageFilter.GaussianBlur(2)).resize((w, h), Image.BILINEAR)
    mask = Image.new("L", (max(w // 8, 1), max(h // 8, 1)), 0)
    ImageDraw.Draw(mask).rectangle((pad // 16, pad // 16, mask.width - pad // 16 - 1, mask.height - pad // 16 - 1), fill=255)
    mask = mask.filter(ImageFilter.GaussianBlur(pad / 16)).resize((w, h), Image.BILINEAR)
    scene.paste(spot, (x0, y0), mask)


_cursors = {}


def pen_cursor(color, diameter):
    """A Windows pointer for drawing: a dot in the pen's color and size, its center exactly where
    the ink lands, with a thin light and dark ring so it shows on any background."""
    d_ = max(4, min(28, round(diameter)))
    key = (color, d_)
    if key not in _cursors:
        size, k4 = 32, 4
        c = size * k4 / 2
        img = Image.new("RGBA", (size * k4, size * k4), (0, 0, 0, 0))
        dr = ImageDraw.Draw(img)
        r = d_ / 2 * k4
        dr.ellipse((c - r - 7, c - r - 7, c + r + 7, c + r + 7), fill=(255, 255, 255, 235))
        dr.ellipse((c - r - 3.5, c - r - 3.5, c + r + 3.5, c + r + 3.5), fill=(20, 20, 20, 235))
        dr.ellipse((c - r, c - r, c + r, c + r), fill=color)
        img = shrink(img, (size, size))
        # A .cur file: like an .ico, plus the "hot spot" (the exact point that draws).
        bih = struct.pack("<IiiHHIIiiII", 40, size, size * 2, 1, 32, 0, 0, 0, 0, 0, 0)
        pixels = img.transpose(Image.FLIP_TOP_BOTTOM).tobytes("raw", "BGRA")
        data = bih + pixels + bytes(((size + 31) // 32) * 4 * size)
        cur = struct.pack("<HHH", 0, 2, 1) + struct.pack("<BBBBHHII", size, size, 0, 0, size // 2, size // 2,
                                                         len(data), 22) + data
        path = Path(tempfile.gettempdir()) / f"snapnote_pen_{color.lstrip('#')}_{d_}.cur"
        try:
            path.write_bytes(cur)
            _cursors[key] = "@" + str(path).replace("\\", "/")
        except OSError:
            _cursors[key] = "crosshair"
    return _cursors[key]


def paint_round(img, box, radius, color, ss=4):
    """A rounded rectangle with smooth edges (drawn 4x larger, then shrunk)."""
    x1, y1, x2, y2 = (round(v) for v in box)
    w, h = max(x2 - x1, 1), max(y2 - y1, 1)
    mask = Image.new("L", (w * ss, h * ss), 0)
    ImageDraw.Draw(mask).rounded_rectangle((0, 0, w * ss - 1, h * ss - 1), radius=max(radius, 0) * ss, fill=255)
    img.paste(Image.new("RGBA", (w, h), color), (x1, y1), mask.resize((w, h), Image.LANCZOS))


_panels = {}  # finished panel pictures (shadow + edge + fill) by size: the same size is never drawn twice


def paint_panel(img, box, s, th, tail=None):
    """A Windows 11 panel painted into img: rounded corners, thin edge, soft shadow (+ optional tail).
    Only the panel's own area (plus room for its shadow) is drawn, and the result is remembered."""
    x1, y1, x2, y2 = box
    m = round(36 * s)  # room for the shadow
    ox, oy = round(x1) - m, round(y1) - m
    w, h = round(x2 - x1) + 2 * m, round(y2 - y1) + 2 * m
    local_tail = tuple((round(x - ox), round(y - oy)) for x, y in tail) if tail else None
    key = (w, h, local_tail, round(s * 100), th["shadow"], th["stroke"], th["layer"])
    patch = _panels.get(key)
    if patch is None:
        ss = 2  # drawn twice as large, then shrunk: smooth corners
        shape = Image.new("L", (w * ss, h * ss), 0)
        d = ImageDraw.Draw(shape)
        d.rounded_rectangle((m * ss, m * ss, (w - m) * ss, (h - m) * ss), radius=18 * s * ss, fill=255)
        if local_tail:
            d.polygon([(x * ss, y * ss) for x, y in local_tail], fill=255)
        shape = shape.resize((w, h), Image.LANCZOS)
        inner = shape.filter(ImageFilter.MinFilter(3))  # 1 px smaller: what is left is the thin edge
        shadow = Image.new("L", (w, h), 0)
        shadow.paste(shape.point(lambda v: v * th["shadow"] // 255), (0, round(6 * s)))
        patch = Image.new("RGBA", (w, h), (0, 0, 0, 0))
        patch.putalpha(shadow.filter(ImageFilter.GaussianBlur(16 * s)))
        edge = Image.new("RGBA", (w, h), th["stroke"])
        edge.putalpha(shape)
        fill = Image.new("RGBA", (w, h), th["layer"])
        fill.putalpha(inner)
        patch.alpha_composite(edge)
        patch.alpha_composite(fill)
        if len(_panels) > 48:
            _panels.clear()
        _panels[key] = patch
    # Paste the part that falls inside img.
    cx1, cy1 = max(0, -ox), max(0, -oy)
    cx2, cy2 = min(w, img.size[0] - ox), min(h, img.size[1] - oy)
    if cx2 > cx1 and cy2 > cy1:
        img.alpha_composite(patch.crop((cx1, cy1, cx2, cy2)), (ox + cx1, oy + cy1))


_small_icons = {}
_masks = {}


def round_mask(size, radius):
    """A mask with soft round corners (remembered per size)."""
    key = (size, radius)
    if key not in _masks:
        if len(_masks) > 64:
            _masks.clear()
        big = Image.new("L", (size[0] * 2, size[1] * 2), 0)
        ImageDraw.Draw(big).rounded_rectangle((0, 0, size[0] * 2 - 1, size[1] * 2 - 1), radius=radius * 2, fill=255)
        _masks[key] = big.resize(size, Image.LANCZOS)
    return _masks[key]


class Capture:
    """One capture: frozen screen, the box you drag, then the note bubble."""

    @property
    def hwnd(self):
        """The screen window's number, read fresh. Tk swaps in a new window right after the first one shows, so a number
        kept from that moment pointed nowhere: "leave SnapNote out of the screenshot" never reached the real window, and
        its dark layer and blue frame ended up in the frozen background and in a second screenshot (proven 2026-11-09)."""
        try:
            return root_hwnd(self.win)
        except tk.TclError:  # (closed)
            return 0

    def __init__(self, app, prev_fg=None, timer=False):
        """timer=True: Ctrl+Shift+Alt with no note open. Nothing shows but the countdown; the part you drag over on the
        frozen screen becomes this snap (finish with the frozen picture)."""
        self.app = app
        self.timer_only = timer  # (until the frozen screen gives it its picture)
        self.prev_fg = prev_fg or user32.GetForegroundWindow()  # where you were; Esc brings you back there
        self.theme = current_look()
        self.vx, self.vy, vw, vh = virtual_screen()
        self.region = None
        self.hit = None
        self.closed = False
        winmm.timeBeginPeriod(1)  # finer timer while capturing: the box follows the mouse more evenly

        # While you drag, the screen stays live: a see-through dark layer with a clear hole for
        # the box. Moving the hole costs almost nothing, so dragging stays smooth.
        self.win = tk.Toplevel(app.root)
        self.win.withdraw()
        self.win.overrideredirect(True)
        self.win.attributes("-topmost", True)
        self.win.geometry(f"{vw}x{vh}+{self.vx}+{self.vy}")
        self.canvas = tk.Canvas(self.win, width=vw, height=vh, bg="black", cursor="crosshair",
                                highlightthickness=0, bd=0)
        self.canvas.pack()
        self.box_canvas, self.drag_layer = self.canvas, None  # where the box you drag is drawn (a second snap: its own layer)
        self.screen_item = self.canvas.create_image(0, 0, anchor="nw")
        self.hole = self.canvas.create_rectangle(0, 0, 0, 0, fill=HOLE, outline="")
        self.border = self.canvas.create_rectangle(0, 0, 0, 0, outline=self.theme["accent"], width=2)
        self.canvas.bind("<Button-1>", self.click)
        self.canvas.bind("<B1-Motion>", self.draw)
        self.canvas.bind("<ButtonRelease-1>", self.end_stroke)
        self.canvas.bind("<Motion>", self.hover)
        self.canvas.bind("<Button-3>", self.mic_settings)
        self.canvas.bind("<MouseWheel>", self.scroll_rows)
        self.strokes = []  # your drawing: one list of points per line, plus its canvas item
        self.recorder, self.recording, self.board, self.rec_windows = None, None, None, []
        self.atts, self.active, self.adding = [], -1, False  # your screenshots in this message
        self.hidden = False  # minimized: out of sight, note and pictures kept
        self.picking, self.pill = False, None  # after [+]: out of sight until you drag the next area
        self.after_send, self.saved_as = False, None  # just pasted, could not prove it / what History already has
        self.flying = False  # the snap is still gliding to its place
        self.tiles, self.main_note = [], ""  # storyboard frames you can click; your note for the whole message
        self.dictating, self.dictated = False, ""  # talking the note: the microphone is recording
        self.meter_lines, self.meter_time, self.layout_meter = [], None, (0, 0, -1, -1)
        self.voice_warned, self.voice_ready, self.send_when_written = False, False, False
        self.transcribing, self.voice_rec = False, None  # Whisper is writing it down / the recording ffmpeg
        self._drawing = False
        self.tool, self.tool_hits, self.back, self.fwd = "pen", [], [], []  # which tool; undo and redo
        self.text_item, self.text_at, self.shape_item, self._erasing = None, None, None, False
        self.crop_from, self.crop_rect, self.crop_box, self.crop_dim = None, None, None, None
        self.tip_item, self.tip_label, self.tip_name = None, None, None
        self.mouse, self.hot_item, self.hot_photo, self.hot_box = None, None, None, None  # what lights up under the mouse
        self.timer_job, self.freeze, self.count_label = None, None, None  # the timer: counting down / the frozen screen
        self.win.attributes("-transparentcolor", HOLE)
        self.win.attributes("-alpha", 0.5)
        if timer:  # no dark layer: you use your PC during the countdown. Countdown and frozen screen go where the mouse is.
            self.hidden = True
            pt = wt.POINT()
            user32.GetCursorPos(ctypes.byref(pt))
            self.s = monitor_scale(pt.x, pt.y)
            wl, wt_, wr, wb = work_area(pt.x, pt.y)
            self.geom = dict(wl=wl - self.vx, wt=wt_ - self.vy, wr=wr - self.vx, wb=wb - self.vy)  # (the bar's own comes later)
            return
        self.win.deiconify()
        self.win.update_idletasks()  # (Tk settles on its final window first)
        user32.SetWindowDisplayAffinity(self.hwnd, WDA_EXCLUDEFROMCAPTURE)  # never in our own screenshot

    # --- dragging

    def set_box(self, x1, y1, x2, y2):
        l, r = sorted((x1 - self.vx, x2 - self.vx))
        t, b = sorted((y1 - self.vy, y2 - self.vy))
        w, h = max(r - l, 1), max(b - t, 1)
        self.box_canvas.coords(self.hole, l, t, l + w, t + h)
        self.box_canvas.coords(self.border, l - 2, t - 2, l + w + 1, t + h + 1)
        return l, t, l + w, t + h

    def finish(self, x1, y1, x2, y2, shot=None):
        """You let go: the snap and its bar. shot: the timer's frozen picture of the whole screen, instead of taking one now."""
        l, t, r, b = self.set_box(x1, y1, x2, y2)
        if r - l < 6 or b - t < 6:
            self.cancel()
            return
        self.region = (l, t, r, b)
        t0 = time.perf_counter()
        # You let go: take the screenshot now (our dark layer is left out), then freeze the scene
        # (dimmed screen, bright box, edge) as one picture with the bubble drawn on top.
        self.shot = shot if shot is not None else ImageGrab.grab(all_screens=True)  # (our dark layer is left out)
        self.region_img = self.shot.crop(self.region).convert("RGB")
        self.atts, self.active = [dict(region=self.region, region_img=self.region_img, strokes=self.strokes,
                                       board=None, recording=None)], 0
        self.scene = self.shot.point(DIM)  # the screen, darker, so your picture stands out (a quick lookup table)
        soften_spot(self.scene, self.region)
        self.scene_img = ImageTk.PhotoImage(self.scene)
        self.canvas.itemconfigure(self.screen_item, image=self.scene_img)
        # The snapped area as its own picture ("card") on top, where it was; it glides to the center next.
        self.card, self.k, self.card_key, self.card_base_key = self.region, 1.0, None, None
        self.card_photo = ImageTk.PhotoImage(self.region_img)
        self.card_item = self.canvas.create_image(l, t, anchor="nw", image=self.card_photo, tags="group")
        self.canvas.delete(self.hole, self.border)
        self.canvas.update_idletasks()  # paint the frozen picture first, then make the layer solid:
        self.win.attributes("-alpha", 1.0)  # no flash of the see-through color
        self.win.attributes("-transparentcolor", "")
        if shot is not None:  # (from the timer: this window shows only now, under the frozen screen, which then goes)
            self.hidden = False
            self.win.deiconify()
            if self.freeze is not None:
                self.freeze["win"].lift()
        self.win.update_idletasks()
        make_plain_window(self.hwnd)  # no longer see-through: typing and drawing stay smooth
        user32.SetWindowDisplayAffinity(self.hwnd, WDA_EXCLUDEFROMCAPTURE)  # (again, in case Tk swapped the window)
        if shot is not None:
            self._close_freeze()
        t1 = time.perf_counter()
        self.choices = self.app.targets.choices()
        self.choice = self.app.targets.default_choice(self.choices)
        # Where each app's note goes: ("show", None) = the chat it shows, ("chat", id), ("new", name),
        # ("name", typed) = find it with the app's own search, ("lens", None) = Google Lens.
        saved = self.app.state.setdefault("chats", {})
        if self.app.state.get("claude_chat") and "Claude" not in saved:  # older settings file
            saved["Claude"] = self.app.state["claude_chat"]
        self.dest, self.chats, self.all_chats = {}, {}, {}
        self.web_windows = browser_windows()  # (ChatGPT can be in any browser)
        for r, h in self.choices:
            app = r["name"]
            everything = self.app.chats_of(r, h)
            self.dest[app] = (("new", None) if r.get("kind") == "web" else
                              ("engine", self.app.state.get("search_engine") if self.app.state.get("search_engine")
                               in SEARCH_ENGINES else "lens") if r.get("kind") == "search" else
                              best_chat(app, everything, self.app.state))
            picked = self.dest[app][1]
            self.chats[app] = everything[:CHATS_SHOWN] + [c for c in everything[CHATS_SHOWN:] if c["id"] == picked]
            self.all_chats[app] = everything
        self.auto_dest = dict(self.dest)  # before any guess from your note
        self.suggested, self.manual, self.suggest_job = {}, False, None
        l, t, r, b = self.region  # what you snapped is a clue too: the title of the window under it
        self.window_hint = window_title_at((l + r) / 2 + self.vx, (t + b) / 2 + self.vy)
        self.naming, self.name_entry, self.name_item = False, None, None
        self.filter_entry, self.filter_item, self.filter_hint = None, None, None
        self.filter_text, self.row_index, self.row_offset = "", -1, 0  # the find box, the arrow keys, scrolling
        t2 = time.perf_counter()
        self.show_bubble()
        trace(f"snap: picture frozen {1000 * (t1 - t0):.0f} ms, chats {1000 * (t2 - t1):.0f} ms, "
              f"bar and glide {1000 * (time.perf_counter() - t2):.0f} ms")
        if not self.closed and "Claude" in self.all_chats:  # (Codex chats are all one project: nothing to guess between)
            self.app.chat_index.refresh({"Claude": self.all_chats["Claude"]})  # (after the bar: reading chats slowed it down)

    # --- the note bubble (Windows 11 "teaching tip" style)

    def show_bubble(self):
        l, t, r, b = self.region
        cx = (l + r) / 2
        self.s = s = monitor_scale(cx + self.vx, t + self.vy)  # follow that screen's Windows zoom
        th = self.theme
        wl, wt_, wr, wb = (v - o for v, o in zip(work_area(cx + self.vx, t + self.vy),
                                                (self.vx, self.vy, self.vx, self.vy)))
        margin = 24 * s
        bw = min(700 * s, wr - wl - 2 * margin)  # always the same width: calm, whatever you snapped
        bx = (wl + wr) / 2 - bw / 2  # the group (composer on top, picture below) is centered on this screen
        self.geom = dict(bx=bx, bw=bw, gap=56 * s, margin=margin, wl=wl, wr=wr, wt=wt_, wb=wb)  # gap: room for the tool strip
        self.msg_above = True
        self.lines = 1
        self.more, self.expanded = False, False  # "Show more" for very long notes
        self.glide_job, self.glide_left = None, 0
        self.panel, self.flyout_hits = None, []  # which panel is open: None, "pen", "history" or "chats"
        self.recent, self.loaded, self.loaded_image, self.loaded_item, self.draft = None, None, None, None, ""

        px = lambda n: -round(n * s)  # noqa: E731  (a negative Tk font size means pixels)
        c = self.canvas
        self.bubble_item = c.create_image(0, 0, anchor="nw", tags="group")
        self.note_font = note_font = tkfont.Font(family="Segoe UI Variable Text", size=px(17))
        self.line_h = note_font.metrics("linespace")
        self.entry = tk.Text(c, bg=th["field"], fg=th["text"], insertbackground=th["text"], wrap="word",
                             insertwidth=max(2, round(1.5 * s)), relief="flat", bd=0, highlightthickness=0,
                             padx=0, pady=0, height=1, font=note_font, undo=False)
        self.hint_font = tkfont.Font(family="Segoe UI Variable Text", size=px(17))
        self.hint = tk.Label(c, bg=th["field"], fg=th["muted"], font=self.hint_font,
                             anchor="w", cursor="xterm", bd=0, padx=0, pady=0)
        self.hint.bind("<Button-1>", lambda e: self.entry.focus_set())
        self.entry_item = c.create_window(0, 0, anchor="nw", window=self.entry, tags="group")
        self.msg = c.create_text(0, 0, anchor="s", fill=MESSAGE, tags="group", width=bw, justify="center",
                                 font=("Segoe UI Variable Text", px(15)), text="")

        self.entry.bind("<Return>", lambda e: self.send() or "break")
        self.entry.bind("<Shift-Return>", lambda e: None)  # Shift+Enter: a new line in the note
        self.entry.bind("<Escape>", lambda e: self.cancel())
        self.entry.bind("<Tab>", lambda e: self.switch() or "break")
        self.entry.bind("<Down>", self._down_from_note)
        self.entry.bind("<Shift-Tab>", lambda e: self.switch() or "break")
        self.entry.bind("<Control-z>", lambda e: self.undo() or "break")
        self.entry.bind("<Control-Z>", lambda e: self.undo() or "break")
        self.entry.bind("<Control-y>", lambda e: self.redo() or "break")
        self.entry.bind("<Control-Y>", lambda e: self.redo() or "break")
        self.canvas.bind("<Key>", self.text_key)
        self.entry.bind("<KeyRelease>", lambda e: self.note_changed())
        self.win.bind("<Control-c>", self.copy_key)  # (every box in the bar passes through here)
        self.win.bind("<Control-C>", self.copy_key)
        # The bar comes first, so you can type at once; the snap glides in over it and then settles below.
        self.flying = True
        self.render()
        self.win.update_idletasks()
        force_foreground(self.hwnd)
        self.entry.focus_force()
        self.canvas.tag_raise(self.card_item)
        self.fly_to_center()
        self.flying = False
        if self.closed:
            return
        self.render()
        self.canvas.tag_lower(self.card_item, self.bubble_item)
        self.suggest_job = self.canvas.after(300, self.update_suggestion)  # guess before you type, too

    # --- the centered group: bubble on top, screenshot below, moving together

    def card_src(self):
        if self.loaded is not None:
            return self.loaded_image
        if self.active < 0:  # every screenshot removed: just the bubble (a note on its own)
            return None
        return self.board if self.board is not None else self.region_img

    # --- attachments: several screenshots in one message

    def _store(self):
        """Keep the shown screenshot's drawing / recording in its attachment."""
        if 0 <= self.active < len(self.atts):
            a = self.atts[self.active]
            self.commit_text()
            a.update(region=self.region, region_img=self.region_img, strokes=self.strokes,
                     board=self.board, recording=self.recording, tiles=self.tiles, back=self.back, fwd=self.fwd)
        if hasattr(self, "entry") and self.loaded is None:  # the typing box holds the note of what is shown
            if 0 <= self.active < len(self.atts) and self.atts[self.active].get("frame"):
                self.atts[self.active]["note"] = self.note()
            else:
                self.main_note = self.note()

    def _load(self, i):
        self.active = i
        if i < 0:
            self.region_img, self.strokes, self.board, self.recording, self.tiles = None, [], None, None, []
            self.back, self.fwd = [], []
        else:
            a = self.atts[i]
            self.region, self.region_img, self.strokes = a["region"], a["region_img"], a["strokes"]
            self.board, self.recording, self.tiles = a["board"], a["recording"], a.get("tiles", [])
            self.back, self.fwd = a.setdefault("back", []), a.setdefault("fwd", [])
        self.card_key = None
        if hasattr(self, "entry"):  # show the note that belongs to it: the frame's own, or the main note
            text = self.atts[i].get("note", "") if 0 <= i < len(self.atts) and self.atts[i].get("frame") \
                else self.main_note
            if text != self.note():
                self.entry.delete("1.0", "end")
                self.entry.insert("1.0", text)
                self.note_changed()

    def select_att(self, i):
        if self.loaded is not None:  # leaving an earlier send you were looking at: your own note comes back first
            self.loaded, self.loaded_image = None, None
            self.set_note(self.draft)
        self._store()
        self._load(i)
        self.relayout()
        self.entry.focus_set()

    def remove_att(self, i):
        self._store()
        del self.atts[i]
        if not self.atts:
            self._load(-1)
        else:
            self._load(min(self.active - (1 if i < self.active else 0), len(self.atts) - 1) if i != self.active
                       else min(i, len(self.atts) - 1))
        self.relayout()
        self.entry.focus_set()

    def pick_frame(self, p):
        """A click on a storyboard frame: that frame becomes its own picture, to mark up and to write about."""
        tile = next((t for t in self.tiles if t["box"][0] <= p[0] <= t["box"][2] and t["box"][1] <= p[1] <= t["box"][3]),
                    None)
        if tile is None:
            return False
        video = (self.recording or {}).get("file", "")
        self._store()
        same = next((i for i, a in enumerate(self.atts)
                     if a.get("frame") and a["frame"]["n"] == tile["n"] and a["frame"]["video"] == video), None)
        if same is None:
            self.atts.append(dict(region=self.region, region_img=tile["image"], strokes=[], board=None,
                                  recording=None, tiles=[], note="",
                                  frame=dict(n=tile["n"], seconds=tile["seconds"], video=video)))
            same = len(self.atts) - 1
        self.loaded, self.loaded_image = None, None
        self._load(same)
        self.relayout()
        self.entry.focus_set()
        trace(f"frames: frame {tile['n']} ({tile['seconds']:.1f} s) picked as its own part")
        self.say(f"Frame {tile['n']} at {tile['seconds']:.1f} s: mark it and type a note just for this frame. "
                 f"Click the first picture to go back to your main note.", good=True)
        return True

    def full_note(self):
        """What goes to the chat: your main note, then one part per picked frame (with its own note)."""
        if self.loaded is not None:  # sending an earlier message again: its own note as shown
            return self.note().strip()
        self._store()
        parts = [self.main_note.strip()] if self.main_note.strip() else []
        for i, a in enumerate(self.atts):
            f = a.get("frame")
            if f:
                parts.append(f"Frame {f['n']} at {f['seconds']:.1f} s of the video (picture {i + 1}): "
                             f"{a.get('note', '').strip() or 'see my marks on it'}")
        return "\n\n".join(parts)

    def att_image(self, a):
        """One attachment as it is sent: the screenshot (or storyboard) with your drawing burned in."""
        image = (a["board"] if a["board"] is not None else a["region_img"]).copy()
        layer = ink_layer(image.size, a["strokes"], 1.0)
        image.paste(layer, (0, 0), layer)
        return image

    def mic_choices(self):
        return self.app.microphones()

    def current_mic(self):
        mics = self.mic_choices()
        return self.app.state.get("microphone") if self.app.state.get("microphone") in mics else (mics[0] if mics else None)

    def dictate(self):
        """[microphone]: click, talk, click again: Whisper (on this PC) writes what you said into the note.
        End with "send it" (or "verstuur") and the message is pasted into the chat. The arrow next to it: which microphone."""
        if self.dictating:
            self.finish_dictation()
            return
        if self.transcribing:
            return
        if not whisper.available():
            self.say("Talking needs the Whisper files in SnapNote's whisper folder.")
            return
        ffmpeg, mic = find_ffmpeg(), self.current_mic()
        if not ffmpeg or not mic:
            self.say("No microphone found. Check it is plugged in, then click the arrow next to the microphone.")
            return
        whisper.start()  # loads the model while you talk
        language = self.app.cfg.get("dictation_language", "auto")
        self.voice_rec = VoiceRecorder(ffmpeg, mic, "en" if language.lower().startswith("en") else language,
                                       words=self.app.voice_words())
        self.voice_rec.start()
        self.dictating, self.voice_ready, self.send_when_written = True, False, False
        self.panel = None
        self.render()
        self.entry.focus_set()
        self.entry.mark_set("insert", "end")
        trace(f"dictate: recording from {mic}")
        self.say("Getting your microphone ready...", good=True)
        self._voice_tick()

    def _voice_tick(self):
        """While you talk: the bars follow your voice. Says so when the microphone stops or hears nothing."""
        rec = self.voice_rec
        if not self.dictating or self.closed or rec is None:
            return
        if rec.ended:  # the microphone stopped by itself (busy, unplugged)
            trace(f"dictate: the microphone stopped: {str(rec.error)[:200]}")
            if not rec.levels:
                self.voice_rec, self.dictating = None, False
                self._clear_meter()
                self.render()
                self.say(f"{rec.mic} did not start. Pick another with the arrow next to the microphone.")
                return
            self.finish_dictation()
            return
        if rec.levels and not self.voice_ready:  # the first sound came in: now you can really talk
            self.voice_ready = True
            self.say(f'Listening on {rec.mic}. Click the square when you are done, or say "send it" at the end.', good=True)
        self._draw_meter(rec)
        whisper.last_used = time.time()  # (talking: the model stays loaded)
        if self.voice_ready and len(rec.levels) > 80 and not self.voice_warned and max(rec.levels[-80:]) < 0.0015:
            self.voice_warned = True  # four seconds of nothing at all
            self.say(f"I hear nothing from {rec.mic}. Stop, then pick another with the arrow next to the microphone.")
        elif self.voice_warned and rec.levels and rec.levels[-1] > 0.003:
            self.voice_warned = False
            self.say(f'Listening on {rec.mic}. Click the square when you are done, or say "send it" at the end.', good=True)
        self.canvas.after(40, self._voice_tick)

    def _draw_meter(self, rec):
        """Moving bars, newest on the right. They are plain lines on the canvas, so typing stays smooth."""
        s, th = self.s, self.theme
        x1, y1, x2, y2 = self.layout_meter
        gap, room = 7 * s, 58 * s  # room: for the time on the right
        count = max(6, int((x2 - x1 - room) / gap))
        if len(self.meter_lines) != count:
            self._clear_meter()
            w = max(2, round(3 * s))
            self.meter_lines = [self.canvas.create_line(0, 0, 0, 0, width=w, capstyle="round", fill=th["accent"], tags="group")
                                for _ in range(count)]
            self.meter_time = self.canvas.create_text(0, 0, anchor="e", fill=th["muted"], tags="group",
                                                      font=("Segoe UI Variable Text", -round(13 * s)))
        levels = rec.levels[-count * 2:]  # (two pieces of 50 ms per bar)
        loud = max(0.02, max(rec.levels[-200:], default=0))  # the bars use their full height, on a soft or a loud microphone
        mid, tall, dy = (y1 + y2) / 2, (y2 - y1) * 0.42, self.glide_left
        bars = [max(levels[i:i + 2]) for i in range(0, len(levels), 2)]
        bars = [0.0] * (count - len(bars)) + bars
        for line, i, level in zip(self.meter_lines, range(count), bars):
            x, h = x1 + i * gap + gap / 2, max(1.0, min(1.0, level / loud) ** 0.7 * tall)
            self.canvas.coords(line, x, mid + dy - h, x, mid + dy + h)
        seconds = int(len(rec.levels) * 0.05)
        self.canvas.itemconfigure(self.meter_time, text=f"{seconds // 60}:{seconds % 60:02d}")
        self.canvas.coords(self.meter_time, x2, mid + dy)

    def _clear_meter(self):
        for item in self.meter_lines + ([self.meter_time] if self.meter_time else []):
            self.canvas.delete(item)
        self.meter_lines, self.meter_time = [], None

    def finish_dictation(self):
        """Stop listening. Whisper has been writing along at your pauses, so only the last bit is still to come."""
        rec, self.voice_rec, self.dictating = self.voice_rec, None, False
        if rec is not None:
            rec.stop()
        self._clear_meter()
        self.render()
        self.transcribing = True
        self.say("Writing down the last bit...", good=True)
        self._await_text(rec, time.time())

    def _await_text(self, rec, t0):
        if self.closed:
            return
        if not rec.finished:
            self.canvas.after(50, self._await_text, rec, t0)
            return
        self.transcribing = False
        text = rec.text()
        trace(f"dictate: {len(text.split())} words from {len(rec.levels) * 0.05:.0f} s of talking; "
              f"{time.time() - t0:.1f} s after you stopped")
        if rec.trouble:
            trace(f"dictate: Whisper failed: {rec.trouble}")
            self.say("Could not turn your voice into text (see snapnote.log).")
            if not text:
                return
        if not text:
            self.say("Heard nothing. Click the arrow next to the microphone to check which one is used.")
            return
        current = self.note()
        self.entry.insert("end", (" " if current and not current.endswith((" ", "\n")) else "") + text)
        full = self.note()
        m = SEND_WORDS.search(full)
        if m:
            self.entry.delete("1.0", "end")
            self.entry.insert("1.0", full[:m.start()].rstrip())
            trace(f'dictate: heard "{m.group(1)}": pasting into the chat')
            self.send()
            return
        self.note_changed()
        if self.send_when_written:  # you pressed Enter while talking
            self.send()
            return
        self.say("Done: check the text. Talk again with the microphone, or press Enter.", good=True)

    def stop_dictating(self):
        """Closing the bar while recording: stop the microphone, nothing is kept."""
        rec = getattr(self, "voice_rec", None)
        if rec is not None:
            rec.stop()
        self.voice_rec, self.dictating = None, False

    def toggle_mic_panel(self):
        self.panel = None if self.panel == "mics" else "mics"
        if self.panel:  # a device you plugged in since: shows the next time
            threading.Thread(target=self.app.microphones, args=(True,), daemon=True).start()
        self.render()

    def mic_settings(self, e):
        """Right-click on the microphone: the same list as the arrow next to it."""
        if self.app.tutorial and self.app.tutorial.touring:
            return
        if self.hit and self._inside("mic", e) and not self.dictating and self.panel != "mics":
            self.toggle_mic_panel()

    def pick_mic(self, i):
        mics = self.mic_choices()
        if i == max(1, len(mics)):  # the last row
            os.startfile("ms-settings:sound")
        elif mics:
            self.choose_mic(mics[i])
        self.panel = None
        self.render()
        self.entry.focus_set()

    def choose_mic(self, mic):
        self.app.state["microphone"] = mic
        save_state(self.app.state)
        trace(f"dictate: microphone chosen: {mic}")
        self.say(f"Microphone: {mic}", good=True)

    def search_picture(self, engine):
        """Image search: the picture you see (with your marks) goes to that site; your note goes along as the search words
        where the site takes them. Kept in History like any message."""
        self._store()
        if self.loaded is not None:
            image = self.loaded_image
        elif 0 <= self.active < len(self.atts):
            image = self.att_image(self.atts[self.active])
        else:
            self.say(f"Image search needs a picture: {self.app.hold_name}+drag an area first.")
            return
        words = self.note()
        title = SEARCH_ENGINES[engine]["title"]
        self.app.save_shot([image], words, "Image search", engine, title)
        wait_keys_released([VK_RETURN, VK_SHIFT, VK_CONTROL, VK_MENU, VK_LWIN, VK_RWIN])
        self.app.search_by_picture(engine, image, words)
        self._done()

    def open_lens(self, image):
        """Open Google image search (Lens) on this picture in your own browser: a small page in the shots folder
        hands the picture to Google."""
        buf = io.BytesIO()
        image.save(buf, "PNG")
        data = base64.b64encode(buf.getvalue()).decode("ascii")
        page = self.app.shots_folder() / "google-search.html"
        page.write_text(f"""<!doctype html><meta charset="utf-8"><title>SnapNote: Google image search</title>
<p style="font:16px Segoe UI,sans-serif">Sending your screenshot to Google image search...</p>
<form id="f" method="POST" enctype="multipart/form-data" action="{LENS_UPLOAD}">
<input type="file" name="encoded_image" id="i" hidden></form>
<script>
const bytes = Uint8Array.from(atob("{data}"), c => c.charCodeAt(0));
const dt = new DataTransfer();
dt.items.add(new File([bytes], "snapnote.png", {{type: "image/png"}}));
document.getElementById("i").files = dt.files;
document.getElementById("f").submit();
</script>""", encoding="utf-8")
        trace("google: opening Google image search in the browser")
        user32.AllowSetForegroundWindow(0xFFFFFFFF)
        os.startfile(page)

    def add_by_click(self):
        """[+]: the bar steps aside. Use your PC as usual (mouse, Esc, everything); Ctrl+Shift+drag snaps the next area."""
        if self.rec_active or self.adding or self.picking:
            return
        trace("add-check: [+] pressed: bar steps aside, waiting for Ctrl+Shift+drag")
        self.minimize(quiet=True)
        self.picking = True
        self.show_pill()

    def show_pill(self, text=None):
        """A small note at the top of the screen while the bar is away (so it is clear what is going on)."""
        th, s, g = self.theme, self.s, self.geom
        self.pill = pill = tk.Toplevel(self.app.root)
        pill.withdraw()
        pill.overrideredirect(True)
        pill.attributes("-topmost", True)
        frame = tk.Frame(pill, bg=th["layer"])
        frame.pack()
        label = tk.Label(frame, text=text or f"Adding a screenshot: {self.app.hold_name}+drag over any area. "
                                             "Your PC works as usual.    Click here: back to your note",
                         bg=th["layer"], fg=th["text"], font=("Segoe UI Variable Text", -round(15 * s)),
                         padx=round(16 * s), pady=round(8 * s), cursor="hand2")
        label.pack()
        for w in (frame, label):
            w.bind("<Button-1>", lambda e: self.restore())
        pill.update_idletasks()
        x = round(self.vx + (g["wl"] + g["wr"]) / 2 - pill.winfo_reqwidth() / 2)
        pill.geometry(f"+{x}+{round(self.vy + g['wt'] + 12 * s)}")
        pill.deiconify()
        pill.update_idletasks()  # (Tk settles on its final window first)
        hwnd = root_hwnd(pill)
        style = user32.GetWindowLongPtrW(hwnd, GWL_EXSTYLE)
        user32.SetWindowLongPtrW(hwnd, GWL_EXSTYLE, style | 0x08000000 | 0x80)  # never takes focus, no taskbar button
        user32.SetWindowDisplayAffinity(hwnd, WDA_EXCLUDEFROMCAPTURE)  # never in the screenshot itself
        soft_window(hwnd, th)

    # --- the timer: 5, 4, 3, 2, 1 on screen, then the screen freezes and you drag over what you want

    def start_timer(self):
        """[timer]: the bar steps aside and counts down from 5 at the top of the screen (2026-11-30). Open the menu or
        window you want meanwhile; at 0 the whole screen freezes as it is, so things that close when you click or press
        keys stay in the picture. Then you drag over the part you want.
        Ctrl+Shift+Alt starts it too: with the bar minimized or aside after [+] (you stay where you are), or with no note
        at all (timer_only: the part you drag becomes a new snap)."""
        if self.rec_active or self.adding or self.timer_job or self.freeze:
            return
        trace("timer: counting down from 5" + (" (Ctrl+Shift+Alt, no note open)" if self.timer_only else ""))
        if self.picking:  # aside after [+]: the countdown takes the place of its hint
            self._end_picking()
        if not self.hidden:  # (already out of sight: the keyboard stays in the app you are in)
            self.minimize(quiet=True)
        self.picking = True  # (aside like after [+]: Ctrl+Shift+drag still works, the icon by the clock brings it back)
        self._show_countdown()
        self._tick(TIMER_SECONDS)

    def _show_countdown(self):
        th, s, g = self.theme, self.s, self.geom
        self.pill = pill = tk.Toplevel(self.app.root)
        pill.withdraw()
        pill.overrideredirect(True)
        pill.attributes("-topmost", True)
        frame = tk.Frame(pill, bg=th["layer"], padx=round(22 * s), pady=round(8 * s), cursor="hand2")
        frame.pack()
        self.count_label = tk.Label(frame, text=str(TIMER_SECONDS), bg=th["layer"], fg=th["accent"], cursor="hand2",
                                    font=("Segoe UI Variable Display Semibold", -round(44 * s)))
        self.count_label.pack()
        words = tk.Label(frame, text="Screenshot soon  ·  click here to stop", bg=th["layer"], fg=th["muted"], cursor="hand2",
                         font=("Segoe UI Variable Text", -round(13 * s)))
        words.pack()
        for w in (frame, self.count_label, words):
            w.bind("<Button-1>", lambda e: self.restore())
        pill.update_idletasks()
        x = round(self.vx + (g["wl"] + g["wr"]) / 2 - pill.winfo_reqwidth() / 2)
        pill.geometry(f"+{x}+{round(self.vy + g['wt'] + 12 * s)}")
        pill.deiconify()
        pill.update_idletasks()  # (Tk settles on its final window first)
        hwnd = root_hwnd(pill)
        style = user32.GetWindowLongPtrW(hwnd, GWL_EXSTYLE)
        user32.SetWindowLongPtrW(hwnd, GWL_EXSTYLE, style | 0x08000000 | 0x80)  # never takes focus, no taskbar button
        user32.SetWindowDisplayAffinity(hwnd, WDA_EXCLUDEFROMCAPTURE)  # never in the screenshot itself
        soft_window(hwnd, th)

    def _tick(self, left):
        self.timer_job = None
        if self.closed:
            return
        if left > 0:
            if self.count_label is not None:
                try:
                    self.count_label.configure(text=str(left))
                except tk.TclError:
                    pass
            self.timer_job = self.canvas.after(1000, self._tick, left - 1)
            return
        self._end_picking()  # the countdown goes (it is left out of the picture anyway)
        self.timer_job = self.canvas.after(80, self._freeze_screen)

    def _stop_timer(self):
        if self.timer_job is not None:
            try:
                self.canvas.after_cancel(self.timer_job)
            except tk.TclError:
                pass
            self.timer_job = None
            trace("timer: stopped")

    def _freeze_screen(self):
        """The screen as it is right now, frozen and darker; the part you drag over lights up."""
        self.timer_job = None
        if self.closed:
            return
        prev = user32.GetForegroundWindow()  # the window you were in at 0 (Esc later brings you back there)
        try:
            shot = ImageGrab.grab(all_screens=True)
        except OSError as e:  # Windows refused the screen (an administrator prompt, a locked screen): say so, come back
            trace(f"timer: the screen could not be captured: {e}")
            if self.timer_only:  # (no note to come back to)
                self._done()
                self.app.toast("Windows did not allow a screenshot just then. Try the timer again.", ms=3000)
                return
            self.restore()
            self.say("Windows did not allow a screenshot just then. Try the timer again.")
            return
        vx, vy, vw, vh = virtual_screen()
        win = tk.Toplevel(self.app.root)
        win.withdraw()
        win.overrideredirect(True)
        win.attributes("-topmost", True)
        win.geometry(f"{vw}x{vh}+{vx}+{vy}")
        canvas = tk.Canvas(win, width=vw, height=vh, bg="black", cursor="crosshair", highlightthickness=0, bd=0)
        canvas.pack()
        dim = ImageTk.PhotoImage(shot.point(FREEZE_DIM))
        canvas.create_image(0, 0, anchor="nw", image=dim)
        bright = canvas.create_image(0, 0, anchor="nw", state="hidden")
        border = canvas.create_rectangle(0, 0, 0, 0, outline=self.theme["accent"], width=2, state="hidden")
        s, g = self.s, self.geom
        hint_x, hint_y = (g["wl"] + g["wr"]) / 2, g["wt"] + 24 * s
        hint = canvas.create_text(hint_x, hint_y, anchor="n", fill="#FFFFFF", font=("Segoe UI Variable Text", -round(15 * s)),
                                  text="Frozen. Drag over what you want  ·  Esc: " +
                                       ("cancel" if self.timer_only else "back to your note"))
        box = canvas.bbox(hint)
        back = canvas.create_rectangle(box[0] - 14 * s, box[1] - 7 * s, box[2] + 14 * s, box[3] + 7 * s, fill="#000000", outline="")
        canvas.tag_lower(back, hint)
        canvas.bind("<ButtonPress-1>", lambda e: self.freeze_press(e.x, e.y))
        canvas.bind("<B1-Motion>", lambda e: self.freeze_move(e.x, e.y))
        canvas.bind("<ButtonRelease-1>", lambda e: self.freeze_release(e.x, e.y))
        canvas.bind("<Escape>", lambda e: self.cancel_freeze())
        self.freeze = dict(win=win, canvas=canvas, shot=shot, dim=dim, bright=bright, border=border, hint=(hint, back),
                           photo=None, start=None, box=None, drawn=0.0, prev=prev)
        win.deiconify()
        win.update_idletasks()  # (Tk settles on its final window first)
        user32.SetWindowDisplayAffinity(root_hwnd(win), WDA_EXCLUDEFROMCAPTURE)
        force_foreground(root_hwnd(win))
        canvas.focus_force()
        self.hidden, self.picking = False, False  # (Esc is ours again)
        trace("timer: screen frozen; waiting for your drag")

    def freeze_press(self, x, y):
        f = self.freeze
        if f is None:
            return
        f["start"], f["box"] = (x, y), None
        for item in f["hint"]:
            f["canvas"].itemconfigure(item, state="hidden")

    def freeze_move(self, x, y, force=False):
        f = self.freeze
        if f is None or f["start"] is None:
            return
        W, H = f["shot"].size
        l, r = sorted((clamp(f["start"][0], 0, W), clamp(x, 0, W)))
        t, b = sorted((clamp(f["start"][1], 0, H), clamp(y, 0, H)))
        f["box"] = (round(l), round(t), round(r), round(b))
        c = f["canvas"]
        c.coords(f["border"], l - 1, t - 1, r + 1, b + 1)
        c.itemconfigure(f["border"], state="normal")
        now = time.perf_counter()
        if r - l >= 1 and b - t >= 1 and (force or now - f["drawn"] > 0.016):  # (the bright part: at most every screen refresh)
            f["drawn"] = now
            f["photo"] = ImageTk.PhotoImage(f["shot"].crop(f["box"]))
            c.itemconfigure(f["bright"], image=f["photo"], state="normal")
            c.coords(f["bright"], l, t)

    def freeze_release(self, x, y):
        f = self.freeze
        if f is None or f["start"] is None:
            return
        self.freeze_move(x, y, force=True)
        l, t, r, b = f["box"] or (0, 0, 0, 0)
        if r - l < 6 or b - t < 6:  # just a click: nothing happens, drag again
            f["start"], f["box"] = None, None
            for item in (f["bright"], f["border"]):
                f["canvas"].itemconfigure(item, state="hidden")
            return
        self._take_frozen((l, t, r, b))

    def freeze_mouse(self, kind, ev):
        """Ctrl+Shift+drag on the frozen screen works too (the mouse watcher hands it over, in screen coordinates)."""
        vx, vy, _, _ = virtual_screen()
        if kind == "start":
            self.freeze_press(ev[1] - vx, ev[2] - vy)
            self.freeze_move(ev[3] - vx, ev[4] - vy)
        elif kind == "move":
            self.freeze_move(ev[1] - vx, ev[2] - vy)
        elif kind == "up":
            self.freeze_release(ev[1] - vx, ev[2] - vy)

    def _take_frozen(self, box):
        """The part you dragged over joins your message, exactly as the screen was at 0."""
        l, t, r, b = box
        shot, prev = self.freeze["shot"], self.freeze.get("prev")
        if prev and prev != self.hwnd and user32.IsWindow(prev):
            self.prev_fg = prev
        if self.timer_only:  # Ctrl+Shift+Alt with no note open: this part is a new snap, like a Ctrl+Shift+drag
            self.timer_only = False
            trace(f"timer: new snap from the frozen screen ({r - l}x{b - t})")
            self.finish(l + self.vx, t + self.vy, r + self.vx, b + self.vy, shot=shot)
            return
        self._store()
        self.shot = shot
        self.scene = shot.point(DIM)
        soften_spot(self.scene, box)
        self.scene_img = ImageTk.PhotoImage(self.scene)
        self.atts.append(dict(region=box, region_img=shot.crop(box).convert("RGB"), strokes=[], board=None, recording=None))
        self.loaded, self.loaded_image = None, None
        self._load(len(self.atts) - 1)
        self._close_freeze()
        self.canvas.itemconfigure(self.screen_item, image=self.scene_img)
        self.hidden = False
        self.win.deiconify()
        self.win.update_idletasks()
        make_plain_window(self.hwnd)
        user32.SetWindowDisplayAffinity(self.hwnd, WDA_EXCLUDEFROMCAPTURE)
        self.relayout()
        self.win.update_idletasks()
        force_foreground(self.hwnd)
        self.entry.focus_force()
        trace(f"timer: screenshot added ({r - l}x{b - t})")
        self.say(f"{len(self.atts)} screenshots. The timer is next to + again.", good=True)

    def cancel_freeze(self):
        """Esc on the frozen screen: back to your note, nothing added."""
        if self.freeze is None:
            return
        if self.timer_only:
            trace("timer: frozen screen closed without a screenshot (no note open: nothing else to show)")
            self._drop_timer()
            return
        self._close_freeze()
        trace("timer: frozen screen closed without a screenshot")
        self.hidden = True
        self.restore()

    def _drop_timer(self):
        """The timer with no note open, stopped (countdown clicked, Esc, the icon by the clock): everything goes, and you
        are back in the window you were in."""
        prev = (self.freeze or {}).get("prev") or self.prev_fg
        if self.freeze is not None and prev and user32.IsWindow(prev):
            user32.SetForegroundWindow(prev)  # (while the frozen screen still has the keyboard, Windows allows it)
        self._done()

    def _close_freeze(self):
        f, self.freeze = self.freeze, None
        if f is not None:
            try:
                f["win"].destroy()
            except tk.TclError:
                pass

    def _end_picking(self):
        self.picking = False
        if self.pill is not None:
            try:
                self.pill.destroy()
            except tk.TclError:
                pass
            self.pill = None

    def minimize(self, quiet=False):
        """[-]: out of sight, so you can use other apps; the note and pictures wait here."""
        if self.rec_active or self.adding:
            return
        if not quiet:
            trace("add-check: [-] pressed: note kept out of sight")
        self._settle()
        self.panel, self.naming = None, False
        self.render()
        self.hidden = True
        prev = self.prev_fg
        if prev and prev != self.hwnd and user32.IsWindow(prev):
            user32.SetForegroundWindow(prev)
        self.win.withdraw()
        if not quiet and not self.app.told_minimize:  # say once how to get it back
            self.app.told_minimize = True
            self.app.tray.notify(f"Your note is kept. Click the SnapNote icon by the clock to bring it back, "
                                 f"or {self.app.hold_name}+drag to add a screenshot to it.")

    def restore(self):
        """Back from [-] (or from [+] without a new screenshot, or from a send that did not land): the bar as you left it."""
        if self.timer_only:  # (the timer with no note open: there is no bar to come back to)
            trace("timer: stopped (no note open)")
            self._drop_timer()
            return
        self._end_picking()
        self._stop_timer()
        self.after_send = False
        if not self.hidden:
            return
        trace("add-check: bar back (icon by the clock, hint or Esc)")
        fg = user32.GetForegroundWindow()
        if fg and fg != self.hwnd:
            self.prev_fg = fg  # Esc now brings you back to the app you were just in
        self.hidden = False
        self.win.deiconify()
        self.win.update_idletasks()
        make_plain_window(self.hwnd)
        user32.SetWindowDisplayAffinity(self.hwnd, WDA_EXCLUDEFROMCAPTURE)  # (again, in case Tk swapped the window)
        self.win.update_idletasks()
        force_foreground(self.hwnd)
        self.entry.focus_force()

    def begin_add(self):
        """Ctrl+Shift+drag while the bubble is open (or after [+]): the live screen comes back to snap one more area.
        A fresh see-through dark layer does the dragging, made exactly like the one for your first snap; the bar's own
        window just steps aside. (Switching the bar's window back to see-through showed its old picture through the dark
        layer, and Windows then put that into the capture: the second screenshot came out half dark with the old bar and
        picture in it. Proven 2026-11-09.)"""
        self._end_picking()
        self._stop_timer()  # (Ctrl+Shift+drag during the countdown: that drag wins)
        was_hidden = self.hidden
        if was_hidden:  # minimized (or after [+]): this screenshot joins the message you kept
            fg = user32.GetForegroundWindow()
            if fg and fg != self.hwnd:
                self.prev_fg = fg
            self.hidden = False
        self._store()
        self._settle()
        self.panel, self.naming, self.adding = None, False, True
        vx, vy, vw, vh = virtual_screen()
        layer = tk.Toplevel(self.app.root)
        layer.withdraw()
        layer.overrideredirect(True)
        layer.attributes("-topmost", True)
        layer.geometry(f"{vw}x{vh}+{vx}+{vy}")
        canvas = tk.Canvas(layer, width=vw, height=vh, bg="black", cursor="crosshair", highlightthickness=0, bd=0)
        canvas.pack()
        self.hole = canvas.create_rectangle(0, 0, 0, 0, fill=HOLE, outline="")
        self.border = canvas.create_rectangle(0, 0, 0, 0, outline=self.theme["accent"], width=2)
        layer.attributes("-transparentcolor", HOLE)
        layer.attributes("-alpha", 0.5)
        layer.deiconify()
        layer.update_idletasks()  # (Tk settles on its final window first)
        user32.SetWindowDisplayAffinity(root_hwnd(layer), WDA_EXCLUDEFROMCAPTURE)  # never in the screenshot itself
        self.drag_layer, self.box_canvas = layer, canvas
        if not was_hidden:
            self.win.withdraw()  # (after the layer is up: no moment without the dark layer)

    def _back_to_bubble(self):
        if self.drag_layer is not None:
            try:
                self.drag_layer.destroy()
            except tk.TclError:
                pass
        self.drag_layer, self.box_canvas = None, self.canvas
        self.canvas.itemconfigure(self.screen_item, image=self.scene_img)
        self.win.deiconify()
        self.win.update_idletasks()
        user32.SetWindowDisplayAffinity(self.hwnd, WDA_EXCLUDEFROMCAPTURE)  # (again, in case Tk swapped the window)
        self.adding = False

    def finish_add(self, x1, y1, x2, y2):
        l, t, r, b = self.set_box(x1, y1, x2, y2)
        if r - l < 6 or b - t < 6:
            self.cancel_add()
            return
        self.shot = ImageGrab.grab(all_screens=True)  # (the bar is out of sight; the dark layer is left out)
        self.scene = self.shot.point(DIM)
        soften_spot(self.scene, (l, t, r, b))
        self.scene_img = ImageTk.PhotoImage(self.scene)
        self.atts.append(dict(region=(l, t, r, b), region_img=self.shot.crop((l, t, r, b)).convert("RGB"), strokes=[],
                              board=None, recording=None))
        self.loaded, self.loaded_image = None, None
        self._load(len(self.atts) - 1)
        self._back_to_bubble()
        self.relayout()
        self.win.update_idletasks()
        force_foreground(self.hwnd)
        self.entry.focus_force()
        self.say(f"{len(self.atts)} screenshots. {self.app.hold_name}+drag again to add more.", good=True)

    def cancel_add(self):
        self._back_to_bubble()
        self.relayout()
        force_foreground(self.hwnd)
        self.entry.focus_force()

    def place_group(self, bh):
        """Center [composer + gap + picture] on the screen; shrink the picture only if it must.
        Returns the composer's top, the picture's box and how much the picture was shrunk."""
        s, g = self.s, self.geom
        avail_w = g["wr"] - g["wl"] - 2 * g["margin"]
        avail_h = g["wb"] - g["wt"] - 2 * g["margin"]
        room = 34 * s  # for a message above the composer
        cx = (g["wl"] + g["wr"]) / 2
        if self.card_src() is None:  # no picture: center the composer alone
            top = g["wt"] + g["margin"] + room + max(0, (avail_h - bh - room) / 2)
            return top, (cx, top + bh, cx, top + bh), 1.0
        sw, sh = self.card_src().size
        k = min(1.0, avail_w / sw, max(avail_h - bh - g["gap"] - room, 160 * s) / sh)
        cw, ch = sw * k, sh * k
        top = g["wt"] + g["margin"] + room + max(0, (avail_h - bh - g["gap"] - ch - room) / 2)
        return top, (cx - cw / 2, top + bh + g["gap"], cx + cw / 2, top + bh + g["gap"] + ch), k

    def card_picture(self, w, h, x, y):
        """The picture at display size with soft corners. Resizing is remembered per size; the corners show the screen
        behind them, so they follow where the picture sits."""
        src = self.card_src()
        base = (id(src), w, h)
        if base != self.card_base_key:
            self.card_base, self.card_base_key = src.resize((max(w, 1), max(h, 1)), Image.LANCZOS).convert("RGB"), base
            self.card_key = None
        key = base + (x, y)
        if key != self.card_key:
            r = round(14 * self.s)
            im = Image.composite(self.card_base, self.scene.crop((x, y, x + w, y + h)).convert("RGB"), round_mask((w, h), r))
            ImageDraw.Draw(im).rounded_rectangle((0, 0, w - 1, h - 1), radius=r, outline=self.theme["stroke"], width=1)
            self.card_pil, self.card_key = im, key
            self.refresh_ink()
        return self.card_photo

    def refresh_ink(self):
        """Redraw all your marks on the card (after undo, a size change, or switching pictures)."""
        w, h = self.card_pil.size
        self.ink_ss = 3 if w * h < 1_200_000 else 2  # how much larger the ink is drawn, for soft edges
        self.ink_hi = Image.new("RGBA", (w * self.ink_ss, h * self.ink_ss), (0, 0, 0, 0))
        self.mark_hi = None  # the highlighter's own layer: it stays under the rest
        f = self.k * self.ink_ss
        for m in (self.strokes if self.loaded is None else []):
            draw_mark(ImageDraw.Draw(self._layer_of(m)), m, f)
        self.card_comp = self.card_pil.copy()
        self.card_photo = ImageTk.PhotoImage(self.card_comp)
        self.canvas.itemconfigure(self.card_item, image=self.card_photo)
        if self.mark_hi is not None or (self.strokes and self.loaded is None):
            self._repaint((0, 0, w, h))

    def _layer_of(self, mark):
        if mark[1] != "marker":
            return self.ink_hi
        if self.mark_hi is None:
            self.mark_hi = Image.new("RGBA", self.ink_hi.size, (0, 0, 0, 0))
        return self.mark_hi

    def _repaint(self, box):
        """One spot of the card, from its layers: the picture, the highlighter, the rest of your marks."""
        x0, y0, x1, y1 = box
        ss, size = self.ink_ss, (x1 - x0, y1 - y0)
        spot = self.card_pil.crop(box)
        where = (x0 * ss, y0 * ss, x1 * ss, y1 * ss)
        if self.mark_hi is not None:
            patch = shrink(self.mark_hi.crop(where), size)
            patch.putalpha(patch.getchannel("A").point(MARKER_ALPHA))
            spot.paste(patch, (0, 0), patch)
        patch = shrink(self.ink_hi.crop(where), size)
        spot.paste(patch, (0, 0), patch)
        self.card_comp.paste(spot, (x0, y0))
        self.card_photo.paste(self.card_comp)

    def _paint_segment(self, seg):
        """Add a piece of the line you are drawing; only that spot of the card is redrawn."""
        mark = self.strokes[-1]
        _, _, color, width = mark
        k, ss = self.k, self.ink_ss
        draw_ink(ImageDraw.Draw(self._layer_of(mark)), [(x * k * ss, y * k * ss) for x, y in seg], color, width * k * ss)
        w, h = self.card_comp.size
        pad = width * k / 2 + 3
        x0 = max(0, int(min(x for x, _ in seg) * k - pad))
        y0 = max(0, int(min(y for _, y in seg) * k - pad))
        x1 = min(w, int(max(x for x, _ in seg) * k + pad) + 1)
        y1 = min(h, int(max(y for _, y in seg) * k + pad) + 1)
        if x1 > x0 and y1 > y0:
            self._repaint((x0, y0, x1, y1))

    def _add_mark(self, mark):
        """A finished arrow, box or text goes onto the card; only its spot is redrawn."""
        draw_mark(ImageDraw.Draw(self._layer_of(mark)), mark, self.k * self.ink_ss)
        x0, y0, x1, y1 = mark_bounds(mark, self.k)
        w, h = self.card_comp.size
        box = (max(0, x0), max(0, y0), min(w, x1), min(h, y1))
        if box[2] > box[0] and box[3] > box[1]:
            self._repaint(box)

    def fly_to_center(self):
        """Let the snapped area glide from where you took it to its place in the centered group."""
        src = self.card_src()
        start = self.region
        end = self.layout()["card"]  # exactly where the bar's layout puts it, so it lands without a jump
        t0, dur = time.perf_counter(), 0.12  # short: snappy like Windows' own tools (was 0.26)
        while True:
            t = min(1.0, (time.perf_counter() - t0) / dur)
            e = 1 - (1 - t) ** 3  # ease out: fast start, soft landing
            x1, y1, x2, y2 = (a + (b_ - a) * e for a, b_ in zip(start, end))
            w, h = max(round(x2 - x1), 1), max(round(y2 - y1), 1)
            self._fly_photo = ImageTk.PhotoImage(src.resize((w, h), Image.BILINEAR))
            self.canvas.itemconfigure(self.card_item, image=self._fly_photo)
            self.canvas.coords(self.card_item, x1, y1)
            self.canvas.update()
            if t >= 1 or self.closed:  # (closed mid-glide, e.g. a quick Esc: stop, the window is gone)
                break

    def _settle(self):
        """Finish a glide that is still running, so everything sits at its real place."""
        if self.glide_job:
            self.canvas.after_cancel(self.glide_job)
            self.canvas.move("group", 0, -self.glide_left)
            self.glide_job, self.glide_left = None, 0

    def _glide_from(self, old_top):
        """Everything was just re-placed; start it where it was and let it glide into the new spot."""
        dy = old_top - self.card[1]
        if abs(dy) >= 1:
            self.canvas.move("group", 0, dy)
            self.glide_left = dy
            self._glide(dy, time.perf_counter())

    def relayout(self):
        """Re-place the group (e.g. a different picture loaded), gliding smoothly to the new spot."""
        self._settle()
        old_top = self.card[1]
        self.render()
        self._glide_from(old_top)

    def _glide(self, dy, t0, dur=0.18):
        t = min(1.0, (time.perf_counter() - t0) / dur)
        left = dy * (1 - t) ** 3  # ... and ease into the new place
        self.canvas.move("group", 0, left - self.glide_left)
        self.glide_left = left
        if t < 1:
            self.glide_job = self.canvas.after(10, self._glide, dy, t0, dur)
        else:
            self.canvas.move("group", 0, -self.glide_left)
            self.glide_job, self.glide_left = None, 0

    def layout(self):
        """Where everything goes, in screen-picture coordinates."""
        s, g = self.s, self.geom
        bx, bw = g["bx"], g["bw"]
        pad, h = 14 * s, 38 * s  # h: the buttons along the bottom
        more_h = 26 * s if self.more else 0
        show_thumbs = len(self.atts) > 1 or any(a["recording"] or a.get("frame") for a in self.atts)
        tray_h = 60 * s if show_thumbs else 0  # small pictures only when there is more than the one you see
        text_h = max(self.lines, 2) * self.line_h + 8 * s
        bh = pad + tray_h + text_h + more_h + 8 * s + h + 10 * s
        by, card, k = self.place_group(bh)
        self.card, self.k = card, k
        thumbs, dels = [], []
        tw, th_ = 76 * s, 46 * s
        top = by + pad
        wb = 30 * s  # keep for later and close, top right: quiet until you need them
        close = (bx + bw - 10 * s - wb, by + 8 * s, bx + bw - 10 * s, by + 8 * s + wb)
        minimize = (close[0] - 2 * s - wb, close[1], close[0] - 2 * s, close[3])
        x0 = bx + pad
        for i in range(len(self.atts) if show_thumbs else 0):
            if x0 + tw > minimize[0] - 8 * s:
                break  # (more than fit: the rest is still sent)
            box = (x0, top, x0 + tw, top + th_)
            thumbs.append((box, i))
            dels.append(((box[2] - 11 * s, box[1] - 7 * s, box[2] + 7 * s, box[1] + 11 * s), i))
            x0 += tw + 12 * s
        y = by + bh - 10 * s - h  # the bottom row: tools on the left; where it goes and send on the right
        step = h + 2 * s
        x0 = bx + 10 * s
        add, timer, hist, rec, mic = ((x0 + i * step, y, x0 + i * step + h, y + h) for i in range(5))
        micpick = (mic[2] - 3 * s, y, mic[2] + 15 * s, y + h)
        send = (bx + bw - 10 * s - h, y, bx + bw - 10 * s, y + h)
        measure = ImageDraw.Draw(Image.new("L", (1, 1)))
        key_w = measure.textlength("Ctrl+C", font=font("seguisb.ttf", 11 * s)) + 12 * s  # the hint: Ctrl+C copies and closes
        copy_w = key_w + 7 * s + measure.textlength("copy & close", font=font("SegUIVar.ttf", 12.5 * s))
        copy = (micpick[2] + 8 * s, y, micpick[2] + 8 * s + copy_w, y + h)
        rule, _ = self.target()
        chip_font = font("seguisb.ttf", 15 * s)
        icon_w = 24 * s + 8 * s if rule else 0
        chev_w = 8 * s + 12 * s if rule else 0
        tag = "suggested" if self.is_suggested() else ""
        tag_w = measure.textlength(tag, font=font("SegUIVar.ttf", 13 * s)) + 8 * s if tag else 0
        room = send[0] - 8 * s - (copy[2] + 10 * s) - (10 * s + icon_w + tag_w + chev_w + 10 * s)
        name = fit_text(measure, self.chip_label(), chip_font, max(room, 60 * s))
        name_w = measure.textlength(name, font=chip_font)
        chip_w = 10 * s + icon_w + name_w + tag_w + chev_w + 10 * s
        chip = (send[0] - 8 * s - chip_w, y, send[0] - 8 * s, y + h)
        meter = (0, 0, -1, -1)
        if self.dictating:  # listening: the tools make way for a stop button and the moving bars
            off = (0, 0, -1, -1)
            add, timer, hist, rec, micpick, copy = off, off, off, off, off, off
            mic = (x0, y, x0 + h, y + h)
            meter = (mic[2] + 12 * s, y, chip[0] - 12 * s, y + h)
        # The tool strip: what edits the picture sits with the picture, one click away.
        strip, tools, pen, band = (0, 0, -1, -1), [], (0, 0, -1, -1), (0, 0, -1, -1)
        if self.card_src() is not None:
            bt, sy = 36 * s, by + bh + 8 * s
            sw_ = len(EDIT_TOOLS) * (bt + 2 * s) + 8 * s + bt + 2 * 2 * s
            sx = bx + bw / 2 - sw_ / 2
            strip = (sx, sy, sx + sw_, sy + 40 * s)
            for i, entry in enumerate(EDIT_TOOLS):
                x_ = sx + 2 * s + i * (bt + 2 * s)
                tools.append(((x_, sy + 2 * s, x_ + bt, sy + 2 * s + bt), entry[0]))
            pen = (strip[2] - 2 * s - bt, sy + 2 * s, strip[2] - 2 * s, sy + 2 * s + bt)
            band = (min(bx, card[0]), by + bh, max(bx + bw, card[2]), card[1])  # a click here is not a click "outside"
        fx2 = bx + bw - pad if show_thumbs else minimize[0] - 6 * s  # (the text stays clear of the two corner buttons)
        field = (bx + pad, by + pad + tray_h, fx2, by + pad + tray_h + text_h + more_h)
        L = dict(chip=chip, pen=pen, strip=strip, tools=tools, band=band, timer=timer, hist=hist, rec=rec, mic=mic, micpick=micpick, copy=copy,
                 key_w=key_w, meter=meter, send=send,
                 field=field, name=name,
                 name_w=name_w, h=h, tag=tag, tag_w=tag_w,
                 bubble=(bx, by, bx + bw, by + bh), card=card, more_h=more_h, thumbs=thumbs, dels=dels,
                 add=add, minimize=minimize, close=close)
        if self.more:
            L["more"] = (field[2] - 150 * s, field[3] - more_h, field[2], field[3])

        def flyout_y(fh):  # panels drop down over the picture when they fit, else they open above the composer
            above, below = by - 8 * s - fh, by + bh + 8 * s
            fy = below if below + fh <= g["wb"] - 4 * s or above < g["wt"] + 4 * s else above
            return clamp(fy, g["wt"] + 4 * s, g["wb"] - fh - 4 * s)
        if self.panel == "chats":  # where to send: [+ New chat] [chat on screen] [recent chats] of the app
            all_rows = self.chat_list()
            self.row_offset = clamp(self.row_offset, 0, max(0, len(all_rows) - CHAT_ROWS))
            shown_n = len(all_rows[self.row_offset:self.row_offset + CHAT_ROWS])
            row_h, fw = 54 * s, 640 * s
            tile_h, find_h = 66 * s, (48 * s if self.has_find_box() else 0)
            fh = 2 * pad + tile_h + 6 * s + find_h + shown_n * row_h
            fx = clamp(send[2] - fw, g["wl"] + 8 * s, g["wr"] - fw - 8 * s)
            fy = flyout_y(fh)
            L["flyout"] = (fx, fy, fx + fw, fy + fh)
            count = max(1, len(self.choices))
            tile_w = min(96 * s, (fw - 2 * pad) / count)
            L["tabs"] = [((fx + pad + i * tile_w, fy + pad, fx + pad + (i + 1) * tile_w, fy + pad + tile_h), i)
                         for i in range(count) if self.choices]
            top = fy + pad + tile_h + 6 * s
            if find_h:
                L["find"] = (fx + pad, top + 2 * s, fx + fw - pad, top + find_h - 8 * s)
                top += find_h
            L["chat_rows"] = [(fx + pad, top + i * row_h, fx + fw - pad, top + (i + 1) * row_h) for i in range(shown_n)]
        if self.panel == "mics":  # which microphone: your devices, and Windows' own sound settings
            row_h, fw = 46 * s, 460 * s
            n = max(1, len(self.mic_choices())) + 1
            fh = 2 * pad + n * row_h
            fx = clamp(mic[0] - pad, g["wl"] + 8 * s, g["wr"] - fw - 8 * s)
            fy = flyout_y(fh)
            L["flyout"] = (fx, fy, fx + fw, fy + fh)
            L["mic_rows"] = [(fx + pad, fy + pad + i * row_h, fx + fw - pad, fy + pad + (i + 1) * row_h) for i in range(n)]
        if self.panel == "history":  # recent sends: "This screenshot" + the newest few
            row_h, fw = 64 * s, 560 * s
            n = 1 + len(self.recent)
            fh = 2 * pad + n * row_h
            fx = clamp(hist[0] - pad, g["wl"] + 8 * s, g["wr"] - fw - 8 * s)
            fy = flyout_y(fh)
            L["flyout"] = (fx, fy, fx + fw, fy + fh)
            L["rows"] = [(fx + pad, fy + pad + i * row_h, fx + fw - pad, fy + pad + (i + 1) * row_h) for i in range(n)]
        if self.panel == "pen":  # the pen panel: 8 colors | 3 thicknesses
            sw, sep = 40 * s, 17 * s
            fw, fh = 2 * pad + len(PEN_COLORS) * sw + sep + len(PEN_SIZES) * sw, 2 * pad + sw
            fx = clamp(pen[2] - fw, g["wl"] + 8 * s, g["wr"] - fw - 8 * s)
            fy = clamp(strip[3] + 6 * s, g["wt"] + 4 * s, g["wb"] - fh - 4 * s)
            L["flyout"] = (fx, fy, fx + fw, fy + fh)
            L["swatches"] = [(fx + pad + i * sw, fy + pad, fx + pad + (i + 1) * sw, fy + pad + sw)
                             for i in range(len(PEN_COLORS))]
            x0 = fx + pad + len(PEN_COLORS) * sw + sep
            L["sizes"] = [(x0 + i * sw, fy + pad, x0 + (i + 1) * sw, fy + pad + sw) for i in range(len(PEN_SIZES))]
            L["sep"] = x0 - sep / 2
        return L

    def render(self):
        """Draw the bubble (and the pen panel when open) as one picture with shadows and edges."""
        s, th = self.s, self.theme
        L = self.layout()
        boxes = [L["bubble"]] + ([L["flyout"]] if "flyout" in L else []) + ([L["strip"]] if L["tools"] else [])
        m = round(36 * s)  # room around the panels for shadows
        ox = round(min(b[0] for b in boxes)) - m
        oy = round(min(b[1] for b in boxes)) - m
        W = round(max(b[2] for b in boxes)) + m - ox
        H = round(max(b[3] for b in boxes)) + m - oy
        loc = lambda b_: (b_[0] - ox, b_[1] - oy, b_[2] - ox, b_[3] - oy)  # noqa: E731  canvas -> picture

        # What is under the composer's shadow: the darkened screen, your picture and your ink.
        card = L["card"]
        cw, ch = round(card[2] - card[0]), round(card[3] - card[1])
        img = self.scene.crop((ox, oy, ox + W, oy + H)).convert("RGBA")
        if self.flying:  # the snap is on its way: leave it where the glide has it
            pass
        elif ch >= 1:
            self.canvas.itemconfigure(self.card_item, image=self.card_picture(cw, ch, round(card[0]), round(card[1])),
                                      state="normal")
            self.canvas.coords(self.card_item, round(card[0]), round(card[1]))
            img.paste(self.card_comp, (round(card[0]) - ox, round(card[1]) - oy))
        else:
            self.canvas.itemconfigure(self.card_item, state="hidden")
        paint_panel(img, loc(L["bubble"]), s, th)
        d = ImageDraw.Draw(img)

        def tool(box, glyph, on=False, size=17, color=None, fill=None):
            """A quiet button: only its symbol, until it is on."""
            b_ = loc(box)
            if box[2] < box[0]:  # (not shown right now)
                return
            if on or fill:
                paint_round(img, b_, 11 * s, fill or th["accent"])
            d.text(((b_[0] + b_[2]) / 2, (b_[1] + b_[3]) / 2), glyph, font=font("SegoeIcons.ttf", size * s),
                   fill=th["on_accent"] if on and not fill else color or th["icon"], anchor="mm")

        # [icon Name v]
        rule, hwnd = self.target()
        chip, h = loc(L["chip"]), L["h"]
        paint_round(img, chip, h / 2, th["chip"])
        cx_, cy_ = chip[0] + 10 * s, (chip[1] + chip[3]) / 2
        if rule:
            icon_sz = round(24 * s)
            picked = self.dest.get(rule["name"], (None, None))
            icon = (app_icon(window_exe_path(int(picked[1])), th["light"], icon_sz)  # the icon of the browser you picked
                    if rule.get("kind") in ("browser", "web") and picked[0] == "chat" and user32.IsWindow(int(picked[1]))
                    else rule_icon(rule, hwnd, th["light"], icon_sz))
            iy = round(cy_ - icon_sz / 2)
            if icon:
                img.alpha_composite(icon, (round(cx_), iy))
            else:  # no logo found: a colored dot with its sign, or the first letter
                paint_round(img, (cx_, iy, cx_ + icon_sz, iy + icon_sz), icon_sz / 2, rule.get("color", th["accent"]))
                d.text((cx_ + icon_sz / 2, cy_), rule.get("glyph") or L["name"][0],
                       font=font("SegoeIcons.ttf", 11 * s) if rule.get("glyph") else font("seguisb.ttf", 14 * s),
                       fill="white", anchor="mm")
            cx_ += icon_sz + 8 * s
        d.text((cx_, cy_), L["name"], font=font("seguisb.ttf", 15 * s), fill=th["text"] if rule else MESSAGE,
               anchor="lm")
        if L["tag"]:  # guessed from your note: say so, in the accent color
            d.text((cx_ + L["name_w"] + 8 * s, cy_ + 1 * s), L["tag"], font=font("SegUIVar.ttf", 13 * s),
                   fill=th["accent"], anchor="lm")
        if rule:
            d.text((cx_ + L["name_w"] + L["tag_w"] + 14 * s, cy_ + 1 * s), GLYPH_CHEVRON,
                   font=font("SegoeIcons.ttf", 10 * s), fill=th["muted"], anchor="mm")

        # [+] one more screenshot; [clock] your recent sends
        tool(L["add"], GLYPH_ADD, size=16)
        tool(L["timer"], GLYPH_TIMER, size=16)  # [timer]: count down from 5, then the screen freezes and you drag
        tool(L["hist"], GLYPH_HISTORY, on=self.panel == "history" or self.loaded is not None)

        # The tool strip: pen, highlighter, arrow, box, text, crop, eraser, undo, redo; the dot: color and size
        if L["tools"]:
            paint_panel(img, loc(L["strip"]), s, th)
            for (box, name), (_, glyph, _) in zip(L["tools"], EDIT_TOOLS):
                idle = self.loaded is not None or (name == "undo" and not self.back) or (name == "redo" and not self.fwd)
                tool(box, glyph, on=self.tool == name and self.loaded is None, size=15, color=th["faint"] if idle else None)
            pen = loc(L["pen"])
            if self.panel == "pen":
                paint_round(img, pen, 11 * s, th["chip"])
            r_, px_, py_ = (6, 8, 10)[self.app.pen["size"]] * s, (pen[0] + pen[2]) / 2, (pen[1] + pen[3]) / 2
            paint_round(img, (px_ - r_ - 1, py_ - r_ - 1, px_ + r_ + 1, py_ + r_ + 1), r_ + 1, th["muted"])
            paint_round(img, (px_ - r_, py_ - r_, px_ + r_, py_ + r_), r_, self.tool_color())

        # The attachments: a small picture per screenshot (blue edge = the one shown big), a cross to remove it.
        for (box, i) in L["thumbs"]:
            a = self.atts[i]
            pic = a["board"] if a["board"] is not None else a["region_img"]
            x1_, y1_, x2_, y2_ = loc(box)
            tw_, th2 = round(x2_ - x1_), round(y2_ - y1_)
            key = (id(pic), tw_, th2)
            if key not in _small_icons:
                small = pic.copy()
                small.thumbnail((tw_, th2), Image.LANCZOS)
                _small_icons[key] = small
            small = _small_icons[key]
            r_ = round(10 * s)
            paint_round(img, (x1_, y1_, x2_, y2_), r_, th["chip"])
            if (tw_, th2) not in _masks:  # the small picture fills its soft-cornered tile
                pass
            px_, py_ = round(x1_ + (tw_ - small.width) / 2), round(y1_ + (th2 - small.height) / 2)
            img.paste(small, (px_, py_), round_mask(small.size, min(r_, small.height // 2)))
            on = i == self.active and self.loaded is None
            d.rounded_rectangle((x1_, y1_, x2_, y2_), radius=r_, outline=th["accent"] if on else th["stroke"],
                                width=max(1, round((2 if on else 1) * s)))
            if a["recording"]:
                d.text((x1_ + 6 * s, y2_ - 5 * s), "\uE714", font=font("SegoeIcons.ttf", 11 * s), fill="white",
                       anchor="ls", stroke_width=2, stroke_fill="black")  # (a small video camera)
                d.text((x1_ + 21 * s, y2_ - 5 * s), f"{a['recording']['seconds']:.0f} s", font=font("seguisb.ttf", 11 * s),
                       fill="white", anchor="ls", stroke_width=2, stroke_fill="black")
            elif a.get("frame"):  # a frame picked from a recording: its number and time
                d.text((x1_ + 6 * s, y2_ - 5 * s), f"Frame {a['frame']['n']} · {a['frame']['seconds']:.0f} s",
                       font=font("seguisb.ttf", 11 * s), fill="white", anchor="ls", stroke_width=2, stroke_fill="black")
        for (box, i) in L["dels"]:
            x1_, y1_, x2_, y2_ = loc(box)
            paint_round(img, (x1_, y1_, x2_, y2_), (x2_ - x1_) / 2, th["chip"])
            d.text(((x1_ + x2_) / 2, (y1_ + y2_) / 2), GLYPH_CLOSE, font=font("SegoeIcons.ttf", 8 * s),
                   fill=th["text"], anchor="mm")
        # Keep for later and throw away, in the corner.
        tool(L["minimize"], GLYPH_MINIMIZE, size=10, color=th["muted"])
        tool(L["close"], GLYPH_WINDOW_CLOSE, size=10, color=th["muted"])

        # [record]: a red dot; filled in when this capture is a recording
        has = self.recording is not None and self.loaded is None
        tool(L["rec"], GLYPH_RECORD, size=16, color="white" if has else "#E5484D", fill="#C42B1C" if has else None)
        # [microphone]: talk your note; while it listens it is a stop button, next to moving bars
        tool(L["mic"], GLYPH_STOP if self.dictating else GLYPH_MIC, on=self.dictating, size=14 if self.dictating else 16)
        if not self.dictating:  # the small arrow: which microphone
            b_ = loc(L["micpick"])
            d.text(((b_[0] + b_[2]) / 2, (b_[1] + b_[3]) / 2 + 1 * s), GLYPH_CHEVRON, font=font("SegoeIcons.ttf", 9 * s),
                   fill=th["accent"] if self.panel == "mics" else th["muted"], anchor="mm")
        # the hint: Ctrl+C copies the picture and closes (click it too)
        if L["copy"][2] > L["copy"][0] and self.card_src() is not None:
            b_ = loc(L["copy"])
            my_, key_ = (b_[1] + b_[3]) / 2, b_[0] + L["key_w"]
            d.rounded_rectangle((b_[0], my_ - 11 * s, key_, my_ + 11 * s), radius=6 * s, outline=th["stroke"], width=1)
            d.text(((b_[0] + key_) / 2, my_), "Ctrl+C", font=font("seguisb.ttf", 11 * s), fill=th["muted"], anchor="mm")
            d.text((key_ + 7 * s, my_), "copy & close", font=font("SegUIVar.ttf", 12.5 * s), fill=th["muted"], anchor="lm")
        # [send]: the one bright thing
        send = loc(L["send"])
        paint_round(img, send, 12 * s, th["accent"])
        d.text(((send[0] + send[2]) / 2, (send[1] + send[3]) / 2), GLYPH_UP, font=font("SegoeIcons.ttf", 16 * s),
               fill=th["on_accent"], anchor="mm")

        if "more" in L:  # "Show more" / "Show less" in the corner of the note box
            mx1, my1, mx2, my2 = loc(L["more"])
            label = "Show less" if self.expanded else "Show more"
            d.text((mx2, (my1 + my2) / 2), label, font=font("seguisb.ttf", 14 * s), fill=th["accent"], anchor="rm")

        if "rows" in L:
            paint_panel(img, loc(L["flyout"]), s, th)
            self._history_rows(img, d, [loc(r_) for r_ in L["rows"]])
        if "mic_rows" in L:
            paint_panel(img, loc(L["flyout"]), s, th)
            self._mic_rows(img, d, [loc(r_) for r_ in L["mic_rows"]])
        if "chat_rows" in L:
            paint_panel(img, loc(L["flyout"]), s, th)
            if "find" in L:  # the find box: its frame (the text box itself sits on top)
                fb = loc(L["find"])
                paint_round(img, fb, (fb[3] - fb[1]) / 2, th["chip"])
                d.text((fb[0] + 20 * s, (fb[1] + fb[3]) / 2), GLYPH_SEARCH, font=font("SegoeIcons.ttf", 13 * s),
                       fill=th["muted"], anchor="mm")
            self._chat_tabs(img, d, [(loc(b_), i) for b_, i in L["tabs"]])
            self._chat_rows(img, d, [loc(r_) for r_ in L["chat_rows"]])

        # The pen panel: colors, a thin divider, thicknesses.
        if "swatches" in L:
            paint_panel(img, loc(L["flyout"]), s, th)
            for color, box in zip(PEN_COLORS, L["swatches"]):
                x1, y1, x2, y2 = loc(box)
                cx, cy, r = (x1 + x2) / 2, (y1 + y2) / 2, 12 * s
                if color == self.tool_color():  # ring around the chosen color
                    paint_round(img, (cx - r - 4 * s, cy - r - 4 * s, cx + r + 4 * s, cy + r + 4 * s), r + 4 * s,
                                th["text"])
                    paint_round(img, (cx - r - 2 * s, cy - r - 2 * s, cx + r + 2 * s, cy + r + 2 * s), r + 2 * s,
                                th["layer"])
                paint_round(img, (cx - r, cy - r, cx + r, cy + r), r, th["stroke"])
                paint_round(img, (cx - r + 1, cy - r + 1, cx + r - 1, cy + r - 1), r - 1, color)
            sx = L["sep"] - ox
            fy1, fy2 = loc(L["flyout"])[1], loc(L["flyout"])[3]
            d.line((sx, fy1 + 14 * s, sx, fy2 - 14 * s), fill=th["stroke"], width=max(1, round(s)))
            for i, box in enumerate(L["sizes"]):
                b_ = loc(box)
                if i == self.app.pen["size"]:
                    paint_round(img, (b_[0] + 2 * s, b_[1] + 2 * s, b_[2] - 2 * s, b_[3] - 2 * s), 10 * s, th["chip"])
                self._pen_dot(img, ((b_[0] + b_[2]) / 2, (b_[1] + b_[3]) / 2), i, color=th["text"])

        self.bubble_photo = ImageTk.PhotoImage(img)
        self.canvas.itemconfigure(self.bubble_item, image=self.bubble_photo)
        self.canvas.coords(self.bubble_item, ox, oy)
        self.canvas.coords(self.msg, (L["bubble"][0] + L["bubble"][2]) / 2, L["bubble"][1] - 10 * s)
        self.hit = dict(chip=L["chip"], pen=L["pen"], timer=L["timer"], hist=L["hist"], rec=L["rec"], mic=L["mic"], micpick=L["micpick"], copy=L["copy"], band=L["band"], send=L["send"], bubble=L["bubble"],
                        region=card, flyout=L.get("flyout", (0, 0, -1, -1)), more=L.get("more", (0, 0, -1, -1)),
                        add=L["add"], minimize=L["minimize"], close=L["close"])
        self.flyout_hits = ([(b_, ("color", c)) for b_, c in zip(L["swatches"], PEN_COLORS)] +
                            [(b_, ("size", i)) for i, b_ in enumerate(L["sizes"])]) if "swatches" in L else []
        self.flyout_hits += [(b_, ("history", i - 1)) for i, b_ in enumerate(L.get("rows", []))]
        self.flyout_hits += [(b_, ("chat", i)) for i, b_ in enumerate(L.get("chat_rows", []))]
        self.flyout_hits += [(b_, ("mic", i)) for i, b_ in enumerate(L.get("mic_rows", []))]
        self.flyout_hits += [(b_, ("tab", i)) for b_, i in L.get("tabs", [])]
        self.tray_hits = [(b_, ("del", i)) for b_, i in L["dels"]] + [(b_, ("att", i)) for b_, i in L["thumbs"]]
        self.tool_hits = L["tools"]
        self._light_up()  # (the panel may have changed under the mouse)
        self._place_name_field(L)
        self._place_find_box(L)
        self.layout_meter = L["meter"]
        fx1, fy1, fx2, fy2 = L["field"]
        self.canvas.coords(self.entry_item, fx1, fy1)
        self.canvas.itemconfigure(self.entry_item, width=fx2 - fx1, height=max(self.lines, 2) * self.line_h)
        self.refresh_hint()

    def _mic_rows(self, img, d, rows):
        s, th = self.s, self.theme
        f = font("SegUIVar.ttf", 15 * s)
        mics, chosen = self.mic_choices(), self.current_mic()
        for i, (x1, y1, x2, y2) in enumerate(rows):
            my = (y1 + y2) / 2
            if i == len(rows) - 1:
                d.text((x1 + 40 * s, my), "Windows sound settings", font=f, fill=th["muted"], anchor="lm")
                continue
            if not mics:
                d.text((x1 + 40 * s, my), "No microphone found", font=f, fill=th["muted"], anchor="lm")
                continue
            on = mics[i] == chosen
            if on:
                paint_round(img, (x1, y1 + 2 * s, x2, y2 - 2 * s), 11 * s, th["chip"])
                d.text((x1 + 20 * s, my), "\uE73E", font=font("SegoeIcons.ttf", 13 * s), fill=th["accent"], anchor="mm")
            d.text((x1 + 40 * s, my), fit_text(d, mics[i], f, x2 - x1 - 52 * s), font=f, fill=th["text"], anchor="lm")

    def _history_rows(self, img, d, rows):
        """Rows in the History panel: small picture, start of the note, when and to whom."""
        s, th = self.s, self.theme
        title_f, sub_f = font("SegUIVar.ttf", 15 * s), font("SegUIVar.ttf", 13 * s)
        items = [(self.shot.crop(self.region), "This screenshot", "What you just captured", None)]
        for e in self.recent:
            when = e.get("time", "")
            try:
                when = datetime.strptime(when, "%Y-%m-%d_%H-%M-%S").strftime("%d %b, %H:%M")
            except ValueError:
                pass
            items.append((e.get("thumb"), (e.get("note") or "(no note)").replace("\n", " "),
                          f"{when}  ·  to {e.get('to', '?')}", e))
        for (x1, y1, x2, y2), (pic, title, sub, e) in zip(rows, items):
            if (e is None and self.loaded is None) or (e is not None and e is self.loaded):
                paint_round(img, (x1, y1 + 2 * s, x2, y2 - 2 * s), 11 * s, th["chip"])
            tw, tht = round(88 * s), round(50 * s)
            tx, ty = round(x1 + 8 * s), round((y1 + y2) / 2 - tht / 2)
            paint_round(img, (tx - 1, ty - 1, tx + tw + 1, ty + tht + 1), 8 * s, th["stroke"])
            if pic is not None:
                key = (id(pic), tw, tht)
                if key not in _small_icons:
                    small = pic.copy()
                    small.thumbnail((tw, tht), Image.LANCZOS)
                    _small_icons[key] = small
                p = _small_icons[key]
                img.paste(p, (tx + (tw - p.width) // 2, ty + (tht - p.height) // 2), round_mask(p.size, min(round(7 * s), p.height // 2)))
            text_x, max_w = tx + tw + 12 * s, x2 - (tx + tw + 12 * s) - 8 * s
            title = fit_text(d, title, title_f, max_w)
            d.text((text_x, (y1 + y2) / 2 - 2 * s), title, font=title_f, fill=th["text"], anchor="ls")
            d.text((text_x, (y1 + y2) / 2 + 4 * s), sub, font=sub_f, fill=th["muted"], anchor="lt")

    def chip_label(self):
        rule, _ = self.target()
        if not rule:
            return "No chat open"
        kind, value = self.dest.get(rule["name"], ("show", None))
        label = rule.get("label") or rule["name"]
        if kind == "chat":
            return next((c["title"] for c in self.all_chats.get(rule["name"], []) if c["id"] == value), label)
        if kind == "name":
            return f"{value} ({label})"
        if kind == "lens":
            return "Google Lens"
        if kind == "engine":
            return SEARCH_ENGINES[value]["title"] if value in SEARCH_ENGINES else "Image search: pick a site"
        if kind == "new":
            return f"New chat: {value}" if value else ("ChatGPT: new chat" if rule.get("kind") == "web" else "New chat")
        if kind == "pick":
            return f"{label}: pick"
        return label

    def chat_list(self):
        """All rows for the chosen app: (kind, value, app, title, detail). The panel shows a part; you scroll or type."""
        rule, _ = self.target()
        if not rule:
            return []
        app, k, label = rule["name"], rule.get("kind"), rule.get("label") or rule["name"]
        q = self.filter_text.strip().lower()
        rows = []
        if k == "links":
            if not q:
                rows += [("new", None, app, "New chat", "Give it a name, then press Enter"),
                         ("show", None, app, f"Whichever chat {app} is showing", f"{app} app, as it is now")]
            for c in self.all_chats.get(app, []):
                if q in c["title"].lower():
                    detail = ago(c["seen"]) if not c["project"] else f"{c['project']}  ·  {ago(c['seen'])}"
                    if self.suggested.get(app) == c["id"]:
                        detail = "Suggested from what you snapped and typed  ·  " + detail
                    rows.append(("chat", c["id"], app, c["title"], detail + ("  ·  pinned" if c["pinned"] else "")))
        elif k == "web":
            rows.append(("new", None, app, "New chat", f"Opens {rule['url']} in your browser"))
            rows += [("chat", c["id"], app, c["title"], f"{c['project']}  ·  the tab you see in that window")
                     for c in self.web_windows]
        elif k == "search":
            rows += [("engine", key, app, e["title"], e["detail"]) for key, e in SEARCH_ENGINES.items()
                     if not q or q in e["title"].lower()]
        elif k == "browser":
            rows += [("chat", c["id"], app, c["title"], f"{c['project']}  ·  the tab you see in that window")
                     for c in self.all_chats.get(app, [])]
        else:  # WhatsApp, Discord and other chat apps
            if not q:
                rows.append(("show", None, app, "The chat open now", f"Whatever {label} is showing"))
            rows += [("chat", c["id"], app, c["title"], label)
                     for c in self.all_chats.get(app, []) if q in c["title"].lower()]
            if q and k in ("whatsapp", "discord"):
                rows.append(("name", self.filter_text.strip(), app, f"Find \"{self.filter_text.strip()}\" in {label}",
                             f"Uses {label}'s own search"))
        return rows

    def has_find_box(self):
        rule, _ = self.target()
        return bool(rule) and rule.get("kind") in ("links", "whatsapp", "discord")

    def select_tile(self, i):
        """You chose an app in the row: its chats below; a closed WhatsApp starts, so its list can be read."""
        self.choice, self.naming = i, False
        self.filter_text, self.row_index, self.row_offset = "", -1, 0
        if self.filter_entry is not None:
            self.filter_entry.delete(0, "end")
        self.refresh_chats()
        self.render()

    def refresh_chats(self):
        rule, hwnd = self.target()
        if not rule or rule.get("kind") != "whatsapp" or (self.app.tutorial and self.app.tutorial.touring):
            return
        if hwnd and user32.IsWindow(hwnd):
            self._read_whatsapp()
            return
        self.say(f"Opening {rule['name']}...", good=True)
        open_app(rule)
        self.canvas.after(200, self._wait_for_app, rule, time.time())

    def _wait_for_app(self, rule, t0):
        if self.closed:
            return
        hwnd = self.app.targets._find_open(rule["name"])
        if hwnd:
            self.choices = [(r, hwnd if r is rule else h) for r, h in self.choices]
            force_foreground(self.hwnd)  # (it took the keyboard while starting)
            (self.filter_entry or self.entry).focus_force()
            self.say(f"{rule['name']} is open.", good=True)
            self.canvas.after(800, self._read_whatsapp)
        elif time.time() - t0 > 20:
            self.say(f"{rule['name']} did not open.")
        else:
            self.canvas.after(200, self._wait_for_app, rule, t0)

    def _read_whatsapp(self, tries=0):
        """Read WhatsApp's chat names beside the bar (the bar never waits for it)."""
        result = queue.Queue()
        threading.Thread(target=lambda: result.put(whatsapp_chats()), daemon=True).start()
        self._await_list(result, tries)

    def _await_list(self, result, tries):
        if self.closed:
            return
        try:
            names = result.get_nowait()
        except queue.Empty:
            self.canvas.after(50, self._await_list, result, tries)
            return
        if names:
            remember_seen(self.app.state, "WhatsApp", names)
            self.all_chats["WhatsApp"] = seen_chats(self.app.state, "WhatsApp")
            if self.panel == "chats":
                self.render()
        elif tries < 6:  # just started: its list is not ready yet
            self.canvas.after(700, self._read_whatsapp, tries + 1)

    def open_panel(self):
        self.panel, self.naming = "chats", False
        self.filter_text, self.row_index, self.row_offset = "", -1, 0
        if self.filter_entry is not None:
            self.filter_entry.delete(0, "end")
        self.refresh_chats()
        self.render()
        if self.has_find_box() and self.filter_entry is not None:
            self.filter_entry.focus_set()

    def close_panel(self):
        self.panel, self.naming = None, False
        self.render()
        self.entry.focus_set()

    def _place_find_box(self, L):
        """The 'find a chat' box in the panel (a real text box; your typing narrows the rows)."""
        box = L.get("find")
        if not box:
            if self.filter_item is not None:
                self.canvas.itemconfigure(self.filter_item, state="hidden")
            if self.panel is None and self.filter_hint is not None:
                self.filter_hint.place_forget()
            return
        s, th = self.s, self.theme
        if self.filter_entry is None:
            f = ("Segoe UI Variable Text", -round(15 * s))
            self.filter_entry = tk.Entry(self.canvas, bg=th["chip"], fg=th["text"], insertbackground=th["text"],
                                         relief="flat", bd=0, highlightthickness=0, font=f)
            self.filter_entry.bind("<KeyRelease>", self._filter_key)
            self.filter_entry.bind("<Return>", lambda e: self._pick_highlighted() or "break")
            self.filter_entry.bind("<Down>", lambda e: self._move_row(1) or "break")
            self.filter_entry.bind("<Up>", lambda e: self._move_row(-1) or "break")
            self.filter_entry.bind("<Tab>", lambda e: self._move_tile(1) or "break")
            self.filter_entry.bind("<Shift-Tab>", lambda e: self._move_tile(-1) or "break")
            self.filter_entry.bind("<Left>", lambda e: self._arrow_tile(e, -1))
            self.filter_entry.bind("<Right>", lambda e: self._arrow_tile(e, 1))
            self.filter_item = self.canvas.create_window(0, 0, anchor="w", window=self.filter_entry, tags="group")
            self.filter_hint = tk.Label(self.filter_entry, bg=th["chip"], fg=th["muted"], font=f, anchor="w", bd=0, padx=0,
                                        pady=0, cursor="xterm")
            self.filter_hint.bind("<Button-1>", lambda e: self.filter_entry.focus_set())
        x1, y1, x2, y2 = box
        self.canvas.coords(self.filter_item, x1 + 36 * s, (y1 + y2) / 2)
        self.canvas.itemconfigure(self.filter_item, width=x2 - x1 - 52 * s, height=26 * s, state="normal")
        n = len(self.chat_list())
        self.filter_hint.configure(text=f"Find a chat  ·  {n} here, scroll for more" if n > CHAT_ROWS else "Find a chat")
        if self.filter_text:
            self.filter_hint.place_forget()
        else:
            self.filter_hint.place(x=0, rely=0.5, anchor="w")

    def _filter_key(self, e):
        text = self.filter_entry.get()
        if text != self.filter_text:
            self.filter_text, self.row_index, self.row_offset = text, 0 if text.strip() else -1, 0
            self.render()

    def _move_row(self, step):
        n = len(self.chat_list())
        if n:
            self.row_index = clamp(self.row_index + step, 0, n - 1)
            if self.row_index < self.row_offset:
                self.row_offset = self.row_index
            elif self.row_index >= self.row_offset + CHAT_ROWS:
                self.row_offset = self.row_index - CHAT_ROWS + 1
            self.render()

    def _pick_highlighted(self):
        rows = self.chat_list()
        if not rows:
            return
        self.pick_chat(self.row_index if self.row_index >= 0 else 0)

    def _move_tile(self, step):
        if self.choices:
            self.select_tile((self.choice + step) % len(self.choices))

    def _arrow_tile(self, e, step):
        if self.filter_text:  # you are typing: the arrows move in your text
            return None
        self._move_tile(step)
        return "break"

    def scroll_rows(self, e):
        """The mouse wheel over the panel goes through all chats of the app."""
        if self.panel != "chats":
            return
        n = len(self.chat_list())
        self.row_offset = clamp(self.row_offset + (-3 if e.delta > 0 else 3), 0, max(0, n - CHAT_ROWS))
        self.render()

    def _chat_tabs(self, img, d, tabs):
        """The row of apps: logo above name, the chosen one marked. Closed apps are here too."""
        s, th = self.s, self.theme
        f = font("SegUIVar.ttf", 12 * s)
        for (x1, y1, x2, y2), i in tabs:
            rule, hwnd = self.choices[i]
            label = rule.get("label") or rule["name"]
            if i == self.choice:  # a small line, no filled tile: a fill means "your mouse is here" (2026-12-28)
                mid = (x1 + x2) / 2
                paint_round(img, (mid - 10 * s, y2 - 5 * s, mid + 10 * s, y2 - 2 * s), 1.5 * s, th["accent"])
            isz = round(32 * s)
            ix, iy = round((x1 + x2 - isz) / 2), round(y1 + 6 * s)
            icon = rule_icon(rule, hwnd, th["light"], isz)
            if icon:
                img.alpha_composite(icon, (ix, iy))
            else:  # no logo found: a colored dot with its sign, or the first letter
                paint_round(img, (ix, iy, ix + isz, iy + isz), isz / 2, rule.get("color", th["accent"]))
                d.text((ix + isz / 2, iy + isz / 2), rule.get("glyph") or label[0],
                       font=font("SegoeIcons.ttf", 14 * s) if rule.get("glyph") else font("seguisb.ttf", 15 * s),
                       fill="white", anchor="mm")
            d.text(((x1 + x2) / 2, y2 - 10 * s), fit_text(d, label, f, x2 - x1 - 4 * s), font=f, anchor="ms",
                   fill=th["text"] if i == self.choice else th["muted"])

    def _chat_rows(self, img, d, boxes):
        s, th = self.s, self.theme
        title_f, sub_f = font("SegUIVar.ttf", 15 * s), font("SegUIVar.ttf", 13 * s)
        rule, hwnd = self.target()
        kind_now, value_now = self.dest.get(rule["name"], ("show", None)) if rule else (None, None)
        shown = self.chat_list()[self.row_offset:self.row_offset + CHAT_ROWS]
        for n, ((x1, y1, x2, y2), (kind, value, app, title, sub)) in enumerate(zip(boxes, shown)):
            chosen = kind == kind_now and (kind not in ("chat", "name", "engine") or value == value_now)
            if chosen:  # (a small line, like the chosen app)
                mid = (y1 + y2) / 2
                paint_round(img, (x1 + 2 * s, mid - 10 * s, x1 + 5 * s, mid + 10 * s), 1.5 * s, th["accent"])
            if (kind == "new" and self.naming) or n + self.row_offset == self.row_index:
                paint_round(img, (x1, y1 + 2 * s, x2, y2 - 2 * s), 11 * s, th["chip"])
            if n + self.row_offset == self.row_index:  # where the arrow keys are
                d.rounded_rectangle((x1, y1 + 2 * s, x2, y2 - 2 * s), radius=11 * s, outline=th["accent"],
                                    width=max(1, round(s)))
            isz = round(24 * s)
            ix, iy = round(x1 + 10 * s), round((y1 + y2) / 2 - isz / 2)
            if kind == "new":  # a round "+" in the accent color
                paint_round(img, (ix, iy, ix + isz, iy + isz), isz / 2, th["accent"])
                d.text((ix + isz / 2, iy + isz / 2), GLYPH_ADD, font=font("SegoeIcons.ttf", 13 * s),
                       fill=th["on_accent"], anchor="mm")
            else:
                windowed = kind == "chat" and rule.get("kind") in ("browser", "web")  # one browser window: its own logo
                icon = (app_icon(window_exe_path(int(value)), th["light"], isz) if windowed and user32.IsWindow(int(value))
                        else rule_icon(rule, hwnd, th["light"], isz))
                if icon:
                    img.alpha_composite(icon, (ix, iy))
                elif rule.get("glyph"):
                    paint_round(img, (ix, iy, ix + isz, iy + isz), isz / 2, rule.get("color", th["accent"]))
                    d.text((ix + isz / 2, iy + isz / 2), rule["glyph"], font=font("SegoeIcons.ttf", 11 * s), fill="white",
                           anchor="mm")
            tx = ix + isz + 12 * s
            max_w = x2 - tx - 10 * s
            if kind == "new" and self.naming:  # the name field sits here (a real text box on top)
                line = max(2, round(2 * s))
                fb = (tx - 6 * s, (y1 + y2) / 2 - 18 * s, x2 - 8 * s, (y1 + y2) / 2 + 18 * s)
                paint_round(img, fb, 10 * s, th["accent"])
                paint_round(img, (fb[0] + 1, fb[1] + 1, fb[2] - 1, fb[3] - line), 9 * s, th["field"])
                continue
            d.text((tx, (y1 + y2) / 2 - 1 * s), fit_text(d, title, title_f, max_w), font=title_f,
                   fill=th["accent"] if kind == "new" else th["text"], anchor="ls")
            d.text((tx, (y1 + y2) / 2 + 4 * s), fit_text(d, sub, sub_f, max_w), font=sub_f, fill=th["muted"],
                   anchor="lt")

    def _place_name_field(self, L):
        """Show the 'name the new chat' text box on the + New chat row while naming."""
        if not (self.naming and L.get("chat_rows")):
            if self.name_item is not None:
                self.canvas.itemconfigure(self.name_item, state="hidden")
            return
        s, th = self.s, self.theme
        x1, y1, x2, y2 = L["chat_rows"][0]
        if self.name_entry is None:
            self.name_entry = tk.Entry(self.canvas, bg=th["field"], fg=th["text"], insertbackground=th["text"],
                                       relief="flat", bd=0, highlightthickness=0,
                                       font=("Segoe UI Variable Text", -round(16 * s)))
            self.name_entry.bind("<Return>", lambda e: self.confirm_new() or "break")
            self.name_item = self.canvas.create_window(0, 0, anchor="w", window=self.name_entry, tags="group")
        tx = x1 + 10 * s + 24 * s + 12 * s
        self.canvas.coords(self.name_item, tx + 4 * s, (y1 + y2) / 2 - 1 * s)
        self.canvas.itemconfigure(self.name_item, width=x2 - 8 * s - tx - 14 * s, height=28 * s, state="normal")

    def _down_from_note(self, e):
        """Arrow down from the note: open the send-to panel (unless you are moving through several lines)."""
        if self.panel is None and self.entry.compare("insert lineend", "==", "end-1c"):
            self.open_panel()
            return "break"
        return None

    def pick_chat(self, index):
        kind, value, app = self.chat_list()[index][:3]
        rule, _ = self.target()
        if kind == "engine":  # a picture-search site: remembered for next time
            self.app.state["search_engine"] = value
            save_state(self.app.state)
        if kind in ("lens", "name", "engine") or (kind == "new" and rule.get("kind") == "web"):  # no name needed
            self.dest[app] = (kind, value)
            self.manual = True
            self.close_panel()
            return
        if kind == "new":  # first ask for a name, right here in the row
            self.naming = True
            self.render()
            self.name_entry.delete(0, "end")
            self.name_entry.focus_set()
            return
        self.dest[app] = (kind, value)
        remember_chat(self.app.state, app, value)  # the starting point for your next captures
        self.manual = True  # you chose: no more guessing for this capture
        self.close_panel()

    def confirm_new(self):
        rule, _ = self.target()
        if rule:
            self.dest[rule["name"]] = ("new", self.name_entry.get().strip())
            self.manual = True
        self.panel, self.naming = None, False
        self.render()
        self.entry.focus_set()  # back to your note; Enter there sends it to the new chat

    def load_recent(self):
        """The newest few sends from the history file, with small pictures."""
        out = []
        for e in load_history(self.app.shots_folder(), RECENT):
            try:
                pic = Image.open(e["path"]).convert("RGB")
                pic.thumbnail((round(176 * self.s), round(100 * self.s)), Image.LANCZOS)
            except OSError:
                pic = None
            e["thumb"] = pic
            out.append(e)
        return out

    def pick_history(self, index):
        """index -1: back to this screenshot; otherwise load that earlier send (picture + note)."""
        self.panel = None
        if index < 0:
            if self.loaded is not None:
                self.loaded, self.loaded_image = None, None
                self.set_note(self.draft)
        else:
            e = self.recent[index]
            try:
                image = Image.open(e["path"]).convert("RGB")
            except OSError:
                self.say("That picture is missing from the shots folder.")
                self.render()
                return
            if self.loaded is None:
                self.draft = self.note()
            self.loaded, self.loaded_image = e, image
            self.set_note(e.get("note", ""))
            names = [r["name"] for r, _ in self.choices]  # pick the app it went to before (Tab still switches)
            if e.get("to") in names:
                self.choice = names.index(e["to"])
            app = e.get("to")
            if e.get("chat") and app in self.dest and any(c["id"] == e["chat"] for c in self.all_chats.get(app, [])):
                self.dest[app] = ("chat", e["chat"])
            elif app == "Image search" and e.get("chat") in SEARCH_ENGINES:
                self.dest[app] = ("engine", e["chat"])
        self.relayout()
        self.entry.focus_set()

    def show_loaded(self, image):
        """Show an earlier screenshot in the box, fitted, so you see what you are about to send."""
        l, t, r, b = self.region
        view = ImageEnhance.Brightness(self.scene.crop(self.region)).enhance(0.35)
        fit = image.copy()
        fit.thumbnail((r - l, b - t), Image.LANCZOS)
        view.paste(fit, ((r - l - fit.width) // 2, (b - t - fit.height) // 2))
        self.loaded_photo = ImageTk.PhotoImage(view)
        if self.loaded_item is None:
            self.loaded_item = self.canvas.create_image(l, t, anchor="nw")
        self.canvas.itemconfigure(self.loaded_item, image=self.loaded_photo, state="normal")
        self.canvas.tag_lower(self.loaded_item, self.bubble_item)

    def set_note(self, text):
        self.entry.delete("1.0", "end")
        self.entry.insert("1.0", text)
        self.note_changed()

    def _pen_dot(self, img, center, size, color=None):
        """A dot showing a pen thickness (in the pen's color, with a thin edge so white and black show)."""
        r = (4, 6, 9)[size] * self.s
        x, y = center
        paint_round(img, (x - r - 1, y - r - 1, x + r + 1, y + r + 1), r + 1, self.theme["muted"])
        paint_round(img, (x - r, y - r, x + r, y + r), r, color or self.app.pen["color"])

    def _inside(self, key, e):
        x1, y1, x2, y2 = self.hit[key]
        return x1 <= e.x <= x2 and y1 <= e.y <= y2

    def click(self, e):
        if not self.hit:
            self.cancel()
            return
        if self.app.tutorial and self.app.tutorial.touring and not self.app.tutorial.allows(self, e):
            return
        self.commit_text()  # (a click anywhere finishes the text you were typing on the picture)
        if self.panel:
            for (x1, y1, x2, y2), (kind, value) in self.flyout_hits:
                if x1 <= e.x <= x2 and y1 <= e.y <= y2:
                    if kind == "history":
                        self.pick_history(value)
                    elif kind == "chat":
                        self.pick_chat(value + self.row_offset)
                    elif kind == "tab":
                        self.select_tile(value)
                    elif kind == "mic":
                        self.pick_mic(value)
                    else:
                        self.set_pen(kind, value)
                        self.render()
                    return
            if self._inside("flyout", e):
                return
            if not any(self._inside(k, e) for k in ("pen", "hist", "chip", "micpick")):  # clicking elsewhere closes it
                self.panel, self.naming = None, False
                self.render()
        for (x1, y1, x2, y2), name in self.tool_hits:
            if x1 <= e.x <= x2 and y1 <= e.y <= y2:
                self.choose_tool(name)
                return
        if self._inside("add", e):
            self.add_by_click()
            return
        if self._inside("timer", e):
            self.start_timer()
            return
        if self._inside("minimize", e):
            self.minimize()
            return
        if self._inside("close", e):
            self.cancel()
            return
        for (x1, y1, x2, y2), (kind, i) in self.tray_hits:
            if x1 <= e.x <= x2 and y1 <= e.y <= y2:
                (self.remove_att if kind == "del" else self.select_att)(i)
                return
        if self._inside("pen", e):
            self.panel = None if self.panel == "pen" else "pen"
            self.render()
        elif self._inside("mic", e):
            self.dictate()
        elif self._inside("micpick", e):
            self.toggle_mic_panel()
        elif self._inside("copy", e):
            self.copy_and_close()
        elif self._inside("rec", e):
            self.start_recording()
        elif self._inside("hist", e):
            if self.panel != "history" and self.recent is None:
                self.recent = self.load_recent()
            self.panel = None if self.panel == "history" else "history"
            self.render()
        elif self._inside("chip", e):
            if self.panel == "chats":
                self.close_panel()
            else:
                self.open_panel()
        elif self._inside("send", e):
            self.send()
        elif self._inside("more", e):
            self.toggle_more()
        elif self._inside("bubble", e):
            self.entry.focus_set()
        elif self._inside("band", e):
            self.entry.focus_set()
        elif self._inside("region", e):
            self.start_stroke(e)
        else:
            self.cancel()

    # --- drawing on the picture (like the Snipping Tool pen)

    def _pen_point(self, e):
        """Mouse position -> pixel in the screenshot (the card may be moved and shrunk)."""
        x1, y1, x2, y2 = self.card
        return (clamp(e.x, x1, x2 - 1) - x1) / self.k, (clamp(e.y, y1, y2 - 1) - y1) / self.k

    def tool_color(self):
        """The highlighter keeps its own color (yellow to start with); everything else shares one."""
        pen = self.app.pen
        return pen.get("marker", "#FFB900") if self.tool == "marker" else pen["color"]

    def set_pen(self, kind, value):
        if kind == "size":
            self.app.pen["size"] = value
        else:
            self.app.pen["marker" if self.tool == "marker" else "color"] = value

    def choose_tool(self, name):
        self.commit_text()
        if name == "undo":
            self.undo()
        elif name == "redo":
            self.redo()
        elif self.loaded is not None:
            self.say('Go back to "This screenshot" (clock button) to edit.')
        elif name == "crop" and self.board is not None:
            self.say("Crop works on a screenshot or a single frame, not on the overview of a recording.")
        else:
            self.tool, self.panel = name, None
            self.render()
            self.say(TOOL_SAYS[name], good=True)
            self.entry.focus_set()

    def _snapshot(self):
        return dict(region=self.region, region_img=self.region_img, strokes=list(self.strokes))

    def _remember(self):
        """Before a change: what Undo goes back to."""
        self.back.append(self._snapshot())
        del self.back[:-50]
        self.fwd.clear()

    def _bring_back(self, snap):
        self.region, self.region_img, self.strokes = snap["region"], snap["region_img"], snap["strokes"]
        self.card_key = None
        self.relayout()

    def undo(self):
        self.commit_text()
        if self.back and self.loaded is None:
            self.fwd.append(self._snapshot())
            self._bring_back(self.back.pop())

    def redo(self):
        self.commit_text()
        if self.fwd and self.loaded is None:
            self.back.append(self._snapshot())
            self._bring_back(self.fwd.pop())

    def start_stroke(self, e):
        if self.loaded is not None or self.active < 0 or self.flying:  # (nothing to draw on, or still gliding in)
            return
        tool, p = self.tool, self._pen_point(e)
        if tool == "text":
            self.begin_text(p)
            return
        if tool == "crop":
            self.begin_crop(e)
            return
        self._remember()
        if tool == "erase":
            self._erasing, self._erased = True, False
            self.erase_at(p)
            return
        color, size = self.tool_color(), PEN_SIZES[self.app.pen["size"]] * self.s / self.k  # in screenshot pixels: looks as drawn
        if tool in ("arrow", "box"):
            self.strokes.append(([p, p], tool, color, size))
            w, x, y = max(1, round(size * self.k)), e.x, e.y
            if tool == "arrow":
                head = w * 2.5 + 8
                self.shape_item = self.canvas.create_line(x, y, x, y, width=w, fill=color, capstyle="round", arrow="last",
                                                          arrowshape=(head, head, head * 0.55))
            else:
                self.shape_item = self.canvas.create_rectangle(x, y, x, y, width=w, outline=color)
            self._drawing = True
            return
        self.strokes.append(([p], "marker" if tool == "marker" else None, color, size * (MARKER_WIDTH if tool == "marker" else 1)))
        self._drawing = True
        self._paint_segment([p])  # a click alone leaves a dot

    def draw(self, e):
        if self.crop_from is not None:
            self._crop_drag(e)
            return
        if self._erasing:
            self.erase_at(self._pen_point(e))
            return
        if not self._drawing:
            return
        mark = self.strokes[-1]
        pts = mark[0]
        p = self._pen_point(e)
        if mark[1] in ("arrow", "box"):
            pts[1] = p
            x1, y1 = self.card[0] + pts[0][0] * self.k, self.card[1] + pts[0][1] * self.k
            self.canvas.coords(self.shape_item, x1, y1, self.card[0] + p[0] * self.k, self.card[1] + p[1] * self.k)
            return
        if math.dist(p, pts[-1]) * self.k < 1.5:  # ignore tiny jitters: smoother lines
            return
        pts.append(p)
        if len(pts) == 3:  # the curve up to halfway the newest step is now certain: draw it
            self._paint_segment([pts[0]] + _curve(pts[0], pts[1], _mid(pts[1], pts[2])))
        elif len(pts) > 3:
            a = _mid(pts[-3], pts[-2])
            self._paint_segment([a] + _curve(a, pts[-2], _mid(pts[-2], pts[-1])))

    def end_stroke(self, e):
        if self.crop_from is not None:
            self._crop_end()
            return
        if self._erasing:
            self._erasing = False
            if not self._erased:  # nothing was hit: nothing to undo
                self.back.pop()
            self.render()
            self.entry.focus_set()
            return
        if self._drawing:
            self._drawing = False
            mark = self.strokes[-1]
            pts = mark[0]
            if mark[1] in ("arrow", "box"):
                self.canvas.delete(self.shape_item)
                self.shape_item = None
                if math.dist(pts[0], pts[1]) * self.k < 4:  # just a click: no mark
                    self.strokes.pop()
                    self.back.pop()
                else:
                    self._add_mark(mark)
                self.render()
                self.entry.focus_set()
                return
            if len(pts) == 1 and self.tiles and self.board is not None:  # a click on the storyboard: pick a frame
                self.strokes.pop()
                self.back.pop()
                self.refresh_ink()
                if self.pick_frame(pts[0]):
                    return
            if len(pts) == 2:
                self._paint_segment(pts)
            elif len(pts) > 2:  # the last half step
                self._paint_segment([_mid(pts[-2], pts[-1]), pts[-1]])
            self.render()  # so ink near the bubble's edge is part of its shadow picture too
            self.entry.focus_set()  # keep typing right after drawing

    def erase_at(self, p):
        for i in range(len(self.strokes) - 1, -1, -1):  # the top one first
            if mark_hit(self.strokes[i], p, 5 / self.k):
                del self.strokes[i]
                self._erased = True
                self.refresh_ink()
                return

    # --- text on the picture: you type right on it, in the chosen color and size

    def begin_text(self, p):
        self.commit_text()
        size = TEXT_SIZES[self.app.pen["size"]] * self.s
        color = self.tool_color()
        x, y = p[0], p[1] - size * 0.7 / self.k  # the click is the middle of the line
        self.text_at = (x, y, color, size / self.k)
        self.text_item = self.canvas.create_text(self.card[0] + x * self.k, self.card[1] + y * self.k, anchor="nw", text="", fill=color,
                                                 font=("Segoe UI Semibold", -round(size)), tags="group")
        self.canvas.configure(insertbackground=color, insertwidth=max(2, round(2 * self.s)))
        self.canvas.focus_set()
        self.canvas.focus(self.text_item)
        self.canvas.icursor(self.text_item, "end")

    def text_key(self, e):
        item = self.text_item
        if item is None:
            return None
        c, k = self.canvas, e.keysym
        if e.state & 0x4:  # Ctrl: paste here; everything else keeps its meaning (Ctrl+C copies and closes)
            if k not in ("v", "V"):
                return None
            try:
                c.insert(item, "insert", self.win.clipboard_get().replace("\n", " "))
            except tk.TclError:  # no text on the clipboard
                pass
        elif k in ("Return", "KP_Enter"):
            self.commit_text()
        elif k == "Escape":
            self.cancel_text()
        elif k == "BackSpace":
            i = c.index(item, "insert")
            if i > 0:
                c.dchars(item, i - 1)
        elif k == "Delete":
            c.dchars(item, "insert")
        elif k in ("Left", "Right"):
            c.icursor(item, max(0, c.index(item, "insert") + (1 if k == "Right" else -1)))
        elif e.char and e.char.isprintable():
            c.insert(item, "insert", e.char)
        return "break"

    def commit_text(self):
        """Enter, or a click anywhere: the words become part of the picture. Nothing typed: nothing added."""
        item = self.text_item
        if item is None:
            return
        words = self.canvas.itemcget(item, "text").strip()
        self.canvas.delete(item)
        self.text_item = None
        x, y, color, size = self.text_at
        if words:
            self._remember()
            self.strokes.append(([(x, y)], ("text", words), color, size))
            self._add_mark(self.strokes[-1])
            self.render()
        self.entry.focus_set()

    def cancel_text(self):
        if self.text_item is not None:
            self.canvas.delete(self.text_item)
            self.text_item = None
            self.entry.focus_set()

    # --- crop: drag over the part you want to keep

    def begin_crop(self, e):
        if self.board is not None:
            self.say("Crop works on a screenshot or a single frame, not on the overview of a recording.")
            return
        self.crop_from = (e.x, e.y)
        self.crop_box = None
        self.crop_dim = ImageEnhance.Brightness(self.card_comp).enhance(0.35)  # (made once: dragging stays smooth)
        self.crop_rect = self.canvas.create_rectangle(e.x, e.y, e.x, e.y, outline="#FFFFFF", width=max(1, round(2 * self.s)))

    def _crop_drag(self, e):
        x0, y0, x1, y1 = self.card
        ax, bx = sorted((clamp(self.crop_from[0], x0, x1), clamp(e.x, x0, x1)))
        ay, by = sorted((clamp(self.crop_from[1], y0, y1), clamp(e.y, y0, y1)))
        self.canvas.coords(self.crop_rect, ax, ay, bx, by)
        box = (round(ax - x0), round(ay - y0), round(bx - x0), round(by - y0))
        self.crop_box = box
        view = self.crop_dim.copy()  # what stays is bright, what goes is dark
        if box[2] > box[0] and box[3] > box[1]:
            view.paste(self.card_comp.crop(box), box[:2])
        self.card_photo.paste(view)

    def _crop_end(self):
        box = self.crop_box
        self.canvas.delete(self.crop_rect)
        self.crop_from, self.crop_rect, self.crop_dim, self.crop_box = None, None, None, None
        self.card_photo.paste(self.card_comp)
        if box is None or box[2] - box[0] < 8 or box[3] - box[1] < 8:  # just a click: nothing happens
            return
        k = self.k
        w, h = self.region_img.size
        l, t, r, b = max(0, round(box[0] / k)), max(0, round(box[1] / k)), min(w, round(box[2] / k)), min(h, round(box[3] / k))
        self._remember()
        self.region_img = self.region_img.crop((l, t, r, b))
        self.strokes = [([(x - l, y - t) for x, y in m[0]], m[1], m[2], m[3]) for m in self.strokes]
        rl, rt, _, _ = self.region
        self.region = (rl + l, rt + t, rl + r, rt + b)
        self.tool, self.card_key = "pen", None  # cropped once: back to the pen
        self._store()
        self.relayout()
        self.entry.focus_set()
        trace(f"edit: cropped to {r - l}x{b - t}")
        self.say("Cropped. Ctrl+Z brings the rest back.", good=True)

    def _tool_tip(self, e):
        """The name of a tool while the mouse is on it."""
        name = next((n for (x1, y1, x2, y2), n in self.tool_hits if x1 <= e.x <= x2 and y1 <= e.y <= y2), None)
        box = next(((x1, y1, x2, y2) for (x1, y1, x2, y2), n in self.tool_hits if n == name), None)
        if name is None and self.tool_hits and self._inside("pen", e):
            name, box = "color", self.hit["pen"]
        if name is None:  # the buttons of the bar itself
            name = next((k for k in BUTTON_SAYS if self._inside(k, e)), None)
            box = self.hit[name] if name else None
        if name == self.tip_name:
            return
        self.tip_name = name
        if self.tip_item is None:
            th = self.theme
            self.tip_label = tk.Label(self.canvas, bg=th["raised"], fg=th["text"], padx=round(8 * self.s), pady=round(3 * self.s),
                                      font=("Segoe UI Variable Text", -round(13 * self.s)))
            self.tip_item = self.canvas.create_window(0, 0, anchor="n", window=self.tip_label, state="hidden")
        if name is None or self.panel:
            self.canvas.itemconfigure(self.tip_item, state="hidden")
            return
        words = "Color and size" if name == "color" else BUTTON_SAYS[name] if name in BUTTON_SAYS else next(t for n, _, t in EDIT_TOOLS if n == name)
        self.tip_label.configure(text=words)
        self.canvas.coords(self.tip_item, (box[0] + box[2]) / 2, box[3] + 8 * self.s)
        self.canvas.itemconfigure(self.tip_item, state="normal")

    def marked_image(self):
        """The screenshot with your drawing burned in."""
        image = (self.board if self.board is not None else self.region_img).copy()
        layer = ink_layer(image.size, self.strokes, 1.0)  # same smooth lines, at full detail
        image.paste(layer, (0, 0), layer)
        return image

    def _light_up(self):
        """The app or row under the mouse lights up: a see-through patch over the panel, so nothing is drawn again."""
        box = None
        if self.panel and self.mouse and not self.naming:
            x, y = self.mouse
            box = next((b_ for b_, (kind, _) in self.flyout_hits if kind in ("tab", "chat", "history", "mic")
                        and b_[0] <= x <= b_[2] and b_[1] <= y <= b_[3]), None)
        if box is None:
            if self.hot_item is not None and self.hot_box is not None:
                self.canvas.itemconfigure(self.hot_item, state="hidden")
            self.hot_box = None
            return
        if box != self.hot_box:
            size = (max(round(box[2] - box[0]), 1), max(round(box[3] - box[1]), 1))
            patch = Image.new("RGBA", size, (0, 0, 0, 0) if self.theme["light"] else (255, 255, 255, 0))
            patch.putalpha(round_mask(size, round(11 * self.s)).point([v * 22 // 255 for v in range(256)]))
            self.hot_photo = ImageTk.PhotoImage(patch)
            if self.hot_item is None:
                self.hot_item = self.canvas.create_image(0, 0, anchor="nw", tags="group")
            self.canvas.itemconfigure(self.hot_item, image=self.hot_photo, state="normal")
            self.canvas.coords(self.hot_item, round(box[0]), round(box[1]))
            self.hot_box = box
        self.canvas.tag_raise(self.hot_item, self.bubble_item)

    def hover(self, e):
        self.mouse = (e.x, e.y)
        if self.hit:
            self._light_up()
            keys = ("chip", "pen", "timer", "hist", "rec", "mic", "micpick", "copy", "send", "more", "add", "minimize", "close")
            on_button = any(self._inside(k, e) for k in keys) or any(
                x1 <= e.x <= x2 and y1 <= e.y <= y2 for (x1, y1, x2, y2), _ in self.flyout_hits + self.tray_hits + self.tool_hits)
            self._tool_tip(e)
            cursor = ("crosshair" if self.adding
                      else "hand2" if on_button
                      else "arrow" if self._inside("bubble", e) or self._inside("flyout", e) or self._inside("band", e)
                      else ("arrow" if self.loaded or self.active < 0 else self.pen_pointer()) if self._inside("region", e)
                      else "crosshair")
            if self.canvas.cget("cursor") != cursor:
                try:
                    self.canvas.configure(cursor=cursor)
                except tk.TclError:  # the dot pointer could not load: a plain cross still marks the spot
                    self.canvas.configure(cursor="crosshair")

    def pen_pointer(self):
        if self.tool == "text":
            return "xterm"
        if self.tool in ("arrow", "box", "crop"):
            return "crosshair"
        if self.tool == "erase":
            return pen_cursor("#FFFFFF", 14 * self.s)
        return pen_cursor(self.tool_color(), PEN_SIZES[self.app.pen["size"]] * self.s * (MARKER_WIDTH if self.tool == "marker" else 1))

    def target(self):
        return self.choices[self.choice] if self.choices else (None, None)

    def note(self):
        return self.entry.get("1.0", "end-1c")

    def note_changed(self):
        """Fit the composer to the note: it grows with your text (up to MAX_COLLAPSED lines, then "Show more").
        The group glides to stay centered."""
        self._settle()
        old_top = self.card[1]
        before = (self.lines, self.more)
        self.entry.update_idletasks()
        n = self.entry.count("1.0", "end", "displaylines")
        n = max(1, n[0] if isinstance(n, tuple) else n or 1)
        self.more = n > MAX_COLLAPSED
        if not self.more:
            self.expanded = False
        self.lines = min(n, MAX_EXPANDED if self.expanded else MAX_COLLAPSED)
        if (self.lines, self.more) != before:
            self.render()
            self._glide_from(old_top)
            self.entry.see("insert")
        else:
            self.refresh_hint()
        if self.suggest_job:
            self.canvas.after_cancel(self.suggest_job)
        self.suggest_job = self.canvas.after(350, self.update_suggestion)

    def is_suggested(self):
        rule, _ = self.target()
        return bool(rule and self.suggested.get(rule["name"])
                    and self.dest.get(rule["name"]) == ("chat", self.suggested[rule["name"]]))

    def update_suggestion(self):
        """Guess the chat from what you typed; show it as suggested. Your own pick always wins."""
        self.suggest_job = None
        rule, _ = self.target()
        if self.manual or not rule or rule["name"] != "Claude" or self.loaded is not None:
            return
        app = rule["name"]
        if self.app.chat_index.busy:  # still reading your chats: try again in a moment
            self.suggest_job = self.canvas.after(300, self.update_suggestion)
            return
        clue = f"{self.note()} {self.window_hint}"
        guess = self.app.chat_index.suggest(clue, self.all_chats[app][:INDEX_CHATS])
        auto = self.auto_dest.get(app, ("show", None))
        if guess and guess != self.suggested.get(app):
            if auto == ("chat", guess):  # the guess is your usual chat anyway: nothing to point out
                self.suggested.pop(app, None)
                self.dest[app] = auto
            else:
                self.suggested[app] = guess
                self.dest[app] = ("chat", guess)
                if all(c["id"] != guess for c in self.chats[app]):
                    self.chats[app].append(next(c for c in self.all_chats[app] if c["id"] == guess))
        elif not guess and self.suggested.get(app):  # the note no longer points anywhere clearly
            self.suggested.pop(app)
            self.dest[app] = auto
        else:
            return
        self.render()

    def toggle_more(self):
        self.expanded = not self.expanded
        self.note_changed()
        self.entry.focus_set()

    def refresh_hint(self):
        rule, _ = self.target()
        if self.note():
            self.hint.place_forget()
            return
        frame = self.atts[self.active].get("frame") if 0 <= self.active < len(self.atts) else None
        if frame:
            options = [f"Note for frame {frame['n']} ({frame['seconds']:.1f} s) · draw on it to mark things",
                       f"Note for frame {frame['n']}", "Note"]
        elif self.tiles and self.board is not None:
            options = ["Main note · click a frame to write about it on its own", "Main note", "Note"]
        else:
            label = rule.get("label") or rule["name"] if rule else ""
            options = ([f"Note for {label} · draw on the picture to mark things", f"Note for {label}",
                        "Add a note", "Note"] if rule else ["Open Claude or Codex first. Esc closes.", "No chat open"])
        # The longest wording that fits the note field (it gets narrower when a long chat name is chosen).
        room = float(self.canvas.itemcget(self.entry_item, "width") or 0) - 10 * self.s
        text = next((o for o in options if room <= 0 or self.hint_font.measure(o) <= room), "")
        self.hint.configure(text=text)
        # Start a little to the right, so the blinking cursor stays visible in front of it.
        self.hint.place(in_=self.entry, x=round(5 * self.s), y=self.line_h / 2, anchor="w")

    def switch(self):
        if len(self.choices) > 1:
            self.choice = (self.choice + 1) % len(self.choices)
            self.render()

    def say(self, text, good=False):
        """A short line above the bubble: pink for problems, plain for good news."""
        self.canvas.itemconfigure(self.msg, text=text, fill="#FFFFFF" if good else MESSAGE)

    def send(self):
        """Enter: hand everything to the chosen app. The bar only steps aside; it closes once the paste is proven,
        and comes back with everything (saying what went wrong) when it is not. History is the backup, not the plan."""
        if self.app.tutorial and self.app.tutorial.touring:  # (nothing is sent: Enter goes on to the next part)
            self.app.tutorial.next()
            return
        if self.dictating or self.transcribing:  # Enter while talking: first your words, then it goes
            self.send_when_written = True
            if self.dictating:
                self.finish_dictation()
            return
        rule, hwnd = self.target()
        if not rule:
            self.say("Nothing to send to.")
            return
        note = self.full_note()
        kind, value = self.dest.get(rule["name"], ("show", None))
        label = rule.get("label") or rule["name"]
        if rule.get("kind") == "browser" and kind not in ("chat", "lens"):
            self.open_panel()
            self.say(f"Pick the {label} window with your chat.")
            return
        if rule.get("kind") == "search":
            if kind != "engine" or value not in SEARCH_ENGINES:  # (not a site we know: ask, never guess)
                self.open_panel()
                self.say("Pick where to search: Google Lens, TinEye, Bing or Yandex.")
                return
            self.search_picture(value)
            return
        self._store()
        if self.loaded is not None:
            images, recs = [self.loaded_image], [r for r in [self.loaded.get("recording")] if r]
        else:
            images = [self.att_image(a) for a in self.atts]
            recs = [a["recording"] for a in self.atts if a["recording"]]
        if not images and not note:
            self.say(f"Nothing to send yet: add a screenshot ({self.app.hold_name}+drag) or type a note.")
            return
        if kind == "lens" and not images:
            self.say(f"Google Lens needs a picture: {self.app.hold_name}+drag an area first.")
            return
        rec = recs[0] if recs else None
        key = (note, len(images), rule["name"], kind, value)  # (a retry is not a new message in History)
        if self.saved_as and self.saved_as[0] == key:
            path = self.saved_as[1]
        else:
            path = self.app.save_shot(images, note, rule["name"], value if kind in ("chat", "name") else None,
                                      self.chip_label() if kind != "show" else None, rec, recs)
            self.saved_as = (key, path)
        wait_keys_released([VK_RETURN, VK_SHIFT, VK_CONTROL, VK_MENU, VK_LWIN, VK_RWIN])
        if kind == "lens":
            self.open_lens(images[self.active] if 0 <= self.active < len(images) else images[0])
            self._done()
            return
        if kind == "chat":
            remember_chat(self.app.state, rule["name"], value)
        for r_ in (recs if rule["name"] in CHAT_LINKS else []):  # so a coding chat can step through every frame
            note = f"{note}\n\n{recording_line(r_)}" if note else recording_line(r_)
        if kind == "new" and value:  # the new chat's first line asks it to take this name
            note = f"Name this chat: {value}\n\n{note}"
        self.panel, self.naming = None, False
        self.hidden = True
        self.win.withdraw()
        self.win.update_idletasks()
        try:
            result = self.app.deliver(rule, images, note, path, kind=kind, value=value,
                                      attach=[r_["file"] for r_ in recs if r_.get("file")], hwnd=hwnd)
        except Exception as e:  # whatever it was: your message is not lost
            traceback.print_exc()
            result = dict(ok=False, why=f"something unexpected went wrong ({e})")
        if not result["ok"]:
            self.restore()
            self.render()
            if result.get("pasted"):  # stopped halfway: a blind retry could put the same thing in twice
                self.say(f"Stopped halfway: {result['why']}. Part of it may already be in {label}; "
                         f"look there before you press Enter again.")
            else:
                self.say(f"Not there yet: {result['why']}. Everything is still here; press Enter to try again.")
        elif result.get("proven") or result.get("sent"):
            self._done()
        else:  # pasted, but not seen in the box: you look; the bar never comes back by itself (it would invite a double paste)
            self.after_send = True
            self.show_pill(f"Pasted into {label}. Not there? Click here to get your message back.")
            self.canvas.after(9000, self._after_send_over)

    def _after_send_over(self):
        if self.after_send and not self.closed:
            self._done()

    def _done(self):
        self.close()
        if self.app.capture is self:
            self.app.capture = None

    # --- recording: the overlay steps aside, a red frame marks the area, frames go into a folder

    def start_recording(self):
        if self.active < 0:
            self.say(f"{self.app.hold_name}+drag an area first, then record it.")
            return
        if self.loaded is not None:
            self.say("Go back to \"This screenshot\" (clock button) to record.")
            return
        ffmpeg = find_ffmpeg()
        if not ffmpeg:
            self.say("Recording needs ffmpeg (a free video tool). Install it with: winget install Gyan.FFmpeg")
            return
        l, t, r, b = self.region
        x, y, w, h = round(l + self.vx), round(t + self.vy), round(r - l), round(b - t)
        stamp = datetime.now().strftime("%Y-%m-%d_%H-%M-%S")
        video = self.app.shots_folder() / f"{stamp}_recording.mp4"
        self.panel = None
        self._settle()
        # Step aside: give the keyboard back to the app you snapped, hide the overlay.
        if self.prev_fg and user32.IsWindow(self.prev_fg):
            user32.SetForegroundWindow(self.prev_fg)
        self.win.withdraw()
        self._show_rec_frame(x, y, w, h)
        self.recorder = Recorder((x, y, w, h), video, ffmpeg)
        self.recorder.start()
        self._rec_tick()

    def _rec_window(self, x, y, w, h, color):
        win = tk.Toplevel(self.app.root, bg=color)
        win.overrideredirect(True)
        win.attributes("-topmost", True)
        win.geometry(f"{max(1, w)}x{max(1, h)}+{x}+{y}")
        win.update_idletasks()
        hwnd = root_hwnd(win)
        style = user32.GetWindowLongPtrW(hwnd, GWL_EXSTYLE)
        user32.SetWindowLongPtrW(hwnd, GWL_EXSTYLE, style | 0x08000000 | 0x80)  # never takes focus, no taskbar
        user32.SetWindowDisplayAffinity(hwnd, WDA_EXCLUDEFROMCAPTURE)  # never in the recording itself
        self.rec_windows.append(win)
        return win

    def _show_rec_frame(self, x, y, w, h):
        s, t_ = self.s, max(2, round(3 * self.s))
        red = "#E81123"
        for bx_, by_, bw_, bh_ in ((x - t_, y - t_, w + 2 * t_, t_), (x - t_, y + h, w + 2 * t_, t_),
                                   (x - t_, y, t_, h), (x + w, y, t_, h)):
            self._rec_window(bx_, by_, bw_, bh_, red)
        # The control pill: "● REC 0:03   Stop", just outside the area (above, or below if no room).
        pw, ph = round(230 * s), round(40 * s)
        wl, wt_, wr, wb = work_area(x + w / 2, y)
        px_ = clamp(round(x + w / 2 - pw / 2), wl + 4, wr - pw - 4)
        py_ = y - t_ - ph - round(6 * s) if y - t_ - ph - 6 * s >= wt_ else min(wb - ph - 4, y + h + t_ + round(6 * s))
        pill = self._rec_window(px_, py_, pw, ph, "#202020")
        f = ("Segoe UI Variable Text Semibold", -round(15 * s))
        tk.Label(pill, text="\u25CF", fg=red, bg="#202020", font=f).pack(side="left", padx=(round(12 * s), 4))
        self.rec_label = tk.Label(pill, text="REC 0:00", fg="white", bg="#202020", font=f)
        self.rec_label.pack(side="left")
        stop = tk.Label(pill, text="\u25A0  Stop", fg="white", bg="#C42B1C", font=f, cursor="hand2",
                        padx=round(12 * s), pady=round(3 * s))
        stop.pack(side="right", padx=round(6 * s), pady=round(5 * s))
        stop.bind("<Button-1>", lambda e: self.stop_recording())

    def _rec_tick(self):
        rec = self.recorder
        if rec is None:
            return
        if not rec.is_alive():  # reached the longest recording
            self.stop_recording()
            return
        secs = int(time.time() - rec.started)
        left = RECORD_MAX_S - secs
        self.rec_label.configure(text=f"REC {secs // 60}:{secs % 60:02d}" + (f"  ({left} s left)" if left <= 10 else ""))
        self.rec_job = self.canvas.after(250, self._rec_tick)

    @property
    def rec_active(self):
        return self.recorder is not None

    def stop_recording(self):
        """Stop, make the storyboard, and bring the bubble back with it."""
        rec, self.recorder = self.recorder, None
        if rec is None:
            return
        for win in self.rec_windows:
            win.destroy()
        self.rec_windows = []
        ok = rec.finish()
        board, tiles = (make_storyboard(rec.video, rec.frames, rec.smalls, font("seguisb.ttf", 18), rec.ffmpeg)
                        if ok else (None, []))
        if not ok:
            print(f"Recording failed: {rec.error}")
        if board is not None:
            self.board, self.tiles = board, tiles
            self.recording = dict(file=str(rec.video), frames=rec.frames, seconds=rec.seconds())
            self.strokes, self.back, self.fwd = [], [], []  # (lines drawn on the screenshot do not fit the storyboard)
        self.win.deiconify()
        self.relayout()
        self.win.update_idletasks()
        force_foreground(self.hwnd)
        self.entry.focus_force()
        if board is not None:
            self.say(f"Recorded {rec.seconds():.1f} s. Click a frame to give it its own marks and note; "
                     f"the video goes along.", good=True)
        else:
            self.say("The recording did not work (see snapnote.log). Your screenshot is still here.")

    def keep_draft(self):
        """Closed without sending (Esc, [x], a click outside): a typed note still goes into History."""
        note = self.full_note() if hasattr(self, "entry") else ""
        if not note or self.closed or (self.app.tutorial and self.app.tutorial.touring):
            return
        try:
            self._store()
            rule, _ = self.target()
            self.app.save_shot([self.att_image(a) for a in self.atts], note, rule["name"] if rule else "?", sent=False)
            trace("draft: closed without sending; kept in History as not sent")
        except Exception:
            traceback.print_exc()

    def copy_key(self, e):
        """Ctrl+C: with text selected in a box it copies that text, as everywhere. Otherwise: the picture, and the bar closes."""
        w = e.widget
        try:
            selected = (isinstance(w, tk.Text) and w.tag_ranges("sel")) or (isinstance(w, tk.Entry) and w.selection_present())
        except tk.TclError:
            selected = False
        if selected:
            return None
        self.copy_and_close(link=bool(e.state & 0x1))  # (Shift too: Ctrl+Shift+C)
        return "break"

    def copy_and_close(self, link=False):
        """The picture you see, with your marks, on the clipboard; everything goes away, you are back where you were.
        A typed note is kept in History, like any note you close.
        It pastes as a picture, and as a file on the desktop or in a folder. link (Ctrl+Shift+C): its address instead, which
        opens it in a browser tab. Not both at once: a chat would paste the address as text (2026-12-28)."""
        if self.closed or self.rec_active or self.adding:
            return
        if self.loaded is not None:
            image = self.loaded_image
        elif 0 <= self.active < len(self.atts):
            self._store()
            image = self.att_image(self.atts[self.active])
        else:
            self.say("There is no picture to copy.")
            return
        try:
            file = self.app.copied_file(image)
        except OSError as e:  # (disk full or folder gone: the picture itself can still be copied)
            trace(f"copy: no file made: {e}")
            file = None
        if link and file is None:
            self.say("The picture could not be saved, so there is no link to copy.")
            return
        try:
            if link:
                clipboard_set_text(self.app.owner, file.as_uri())
            else:
                clipboard_set_image(self.app.owner, image, file)
        except RuntimeError:  # another program is using the clipboard
            self.say("Windows' clipboard is busy. Press Ctrl+C again.")
            return
        trace(f"copy: {'link' if link else 'picture'} on the clipboard ({image.size[0]}x{image.size[1]}); bar closed")
        self.cancel()
        self.app.toast("Link copied. Paste it in your browser's address bar." if link else
                       "Picture copied. Paste it anywhere with Ctrl+V.")

    def cancel(self):
        self.keep_draft()
        # Hand focus back to where you were before closing, so Windows does not pick
        # some other window (whatever happened to be behind the overlay).
        prev = self.prev_fg
        if prev and prev != self.hwnd and user32.IsWindow(prev):
            if user32.GetForegroundWindow() == self.hwnd:
                user32.SetForegroundWindow(prev)
        self.close()
        self.app.capture = None

    def close(self):
        if self.closed:
            return
        self.closed = True
        self._end_picking()
        self._stop_timer()
        self._close_freeze()
        self.stop_dictating()
        if self.recorder is not None:  # closing mid-recording (e.g. a new capture started)
            self.recorder.stop_flag.set()
            self.recorder = None
        for win in self.rec_windows:
            try:
                win.destroy()
            except tk.TclError:
                pass
        winmm.timeEndPeriod(1)
        for win in (self.drag_layer, self.win):
            try:
                if win is not None:
                    win.destroy()
            except tk.TclError:
                pass


# ---------------------------------------------------------------- history window

def dark_title_bar(hwnd, dark):
    """Windows 11 draws the title bar dark when the app asks for it (matches dark mode)."""
    value = ctypes.c_int(1 if dark else 0)
    ctypes.windll.dwmapi.DwmSetWindowAttribute(wt.HWND(hwnd), 20, ctypes.byref(value), ctypes.sizeof(value))


def _window_color(hwnd, attribute, color):
    value = ctypes.c_int(int(color[1:3], 16) | int(color[3:5], 16) << 8 | int(color[5:7], 16) << 16)
    ctypes.windll.dwmapi.DwmSetWindowAttribute(wt.HWND(hwnd), attribute, ctypes.byref(value), ctypes.sizeof(value))


def soft_window(hwnd, th):
    """Round corners and a thin edge in SnapNote's colors, also on a window without a title bar."""
    value = ctypes.c_int(2)  # round
    ctypes.windll.dwmapi.DwmSetWindowAttribute(wt.HWND(hwnd), 33, ctypes.byref(value), ctypes.sizeof(value))
    _window_color(hwnd, 34, th["stroke"])


class _ThemeOptions(ctypes.Structure):
    _fields_ = [("flags", wt.DWORD), ("mask", wt.DWORD)]


def seamless_title_bar(hwnd, th):
    """The title bar takes the window's own color and shows no icon or text: only the three buttons stay.
    You still get everything a real window does (drag, snap, resize, shadow, moving between screens)."""
    dark_title_bar(hwnd, not th["light"])
    _window_color(hwnd, 35, th["layer"])  # the bar
    _window_color(hwnd, 34, th["layer"])  # the edge
    opts = _ThemeOptions(3, 3)  # no caption, no icon
    ctypes.windll.uxtheme.SetWindowThemeAttribute(wt.HWND(hwnd), 1, ctypes.byref(opts), ctypes.sizeof(opts))


CHAT_LINKS = {"Claude": "claude://claude.ai/epitaxy/{}",  # opens one specific chat in that app
              "Codex": "codex://threads/{}"}
CHATS_SHOWN = 6  # recent chats listed per app
CHAT_ROWS = 7  # rows the panel shows at a time (scroll or type for the rest)
STATE_PATH = DATA / "snapnote-state.json"  # remembers the chat you picked last, per app


_chat_files = {}  # file -> (changed time, contents): unchanged chat files are not read again


def claude_chats():
    """Your Claude chats, read from the Claude app's own files (title, project, when you last used it)."""
    local, roaming = Path(os.environ.get("LOCALAPPDATA", "")), Path(os.environ.get("APPDATA", ""))
    out = []
    for f in [*local.glob("Claude-Data/*/claude-code-sessions/*/*/local_*.json"),
              *roaming.glob("Claude/claude-code-sessions/*/*/local_*.json")]:  # (where it is depends on how Claude was installed)
        try:
            changed = f.stat().st_mtime
            known = _chat_files.get(f)
            if known and known[0] == changed:
                j = known[1]
            else:
                j = json.loads(f.read_text(encoding="utf-8"))
                _chat_files[f] = (changed, j)
        except (OSError, ValueError):
            continue
        if j.get("isArchived") or not j.get("sessionId"):
            continue
        project = Path(j.get("cwd") or "").name
        out.append(dict(id=j["sessionId"], title=j.get("title") or "Untitled chat",
                        project="No folder" if project.startswith("scratch-") else project,
                        seen=max(j.get("lastFocusedAt") or 0, j.get("lastActivityAt") or 0) / 1000,
                        cli=j.get("cliSessionId"), opened=(j.get("lastFocusedAt") or 0) / 1000, typed=(j.get("latestUserFrameAt") or 0) / 1000,
                        active=(j.get("lastActivityAt") or 0) / 1000,
                        pinned=bool(j.get("isStarred"))))
    out.sort(key=lambda c: -c["seen"])
    return out


def codex_chats():
    """Your Codex chats, read from Codex's own chat list (name, last update)."""
    index = Path(os.path.expanduser("~")) / ".codex" / "session_index.jsonl"
    latest = {}
    try:
        lines = index.read_text(encoding="utf-8").splitlines()
    except OSError:
        return []
    for line in lines:  # a chat appears again each time it is renamed or updated: keep the last
        try:
            j = json.loads(line)
        except ValueError:
            continue
        if j.get("id"):
            latest[j["id"]] = j
    out = []
    for j in latest.values():
        try:
            seen = datetime.strptime(j.get("updated_at", "")[:19], "%Y-%m-%dT%H:%M:%S").replace(
                tzinfo=timezone.utc).timestamp()
        except ValueError:
            seen = 0
        out.append(dict(id=j["id"], title=j.get("thread_name") or "Untitled chat", project="", seen=seen,
                        pinned=False))
    out.sort(key=lambda c: -c["seen"])
    return out


BROWSER_EXES = {"firefox.exe": "Firefox", "chrome.exe": "Chrome", "msedge.exe": "Edge", "brave.exe": "Brave",
                "opera.exe": "Opera", "vivaldi.exe": "Vivaldi", "duckduckgo.exe": "DuckDuckGo"}


CHAT_APP_EXES = {"discord.exe": "Discord", "discordptb.exe": "Discord PTB", "discordcanary.exe": "Discord Canary",
                 "whatsapp.exe": "WhatsApp", "whatsapp.root.exe": "WhatsApp", "telegram.exe": "Telegram",
                 "signal.exe": "Signal", "slack.exe": "Slack", "ms-teams.exe": "Teams", "teams.exe": "Teams",
                 "messenger.exe": "Messenger", "element.exe": "Element", "skype.exe": "Skype", "viber.exe": "Viber",
                 "line.exe": "LINE", "wechat.exe": "WeChat", "weixin.exe": "WeChat"}


def windows_of(programs):
    """Open windows (as seen on the taskbar) of the given programs {exe: name}, most recently used first."""
    out = []

    def each(hwnd, _):
        if not user32.IsWindowVisible(hwnd) or user32.GetWindow(hwnd, GW_OWNER) or not user32.GetWindowTextLengthW(hwnd):
            return True
        exe = window_exe_path(hwnd).rsplit("\\", 1)[-1].lower()
        if exe in programs:
            cloaked = ctypes.c_int(0)
            ctypes.windll.dwmapi.DwmGetWindowAttribute(wt.HWND(hwnd), 14, ctypes.byref(cloaked), ctypes.sizeof(cloaked))
            if not cloaked.value:
                title = re.split(r" [-\u2014\u2013] ", window_title(hwnd))[0].strip() or programs[exe]
                out.append(dict(id=str(hwnd), title=title, project=programs[exe], seen=0, opened=0, typed=0,
                                pinned=False, hwnd=hwnd))
        return True

    user32.EnumWindows(WNDENUMPROC(each), 0)  # (Windows lists them in the order you last used them)
    return out


def browser_windows():
    """Your open browser windows (the tab you see in each), for sending to e.g. a ChatGPT chat."""
    return windows_of(BROWSER_EXES)


def chat_app_windows():
    """Open chat apps (Discord, WhatsApp, Telegram, ...): you pick the window, the open chat there gets it."""
    return windows_of(CHAT_APP_EXES)


CHAT_SOURCES = {"Claude": claude_chats, "Codex": codex_chats}
for _exe, _name in BROWSER_EXES.items():  # each browser lists its own windows
    CHAT_SOURCES[_name] = functools.partial(windows_of, {_exe: _name})
PICK_ONLY = set(BROWSER_EXES.values())  # a destination you always pick yourself, never a guess


def installed_packages():
    """Store apps on this PC: {name: install folder}, from the registry (instant)."""
    out = {}
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, r"Software\Classes\Local Settings\Software\Microsoft\Windows"
                                                      r"\CurrentVersion\AppModel\Repository\Packages") as k:
            for i in range(winreg.QueryInfoKey(k)[0]):
                full = winreg.EnumKey(k, i)
                try:
                    with winreg.OpenKey(k, full) as sub:
                        folder = winreg.QueryValueEx(sub, "PackageRootFolder")[0]
                except OSError:
                    continue
                if Path(folder).exists():
                    out[full.split("_")[0]] = folder
    except OSError:
        traceback.print_exc()
    return out


def default_browser():
    """(name, program file) of your default web browser."""
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, r"Software\Microsoft\Windows\Shell\Associations\UrlAssociations"
                                                      r"\https\UserChoice") as k:
            prog = winreg.QueryValueEx(k, "ProgId")[0]
        with winreg.OpenKey(winreg.HKEY_CLASSES_ROOT, prog + r"\shell\open\command") as k:
            command = winreg.QueryValueEx(k, "")[0]
        m = re.match(r'"([^"]+)"|(\S+)', command)
        exe = m.group(1) or m.group(2)
        return BROWSER_EXES.get(Path(exe).name.lower(), Path(exe).stem.title()), exe
    except (OSError, AttributeError):
        return "Browser", None


def registry_value(root, key, name="", view=0):
    try:
        with winreg.OpenKey(root, key, 0, winreg.KEY_READ | view) as k:
            return str(winreg.QueryValueEx(k, name)[0])
    except OSError:
        return ""


def command_program(command):
    """The program file in a start command from the registry, if it is really there; else None."""
    m = re.match(r'\s*"([^"]+)"|\s*(.+?\.exe)', os.path.expandvars(command), re.I)
    path = (m.group(1) or m.group(2)) if m else ""
    return path if path and Path(path).exists() else None


def link_program(scheme):
    """The program that opens this kind of link (claude://, codex://) on this PC, or None."""
    return command_program(registry_value(winreg.HKEY_CLASSES_ROOT, scheme + r"\shell\open\command"))


def installed_browsers(packages):
    """The browsers from BROWSER_EXES that are on this PC, your default one first: [(name, program file)]."""
    default, found = default_browser(), {}

    def add(path):
        name = BROWSER_EXES.get(Path(path).name.lower()) if path else None
        if name:
            found.setdefault(name, path)
    if default[1] and Path(default[1]).exists():
        add(default[1])
    for root in (winreg.HKEY_CURRENT_USER, winreg.HKEY_LOCAL_MACHINE):
        for view in (winreg.KEY_WOW64_64KEY, winreg.KEY_WOW64_32KEY):
            for exe in BROWSER_EXES:
                add(command_program(f'"{registry_value(root, APP_PATHS + exe, view=view).strip(chr(34))}"'))
            try:
                with winreg.OpenKey(root, r"Software\Clients\StartMenuInternet", 0, winreg.KEY_READ | view) as k:
                    names = [winreg.EnumKey(k, i) for i in range(winreg.QueryInfoKey(k)[0])]
            except OSError:
                continue
            for n in names:
                add(command_program(registry_value(root, rf"Software\Clients\StartMenuInternet\{n}\shell\open\command", view=view)))
    if "DuckDuckGo.DesktopBrowser" in packages:  # (a Store kind of app: not in the lists above)
        found.setdefault("DuckDuckGo", str(Path(packages["DuckDuckGo.DesktopBrowser"]) / "DuckDuckGo.exe"))
    return list(found.items())


APP_PATHS = "Software\\Microsoft\\Windows\\CurrentVersion\\App Paths\\"


def html_escape(text):
    return text.replace("&", "&amp;").replace('"', "&quot;").replace("<", "&lt;").replace(">", "&gt;")


def post_file(url, field, data, name="snapnote.png"):
    """Upload one picture as a web form would (multipart), with a normal browser name; returns the reply text."""
    b = uuid.uuid4().hex
    body = (f'--{b}\r\nContent-Disposition: form-data; name="{field}"; filename="{name}"\r\n'
            f"Content-Type: image/png\r\n\r\n").encode() + data + f"\r\n--{b}--\r\n".encode()
    req = urllib.request.Request(url, body, {"Content-Type": f"multipart/form-data; boundary={b}", "User-Agent": BROWSER_AGENT})
    return urllib.request.urlopen(req, timeout=30).read().decode("utf-8", "replace")


def build_destinations():
    """The apps in the row: from this fixed list, only what is on this PC (ChatGPT and image search are websites: always)."""
    pk = installed_packages()
    home, roaming = os.environ.get("LOCALAPPDATA", ""), os.environ.get("APPDATA", "")

    def package(name):  # a path inside the app's folder: enough to find its logo
        return str(Path(pk[name]) / "app.exe") if name in pk else None

    def newest(pattern):
        found = sorted(Path(home).glob(pattern))
        return str(found[-1]) if found else None

    claude = package("Claude") or link_program("claude") or newest("AnthropicClaude/claude.exe")
    codex = package("OpenAI.Codex") or link_program("codex")
    out = [dict(name="Claude", kind="links", color="#D97757", app_exe=["claude.exe"], icon_path=claude,
                link="claude://"),
           dict(name="Codex", kind="links", color="#10A37F", app_exe=["chatgpt.exe", "codex.exe"],
                app_path_contains=["OpenAI.Codex", "\\Codex\\"], icon_path=codex, link="codex://"),
           dict(name="ChatGPT", kind="web", color="#10A37F", app_exe=[], icon_path=package("OpenAI.ChatGPT-Desktop"),
                url="https://chatgpt.com/", title_has="ChatGPT"),
           *(dict(name=name, kind="browser", color="#3B82F6", icon_path=path,
                  app_exe=[e for e, n in BROWSER_EXES.items() if n == name]) for name, path in installed_browsers(pk)),
           dict(name="Image search", kind="search", color="#4285F4", app_exe=[], glyph=GLYPH_SEARCH)]
    out = [r for r in out if r["kind"] != "links" or r["icon_path"]]  # no Claude or Codex app here: not in the row
    apps = [dict(name="WhatsApp", kind="whatsapp", color="#25D366", app_exe=["whatsapp.exe", "whatsapp.root.exe"],
                 icon_path=package("5319275A.WhatsAppDesktop"), link="whatsapp://", image_wait=0.7),
            dict(name="Discord", kind="discord", color="#5865F2", app_exe=["discord.exe"],
                 icon_path=newest("Discord/app-*/Discord.exe"), link="discord://", image_wait=0.3),
            dict(name="Telegram", kind="window", color="#2AABEE", app_exe=["telegram.exe"],
                 icon_path=str(Path(roaming) / "Telegram Desktop" / "Telegram.exe"), start=True),
            dict(name="Signal", kind="window", color="#3A76F0", app_exe=["signal.exe"],
                 icon_path=str(Path(home) / "Programs" / "signal-desktop" / "Signal.exe"), start=True),
            dict(name="Slack", kind="window", color="#611F69", app_exe=["slack.exe"],
                 icon_path=newest("slack/app-*/slack.exe"), start=True)]
    for a in apps:  # only what is on this PC
        if a["icon_path"] and (a.get("link") or Path(a["icon_path"]).exists()):
            out.append(a)
    return out


def open_app(rule):
    """Start this app (it comes up by itself; the caller waits for its window)."""
    user32.AllowSetForegroundWindow(0xFFFFFFFF)
    if rule.get("link"):
        os.startfile(rule["link"])
    elif rule.get("start") and rule.get("icon_path"):
        os.startfile(rule["icon_path"])


def process_tree(names):
    """Process ids of these programs plus everything they started (a chat app's inner web view runs apart)."""
    class ENTRY(ctypes.Structure):
        _fields_ = [("dwSize", wt.DWORD), ("cntUsage", wt.DWORD), ("th32ProcessID", wt.DWORD),
                    ("th32DefaultHeapID", ctypes.c_size_t), ("th32ModuleID", wt.DWORD), ("cntThreads", wt.DWORD),
                    ("th32ParentProcessID", wt.DWORD), ("pcPriClassBase", wt.LONG), ("dwFlags", wt.DWORD),
                    ("szExeFile", ctypes.c_wchar * 260)]
    kernel32.CreateToolhelp32Snapshot.restype = wt.HANDLE
    snap = kernel32.CreateToolhelp32Snapshot(2, 0)
    entry, parents, exes = ENTRY(), {}, {}
    entry.dwSize = ctypes.sizeof(ENTRY)
    more = kernel32.Process32FirstW(wt.HANDLE(snap), ctypes.byref(entry))
    while more:
        parents[entry.th32ProcessID] = entry.th32ParentProcessID
        exes[entry.th32ProcessID] = entry.szExeFile.lower()
        more = kernel32.Process32NextW(wt.HANDLE(snap), ctypes.byref(entry))
    kernel32.CloseHandle(wt.HANDLE(snap))
    tree = {pid for pid, exe in exes.items() if exe in names}
    grew = True
    while grew:
        added = {pid for pid, parent in parents.items() if parent in tree and pid not in tree}
        tree |= added
        grew = bool(added)
    return tree


def inner_web_view(names):
    """The window inside a chat app that holds its contents (WhatsApp: a web view, in another process)."""
    tree, found = process_tree(names), []

    def child(hwnd, _):
        pid, cls = wt.DWORD(), ctypes.create_unicode_buffer(64)
        user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        user32.GetClassNameW(hwnd, cls, 64)
        if pid.value in tree and cls.value == "Chrome_RenderWidgetHostHWND":
            found.append(hwnd)
        return True

    def top(hwnd, _):
        user32.EnumChildWindows(hwnd, WNDENUMPROC(child), 0)
        return True
    user32.EnumWindows(WNDENUMPROC(top), 0)
    return found[0] if found else None


WHATSAPP_EXES = {"whatsapp.root.exe", "whatsapp.exe"}
CHAT_TIME = re.compile(r"\s+(\d{1,2}:\d{2}(\s?[ap]\.?m\.?)?|\d{1,2}[/.-]\d{1,2}[/.-]\d{2,4}|yesterday|gisteren|"
                       r"monday|tuesday|wednesday|thursday|friday|saturday|sunday|maandag|dinsdag|woensdag|donderdag|"
                       r"vrijdag|zaterdag|zondag)$", re.I)


def whatsapp_rows(view):
    """What WhatsApp's chat rows say now, as they are (name + time). [] when not ready."""
    answer = prompt_focus.ask(f"wa-rows {view}", timeout=4.0) or ""
    if not answer.startswith("["):
        return []
    try:
        return [str(n) for n in json.loads(answer)]
    except ValueError:
        return []


def clean_chat_name(raw):
    return CHAT_TIME.sub("", " ".join(raw.split())).strip()


def whatsapp_chats():
    """The chats WhatsApp shows now (names only, newest first). [] when it is closed or not ready."""
    view = inner_web_view(WHATSAPP_EXES)
    if not view:
        return []
    seen, out = set(), []
    for raw in whatsapp_rows(view):
        n = clean_chat_name(raw)
        if n and n not in seen:
            seen.add(n)
            out.append(n)
    return out


class Undelivered(Exception):
    """A step of sending did not work. The text says which, in plain words; the bar comes back with everything."""


def discord_chat_of(title):
    """'@name - Discord' -> '@name'; '#channel | Server - Discord' -> '#channel | Server'; else ''."""
    m = re.match(r"(.+?) - Discord$", title or "")
    return m.group(1).strip() if m else ""


def seen_chats(state, app):
    """Chats SnapNote knows of for an app that has no list of its own, as rows (the newest first)."""
    return [dict(id=n, title=n, project="", seen=t, opened=0, typed=0, pinned=False)
            for n, t in state.get("seen_chats", {}).get(app, [])]


def remember_seen(state, app, names):
    """Keep chat names per app (newest first, at most 40); saved only when something changed."""
    now = time.time()
    old = state.setdefault("seen_chats", {}).get(app, [])
    ordered = [[n, now] for n in names] + [e for e in old if e[0] not in names]
    if [e[0] for e in ordered][:40] != [e[0] for e in old][:40]:
        state["seen_chats"][app] = ordered[:40]
        save_state(state)
CHAT_TAIL_BYTES = 600_000  # read only the recent part of each conversation
INDEX_CHATS = 12  # how many recent chats per app SnapNote reads for guessing
STOP_WORDS = set("""the and for that this with you are was but not have has can its into from your they them then than
there what when where which will would should could just like also need needs make made more some any all one two
get got about over only very much does did done been were our out use used using want wants now still here this
that's it's dont don't i'm i've let lets it's yes okay thanks please way thing things""".split())


def note_words(text):
    """Words worth comparing: lower case, no filler words; short words only if they hold a digit (c4)."""
    return [w for w in re.findall(r"[a-z0-9]+", text.lower())
            if w not in STOP_WORDS and (len(w) >= 3 or (len(w) >= 2 and any(ch.isdigit() for ch in w)))]


def _texts(o, out):
    if isinstance(o, dict):
        for k, v in o.items():
            if k == "text" and isinstance(v, str):
                out.append(v)
            elif isinstance(v, (dict, list)):
                _texts(v, out)
    elif isinstance(o, list):
        for v in o:
            _texts(v, out)


def conversation_words(path):
    """Word counts of the recent part of one chat's conversation file."""
    with open(path, "rb") as f:
        f.seek(0, 2)
        size = f.tell()
        f.seek(max(0, size - CHAT_TAIL_BYTES))
        lines = f.read().decode("utf-8", "ignore").splitlines()
    if size > CHAT_TAIL_BYTES:
        lines = lines[1:]  # the first line was cut in half
    texts = []
    for line in lines:
        try:
            _texts(json.loads(line), texts)
        except ValueError:
            continue
    return Counter(note_words(" ".join(texts)))


class ChatIndex:
    """What your recent chats are about (word counts), read in the background and kept between captures."""

    def __init__(self):
        self.words = {}  # chat id -> Counter
        self._files = {}  # chat id -> (path, size) last read
        self._lock = threading.Lock()
        self.busy = False

    @staticmethod
    def find_file(app, chat):
        home = Path(os.path.expanduser("~"))
        if app == "Claude" and chat.get("cli"):
            return next(iter((home / ".claude" / "projects").glob(f"*/{chat['cli']}.jsonl")), None)
        if app == "Codex":
            return next(iter((home / ".codex" / "sessions").glob(f"*/*/*/rollout-*{chat['id']}.jsonl")), None)
        return None

    def refresh(self, chats_by_app):
        def work():
            for app, chats in chats_by_app.items():
                for chat in chats[:INDEX_CHATS]:
                    try:
                        known = self._files.get(chat["id"])
                        path = known[0] if known else self.find_file(app, chat)
                        if not path:
                            continue
                        size = path.stat().st_size
                        if known and known[1] == size:
                            continue  # unchanged since last time
                        counts = conversation_words(path)
                        with self._lock:
                            self.words[chat["id"]] = counts
                            self._files[chat["id"]] = (path, size)
                    except OSError:
                        continue

        def run():
            try:
                work()
            finally:
                self.busy = False

        self.busy = True
        threading.Thread(target=run, daemon=True).start()

    def suggest(self, note, chats):
        """The chat your note is clearly about, or None. First the project (all its chats together,
        its folder name and chat titles), then the chat in that project you opened most recently."""
        query = set(note_words(note))
        if len(query) < 2:
            return None
        groups = {}  # project -> [chats]; chats without a project folder stand alone
        for c in chats:
            real = c.get("project") and c["project"] != "No folder"
            groups.setdefault(c["project"] if real else "chat:" + c["id"], []).append(c)
        stats = []
        with self._lock:
            for key, members in groups.items():
                counts = Counter()
                for c in members:
                    counts.update(self.words.get(c["id"], {}))
                titles = set(w for c in members for w in note_words(c["title"]))
                name = set(note_words(key)) if not key.startswith("chat:") else set()
                stats.append((key, members, counts, titles, name))
        if len(stats) < 2:
            return None
        n = len(stats)
        df = {w: sum(1 for _, _, cnt, ti, nm in stats if cnt.get(w) or w in ti or w in nm) for w in query}
        scored = []
        for key, members, cnt, titles, name in stats:
            named = query & name  # you typed the project's own name (e.g. "garden"): a strong, clear clue
            score, hits = 6.0 * len(named), len(named)
            for w in query - named:
                tf = cnt.get(w, 0)
                bonus = 1.5 if w in titles else 0
                if tf or bonus:
                    # How much this project talks about the word; words every project uses count for little.
                    score += math.log((n + 1) / (df[w] + 0.5)) * (math.log1p(tf) + bonus)
                    hits += 1
            scored.append((score, hits, members))
        scored.sort(key=lambda x: -x[0])
        best, second = scored[0], scored[1][0]
        if best[1] < 2 or best[0] < 2.0 or best[0] < 1.3 * second:
            return None  # no project clearly stands out
        return max(best[2], key=lambda c: c.get("opened") or c["seen"])["id"]


STAYED_S = 90  # "spent time in it": stayed this long in a chat you opened, or typed a message there


def best_chat(app, chats, state):
    """Which chat a new capture goes to: the chat you last sent to with SnapNote, unless you have
    since opened another Claude chat and spent time in it (typed there, or stayed 90 s)."""
    saved = state.get("chats", {}).get(app)
    last = next((c for c in chats if c["id"] == saved), None)
    if app in PICK_ONLY:  # never a guess: only the window you picked yourself (if still open)
        return ("chat", last["id"]) if last else ("pick", None)
    if saved == "":  # you chose "whichever chat is showing"
        return ("show", None)
    if app == "Claude" and chats:  # (Codex does not record when you open a chat)
        sent_at = state.get("sent_at", {}).get(app, 0)
        newest = max(chats, key=lambda c: c["opened"])
        if newest is not last and newest["opened"] > sent_at:
            typed = newest["typed"] > sent_at + 10  # not SnapNote's own paste
            stayed = time.time() - newest["opened"] >= STAYED_S
            if typed or stayed or last is None:
                return ("chat", newest["id"])
    return ("chat", last["id"]) if last else ("show", None)


def remember_chat(state, app, chat_id):
    """Save where you sent (or chose to send), and when: the starting point for best_chat."""
    state.setdefault("chats", {})[app] = chat_id or ""
    state.setdefault("sent_at", {})[app] = time.time()
    state.pop("claude_chat", None)
    save_state(state)

# ---------------------------------------------------------------- Windows helpers that live in PowerShell

# Puts the cursor in Claude's typing box (its accessibility name is "Prompt"), like your own click would.
# Several boxes (split view): the one you typed in last ("ProseMirror-focused").
PROMPT_FOCUS_PS = r"""
[Console]::InputEncoding = New-Object System.Text.UTF8Encoding($false)
[Console]::OutputEncoding = New-Object System.Text.UTF8Encoding($false)
Add-Type -AssemblyName UIAutomationClient, UIAutomationTypes
Add-Type @'
using System; using System.Runtime.InteropServices;
public class SnapMouse {
  [StructLayout(LayoutKind.Sequential)] public struct P { public int X; public int Y; }
  [DllImport("user32.dll")] static extern bool GetCursorPos(out P p);
  [DllImport("user32.dll")] static extern bool SetCursorPos(int x, int y);
  [DllImport("user32.dll")] static extern void mouse_event(uint f, uint x, uint y, uint d, UIntPtr e);
  public static void Click(int x, int y) { P o; GetCursorPos(out o); SetCursorPos(x, y); System.Threading.Thread.Sleep(20);
    mouse_event(2, 0, 0, 0, UIntPtr.Zero); mouse_event(4, 0, 0, 0, UIntPtr.Zero); System.Threading.Thread.Sleep(30); SetCursorPos(o.X, o.Y); }
}
'@
$A = [System.Windows.Automation.AutomationElement]
$Scope = [System.Windows.Automation.TreeScope]
$CT = [System.Windows.Automation.ControlType]
function Rows($view) {  # WhatsApp's chat list: each row, with the name as its first inner item
  $grid = $view.FindFirst($Scope::Descendants, (New-Object System.Windows.Automation.PropertyCondition($A::ControlTypeProperty, $CT::DataGrid)))
  if (-not $grid) { return @() }
  $items = New-Object System.Windows.Automation.PropertyCondition($A::ControlTypeProperty, $CT::DataItem)
  $out = @()
  foreach ($row in $grid.FindAll($Scope::Children, [System.Windows.Automation.Condition]::TrueCondition)) {
    $inner = $row.FindAll($Scope::Descendants, $items)
    if ($inner.Count -ge 2) { $out += ,@($inner[1].Current.Name, $row) }
  }
  return $out
}
function Edits($view) {  # places to type, top to bottom: WhatsApp's search box first, the chat box (when a chat is open) last
  $e = $view.FindAll($Scope::Descendants, (New-Object System.Windows.Automation.PropertyCondition($A::ControlTypeProperty, $CT::Edit)))
  return @($e | Sort-Object { $_.Current.BoundingRectangle.Y })
}
function ClickRow($row) {
  $r = $row.Current.BoundingRectangle
  [SnapMouse]::Click([int]($r.X + $r.Width / 2), [int]($r.Y + $r.Height / 2))
}
$cond = New-Object System.Windows.Automation.AndCondition(
  (New-Object System.Windows.Automation.PropertyCondition($A::ControlTypeProperty, [System.Windows.Automation.ControlType]::Edit)),
  (New-Object System.Windows.Automation.PropertyCondition($A::NameProperty, 'Prompt')))
[Console]::Out.WriteLine('ready'); [Console]::Out.Flush()
while ($true) {
  $line = [Console]::In.ReadLine()
  if ($null -eq $line -or $line -eq 'quit') { break }
  if ($line -eq 'focused') {  # what is in the box that has the keyboard now
    try {
      $e = $A::FocusedElement; $text = $null; $vp = $null; $tp = $null
      if ($e.TryGetCurrentPattern([System.Windows.Automation.ValuePattern]::Pattern, [ref]$vp)) { $text = $vp.Current.Value }
      elseif ($e.TryGetCurrentPattern([System.Windows.Automation.TextPattern]::Pattern, [ref]$tp)) { $text = $tp.DocumentRange.GetText(20000) }
      $answer = if ($null -eq $text) { 'unreadable' } else { 'text ' + ($text -replace '\s+', ' ') }
    } catch { $answer = 'unreadable' }
    [Console]::Out.WriteLine($answer); [Console]::Out.Flush()
    continue
  }
  if ($line.StartsWith('wa-')) {  # WhatsApp, by its inner window: wa-rows / wa-click / wa-first / wa-box / wa-search
    try {
      $cmd, $rest = $line.Split(' ', 2)
      $hwnd, $arg = $rest.Split('|', 2)
      $view = $A::FromHandle([IntPtr][int64]$hwnd)
      $answer = 'none'
      if ($cmd -eq 'wa-rows') {
        $names = @(Rows $view | ForEach-Object { $_[0] })
        $answer = if ($names.Count) { ConvertTo-Json -Compress -InputObject $names } else { '[]' }
      } elseif ($cmd -eq 'wa-click' -or $cmd -eq 'wa-first') {  # exact name / the first row that has this text
        foreach ($pair in (Rows $view)) {
          $name = $pair[0]
          $hit = if ($cmd -eq 'wa-click') { $name -eq $arg } else { $name.ToLower().Contains($arg.ToLower()) }
          if ($hit -and -not $pair[1].Current.IsOffscreen) { ClickRow $pair[1]; $answer = 'clicked'; break }
        }
      } elseif ($cmd -eq 'wa-box') {  # the chat box: the lowest place to type, once a chat is open
        $edits = Edits $view
        if ($edits.Count -ge 2) { $edits[-1].SetFocus(); $answer = "ok $($edits.Count)" }
      } elseif ($cmd -eq 'wa-search') {
        $edits = Edits $view
        if ($edits.Count -ge 1) { $edits[0].SetFocus(); $answer = 'ok' }
      }
    } catch { $answer = 'error ' + $_.Exception.Message }
    [Console]::Out.WriteLine($answer); [Console]::Out.Flush()
    continue
  }
  if ($line.StartsWith('title ')) {  # is this chat the one on screen? (its title as text, not a side-list button)
    try {
      $hwnd, $title = $line.Substring(6).Split('|', 2)
      $w = $A::FromHandle([IntPtr][int64]$hwnd)
      $tc = New-Object System.Windows.Automation.AndCondition(
        (New-Object System.Windows.Automation.PropertyCondition($A::NameProperty, $title)),
        (New-Object System.Windows.Automation.PropertyCondition($A::ControlTypeProperty, [System.Windows.Automation.ControlType]::Text)))
      $answer = if ($w.FindFirst([System.Windows.Automation.TreeScope]::Descendants, $tc)) { 'shown' } else { 'no' }
    } catch { $answer = 'error ' + $_.Exception.Message }
    [Console]::Out.WriteLine($answer); [Console]::Out.Flush()
    continue
  }
  if ($line.StartsWith('read ')) {  # what is in the typing box now (one line)
    try {
      $w = $A::FromHandle([IntPtr][int64]$line.Substring(5))
      $all = $w.FindAll([System.Windows.Automation.TreeScope]::Descendants, $cond)
      $text = ''
      foreach ($e in $all) { $vp = $null; if ($e.TryGetCurrentPattern([System.Windows.Automation.ValuePattern]::Pattern, [ref]$vp)) { $text += ' ' + $vp.Current.Value } }
      $answer = 'text ' + ($text -replace '\s+', ' ')
    } catch { $answer = 'error ' + $_.Exception.Message }
    [Console]::Out.WriteLine($answer); [Console]::Out.Flush()
    continue
  }
  try {
    $w = $A::FromHandle([IntPtr][int64]$line)
    $all = $w.FindAll([System.Windows.Automation.TreeScope]::Descendants, $cond)
    $pick = $null
    foreach ($e in $all) { if ($e.Current.ClassName -match 'ProseMirror-focused') { $pick = $e } }
    if (-not $pick -and $all.Count -gt 0) { $pick = $all[0] }
    if ($pick) { $pick.SetFocus(); $answer = "ok $($all.Count)" } else { $answer = 'none' }
  } catch { $answer = 'error ' + $_.Exception.Message }
  [Console]::Out.WriteLine($answer); [Console]::Out.Flush()
}
"""

class PSHelper:
    """A small PowerShell program that keeps running in the background (no window), so asking it is quick."""

    def __init__(self, name, script, args=()):
        self.name, self.script, self.args = name, script, list(args)
        self.proc, self.lines = None, queue.Queue()
        self.lock = threading.Lock()  # one question at a time (the chat list is read in the background)

    def start(self):
        if self.proc and self.proc.poll() is None:
            return True
        path = Path(tempfile.gettempdir()) / f"snapnote-{self.name}.ps1"
        try:
            path.write_text(self.script, encoding="utf-8-sig")
            self.proc = subprocess.Popen(
                ["powershell.exe", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(path), *self.args],
                stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True,
                encoding="utf-8", errors="replace", creationflags=0x08000000)  # CREATE_NO_WINDOW
        except OSError:
            traceback.print_exc()
            return False
        threading.Thread(target=self._read, args=(self.proc,), daemon=True).start()
        return True

    def _read(self, proc):
        for line in proc.stdout:
            self.lines.put(line.rstrip("\r\n"))

    def ask(self, text, timeout=2.0):
        """Send one line, wait for one answer (None if none came in time)."""
        with self.lock:
            if not self.start():
                return None
            while not self.lines.empty():  # an answer that came too late for an earlier question
                line = self.lines.get_nowait()
                if line != "ready":
                    trace(f"helper: dropped a late answer ({len(line)} characters)")
            try:
                self.proc.stdin.write(text + "\n")
                self.proc.stdin.flush()
            except OSError:
                return None
            end = time.time() + timeout
            while time.time() < end:
                try:
                    line = self.lines.get(timeout=max(0.01, end - time.time()))
                except queue.Empty:
                    break
                if line != "ready":
                    return line
            return None

    def stop(self):
        if self.proc and self.proc.poll() is None:
            self.proc.kill()
        self.proc, self.lines = None, queue.Queue()


prompt_focus = PSHelper("prompt-focus", PROMPT_FOCUS_PS)

WHISPER_DIR = DATA / "whisper"  # whisper.cpp (github.com/ggml-org/whisper.cpp, b5454) + its "small" model
WHISPER_PORT = 8178


def microphones(ffmpeg):
    """The microphones ffmpeg can record from, by the names Windows shows."""
    try:
        r = subprocess.run([ffmpeg, "-hide_banner", "-list_devices", "true", "-f", "dshow", "-i", "dummy"],
                           capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=10,
                           creationflags=0x08000000)
    except (OSError, subprocess.TimeoutExpired):
        return []
    return re.findall(r'"([^"]+)" \(audio\)', r.stderr)


class VoiceRecorder:
    """The microphone while you talk. The sound is read as it comes in: that drives the moving bars, and it goes to Whisper
    piece by piece, at your pauses, so when you stop almost everything is written already (all at once, 75 s of talking
    took 13 s after stopping: log 2026-11-04). Nothing is kept: the sound lives in memory only."""

    FRAME_BYTES = 1600  # 50 ms of sound: 16000 samples a second, 2 bytes each
    MIN_FRAMES, PAUSE_FRAMES, MAX_FRAMES = 80, 7, 400  # a piece: at least 4 s; a pause: 0.35 s; at most 20 s without one

    def __init__(self, ffmpeg, mic, language, words=()):
        self.ffmpeg, self.mic, self.language, self.words = ffmpeg, mic, language, list(words)
        self.pcm, self.levels, self.parts = bytearray(), [], []
        self.proc, self.error, self.trouble = None, None, None
        self.stopping, self.ended, self.finished, self.done_frames = False, False, False, 0

    def start(self):
        threading.Thread(target=self._read, daemon=True).start()
        threading.Thread(target=self._write_down, daemon=True).start()

    def _read(self):
        for buffer_ms in ("100", None):  # a small buffer: the bars follow your voice at once. Some devices refuse it.
            cmd = [self.ffmpeg, "-hide_banner", "-loglevel", "error", "-f", "dshow"]
            cmd += ["-audio_buffer_size", buffer_ms] if buffer_ms else []
            cmd += ["-i", f"audio={self.mic}", "-ac", "1", "-ar", "16000", "-t", "900", "-f", "s16le", "-"]
            self.proc = subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                         creationflags=0x08000000)
            while True:
                data = self.proc.stdout.read(self.FRAME_BYTES)
                if not data:
                    break
                self.add(data)
            if self.levels or self.stopping:
                break
            self.error = (self.proc.stderr.read() or b"").decode("utf-8", "ignore").strip()
        self.ended = True

    def add(self, data):
        """Sound came in: remember it and how loud it was."""
        self.pcm += data
        samples = array.array("h", data[:len(data) // 2 * 2])[::4]
        self.levels.append(math.sqrt(sum(v * v for v in samples) / max(len(samples), 1)) / 32768)

    def stop(self):
        self.stopping = True
        if self.proc is not None and self.proc.poll() is None:
            self.proc.kill()  # at once; what was already heard still comes through

    def next_cut(self):
        """Where the next piece ends: at a pause if there is one; None: not yet."""
        n, a = len(self.levels), self.done_frames
        if self.ended:
            return n if n > a else None
        if n - a < self.MIN_FRAMES:
            return None
        quiet, run = max(0.001, max(self.levels[a:n]) * 0.12), 0
        for i in range(n - 1, a + self.MIN_FRAMES - 1, -1):
            run = run + 1 if self.levels[i] < quiet else 0
            if run >= self.PAUSE_FRAMES:
                return i + run // 2
        if n - a >= self.MAX_FRAMES:  # no pause at all: at the quietest moment of the last two seconds
            return min(range(n - 40, n), key=self.levels.__getitem__) + 1
        return None

    def _write_down(self):
        while True:
            cut = self.next_cut()
            if cut is None:
                if self.ended:
                    break
                time.sleep(0.05)
                continue
            self._write_piece(self.done_frames, cut)
            self.done_frames = cut
        self.finished = True

    def _write_piece(self, a, b):
        if max(self.levels[a:b], default=0) < 0.002:  # silence: Whisper would make up words
            return
        buf = io.BytesIO()
        with wave.open(buf, "wb") as w:
            w.setnchannels(1)
            w.setsampwidth(2)
            w.setframerate(16000)
            w.writeframes(bytes(self.pcm[a * self.FRAME_BYTES:b * self.FRAME_BYTES]))
        try:
            hints = (", ".join(self.words) + ". ") if self.words else ""  # your names first, then what you just said
            text = whisper.transcribe(buf.getvalue(), self.language, prompt=hints + " ".join(self.text().split()[-30:]))
        except Exception as e:  # handed to the bar, which says so
            self.trouble = e
            return
        text = drop_fillers(re.sub(r"\[[A-Za-z_ ]+\]", " ", text))  # (pauses and capitals: on the whole text)
        if text and text.strip(" .!?,").lower() not in INVENTED:  # a piece that is only "Thank you." / "you": not you
            self.parts.append(text)

    def text(self):
        return clean_dictation(" ".join(self.parts))


class Whisper:
    """Speech to text on this PC (nothing leaves it); whisper.cpp's server keeps the model loaded.
    With an NVIDIA graphics card and the graphics-card files in whisper/cuda*: the large-v3-turbo model there (much better
    English; on the processor it is far too slow: 12.7 s for one sentence, measured 2026-11-06). Otherwise the small model
    on the processor (2.5 s for one sentence). The graphics card is freed after 10 minutes without talking (games need it)."""

    cpu_exe = WHISPER_DIR / "bin" / "Release" / "whisper-server.exe"
    cpu_model = WHISPER_DIR / "ggml-small.bin"
    gpu_model = WHISPER_DIR / "turbo" / "ggml-large-v3-turbo-q5_0.bin"
    IDLE = 600

    def __init__(self):
        self.proc, self.name, self.gpu_failed, self.last_used = None, "", False, 0.0

    @staticmethod
    def gpu_exe():
        """The graphics-card server, but only where everything it needs is next to it (the CUDA 11.8 download lacked
        NVIDIA's cublas files, so it quietly ran on the processor: proven 2026-11-06)."""
        for exe in sorted(WHISPER_DIR.glob("cuda*/**/whisper-server.exe"), reverse=True):
            here = exe.parent
            if (here / "ggml-cuda.dll").exists() and any(here.glob("cublas64_*.dll")) and any(here.glob("cublasLt64_*.dll")):
                return exe
        return None

    def engine(self):
        """(where it runs, server, model)."""
        exe = self.gpu_exe()
        if exe and self.gpu_model.exists() and not self.gpu_failed:
            try:
                ctypes.WinDLL("nvcuda.dll")  # (the NVIDIA driver)
                return "graphics card", exe, self.gpu_model
            except OSError:
                pass
        return "processor", self.cpu_exe, self.cpu_model

    def available(self):
        _, exe, model = self.engine()
        return exe.exists() and model.exists()

    def start(self):
        self.last_used = time.time()
        if self.proc and self.proc.poll() is None:
            return
        self.name, exe, model = self.engine()
        threads = max(4, (os.cpu_count() or 8) - 2)
        self.proc = subprocess.Popen(
            [str(exe), "-m", str(model), "--host", "127.0.0.1", "--port", str(WHISPER_PORT), "-t", str(threads), "-nt"],
            cwd=str(exe.parent), stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, creationflags=0x08000000)
        trace(f"dictate: Whisper started on the {self.name} ({model.name})")

    def unload_if_idle(self):
        """Ten minutes without talking: the model leaves memory (and the graphics card); the next talk loads it again."""
        if self.proc and self.proc.poll() is None and time.time() - self.last_used > self.IDLE:
            trace(f"dictate: Whisper unloaded after {self.IDLE // 60} minutes unused (frees the {self.name})")
            self.stop()
            self.gpu_failed = False  # (next time the graphics card gets another chance)

    def transcribe(self, wav, language, wait=30, prompt=""):
        """The words in this sound ('en' is quickest; 'auto' also understands Dutch). prompt: what was said just before,
        so a piece reads on from the last one."""
        self.start()
        self.last_used = time.time()
        b = uuid.uuid4().hex
        body = (f'--{b}\r\nContent-Disposition: form-data; name="file"; filename="voice.wav"\r\n'
                f"Content-Type: audio/wav\r\n\r\n").encode() + wav + (
                f'\r\n--{b}\r\nContent-Disposition: form-data; name="language"\r\n\r\n{language}'
                f'\r\n--{b}\r\nContent-Disposition: form-data; name="prompt"\r\n\r\n{prompt}'
                f'\r\n--{b}\r\nContent-Disposition: form-data; name="response_format"\r\n\r\njson\r\n--{b}--\r\n'
                ).encode()
        end = time.time() + wait
        while True:  # the model may still be loading (about 1.3 s the first time)
            req = urllib.request.Request(f"http://127.0.0.1:{WHISPER_PORT}/inference", body,
                                         {"Content-Type": f"multipart/form-data; boundary={b}"})
            try:
                return json.loads(urllib.request.urlopen(req, timeout=120).read()).get("text", "")
            except (urllib.error.URLError, ConnectionError):
                if self.proc is not None and self.proc.poll() is not None and self.name == "graphics card":
                    trace("dictate: Whisper stopped on the graphics card (busy or full?); the processor takes over")
                    self.gpu_failed, self.proc = True, None
                    self.start()
                    end = time.time() + wait
                if time.time() > end:
                    raise
                time.sleep(0.2)

    def stop(self):
        if self.proc and self.proc.poll() is None:
            self.proc.kill()
        self.proc = None


whisper = Whisper()


def show_claude_chat(chat_id, hwnd, timeout=3.0):
    """Make sure Claude shows this chat: its title is on screen as the chat's heading. Already there: nothing to
    do (no reload). Otherwise open its link and wait only until the title shows (Claude's own "focused" time
    does not change for a link, so waiting for that cost 3 s every send, log 2026-10-31).
    Returns "already", seconds taken, or None if the title did not show in time."""
    title = next((c["title"] for c in claude_chats() if c["id"] == chat_id), None)

    def shown():
        return bool(title and hwnd) and prompt_focus.ask(f"title {hwnd}|{title}", timeout=1.5) == "shown"
    if shown():
        return "already"
    t0 = time.time()
    user32.AllowSetForegroundWindow(0xFFFFFFFF)
    os.startfile(CHAT_LINKS["Claude"].format(chat_id))
    while time.time() - t0 < timeout:
        time.sleep(0.06)
        if shown():
            time.sleep(0.1)  # let it finish drawing the typing box
            return time.time() - t0
    return None


def open_chat(app, chat_id):
    """Ask that app to show this chat, and let it come to the front."""
    user32.AllowSetForegroundWindow(0xFFFFFFFF)
    os.startfile(CHAT_LINKS[app].format(chat_id))
    time.sleep(0.9)  # give the app a moment to switch to that chat


def load_state():
    try:
        return json.loads(STATE_PATH.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def save_state(state):
    try:
        STATE_PATH.write_text(json.dumps(state, indent=1), encoding="utf-8")
    except OSError:
        traceback.print_exc()


def ago(t):
    m = int((time.time() - t) // 60)
    if m < 1:
        return "just now"
    if m < 60:
        return f"{m} min ago"
    if m < 1440:
        return f"{m // 60} h ago"
    return datetime.fromtimestamp(t).strftime("%d %b")


def fit_text(d, text, fnt, max_w):
    """Shorten text with an ellipsis until it fits max_w pixels."""
    if d.textlength(text, font=fnt) <= max_w:
        return text
    lo, hi = 0, len(text)  # find the longest start that still fits, halving the search each time
    while lo < hi:
        mid = (lo + hi + 1) // 2
        if d.textlength(text[:mid] + "…", font=fnt) <= max_w:
            lo = mid
        else:
            hi = mid - 1
    return text[:lo].rstrip() + "…"


def wrap_text(d, text, fnt, max_w):
    """A note as lines that fit max_w (a very long word, like a file path, is cut where it must be)."""
    lines = []
    for para in text.split("\n"):
        line = ""
        for word in para.split(" "):
            test = f"{line} {word}" if line else word
            if d.textlength(test, font=fnt) <= max_w:
                line = test
                continue
            if line:
                lines.append(line)
            while d.textlength(word, font=fnt) > max_w and len(word) > 1:
                lo, hi = 1, len(word) - 1
                while lo < hi:
                    mid = (lo + hi + 1) // 2
                    if d.textlength(word[:mid], font=fnt) <= max_w:
                        lo = mid
                    else:
                        hi = mid - 1
                lines.append(word[:lo])
                word = word[lo:]
            line = word
        lines.append(line)
    return lines


COMMON_CAPS = set("""I A An The This That These Those It Its And But So Or If When Where What Why How Who Also Then There Here
They We You He She My Your Our Their Can Could Would Should Will Just Now Not No Yes Ok Okay Maybe Please Thanks Thank Let Make
Do Does Did Is Are Was Were Be Been Have Has Had For From With Without In On At To Of By As Into Over Under After Before
Because While Only Still Even More Most Some Any All Every Each One Two Three First Next Last New Old Chat Note Picture""".split())


def voice_words(texts, limit=30):
    """Names you use in your notes and chat titles (written with a capital, and seldom without), so Whisper spells them
    your way: SnapNote, not Snap Note. It cannot be trained, but it does take hints."""
    caps, lower = Counter(), Counter()
    for text in texts:
        for w in re.findall(r"[A-Za-z][A-Za-z0-9+]*", text or ""):
            (caps if w[0].isupper() else lower)[w if w[0].isupper() else w.lower()] += 1
    found = [w for w, n in caps.most_common() if n >= 2 and len(w) > 1 and w not in COMMON_CAPS and lower[w.lower()] * 3 <= n]
    words = ["SnapNote", "Claude", "Codex", "AI"]  # (AI came out as "the eye")
    return words + [w for w in found if w not in words][:limit - len(words)]


INVENTED = {"you", "bye", "bye bye", "thanks for watching", "thank you for watching"}  # a whole piece of only this: made up
FILLERS = re.compile(r"(?:,\s*)?(?<![\w'-])(?:[Uu]h+m*|[Uu]m+|[Ee]rm+|[Hh]mm+|[Mm]mm+|[Mm]hm)(?![\w'-]),*")  # (not "mm", "UM")
JOIN_AFTER_PAUSE = {"I", "I'm", "I'll", "I've", "I'd"}
STARTERS = set("Actually Anyway However Well Basically Right Still Even Again Plus Otherwise Besides Instead Meanwhile Next Finally Okay Yeah Sure Wait Look See Like Though Although Afterwards".split())  # (words that open a sentence)


def drop_fillers(text):
    """uh, um, uhm, erm, hmm: out (with the comma that went with them)."""
    return re.sub(r"\s{2,}", " ", FILLERS.sub(" ", " " + text + " ")).strip()


def clean_dictation(text):
    """What Whisper heard, as you meant it (2026-11-09: "a lot of uh recorded, which is not useful"; 153 x "..." and
    34 x uh/um in one note): no "..." at your pauses, no uh/um, no "Thank you." / "You." that Whisper makes up in a silence,
    and capitals where a sentence starts. A real "Thank you" at the very end stays."""
    text = drop_fillers(text.replace("…", "..."))
    # A sentence that is only "You." or "Thank you." with more after it: made up in a pause, not said.
    text = re.sub(r"(?:(?<=[.!?])|^)\s*(?:Thank you|Thanks|You)\.(?=\s+\S)", " ", text)
    plain = {w.lower() for w in re.findall(r"(?<![.!?]\s)(?<!^)\b[a-z][\w']*", text)}  # words you also say mid-sentence

    def pause(m):  # "..." at a pause: a full stop when a new sentence starts, otherwise the words just join
        before, rest = text[:m.start()].rstrip(), text[m.end():].lstrip()
        if not rest:
            return "" if before[-1:] in ".!?" else "."
        word = re.match(r"[\w']+", rest)
        word = word.group(0) if word else ""
        if before[-1:] in ".!?" or not word[:1].isupper() or word in JOIN_AFTER_PAUSE:
            return " "
        common = word.lower() in plain or word in COMMON_CAPS or word in STARTERS
        return ". " if common else " "  # (a name after a pause: "My name is... Sam" stays one sentence)
    text = re.sub(r"(?:\s*\.{2,})+\s*", pause, text)
    text = re.sub(r"\s+([,.!?;:])", r"\1", text)
    text = re.sub(r"([,;:])(?:\s*[,;:])+", r"\1", text)  # ", ," left by removed words
    text = re.sub(r"[,;:]\s*([.!?])", r"\1", text)
    text = re.sub(r"([!?])\s*\.+", r"\1", text)  # no "?." or "!."
    text = re.sub(r"(?<!\.)\.(?:\s*\.)+", ".", text)
    text = re.sub(r"\s{2,}", " ", text).strip(" ,;:")
    text = re.sub(r"^[.!?\s]+", "", text)

    def capital(m):  # a capital where a sentence starts; not after e.g. / i.e. / p.m. / a single letter
        before = m.group(1)
        word_before = re.search(r"(\S+)\s*$", text[:m.start(2)])
        token = word_before.group(1) if word_before else ""
        if before and (re.fullmatch(r"(?:\w\.){2,}", token) or re.fullmatch(r"\w\.", token)):
            return m.group(0)
        return before + m.group(2).upper()
    return re.sub(r"(^|[.!?]\s+)([a-z])", capital, text)


def load_history(folder, limit):
    """Your sends from shots/notes.jsonl, newest first."""
    entries = []
    try:
        with open(folder / "notes.jsonl", encoding="utf-8") as f:
            for line in f:
                try:
                    e = json.loads(line)
                except ValueError:
                    continue
                e["path"] = folder / e.get("file", "")
                entries.append(e)
    except FileNotFoundError:
        pass
    return entries[::-1][:limit]


class History:
    """Every screenshot + note you sent, newest first: browse, search, send again, copy, open.
    Only the rows you can see exist and pictures load in the background, so it opens at once and scrolls smoothly however
    long the list gets. It follows what happens around it: its size, the screen it is on, light or dark, and a new send
    shows up right away. It is a real window (drag, snap, resize) whose title bar blends in."""

    LIMIT = 1000  # newest entries shown; older ones stay in the shots folder
    COLLAPSED_LINES = 3

    def __init__(self, app):
        self.app = app
        self.closed = False
        self.th = th = current_look()
        self.s = self._scale()
        self.win = tk.Toplevel(app.root, bg=th["layer"])
        self.win.withdraw()
        self.win.title("SnapNote history")
        try:
            self.win.iconbitmap(str(ICON_ON))
        except tk.TclError:
            pass
        self.win.protocol("WM_DELETE_WINDOW", self.close)
        self.pics, self.wanted, self.fresh = {}, [], []  # small pictures: ready, asked for, just loaded
        self.opened = set()  # rows showing their whole note
        self.items, self.photos, self.spots = {}, {}, {}  # per visible row: its canvas item, picture, clickable spots
        self.hover = None  # (row, spot)
        self.shown, self.tops, self.heights = [], [], []
        self.search_job = self.say_job = self.glide_job = self.resize_job = None
        self.aim, self.drawn_size = 0, (0, 0)

        self.top = tk.Canvas(self.win, highlightthickness=0, bd=0, bg=th["layer"])
        self.top.pack(fill="x")
        self.query = tk.StringVar()
        self.search = tk.Entry(self.top, textvariable=self.query, relief="flat", bd=0, highlightthickness=0)
        self.search_hint = tk.Label(self.search, text="Search notes", bd=0, padx=0, pady=0, cursor="xterm")
        self.search_hint.bind("<Button-1>", lambda e: self.search.focus_set())
        self.query.trace_add("write", lambda *a: self.search_soon())
        body = tk.Frame(self.win, bg=th["layer"])
        body.pack(fill="both", expand=True)
        self.body = body
        self.view = tk.Canvas(body, bg=th["layer"], highlightthickness=0, bd=0, yscrollincrement=1,
                              yscrollcommand=self._scrolled)
        self.bar = tk.Canvas(body, bg=th["layer"], highlightthickness=0, bd=0, cursor="arrow")
        self.bar.pack(side="right", fill="y")
        self.view.pack(side="left", fill="both", expand=True)
        self.bar_thumb = self.bar.create_line(0, 0, 0, 0, capstyle="round", fill=th["stroke"], state="hidden")

        self.view.bind("<Motion>", self._mouse_move)
        self.view.bind("<Leave>", lambda e: self._set_hover(None))
        self.view.bind("<Button-1>", self._click)
        self.bar.bind("<Button-1>", self._bar_drag)
        self.bar.bind("<B1-Motion>", self._bar_drag)
        self.win.bind("<MouseWheel>", lambda e: self._scroll_by(-e.delta / 120 * 150 * self.s))
        self.win.bind("<Down>", lambda e: self._scroll_by(150 * self.s))
        self.win.bind("<Up>", lambda e: self._scroll_by(-150 * self.s))
        self.win.bind("<Next>", lambda e: self._scroll_by(self._view_h() * 0.9))
        self.win.bind("<Prior>", lambda e: self._scroll_by(-self._view_h() * 0.9))
        self.win.bind("<Escape>", self._escape)
        self.win.bind("<Control-f>", lambda e: self.search.focus_set())
        self.win.bind("<Configure>", self._window_changed)
        self.win.bind("<FocusIn>", self._look_changed)

        self._place_window()
        self._style()
        self.entries = self.load()
        self.fill()
        threading.Thread(target=self._load_pictures, daemon=True).start()
        self.win.after(50, self._pick_up_pictures)
        self.win.deiconify()
        self.win.lift()
        self.win.update_idletasks()
        seamless_title_bar(root_hwnd(self.win), th)
        force_foreground(root_hwnd(self.win))
        self.search.focus_set()

    # --- the window and what is around it

    @staticmethod
    def _cursor():
        pt = wt.POINT()
        user32.GetCursorPos(ctypes.byref(pt))
        return pt.x, pt.y

    def _scale(self, x=None, y=None):
        at = self._cursor() if x is None else (x, y)
        return monitor_scale(*at) * 1.2  # (text and buttons should not be small)

    def _place_window(self):
        """Centered on the screen with your mouse, at the size you last gave it."""
        x, y = self._cursor()
        wl, wt_, wr, wb = work_area(x, y)
        w, h = self.app.state.get("history_size") or (round(760 * self.s), round(640 * self.s))
        self.w, self.h = min(w, wr - wl - 40), min(h, wb - wt_ - 40)
        self.win.geometry(f"{self.w}x{self.h}+{wl + (wr - wl - self.w) // 2}+{wt_ + (wb - wt_ - self.h) // 2}")
        self.win.minsize(round(520 * self.s), round(340 * self.s))

    def _window_changed(self, e):
        if e.widget is self.win and (e.width, e.height) != (self.w, self.h):
            self.w, self.h = e.width, e.height
        if e.widget is self.win and not self.resize_job:
            self.resize_job = self.win.after(40, self._fit)

    def _fit(self):
        """After a resize or a move: same width and screen scale? Then nothing needs redrawing."""
        self.resize_job = None
        if self.closed:
            return
        x, y = self.win.winfo_rootx() + self.w // 2, self.win.winfo_rooty() + self.h // 2
        scale = self._scale(x, y)
        if scale != self.s:  # moved to a screen with another Windows zoom
            self.s = scale
            self.pics.clear()
            self._style()
        self._layout()

    def _look_changed(self, e=None):
        if current_look() != self.th:  # Windows switched between light and dark while this was open
            self.restyle()

    def restyle(self):
        """New colors, right away."""
        self.th = current_look()
        self._style()
        seamless_title_bar(root_hwnd(self.win), self.th)
        self._layout()

    def _style(self):
        th, s = self.th, self.s
        for w in (self.win, self.top, self.body, self.view, self.bar):
            w.configure(bg=th["layer"])
        self.top_h, self.gap = round(82 * s), round(10 * s)
        self.row_h = round(152 * s) + self.gap
        self.top.configure(height=self.top_h)
        self.bar.configure(width=round(14 * s))
        self.bar.itemconfigure(self.bar_thumb, width=round(5 * s), fill=th["stroke"])
        f = ("Segoe UI Variable Text", -round(14 * s))
        self.search.configure(bg=th["chip"], fg=th["text"], insertbackground=th["text"], font=f)
        self.search_hint.configure(bg=th["chip"], fg=th["muted"], font=f)
        self.fonts = dict(note=font("SegUIVar.ttf", 15 * s), meta=font("SegUIVar.ttf", 12.5 * s),
                          button=font("seguisb.ttf", 12.5 * s), tag=font("seguisb.ttf", 11 * s))
        self._draw_top()

    def _draw_top(self):
        """The header: title, what is going on, the search pill."""
        s, th, c = self.s, self.th, self.top
        c.delete("all")
        w = max(self.w, c.winfo_width() if c.winfo_width() > 1 else 0)
        x = round(22 * s)
        c.create_text(x, round(8 * s), text="History", anchor="nw", fill=th["text"],
                      font=("Segoe UI Variable Display Semibold", -round(24 * s)))
        self.status = c.create_text(x + 1, round(46 * s), text=getattr(self, "status_text", ""), anchor="nw", fill=th["muted"],
                                    font=("Segoe UI Variable Text", -round(12.5 * s)), width=w - 340 * s)
        pw, ph = round(260 * s), round(36 * s)
        px, py = w - pw - round(22 * s), round(14 * s)
        pill = Image.new("RGBA", (pw, ph), th["layer"])
        pill.paste(Image.new("RGB", (pw, ph), th["chip"]), (0, 0), round_mask((pw, ph), ph // 2))
        ImageDraw.Draw(pill).text((round(18 * s), ph / 2), GLYPH_SEARCH, font=font("SegoeIcons.ttf", 12.5 * s),
                                  fill=th["muted"], anchor="mm")
        self.pill_photo = ImageTk.PhotoImage(pill)
        c.create_image(px, py, anchor="nw", image=self.pill_photo)
        c.create_window(px + round(34 * s), py + ph // 2, anchor="w", window=self.search, width=pw - round(48 * s),
                        height=round(24 * s))
        self.drawn_size = (w, self.s)
        self.search_hint.place(x=0, rely=0.5, anchor="w") if not self.query.get() else self.search_hint.place_forget()

    def close(self):
        self.closed = True
        try:
            if self.win.winfo_width() > 1:
                self.app.state["history_size"] = [self.win.winfo_width(), self.win.winfo_height()]
                save_state(self.app.state)
        except tk.TclError:
            pass
        self.app.history = None
        self.win.destroy()

    def _escape(self, e=None):
        if self.query.get():  # Esc first clears the search, then closes
            self.query.set("")
        else:
            self.close()

    # --- the list

    def load(self):
        return load_history(self.app.shots_folder(), self.LIMIT)

    def reload(self):
        """A new send: it shows at the top right away; you stay where you were."""
        self.entries = self.load()
        self.fill(keep_place=True)

    def search_soon(self):
        """Search once you pause typing, not on every letter."""
        if self.search_job:
            self.win.after_cancel(self.search_job)
        self.search_job = self.win.after(70, self.fill)

    def fill(self, keep_place=False):
        self.search_job = None
        q = self.query.get().strip().lower()
        if q:
            self.search_hint.place_forget()
        else:
            self.search_hint.place(x=0, rely=0.5, anchor="w")
        self.shown = [e for e in self.entries if not q or q in e.get("note", "").lower()
                      or q in e.get("to", "").lower() or q in (e.get("chat_title") or "").lower()]
        self._summary(q)
        self.hover = None
        self._layout(keep_place)

    def _summary(self, q=""):
        if not self.entries:
            text = f"Nothing yet. {self.app.hold_name}+drag over the screen to make your first one."
        elif q:
            text = f"{len(self.shown)} of {len(self.entries)} found"
        else:
            text = f"{len(self.entries)} kept, newest first. Everything stays in the screenshots folder."
        self._status(text, self.th["muted"])

    def say(self, text):
        """A short message in the header; after a moment it shows the count again."""
        self._status(text, self.th["accent"])
        if self.say_job:
            self.win.after_cancel(self.say_job)
        self.say_job = self.win.after(5000, lambda: self._summary(self.query.get().strip().lower()))

    def _status(self, text, color):
        self.status_text = text
        self.top.itemconfigure(self.status, text=text, fill=color)

    def _row_w(self):
        w = self.view.winfo_width()
        return (w if w > 1 else self.w - round(14 * self.s)) - round(22 * self.s) - round(6 * self.s)

    def _view_h(self):
        h = self.view.winfo_height()
        return h if h > 1 else self.h - self.top_h

    def _layout(self, keep_place=False):
        """Where every row goes (just numbers: rows are only drawn once you can see them)."""
        before = self.view.canvasy(0) if keep_place else 0
        for item in self.items.values():
            self.view.delete(item)
        self.items.clear(), self.photos.clear(), self.spots.clear()
        self.view.delete("empty")
        w = self.view.winfo_width() if self.view.winfo_width() > 1 else self.w
        if (w, self.s) != self.drawn_size:
            self._draw_top()
        self.heights = [self._open_height(e) if id(e) in self.opened else self.row_h for e in self.shown]
        self.tops, y = [], round(4 * self.s)
        for h in self.heights:
            self.tops.append(y)
            y += h
        self.total = y + round(10 * self.s)
        self.view.configure(scrollregion=(0, 0, self._row_w(), self.total))
        self._go_to(before)
        self.aim = self.view.canvasy(0)
        self._sync()

    def _go_to(self, y):
        self.view.yview_moveto(max(0, y) / max(self.total, 1))

    def _sync(self):
        """Draw the rows you can see (and a few around them); forget the others."""
        if self.closed or not self.shown:
            return
        top = self.view.canvasy(0)
        low = bisect.bisect_right(self.tops, top - 200 * self.s) - 1
        high = bisect.bisect_left(self.tops, top + self._view_h() + 200 * self.s)
        keep = set(range(max(low, 0), min(high, len(self.shown))))
        for i in [i for i in self.items if i not in keep]:
            self.view.delete(self.items.pop(i))
            self.photos.pop(i, None)
            self.spots.pop(i, None)
        for i in sorted(keep):
            if i not in self.items:
                self._draw_row(i)

    def _draw_row(self, i):
        self.photos[i] = ImageTk.PhotoImage(self._paint(i))
        if i in self.items:
            self.view.itemconfigure(self.items[i], image=self.photos[i])
        else:
            self.items[i] = self.view.create_image(round(22 * self.s), self.tops[i], anchor="nw", image=self.photos[i])

    # --- one row

    def _picture(self, e):
        """The small picture of this row: ready, or asked for (the row redraws when it arrives). False: still loading."""
        key = str(e["path"])
        if key in self.pics:
            return self.pics[key]
        if key not in self.wanted:
            self.wanted.append(key)
        return False

    def _load_pictures(self):
        """In the background, so nothing waits for the disk: the newest request first (what you scrolled to last)."""
        while not self.closed:
            try:
                key = self.wanted[-1]
            except IndexError:
                time.sleep(0.03)
                continue
            size = (round(190 * self.s), round(124 * self.s))
            try:
                im = Image.open(key).convert("RGB")
                im.thumbnail(size, Image.LANCZOS)
            except OSError:
                im = None
            self.pics[key] = im
            self.fresh.append(key)
            if key in self.wanted:
                self.wanted.remove(key)

    def _pick_up_pictures(self):
        if self.closed:
            return
        if self.fresh:
            arrived, self.fresh = set(self.fresh), []
            for i in list(self.items):
                if str(self.shown[i]["path"]) in arrived:
                    self._draw_row(i)
        self.win.after(50, self._pick_up_pictures)

    def _note_lines(self, e):
        text = e.get("note") or ""
        d = ImageDraw.Draw(Image.new("L", (1, 1)))
        pad, tw = 14 * self.s, 190 * self.s
        return wrap_text(d, text, self.fonts["note"], self._row_w() - pad - tw - 16 * self.s - pad)

    def _open_height(self, e):
        n = len(self._note_lines(e))
        return max(self.row_h, round((14 + 24 + n * 21 + 8 + 30 + 14) * self.s) + self.gap)

    def _paint(self, i):
        """One row as a single picture: soft card, small picture, when and where to, the note, its buttons."""
        e = self.shown[i]
        s, th, fonts = self.s, self.th, self.fonts
        w, h = self._row_w(), self.heights[i] - self.gap
        row_hot = self.hover is not None and self.hover[0] == i
        hot = self.hover[1] if row_hot else None
        img = Image.new("RGBA", (w, h), th["layer"])

        def soft(box, radius, color):
            size = (round(box[2] - box[0]), round(box[3] - box[1]))
            img.paste(Image.new("RGB", size, color), (round(box[0]), round(box[1])), round_mask(size, round(radius)))

        soft((0, 0, w, h), 16 * s, th["hover"] if row_hot else th["raised"])
        d = ImageDraw.Draw(img)
        pad, tw, tht = 14 * s, 190 * s, 124 * s
        spots = []
        # the picture
        box = (pad, pad, pad + tw, pad + tht)
        soft(box, 10 * s, th["chip"])
        pic = self._picture(e)
        if pic:
            at = (round(pad + (tw - pic.width) / 2), round(pad + (tht - pic.height) / 2))
            img.paste(pic, at, round_mask(pic.size, min(round(10 * s), pic.height // 2)))
            spots.append((box, "open"))
            count = len(e.get("files") or [])
            if count > 1:  # more than one picture in this message
                tag = (box[2] - 34 * s, box[3] - 26 * s, box[2] - 6 * s, box[3] - 6 * s)
                soft(tag, 10 * s, "#000000")
                d.text(((tag[0] + tag[2]) / 2, (tag[1] + tag[3]) / 2), f"+{count - 1}", font=fonts["tag"], fill="white", anchor="mm")
        elif pic is None:
            d.text(((box[0] + box[2]) / 2, (box[1] + box[3]) / 2), "picture missing", font=fonts["meta"], fill=th["muted"],
                   anchor="mm")
        # when and where to
        x, y = box[2] + 16 * s, pad + 1 * s
        right = w - pad
        if e.get("sent") is False:  # closed before sending: say so, plainly
            tw_ = d.textlength("NOT SENT", font=fonts["tag"]) + 16 * s
            soft((x, y, x + tw_, y + 19 * s), 9 * s, th["accent"])
            d.text((x + tw_ / 2, y + 9.5 * s), "NOT SENT", font=fonts["tag"], fill=th["on_accent"], anchor="mm")
            x_meta = x + tw_ + 8 * s
        else:
            x_meta = x
        when = e.get("time", "")
        try:
            when = datetime.strptime(when, "%Y-%m-%d_%H-%M-%S").strftime("%d %b %Y, %H:%M")
        except ValueError:
            pass
        extra = "  ·  video" if e.get("recording") else ""
        d.text((x_meta, y + 9.5 * s), fit_text(d, f"{when}  ·  to {e.get('chat_title') or e.get('to', '?')}{extra}", fonts["meta"],
                                               right - x_meta), font=fonts["meta"], fill=th["muted"], anchor="lm")
        # the note
        lines = self._note_lines(e)
        is_open = id(e) in self.opened
        cut = not is_open and len(lines) > self.COLLAPSED_LINES
        y = pad + 25 * s
        if not lines or lines == [""]:
            d.text((x, y), "(no note)", font=fonts["note"], fill=th["muted"], anchor="lt")
        for n, line in enumerate(lines[:self.COLLAPSED_LINES] if cut else lines):
            line = fit_text(d, line + "…", fonts["note"], right - x) if cut and n == self.COLLAPSED_LINES - 1 else line
            d.text((x, y + n * 21 * s), line, font=fonts["note"], fill=th["text"], anchor="lt")
        # the buttons
        bh = 30 * s
        y = h - pad - bh
        bx = x
        send_label = "Send" if e.get("sent") is False else "Send again"
        for name, label in [("send", send_label), ("text", "Copy text")] + ([("pic", "Copy picture")] if pic else []):
            bw = d.textlength(label, font=fonts["button"]) + 26 * s
            b = (bx, y, bx + bw, y + bh)
            strong = name == "send" and (row_hot or e.get("sent") is False)
            if strong:
                soft(b, bh / 2, th["accent"])
            elif hot == name or name == "send":
                soft(b, bh / 2, th["chip"])
            d.text(((b[0] + b[2]) / 2, (b[1] + b[3]) / 2), label, font=fonts["button"],
                   fill=th["on_accent"] if strong else th["text"] if hot == name or name == "send" else th["muted"], anchor="mm")
            spots.append((b, name))
            bx += bw + 4 * s
        if cut or is_open:
            label = "Show less" if is_open else "Show all"
            bw = d.textlength(label, font=fonts["button"]) + 22 * s
            b = (right - bw, y, right, y + bh)
            if hot == "more":
                soft(b, bh / 2, th["chip"])
            d.text(((b[0] + b[2]) / 2, (b[1] + b[3]) / 2), label, font=fonts["button"], fill=th["accent"], anchor="mm")
            spots.append((b, "more"))
        self.spots[i] = spots
        return img

    # --- the mouse and scrolling

    def _at(self, e):
        """Which row and which spot of it are under the mouse."""
        y = self.view.canvasy(e.y)
        i = bisect.bisect_right(self.tops, y) - 1
        if i < 0 or i >= len(self.shown) or y > self.tops[i] + self.heights[i] - self.gap:
            return None
        x = self.view.canvasx(e.x) - round(22 * self.s)
        if not 0 <= x <= self._row_w():
            return None
        for (x1, y1, x2, y2), name in self.spots.get(i, []):
            if x1 <= x <= x2 and y1 <= y - self.tops[i] <= y2:
                return i, name
        return i, None

    def _mouse_move(self, e):
        self._set_hover(self._at(e))

    def _set_hover(self, where):
        if where == self.hover:
            return
        old, self.hover = self.hover, where
        self.view.configure(cursor="hand2" if where and where[1] else "")
        for i in {old[0] if old else None, where[0] if where else None}:
            if i is not None and i in self.items:
                self._draw_row(i)

    def _click(self, e):
        where = self._at(e)
        if not where or not where[1]:
            return
        entry = self.shown[where[0]]
        name = where[1]
        if name == "send":
            self.send_again(entry)
        elif name == "text":
            self.copy_text(entry)
        elif name == "pic":
            self.copy_picture(entry)
        elif name == "open":
            self.open_picture(entry)
        elif name == "more":
            self.opened.symmetric_difference_update({id(entry)})
            self._layout(keep_place=True)

    def _scrolled(self, first, last):
        first, last = float(first), float(last)
        if last - first >= 0.999:
            self.bar.itemconfigure(self.bar_thumb, state="hidden")
        else:
            h, x = max(self.bar.winfo_height(), 1), max(self.bar.winfo_width(), 1) / 2
            pad = round(4 * self.s)
            self.bar.coords(self.bar_thumb, x, pad + first * (h - 2 * pad), x, pad + last * (h - 2 * pad))
            self.bar.itemconfigure(self.bar_thumb, state="normal")
        self._sync()

    def _bar_drag(self, e):
        first, last = self.view.yview()
        self.view.yview_moveto(e.y / max(self.bar.winfo_height(), 1) - (last - first) / 2)
        self.aim = self.view.canvasy(0)

    def _scroll_by(self, dy):
        """Soft scrolling: it eases to where you are going."""
        most = max(0, self.total - self._view_h())
        now = self.view.canvasy(0)
        self.aim = clamp((self.aim if self.glide_job else now) + dy, 0, most)
        if not self.glide_job:
            self._glide_step()

    def _glide_step(self):
        self.glide_job = None
        if self.closed:
            return
        now = self.view.canvasy(0)
        left = self.aim - now
        if abs(left) < 1:
            self._go_to(self.aim)
            return
        self._go_to(now + (left * 0.32 if abs(left) > 3 else left))
        self.glide_job = self.win.after(8, self._glide_step)

    # --- what the buttons do

    def copy_text(self, e):
        clipboard_set_text(self.app.owner, e.get("note", ""))
        self.say("Note copied. Paste it with Ctrl+V.")

    def copy_picture(self, e):
        try:
            clipboard_set_image(self.app.owner, Image.open(e["path"]), e["path"])
            self.say("Picture copied. Paste it with Ctrl+V.")
        except OSError:
            self.say("That picture is no longer in the screenshots folder.")

    def open_picture(self, e):
        try:
            os.startfile(e["path"])
        except OSError:
            self.say("That picture is no longer in the screenshots folder.")

    def send_again(self, e):
        """Send this screenshot + note to where it went before, with the same checked steps."""
        choices = self.app.targets.choices(every_app=True)
        to = e.get("to")
        rule, hwnd = next(((r, h) for r, h in choices if r["name"] == to), (None, None))
        kind, value = ("chat", e["chat"]) if e.get("chat") else ("show", None)
        if rule is None and e.get("chat") and str(e["chat"]).isdigit() and user32.IsWindow(int(e["chat"])):
            # an older entry: a chat app's window as it was then
            hwnd = int(e["chat"])
            names = self.app.targets.match(hwnd)
            rule = next((r for r, _ in choices if r["name"] in names), None)
            kind, value = "show", None
        if rule is None:
            self.say("That app or window is gone. Send it from a new snap instead.")
            return
        if rule.get("kind") == "search":
            try:
                picture = Image.open(e["path"]).convert("RGB")
            except OSError:
                self.say("That picture is no longer in the screenshots folder.")
                return
            engine = e.get("chat") if e.get("chat") in SEARCH_ENGINES else "lens"
            self.app.search_by_picture(engine, picture, e.get("note", ""))
            self.say(f"Sending to {SEARCH_ENGINES[engine]['title']}; it opens in your browser.")
            return
        image = []  # every picture of that message, not only the first
        for name in e.get("files") or [e.get("file", "")]:
            try:
                image.append(Image.open(e["path"].parent / name).convert("RGB"))
            except OSError:
                pass
        wait_keys_released([VK_SHIFT, VK_CONTROL, VK_MENU, VK_LWIN, VK_RWIN])
        rec = e.get("recording")
        note = e.get("note", "")
        if rec and rule["name"] in CHAT_LINKS:
            note = f"{note}\n\n{recording_line(rec)}" if note else recording_line(rec)
        result = self.app.deliver(rule, image, note, e["path"], kind=kind, value=value,
                                  attach=(rec or {}).get("file"), hwnd=hwnd)
        label = rule.get("label") or rule["name"]
        self.say(f"Sent to {label}." if result.get("sent") else f"Pasted into {label}: press Enter there." if result["ok"]
                 else f"Not there: {result['why']}.")


# ---------------------------------------------------------------- the first time: how it works

class NotifyIconId(ctypes.Structure):
    _fields_ = [("cbSize", wt.DWORD), ("hWnd", wt.HWND), ("uID", wt.UINT), ("guidItem", GUID)]


def join_boxes(boxes):
    boxes = [b for b in boxes if b[2] > b[0]]
    return (min(b[0] for b in boxes), min(b[1] for b in boxes), max(b[2] for b in boxes), max(b[3] for b in boxes)) if boxes else None


class Tutorial:
    """The first time (2026-12-28): loose text on the screen says how to take a screenshot and stays until you do; you
    can keep using your PC. Then the screen goes dark except for the part being explained, one part at a time, on your
    own real bar. Nothing is sent and nothing goes into History. Again from the menu by the clock."""

    STEPS = [
        ("draw", "Point something out", "Draw on your picture with the pen. The strip above it also has an arrow, a box, text and crop."),
        ("note", "Say what you mean", "Type a short note here. It goes along with your picture."),
        ("chip", "Choose where it goes", "Click here to pick an app or chat. Enter puts your picture and note there. "
                                         "In this tour nothing is really sent."),
        ("more", "When you need more", "From left to right: add another screenshot, a 5 second timer, your recent sends, "
                                       "record a video, and talk instead of type."),
        ("copy", "Or just copy it", "Ctrl+C copies the picture and closes the bar. Paste it in a chat, a document or a folder."),
        ("tray", "SnapNote lives here", "Click the SnapNote icon by the clock for History, Settings and this tour. "
                                        "Don't see it? Click the ^ arrow first."),
    ]

    def __init__(self, app):
        self.app, self.step, self.over = app, -1, False
        self.dark = self.card = self.box = None
        self.text = self._loose_text(f"Hold {app.hold_name} and drag to take a screenshot",
                                     "To skip this, right-click the SnapNote icon by the clock")
        self.job = app.root.after(60, self._tick)

    @property
    def touring(self):  # the screen is dark and a part is being explained
        return self.step >= 0 and not self.over

    def _window(self, extra=0):
        w = tk.Toplevel(self.app.root)
        w.withdraw()
        w.overrideredirect(True)
        w.attributes("-topmost", True)
        w.extra = extra
        return w

    @staticmethod
    def _show(w):
        """On screen without taking your keyboard, and never in a screenshot."""
        before = user32.GetForegroundWindow()
        w.deiconify()
        w.update_idletasks()  # (Tk settles on its final window first)
        hwnd = root_hwnd(w)
        style = user32.GetWindowLongPtrW(hwnd, GWL_EXSTYLE)
        user32.SetWindowLongPtrW(hwnd, GWL_EXSTYLE, style | 0x08000000 | 0x80 | w.extra)
        user32.SetWindowDisplayAffinity(hwnd, WDA_EXCLUDEFROMCAPTURE)
        if before and user32.GetForegroundWindow() == hwnd:
            user32.SetForegroundWindow(before)

    def _loose_text(self, big, small):
        """White letters with a dark edge, no window around them; clicks go straight through."""
        pt = wt.POINT()
        user32.GetCursorPos(ctypes.byref(pt))
        s = monitor_scale(pt.x, pt.y)
        wl, top, wr, _ = work_area(pt.x, pt.y)
        f1, f2 = font("seguisb.ttf", 34 * s), font("seguisb.ttf", 16 * s)
        w, h = round(max(f1.getlength(big), f2.getlength(small)) + 30 * s), round(96 * s)
        img = Image.new("RGB", (w, h), "#010101")
        d = ImageDraw.Draw(img)
        d.text((w / 2, 30 * s), big, font=f1, fill="white", stroke_width=round(3 * s), stroke_fill="#0A0A0A", anchor="mm")
        d.text((w / 2, 72 * s), small, font=f2, fill="#E4E2DA", stroke_width=round(2 * s), stroke_fill="#0A0A0A", anchor="mm")
        win = self._window(0x20)  # (clicks pass through)
        win.attributes("-transparentcolor", "#010101")
        win.photo = ImageTk.PhotoImage(img)
        tk.Label(win, image=win.photo, bg="#010101", bd=0, highlightthickness=0).pack()
        win.geometry(f"{w}x{h}+{round((wl + wr - w) / 2)}+{round(top + 70 * s)}")
        self._show(win)
        return win

    def _tick(self):
        if self.over:
            return
        try:
            c = self.app.capture
            ready = c is not None and not c.closed and c.hit and not c.flying
            if self.step < 0:
                if ready:
                    self._begin(c)
            elif self.STEPS[self.step][0] != "tray" and (c is None or c.closed):  # copied (or closed): on to the last part
                self._go(len(self.STEPS) - 1)
            else:
                self._light(c)
        except Exception:  # the tour must never leave you with a dark screen
            traceback.print_exc()
            self.finish()
            return
        if not self.over:
            self.job = self.app.root.after(60, self._tick)

    def _begin(self, c):
        self.text.destroy()
        self.s, self.theme = c.s, c.theme
        self.vx, self.vy, vw, vh = virtual_screen()
        g = c.geom
        self.area = (g["wl"], g["wt"], g["wr"], g["wb"])
        self.dark = self._window()
        self.dark.geometry(f"{vw}x{vh}+{self.vx}+{self.vy}")
        self.canvas = tk.Canvas(self.dark, width=vw, height=vh, bg="black", highlightthickness=0, bd=0)
        self.canvas.pack()
        self.dark.attributes("-transparentcolor", HOLE)  # (the lit part: you see and click right through it)
        self.dark.attributes("-alpha", 0.66)
        self.card = self._window()
        th, px = self.theme, lambda n: -round(n * self.s)
        self.card.configure(bg=th["raised"])
        body = tk.Frame(self.card, bg=th["raised"], padx=round(20 * self.s), pady=round(16 * self.s))
        body.pack()
        label = lambda parent, size, color, **k: tk.Label(parent, bg=th["raised"], fg=th[color], bd=0, justify="left",  # noqa: E731
                                                          font=("Segoe UI Variable Text", px(size), *k.pop("style", ())), **k)
        self.title = label(body, 19, "text", style=("bold",))
        self.title.pack(anchor="w")
        self.words = label(body, 15, "text", wraplength=round(300 * self.s))
        self.words.pack(anchor="w", pady=(round(6 * self.s), round(14 * self.s)))
        foot = tk.Frame(body, bg=th["raised"])
        foot.pack(fill="x")
        self.count = label(foot, 13, "muted")
        self.count.pack(side="left")
        self.next_button = tk.Label(foot, bg=th["accent"], fg=th["on_accent"], cursor="hand2", padx=round(18 * self.s),
                                    pady=round(6 * self.s), font=("Segoe UI Variable Text", px(15), "bold"))
        self.next_button.pack(side="right")
        self.next_button.bind("<Button-1>", lambda e: self.next())
        self.skip = label(foot, 14, "muted", text="Skip", cursor="hand2", padx=round(16 * self.s))
        self.skip.pack(side="right")
        self.skip.bind("<Button-1>", lambda e: self.finish())
        self._go(0)
        self._show(self.dark)
        self._show(self.card)
        soft_window(root_hwnd(self.card), th)
        c.entry.focus_force()

    def next(self):
        if not self.touring:
            return
        if self.step + 1 >= len(self.STEPS):
            self.finish()
            return
        c = self.app.capture
        if self.STEPS[self.step + 1][0] == "tray" and c is not None:
            c.cancel()  # (the tour's note is not kept: see keep_draft)
        self._go(self.step + 1)

    def _go(self, step):
        self.step, self.box = step, None
        c = self.app.capture
        if c is not None and not c.closed:
            if c.panel:
                c.close_panel()
            c.entry.focus_set()
        name, title, words = self.STEPS[step]
        last = step == len(self.STEPS) - 1
        self.title.configure(text=title)
        self.words.configure(text=words)
        self.count.configure(text=f"{step + 1} of {len(self.STEPS)}")
        self.next_button.configure(text="Done" if last else "Next")
        if last:
            self.skip.pack_forget()
        self._light(c)
        self.dark.lift()
        self.card.lift()

    def _part(self, c):
        """Where the part being explained is now (it can move: the bar grows with your note)."""
        name = self.STEPS[self.step][0]
        if name == "tray":
            return self.app.tray.icon_box(self.vx, self.vy)
        hit = c.hit
        if name == "draw":
            return join_boxes([hit["region"], hit["pen"]] + [b for b, _ in c.tool_hits])
        if name == "note":
            x1, y1, x2, _ = hit["bubble"]
            return (x1, y1, x2, hit["add"][1])
        if name == "chip":
            return join_boxes([hit["chip"], hit["flyout"]] if c.panel == "chats" else [hit["chip"]])
        if name == "more":
            return join_boxes([hit[k] for k in ("add", "timer", "hist", "rec", "mic", "micpick")])
        return hit["copy"] if hit["copy"][2] > hit["copy"][0] else hit["region"]

    def allows(self, c, e):
        """Clicks on the bar during the tour: only what is being explained and cannot send, record or open anything."""
        name = self.STEPS[self.step][0]
        if name == "draw":
            tools = [b for b, _ in c.tool_hits]
            return (c._inside("region", e) or c._inside("pen", e) or c._inside("flyout", e)
                    or any(b[0] <= e.x <= b[2] and b[1] <= e.y <= b[3] for b in tools))
        if name == "chip":
            return c._inside("chip", e) or (c.panel == "chats" and c._inside("flyout", e))
        return name == "copy" and c._inside("copy", e)

    def _light(self, c):
        box = self._part(c)
        key = tuple(round(v) for v in box) if box else ()
        if key == self.box:
            return
        self.box, cv, s = key, self.canvas, self.s
        cv.delete("all")
        if box:
            m = 8 * s
            x1, y1, x2, y2 = key[0] - m, key[1] - m, key[2] + m, key[3] + m
            r = min(16 * s, (x2 - x1) / 2, (y2 - y1) / 2)
            pts = []
            for cx, cy, a in ((x2 - r, y1 + r, -90), (x2 - r, y2 - r, 0), (x1 + r, y2 - r, 90), (x1 + r, y1 + r, 180)):
                pts += [v for k in range(0, 91, 10) for v in (cx + r * math.cos(math.radians(a + k)), cy + r * math.sin(math.radians(a + k)))]
            cv.create_polygon(pts, fill=HOLE, outline=self.theme["accent"], width=max(2, round(3 * s)))
        self._place_card((x1, y1, x2, y2) if box else None)

    def _place_card(self, hole):
        """Next to the lit part, where there is room: below, above, right, left."""
        self.card.update_idletasks()
        w, h, gap = self.card.winfo_reqwidth(), self.card.winfo_reqheight(), 14 * self.s
        al, at, ar, ab = self.area
        fit_x = lambda x: max(al + gap, min(x, ar - gap - w))  # noqa: E731
        fit_y = lambda y: max(at + gap, min(y, ab - gap - h))  # noqa: E731
        if hole is None:
            x, y = ar - gap - w, ab - gap - h
        else:
            x1, y1, x2, y2 = hole
            mx, my = fit_x((x1 + x2 - w) / 2), fit_y((y1 + y2 - h) / 2)
            spots = [(mx, y2 + gap), (mx, y1 - gap - h), (x2 + gap, my), (x1 - gap - w, my)]
            x, y = next(((a, b) for a, b in spots if al <= a and a + w <= ar and at <= b and b + h <= ab),
                        (ar - gap - w, ab - gap - h))
        self.card.geometry(f"+{round(x + self.vx)}+{round(y + self.vy)}")
        self.card.update_idletasks()  # (move it now: lifting it before Tk has moved it cancels the move, proven 2026-12-28)

    def finish(self):
        """Done or skipped: everything of the tour goes, and it does not come back by itself."""
        if self.over:
            return
        c, touring = self.app.capture, self.touring
        if touring and c is not None and not c.closed:
            c.cancel()
        self.over = True
        self.app.root.after_cancel(self.job)
        for w in (self.text, self.dark, self.card):
            if w is not None:
                w.destroy()
        self.app.tutorial = None
        self.app.state["tutorial_done"] = True
        save_state(self.app.state)
        trace("tutorial: finished or skipped")


# ---------------------------------------------------------------- icon next to the clock

WM_APP = 0x8000
WM_TRAY, WM_ALREADY, WM_STOP = WM_APP + 1, WM_APP + 2, WM_APP + 3
WM_RBUTTONUP = 0x205
MF_CHECKED, MF_POPUP = 0x8, 0x10
HOLD_KEYS = [("ctrl+shift", "Ctrl + Shift + drag"), ("ctrl+alt", "Ctrl + Alt + drag")]
# (a fixed language makes Whisper translate the other one into it: Dutch came out as English, 2026-12-29)
DICTATION = [("auto", "Automatic (what you speak)"), ("en", "Always English"), ("nl", "Always Dutch (Nederlands)")]
LOOKS = [("auto", "Follow Windows"), ("dark", "Dark"), ("light", "Light")]
COLORS = [("blue", "Blue"), ("coral", "Coral"), ("green", "Green"), ("violet", "Violet")]
NIM_ADD, NIM_MODIFY, NIM_DELETE = 0, 1, 2
NIF_MESSAGE, NIF_ICON, NIF_TIP, NIF_INFO = 0x1, 0x2, 0x4, 0x10
NIIF_USER, NIIF_LARGE_ICON = 0x4, 0x20
MF_GRAYED, MF_SEPARATOR = 0x1, 0x800
TPM_RIGHTBUTTON, TPM_RETURNCMD = 0x2, 0x100
IMAGE_ICON, LR_LOADFROMFILE = 1, 0x10


def draw_icon(path, color, dot=None):
    """SnapNote's icon: a rounded square with the corners of a selection and a small chat bubble."""
    img = Image.new("RGBA", (256, 256), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    d.rounded_rectangle((8, 8, 248, 248), radius=56, fill=color)
    w, arm = 22, 56
    for cx, cy, dx, dy in ((40, 40, 1, 1), (216, 40, -1, 1), (40, 216, 1, -1), (216, 216, -1, -1)):
        xs, ys = sorted((cx, cx + dx * arm)), sorted((cy, cy + dy * w))
        d.rectangle((xs[0], ys[0], xs[1], ys[1]), fill="white")
        xs, ys = sorted((cx, cx + dx * w)), sorted((cy, cy + dy * arm))
        d.rectangle((xs[0], ys[0], xs[1], ys[1]), fill="white")
    d.rounded_rectangle((82, 88, 174, 152), radius=20, fill="white")
    d.polygon(((100, 148), (128, 148), (96, 178)), fill="white")
    if dot:  # a note is waiting: a bright dot, big enough to see at the size of the icon by the clock
        d.ellipse((132, 0, 256, 124), fill=dot, outline="white", width=12)
    path.parent.mkdir(exist_ok=True)
    img.save(path, sizes=[(s, s) for s in (16, 20, 24, 32, 40, 48, 64, 128, 256)])


def ensure_icons():
    if not ICON_ON.exists():
        draw_icon(ICON_ON, "#2F6FEB")
    if not ICON_PAUSED.exists():
        draw_icon(ICON_PAUSED, "#7A7A7A")
    if not ICON_WAITING.exists():
        draw_icon(ICON_WAITING, "#2F6FEB", dot="#FF8A3D")


class Tray(threading.Thread):
    """The SnapNote icon next to the clock: shows it is on (a dot: a note is waiting). Left click brings a waiting note
    back, or opens the menu; right click always opens the menu, with History, Settings, Pause and Quit."""

    CLASS = "SnapNoteTray"

    def __init__(self, app):
        super().__init__(daemon=True)
        self.app = app
        self.hwnd = None
        self.ready = threading.Event()

    def run(self):
        self._wndproc = WNDPROC(self._proc)  # keep a reference, like the mouse hook
        hinst = kernel32.GetModuleHandleW(None)
        wc = WNDCLASSW(lpfnWndProc=self._wndproc, hInstance=hinst, lpszClassName=self.CLASS)
        user32.RegisterClassW(ctypes.byref(wc))
        self.taskbar_created = user32.RegisterWindowMessageW("TaskbarCreated")  # set before the window gets messages
        self.hwnd = user32.CreateWindowExW(0, self.CLASS, "SnapNote", 0, 0, 0, 0, 0, None, None, hinst, None)
        small, big = user32.GetSystemMetrics(49), user32.GetSystemMetrics(11)
        self.icons = {k: user32.LoadImageW(None, str(p), IMAGE_ICON, small, small, LR_LOADFROMFILE)
                      for k, p in (("on", ICON_ON), ("paused", ICON_PAUSED), ("waiting", ICON_WAITING))}
        self.big_icon = user32.LoadImageW(None, str(ICON_ON), IMAGE_ICON, big, big, LR_LOADFROMFILE)
        added = shell32.Shell_NotifyIconW(NIM_ADD, ctypes.byref(self._data()))
        self.ready.set()
        for _ in range(30):  # started with Windows: the clock area may not be there yet
            if added:
                break
            time.sleep(1)
            added = shell32.Shell_NotifyIconW(NIM_ADD, ctypes.byref(self._data()))
        msg = wt.MSG()
        while user32.GetMessageW(ctypes.byref(msg), None, 0, 0) > 0:
            user32.DispatchMessageW(ctypes.byref(msg))

    def _data(self, flags=NIF_MESSAGE | NIF_ICON | NIF_TIP):
        paused, waiting = self.app.hook.paused, self.app.note_waiting()
        d = NOTIFYICONDATAW(cbSize=ctypes.sizeof(NOTIFYICONDATAW), hWnd=self.hwnd, uID=1, uFlags=flags,
                            uCallbackMessage=WM_TRAY, hIcon=self.icons["waiting" if waiting else "paused" if paused else "on"])
        d.szTip = ("SnapNote: your note is waiting. Click to bring it back." if waiting else
                   "SnapNote: paused" if paused else f"SnapNote: on ({self.app.hold_name} + drag)")
        return d

    def refresh(self):
        """Show the current state on the icon."""
        if self.ready.is_set():
            shell32.Shell_NotifyIconW(NIM_MODIFY, ctypes.byref(self._data()))

    def notify(self, text):
        if not self.ready.is_set():
            return
        d = self._data(NIF_INFO)
        d.szInfo, d.szInfoTitle = text[:255], "SnapNote"
        d.dwInfoFlags, d.hBalloonIcon = NIIF_USER | NIIF_LARGE_ICON, self.big_icon
        shell32.Shell_NotifyIconW(NIM_MODIFY, ctypes.byref(d))

    def icon_box(self, vx, vy):
        """Where the icon by the clock is, or None (e.g. tucked away under the ^ arrow and Windows does not say)."""
        r, i = wt.RECT(), NotifyIconId(cbSize=ctypes.sizeof(NotifyIconId), hWnd=self.hwnd, uID=1)
        if not self.ready.is_set() or shell32.Shell_NotifyIconGetRect(ctypes.byref(i), ctypes.byref(r)) < 0 or r.right <= r.left:
            return None
        return (r.left - vx, r.top - vy, r.right - vx, r.bottom - vy)

    def remove(self):
        if self.ready.is_set():
            shell32.Shell_NotifyIconW(NIM_DELETE, ctypes.byref(self._data(0)))

    def _proc(self, hwnd, msg, wparam, lparam):
        try:
            if msg == WM_TRAY and (lparam & 0xFFFF) == WM_LBUTTONUP and self.app.note_waiting():
                self.app.events.put(("restore",))
                return 0
            if msg == WM_TRAY and (lparam & 0xFFFF) in (WM_LBUTTONUP, WM_RBUTTONUP):
                self._menu()
                return 0
            if msg == WM_ALREADY:  # SnapNote was started again
                if PROGRAM.stat().st_mtime > STARTED:  # code changed since we started: make way
                    self.app.events.put(("quit",))
                elif not wparam:  # you clicked its shortcut on purpose (wparam 1: Windows started it: nothing shows)
                    self.app.events.put(("already",))
                return 0
            if msg == WM_STOP:
                self.app.events.put(("quit",))
                return 0
            if msg == self.taskbar_created:  # Explorer restarted: put the icon back
                shell32.Shell_NotifyIconW(NIM_ADD, ctypes.byref(self._data()))
                return 0
        except Exception:
            traceback.print_exc()
        return user32.DefWindowProcW(hwnd, msg, wparam, lparam)

    def _menu(self):
        hook = self.app.hook
        m = user32.CreatePopupMenu()
        status = "SnapNote is paused" if hook.paused else f"SnapNote is on: {self.app.hold_name} + drag"
        user32.AppendMenuW(m, MF_GRAYED, 0, status)
        user32.AppendMenuW(m, MF_SEPARATOR, 0, None)
        if self.app.capture and self.app.capture.hidden and not getattr(self.app.capture, "timer_only", False):
            user32.AppendMenuW(m, 0, 5, "Back to my note")
        user32.AppendMenuW(m, 0, 4, "History")
        user32.AppendMenuW(m, 0, 2, "Open screenshots folder")
        user32.AppendMenuW(m, 0, 6, "Skip the tour" if self.app.tutorial else "Show me how it works")
        settings = self._settings_menu()
        user32.AppendMenuW(m, MF_POPUP, settings, "Settings")
        user32.AppendMenuW(m, MF_SEPARATOR, 0, None)
        user32.AppendMenuW(m, 0, 1, "Resume" if hook.paused else "Pause")
        user32.AppendMenuW(m, 0, 3, "Quit SnapNote")
        pt = wt.POINT()
        user32.GetCursorPos(ctypes.byref(pt))
        user32.SetForegroundWindow(self.hwnd)  # without this the menu will not close when you click away
        cmd = user32.TrackPopupMenu(m, TPM_RETURNCMD | TPM_RIGHTBUTTON, pt.x, pt.y, 0, self.hwnd, None)
        user32.PostMessageW(self.hwnd, 0, 0, 0)
        user32.DestroyMenu(m)
        if cmd == 1:
            hook.paused = not hook.paused
            shell32.Shell_NotifyIconW(NIM_MODIFY, ctypes.byref(self._data()))
        elif cmd == 4:
            self.app.events.put(("history",))
        elif cmd == 5:
            self.app.events.put(("restore",))
        elif cmd == 6:
            self.app.events.put(("tutorial",))
        elif cmd == 2:
            os.startfile(self.app.shots_folder())
        elif cmd == 3:
            self.app.events.put(("quit",))
        elif cmd in self.setting_items:
            self.app.events.put(("setting", *self.setting_items[cmd]))

    def _settings_menu(self):
        """A short list: what people really want to choose differently. Everything else just works."""
        cfg, self.setting_items = self.app.cfg, {}

        def item(menu, text, key, value, on, grey=False):
            cmd = 10 + len(self.setting_items)
            self.setting_items[cmd] = (key, value)
            user32.AppendMenuW(menu, (MF_CHECKED if on else 0) | (MF_GRAYED if grey else 0), cmd, text)

        def choose(title, key, options, now):
            sub = user32.CreatePopupMenu()
            for value, text in options:
                item(sub, text, key, value, value == now)
            user32.AppendMenuW(m, MF_POPUP, sub, title)

        m = user32.CreatePopupMenu()
        auto = cfg.get("start_with_windows", True)
        item(m, "Start with Windows", "start_with_windows", not auto, auto)
        enter = cfg.get("press_enter_in_chat", False)
        item(m, "Press Enter for me", "press_enter_in_chat", not enter, enter)
        user32.AppendMenuW(m, MF_SEPARATOR, 0, None)
        row = user32.CreatePopupMenu()
        hidden = list(cfg.get("hidden_apps", []))
        names = [(r["name"], r.get("label") or r["name"]) for r in self.app.targets.rules]
        for name, label in names:
            shown = name not in hidden
            last = shown and len(hidden) >= len(names) - 1  # one app always stays
            item(row, label, "hidden_apps", hidden + [name] if shown else [h for h in hidden if h != name], shown, grey=last)
        user32.AppendMenuW(m, MF_POPUP, row, "Apps in the row")
        choose("Shortcut", "hold_key", HOLD_KEYS, cfg.get("hold_key", "ctrl+shift"))
        mics = self.app.microphones()
        now = self.app.state.get("microphone") if self.app.state.get("microphone") in mics else (mics[0] if mics else None)
        if mics:
            choose("Microphone", "microphone", [(m, m) for m in mics], now)
        choose("Dictation language", "dictation_language", DICTATION, cfg.get("dictation_language", "auto"))
        look = user32.CreatePopupMenu()
        for value, text in LOOKS:
            item(look, text, "look", value, value == cfg.get("look", "auto"))
        user32.AppendMenuW(look, MF_SEPARATOR, 0, None)
        for value, text in COLORS:
            item(look, text, "accent", value, value == cfg.get("accent", "blue"))
        user32.AppendMenuW(m, MF_POPUP, look, "Look")
        return m


# ---------------------------------------------------------------- the app

class App:
    def __init__(self, cfg):
        self.cfg = cfg
        self.root = tk.Tk()
        self.root.withdraw()
        self.root.title("SnapNote")
        self.owner = root_hwnd(self.root)
        self.targets = Targets(build_destinations())
        if "Browser" in cfg.get("hidden_apps", []):  # (until 2026-12-29 all browsers were one entry)
            cfg["hidden_apps"] = [a for a in cfg["hidden_apps"] if a != "Browser"] + list(BROWSER_EXES.values())
        self.targets.hidden = set(cfg.get("hidden_apps", []))
        LOOK.update(look=cfg.get("look", "auto"), accent=cfg.get("accent", "blue"))
        self._waiting_shown = False
        self.root.report_callback_exception = self.on_crash
        self.capture = None
        self.history = None
        self.tutorial = None  # the first-time tour, while it is on
        self.told_minimize = False  # the "how to get it back" tip shows once
        self._last_discord = None
        self.events = queue.Queue()
        hold = [k.strip().lower() for k in cfg.get("hold_key", "ctrl+shift").split("+")]
        self.hold_name = "+".join(k.title() for k in hold)
        self.hook = InputHook(self.events, hold, int(cfg.get("drag_start_px", 6)),
                              capture_open=lambda: (self.capture is not None and not self.capture.hidden)
                              or (self.tutorial is not None and self.tutorial.touring))
        self.tray = Tray(self)
        self.drag_start = (0, 0)
        self.pen = {"color": "#E81123", "size": 1}  # red, medium: remembered between captures
        self.state = load_state()  # e.g. the Claude chat you picked last
        self.chat_index = ChatIndex()  # what your recent chats are about, for guessing from your note
        for t in cfg["targets"]:  # chat apps you added in config.json count too
            if t["name"] == "Chat apps":
                for exe in t.get("app_exe", []):
                    CHAT_APP_EXES.setdefault(exe.lower(), Path(exe).stem.replace(".root", "").title())

    def warm_bar(self):
        """Letters, logos and chat lists ready before your first snap (without this the first bar took 100 ms longer)."""
        try:
            pt = wt.POINT()
            user32.GetCursorPos(ctypes.byref(pt))
            s, th = monitor_scale(pt.x, pt.y), current_look()
            for name, sizes in BAR_FONTS.items():
                for size in sizes:
                    font(name, size * s).getlength("SnapNote")
            for rule, hwnd in self.targets.choices():
                for size in (24, 32):
                    rule_icon(rule, hwnd, th["light"], round(size * s))
                self.chats_of(rule, hwnd)
            img = Image.new("RGBA", (round(780 * s), round(240 * s)))
            paint_panel(img, (40 * s, 40 * s, 740 * s, 200 * s), s, th)
            ImageTk.PhotoImage(img)
        except Exception:  # only a head start: without it everything still works
            traceback.print_exc()

    def run(self):
        ensure_icons()
        full_speed()
        self.hook.start()
        prompt_focus.start()  # ready before your first send (the first start takes half a second)

        def warm_up():  # the first look inside Claude's window takes ~1 s; do it now, not during your first send
            hwnd = next((h for r, h in self.targets.choices() if r["name"] == "Claude"), None)
            if hwnd:
                prompt_focus.ask(f"read {hwnd}", timeout=5.0)
        self.root.after(3000, lambda: threading.Thread(target=warm_up, daemon=True).start())
        self.root.after(1000, self.warm_bar)
        if not self.state.get("tutorial_done"):  # the first time: how it works
            self.root.after(1500, lambda: self.events.put(("tutorial",)))
        self.root.after(3500, lambda: threading.Thread(target=self.microphones, daemon=True).start())
        self.tray.start()
        self.tray.ready.wait(3)
        self.keep_autostart()
        found = ", ".join(r["name"] for r, h in self.targets.choices() if h) or "none yet"
        print(f"{datetime.now():%Y-%m-%d %H:%M} SnapNote is on. Chat windows found: {found}")
        if "--background" not in sys.argv and self.state.get("tutorial_done"):  # started by Windows: the icon by the clock says enough
            self.tray.notify(f"SnapNote is on. {self.hold_name} + drag over anything to send it to any chat app.")
        self.root.after(10, self.pump)
        self.root.after(250, self.track)
        self.root.mainloop()
        prompt_focus.stop()
        whisper.stop()
        self.tray.remove()

    def on_crash(self, kind, value, tb):
        """Something went wrong in a button or timer: note it, say it once; SnapNote and your message carry on."""
        print(f"{datetime.now():%Y-%m-%d %H:%M:%S} crash caught:")
        traceback.print_exception(kind, value, tb)
        capture = self.capture
        if capture is not None and not capture.closed and hasattr(capture, "entry"):
            capture.say("Something went wrong (it is in snapnote.log). Your note and pictures are still here.")

    def chats_of(self, rule, hwnd):
        """What we can list for an app right away. WhatsApp is read fresh when you open the panel."""
        app = rule["name"]
        if app in CHAT_SOURCES:
            return CHAT_SOURCES[app]()
        if rule.get("kind") == "discord" and hwnd:  # Discord only shows the open chat, in its window title
            name = discord_chat_of(window_title(hwnd))
            if name:
                remember_seen(self.state, app, [name])
        return seen_chats(self.state, app)

    def microphones(self, fresh=False):
        """Your microphones (asked in the background; it takes a moment)."""
        if getattr(self, "_mics", None) is None or fresh:
            ffmpeg = find_ffmpeg()
            self._mics = microphones(ffmpeg) if ffmpeg else []
        return self._mics

    def search_by_picture(self, engine, image, words=""):
        """A picture to a picture-search site in your own browser (tested 2026-11-30 with made-up pictures only).
        Google Lens and Bing take it from a small page in the shots folder; TinEye and Yandex take an upload, and then the
        results page opens. Your words go along where the site takes them (Google Lens, Yandex)."""
        info = SEARCH_ENGINES.get(engine, SEARCH_ENGINES["lens"])
        words = " ".join((words or "").split())[:200]
        buf = io.BytesIO()
        image.convert("RGB").save(buf, "PNG")
        png = buf.getvalue()
        trace(f"search: {info['title']}" + (" with your words" if words and info["words"] else ""))
        if engine in ("lens", "bing"):
            self._search_page(engine, png, words)
        else:
            threading.Thread(target=self._search_upload, args=(engine, png, words), daemon=True).start()

    def _search_page(self, engine, png, words):
        data = base64.b64encode(png).decode("ascii")
        page = self.shots_folder() / "picture-search.html"
        title = SEARCH_ENGINES[engine]["title"]
        if engine == "lens":
            field = '<input type="file" name="encoded_image" id="i" hidden>'
            extra = f'<input type="hidden" name="q" value="{html_escape(words)}">' if words else ""
            fill = ('const bytes = Uint8Array.from(atob(DATA), c => c.charCodeAt(0));\n'
                    'const dt = new DataTransfer();\n'
                    'dt.items.add(new File([bytes], "snapnote.png", {type: "image/png"}));\n'
                    'document.getElementById("i").files = dt.files;')
            action = LENS_UPLOAD
        else:  # Bing takes the picture as text (base64) in a field called imageBin
            field, extra, fill = '<input type="hidden" name="imageBin" id="i">', "", 'document.getElementById("i").value = DATA;'
            action = BING_UPLOAD
        page.write_text(f"""<!doctype html><meta charset="utf-8"><meta name="referrer" content="no-referrer">
<title>SnapNote: {title}</title>
<p style="font:16px Segoe UI,sans-serif">Sending your screenshot to {title}...</p>
<form id="f" method="POST" enctype="multipart/form-data" action="{action}">{field}{extra}</form>
<script>
const DATA = "{data}";
{fill}
document.getElementById("f").submit();
</script>""", encoding="utf-8", errors="replace")
        user32.AllowSetForegroundWindow(0xFFFFFFFF)
        os.startfile(page)

    def _search_upload(self, engine, png, words):
        """TinEye and Yandex: upload here, then open the results page in your browser. (In the background: no waiting.)"""
        title = SEARCH_ENGINES[engine]["title"]
        try:
            if engine == "tineye":
                reply = json.loads(post_file(TINEYE_UPLOAD, "image", png))
                url = f"https://tineye.com/search/{reply['query_hash']}"
            else:  # yandex
                block = urllib.parse.quote('{"blocks":[{"block":"b-page_type_search-by-image__link"}]}')
                reply = json.loads(post_file(f"{YANDEX_UPLOAD}&request={block}", "upfile", png))
                params = reply["blocks"][0]["params"]
                url = (f"https://yandex.com/images/search?rpt=imageview&url={urllib.parse.quote(params['originalImageUrl'], safe='')}"
                       f"&cbir_id={urllib.parse.quote(params['cbirId'], safe='')}")
                if words:
                    url += f"&text={urllib.parse.quote(words)}"
            user32.AllowSetForegroundWindow(0xFFFFFFFF)
            os.startfile(url)
        except Exception as e:  # said out loud; the picture is in History
            trace(f"search: {title} did not take the picture: {e}")
            self.events.put(("error", f"{title} did not take the picture just now. It is in History; try Google Lens or Bing."))

    def toast(self, text, ms=1800):
        """A small message at the top of the screen. It goes away by itself and never takes your keyboard."""
        th = current_look()
        pt = wt.POINT()
        user32.GetCursorPos(ctypes.byref(pt))
        s = monitor_scale(pt.x, pt.y)
        wl, wt_, wr, _ = work_area(pt.x, pt.y)
        t = tk.Toplevel(self.root)
        t.withdraw()
        t.overrideredirect(True)
        t.attributes("-topmost", True)
        tk.Label(t, text=text, bg=th["layer"], fg=th["text"], font=("Segoe UI Variable Text", -round(15 * s)),
                 padx=round(18 * s), pady=round(10 * s)).pack()
        t.update_idletasks()
        t.geometry(f"+{round((wl + wr) / 2 - t.winfo_reqwidth() / 2)}+{round(wt_ + 16 * s)}")
        before = user32.GetForegroundWindow()
        t.deiconify()
        t.update_idletasks()  # (Tk settles on its final window first)
        hwnd = root_hwnd(t)
        style = user32.GetWindowLongPtrW(hwnd, GWL_EXSTYLE)
        user32.SetWindowLongPtrW(hwnd, GWL_EXSTYLE, style | 0x08000000 | 0x80)  # never takes focus, no taskbar button
        user32.SetWindowDisplayAffinity(hwnd, WDA_EXCLUDEFROMCAPTURE)  # never in a screenshot
        soft_window(hwnd, th)
        if before and user32.GetForegroundWindow() == hwnd:  # it showed before it could be told not to: focus goes back
            user32.SetForegroundWindow(before)
        t.after(ms, t.destroy)

    def voice_words(self):
        """Your names for Whisper, from your notes and Claude chat titles (looked up at most every 10 minutes)."""
        if time.time() - getattr(self, "_words_at", 0) > 600:
            try:
                texts = [e.get("note", "") for e in load_history(self.shots_folder(), 400)]
                texts += [c.get("title", "") for c in claude_chats()]
                self._words = voice_words(texts)
            except Exception:
                traceback.print_exc()
                self._words = voice_words([])
            self._words_at = time.time()
        return self._words

    def note_waiting(self):
        c = self.capture
        return bool(c is not None and c.hidden and not c.closed and not c.after_send and not getattr(c, "timer_only", False))

    def keep_autostart(self):
        """Start with Windows is on unless you turned it off; the shortcut follows this folder if it ever moves."""
        if not self.cfg.get("start_with_windows", True):
            return
        if self.state.get("autostart_for") != str(HERE) or not STARTUP_LINK.exists():
            self.state["autostart_for"] = str(HERE)
            save_state(self.state)
            threading.Thread(target=set_autostart, args=(True,), daemon=True).start()

    def change_setting(self, key, value):
        """One setting from the menu by the clock: takes effect now and is kept in config.json."""
        if key == "microphone":
            self.state["microphone"] = value
            save_state(self.state)
            trace(f"dictate: microphone chosen: {value}")
            return
        self.cfg[key] = value
        save_config(self.cfg)
        trace(f"setting: {key} = {value}")
        if key == "start_with_windows":
            threading.Thread(target=set_autostart, args=(value,), daemon=True).start()
        elif key == "hold_key":
            self.hook.hold_keys = value.split("+")
            self.hold_name = "+".join(k.title() for k in self.hook.hold_keys)
            self.tray.refresh()
        elif key == "hidden_apps":
            self.targets.hidden = set(value)
        elif key in LOOK:  # the next snap has it; History changes right away
            LOOK[key] = value
            if self.history:
                self.history.restyle()

    def track(self):
        own = {self.owner}
        whisper.unload_if_idle()
        if self.note_waiting() != self._waiting_shown:  # the icon by the clock says when a note waits for you
            self._waiting_shown = self.note_waiting()
            self.tray.refresh()
        fg = user32.GetForegroundWindow()  # Discord only tells its open chat in its title: learn your chats from that
        if fg and "Discord" in self.targets.match(fg):
            name = discord_chat_of(window_title(fg))
            if name and name != self._last_discord:
                self._last_discord = name
                remember_seen(self.state, "Discord", [name])
        if self.capture:
            own.add(self.capture.hwnd)
        try:
            self.targets.track(own)
        except Exception:
            traceback.print_exc()
        self.root.after(250, self.track)

    def pump(self):
        items = []
        while True:
            try:
                items.append(self.events.get_nowait())
            except queue.Empty:
                break
        for i, ev in enumerate(items):
            if ev[0] == "move" and i + 1 < len(items) and items[i + 1][0] == "move":
                continue  # only draw the newest mouse position
            try:
                self.handle(ev)
            except Exception:
                traceback.print_exc()
        quick = self.capture and (not self.capture.hidden or self.capture.picking)
        self.root.after(8 if quick else 50, self.pump)  # quick while capturing, calm otherwise

    def handle(self, ev):
        kind = ev[0]
        if self.tutorial and self.tutorial.touring:
            if kind in ("cancel", "tutorial"):  # Esc, or Skip in the menu
                self.tutorial.finish()
                return
            if kind == "history" or (kind == "start" and self.capture is None):  # you have seen enough: on with it
                self.tutorial.finish()
            elif kind in ("start", "move", "up", "timer", "already"):
                return
        elif kind == "tutorial":
            if self.tutorial:
                self.tutorial.finish()
            elif self.capture is None:
                self.hook.paused = False
                self.tray.refresh()
                self.tutorial = Tutorial(self)
            else:
                self.tray.notify("Finish or close your note first, then start the tour again.")
            return
        if self.capture and getattr(self.capture, "freeze", None) and kind in ("start", "move", "up"):  # Ctrl+Shift+drag on a frozen screen
            self.capture.freeze_mouse(kind, ev)
            return
        if self.capture and getattr(self.capture, "freeze", None) and kind in ("restore", "history", "already"):  # tray, History, shortcut
            self.capture.cancel_freeze()  # (while frozen: the frozen screen goes first, your note comes back)
            if kind != "history":
                return
        if kind == "history" and self.capture and getattr(self.capture, "timer_only", False):
            self.capture.restore()  # (counting down with no note open: the countdown stops, History opens below)
        if kind == "start" and self.capture and self.capture.after_send:  # the last send is done: this is a new snap
            self.capture._done()
        if kind == "start" and self.capture and self.capture.region and not self.capture.rec_active \
                and not self.capture.closed:
            where = "aside after [+]" if self.capture.picking else "minimized" if self.capture.hidden else "open"
            trace(f"add-check: drag while the bar is {where}: adding one more screenshot")
            self.drag_start = ev[1:3]  # the bubble is open (or minimized): this drag adds one more screenshot
            if not self.capture.adding:  # (after [+] add mode is on already)
                self.capture.begin_add()
            self.capture.set_box(*self.drag_start, *ev[3:5])
        elif kind == "start":
            if self.capture:
                trace(f"add-check: Ctrl+Shift drag replaces the open bar (region={self.capture.region is not None},"
                      f" recording={self.capture.rec_active}, closed={self.capture.closed})")
            prev = None
            if self.capture:  # a new drag replaces an open bubble
                prev = self.capture.prev_fg
                self.capture.close()
                self.root.update()
                time.sleep(0.05)
            self.drag_start = ev[1:3]
            self.capture = Capture(self, prev)
            self.capture.set_box(*self.drag_start, *ev[3:5])
        elif kind == "move" and self.capture and (not self.capture.region or self.capture.adding):
            self.capture.set_box(*self.drag_start, *ev[1:3])
        elif kind == "up" and self.capture and self.capture.adding:
            self.capture.finish_add(*self.drag_start, *ev[1:3])
        elif kind == "up" and self.capture and not self.capture.region:
            self.capture.finish(*self.drag_start, *ev[1:3])
        elif kind == "click":
            # Not a drag after all: give the click back to whatever was under the mouse.
            user32.mouse_event(MOUSEEVENTF_LEFTDOWN, 0, 0, 0, 0)
            user32.mouse_event(MOUSEEVENTF_LEFTUP, 0, 0, 0, 0)
        elif kind == "error":
            print(ev[1])
            self.tray.notify(ev[1])
        elif kind == "cancel" and self.capture:
            if getattr(self.capture, "freeze", None) is not None:  # Esc on the frozen screen: back to your note
                self.capture.cancel_freeze()
            elif self.capture.text_item is not None:  # Esc while typing on the picture: just that text
                self.capture.cancel_text()
            elif self.capture.panel:  # Esc with a panel open: just the panel
                self.capture.close_panel()
            elif self.capture.picking:  # Esc after [+]: back to your note, nothing added
                self.capture.restore()
            elif self.capture.rec_active:
                self.capture.stop_recording()
            elif self.capture.adding:  # Esc while adding: back to the bubble, nothing lost
                self.capture.cancel_add()
            else:
                self.capture.cancel()
        elif kind == "restore" and self.capture:
            self.capture.restore()
        elif kind == "timer":
            self.timer_key()
        elif kind == "setting":
            self.change_setting(ev[1], ev[2])
        elif kind == "already":  # the shortcut while SnapNote is on: never History (2026-12-28: only from the clock)
            if self.note_waiting():
                self.capture.restore()
            elif self.capture is None:  # (with a note open or the timer running: nothing gets in the way)
                self.tray.notify(f"SnapNote is already on. {self.hold_name} + drag to take a screenshot. "
                                 "History is in the menu of the icon by the clock.")
        elif kind == "history" and self.capture and self.capture.hidden:  # your kept note first
            self.capture.restore()
        elif kind == "history":
            trace("history: opened (you asked: menu by the clock)")
            if self.history:
                self.history.win.deiconify()
                force_foreground(root_hwnd(self.history.win))
            else:
                self.history = History(self)
        elif kind == "quit":
            if self.capture:  # quitting, or a new version takes over: a typed note goes to History, not lost
                self.capture.keep_draft()
            self.root.quit()

    def timer_key(self):
        """Ctrl+Shift+Alt (2026-11-30): the timer straight away. With a note open (or minimized, or aside after
        [+]) the picture joins that note; with none, the part you drag over becomes a new snap with its own bar."""
        c = self.capture
        if c is not None and (c.closed or c.after_send):  # (the last send is done: this is a new snap)
            c._done()
            c = self.capture = None
        if c is not None:
            if c.region is None:  # counting down with no note already, or a Ctrl+Shift+drag still going: leave it
                return
            trace("timer: Ctrl+Shift+Alt with a note open")
            c.start_timer()
            return
        self.capture = Capture(self, timer=True)
        self.capture.start_timer()

    def shots_folder(self):
        folder = Path(self.cfg.get("shots_folder") or DATA / "shots")
        folder.mkdir(parents=True, exist_ok=True)
        return folder

    def copied_file(self, image):
        """The copied picture as a file (shots/copied, the newest 100), so it can be pasted in a folder or opened in a browser."""
        folder = self.shots_folder() / "copied"
        folder.mkdir(exist_ok=True)
        path = folder / f"SnapNote_{datetime.now():%Y-%m-%d_%H-%M-%S-%f}.png"
        image.save(path, compress_level=1)  # (quick: you are waiting for it)
        for old in sorted(folder.glob("SnapNote_*.png"))[:-100]:
            old.unlink(missing_ok=True)
        return path

    def save_shot(self, images, note, target, chat=None, chat_title=None, recording=None, recordings=None, sent=True):
        """Keep every picture of this message and the note in the shots folder (your history)."""
        folder = self.shots_folder()
        stamp = datetime.now().strftime("%Y-%m-%d_%H-%M-%S")
        names = []
        for image in (images if isinstance(images, list) else [images]):
            path = folder / f"{stamp}.png"
            n = 2
            while path.exists():
                path = folder / f"{stamp}_{n}.png"
                n += 1
            image.save(path)
            names.append(path.name)
        path = folder / names[0] if names else folder / f"{stamp}.png"
        with open(folder / "notes.jsonl", "a", encoding="utf-8") as f:
            entry = {"time": stamp, "to": target, "note": note, "file": names[0] if names else ""}
            if len(names) > 1:
                entry["files"] = names
            if recordings and len(recordings) > 1:
                entry["recordings"] = recordings
            if chat:
                entry.update(chat=chat, chat_title=chat_title)
            if recording:
                entry["recording"] = recording
            if not sent:  # closed before sending: kept, so nothing you typed gets lost
                entry["sent"] = False
            f.write(json.dumps(entry, ensure_ascii=False) + "\n")
        if self.history:
            self.history.reload()
        return path

    def deliver(self, rule, images, note, path, kind="show", value=None, attach=None, hwnd=None):
        """Open the app, show the chat, put the cursor in its box, paste, and check it landed. Each step checks itself;
        a step that fails stops here and says why. Returns dict(ok, proven, why): proven = read back from the chat box."""
        if self.capture is not None and self.capture.closed:
            self.capture = None
        self.root.update()
        name = rule.get("label") or rule["name"]
        old = None
        try:
            old = clipboard_get_text(self.owner)
        except RuntimeError:
            pass
        if old is None:
            grabbed = ImageGrab.grabclipboard()
            old = grabbed if isinstance(grabbed, Image.Image) else None
        auto_enter = self.cfg.get("press_enter_in_chat", False)
        pasted = False  # once something is pasted, "try again" could double it
        try:
            hwnd = self._open_step(rule, kind, value, hwnd)
            self._chat_step(rule, kind, value, hwnd)
            if not activate(hwnd):
                raise Undelivered(f"Windows would not bring {name} forward")
            self._box_step(rule, kind, value, hwnd)

            def still_in_front():  # before every paste: is the chat app still the one in front?
                fg = user32.GetForegroundWindow()
                if fg == hwnd or same_process(fg, hwnd):
                    return
                title = window_title(fg)[:40]
                trace(f"send-check: another window came in front while sending; bringing {name} back")
                if not activate(hwnd, 0.7):
                    raise Undelivered(f"another window ('{title}') took over while sending")
            if kind == "new" and rule.get("kind") == "links":  # Ctrl+N is "new chat" in both Claude and Codex
                tap(VK_CONTROL, ord("N"))
                time.sleep(self.cfg.get("new_chat_wait_ms", 1500) / 1000)
                self._box_step(rule, kind, value, hwnd)
            image_wait = self.cfg.get("wait_after_image_ms", 600) / 1000 if auto_enter else rule.get("image_wait", 0.15)
            images = images if isinstance(images, list) else [images]
            for image in images:  # every screenshot of this message (None: picture missing in History)
                if image is not None:
                    clipboard_set_image(self.owner, image)
                    still_in_front()
                    tap(VK_CONTROL, VK_V)
                    pasted = True
                    time.sleep(image_wait)
            if note:
                clipboard_set_text(self.owner, note)
                still_in_front()
                tap(VK_CONTROL, VK_V)
                pasted = True
                time.sleep(0.2)
            videos = [v for v in (attach if isinstance(attach, list) else [attach]) if v and Path(v).exists()]
            if videos and self.cfg.get("attach_video_file", True):
                clipboard_set_files(self.owner, videos)  # like Copy in Explorer: Ctrl+V attaches the videos
                still_in_front()
                tap(VK_CONTROL, VK_V)
                time.sleep(self.cfg.get("wait_after_video_ms", 2500) / 1000 if auto_enter else 0.3)
            proven = self._paste_check(rule, hwnd, note)
            sent = False
            if auto_enter and proven is not False:  # (not seen in the box: never press Enter on a guess)
                sent = True
                still_in_front()
                tap(VK_RETURN)
                if rule["name"] == "Claude" and kind == "chat":  # Claude notes when you last sent
                    self.root.after(1000, self._check_arrived, value, time.time() - 2, 1)
            print(f"Sent to {rule['name']}: {note or '(no note)'}  [{path.name}]")
            trace(f"send-check: pasted into {name}; " + ("proven: your note is in the chat box" if proven
                                                         else "could not be read back"))
            return dict(ok=True, proven=bool(proven), why="", sent=sent)
        except Undelivered as e:
            trace(f"send-check: stopped: {e}")
            return dict(ok=False, proven=False, why=str(e), pasted=pasted, sent=False)
        finally:
            if old is not None:  # put back what you had copied before
                self.root.after(800, lambda: self._restore_clipboard(old))

    def _open_step(self, rule, kind, value, hwnd):
        """Step 1: the app is open. Returns its window."""
        name, k = rule.get("label") or rule["name"], rule.get("kind")
        if k == "web" and kind == "new":
            return self._open_web(rule)
        if k in ("web", "browser") and kind == "chat":
            hwnd = int(value)
            if not user32.IsWindow(hwnd):
                raise Undelivered("that browser window is closed")
            return hwnd
        if hwnd and user32.IsWindow(hwnd) and user32.IsWindowVisible(hwnd):
            return hwnd
        hwnd = self.targets._find_open(rule["name"])
        if hwnd:
            return hwnd
        if not (rule.get("link") or rule.get("start")):
            raise Undelivered(f"{name} is not open")
        trace(f"send-check: starting {name}")
        open_app(rule)
        end = time.time() + 25
        while time.time() < end:
            time.sleep(0.2)
            hwnd = self.targets._find_open(rule["name"])
            if hwnd:
                time.sleep(1.0)  # let it draw itself
                return hwnd
        raise Undelivered(f"{name} did not open within 25 seconds")

    def _open_web(self, rule):
        """A site in your browser (ChatGPT): open it and wait until a browser window shows it."""
        user32.AllowSetForegroundWindow(0xFFFFFFFF)
        os.startfile(rule["url"])
        end = time.time() + 15
        while time.time() < end:
            time.sleep(0.15)
            for w in browser_windows():
                if rule["title_has"].lower() in w["title"].lower():
                    time.sleep(1.2)  # the page puts the cursor in its box once it has loaded
                    return w["hwnd"]
        raise Undelivered(f"{rule['url']} did not open in your browser within 15 seconds")

    def _chat_step(self, rule, kind, value, hwnd):
        """Step 2: the right chat is on screen. Where the app lets us check that, it is checked."""
        k, name = rule.get("kind"), rule.get("label") or rule["name"]
        if k == "links" and kind == "chat":
            if rule["name"] == "Claude":
                took = show_claude_chat(value, hwnd)
                if took is None:
                    raise Undelivered("Claude did not show that chat")
                trace("send-check: chat already on screen (its title shows)" if took == "already"
                      else f"send-check: chat opened, title showed after {took:.2f} s")
            else:
                open_chat(rule["name"], value)
        elif k == "whatsapp":
            if not activate(hwnd):
                raise Undelivered(f"Windows would not bring {name} forward")
            self._whatsapp_chat(rule, kind, value, hwnd)
        elif k == "discord" and kind in ("chat", "name"):
            if not activate(hwnd):
                raise Undelivered(f"Windows would not bring {name} forward")
            self._discord_chat(value, hwnd)

    def _whatsapp_chat(self, rule, kind, value, hwnd):
        """Click the chat in WhatsApp's list; if it is not on screen, find it with WhatsApp's own search."""
        view, end = None, time.time() + 8
        while not view and time.time() < end:
            view = inner_web_view(WHATSAPP_EXES)
            if not view:
                time.sleep(0.2)
        if not view:
            raise Undelivered("could not look inside WhatsApp")
        self.whatsapp_view = view
        if kind not in ("chat", "name"):
            return
        answer = None
        rows, end = [], time.time() + 6
        while not rows and time.time() < end:  # just started: the list takes a moment
            rows = whatsapp_rows(view)
            if not rows:
                time.sleep(0.3)
        raw = next((r for r in rows if clean_chat_name(r) == value), None) if kind == "chat" else None
        if raw is not None:
            answer = prompt_focus.ask(f"wa-click {view}|{raw}", timeout=3.0)
        if answer != "clicked":  # further down the list (or a typed name): WhatsApp's own search
            if prompt_focus.ask(f"wa-search {view}", timeout=3.0) != "ok":
                raise Undelivered("could not reach WhatsApp's search box")
            clipboard_set_text(self.owner, value)
            tap(VK_CONTROL, ord("A"))
            tap(VK_CONTROL, VK_V)
            time.sleep(0.8)
            answer = prompt_focus.ask(f"wa-first {view}|{value}", timeout=3.0)
            if answer != "clicked":
                tap(VK_ESCAPE)
                raise Undelivered(f"WhatsApp has no chat called '{value}'")
        trace(f"send-check: WhatsApp chat clicked ({'in the list' if raw is not None else 'via search'})")
        time.sleep(0.35)

    def _discord_chat(self, value, hwnd):
        """Discord's quick switcher (Ctrl+K) goes to any chat by name; its window title proves where we landed.
        It only types once the switcher has really opened: otherwise the name could end up as a message."""
        wanted = value.split(" | ")[0].strip()
        plain = wanted.lstrip("@#").lower()
        if plain in discord_chat_of(window_title(hwnd)).lower():
            trace("send-check: Discord already shows that chat")
            return
        box = wt.RECT()
        user32.GetWindowRect(hwnd, ctypes.byref(box))
        area = (box.left, box.top, box.right, box.bottom)
        before = ImageGrab.grab(bbox=area, all_screens=True).convert("L")
        tap(VK_CONTROL, ord("K"))
        opened = False
        for _ in range(10):  # the switcher dims the whole window
            time.sleep(0.1)
            after = ImageGrab.grab(bbox=area, all_screens=True).convert("L")
            if ImageStat.Stat(ImageChops.difference(before, after)).mean[0] > 4:
                opened = True
                break
        if not opened:
            raise Undelivered("Discord's quick search (Ctrl+K) did not open")
        clipboard_set_text(self.owner, wanted)
        tap(VK_CONTROL, VK_V)
        time.sleep(0.45)
        tap(VK_RETURN)
        end = time.time() + 2.5
        while time.time() < end:
            time.sleep(0.1)
            if plain in discord_chat_of(window_title(hwnd)).lower():
                trace("send-check: Discord title shows the chat")
                time.sleep(0.2)
                return
        tap(VK_ESCAPE)
        raise Undelivered(f"Discord did not open '{value}'")

    def _box_step(self, rule, kind, value, hwnd):
        """Step 3: the cursor in the chat's typing box, like your own click."""
        k, name = rule.get("kind"), rule.get("label") or rule["name"]
        if rule["name"] == "Claude":
            t0 = time.perf_counter()
            answer = None
            for _ in range(2):  # Claude may still be drawing itself: once more
                answer = prompt_focus.ask(str(hwnd), timeout=3.0)
                if (answer or "").startswith("ok"):
                    break
                time.sleep(0.3)
            trace(f"send-check: cursor into Claude's typing box: {answer or 'no answer'} "
                  f"({1000 * (time.perf_counter() - t0):.0f} ms)")
            if not (answer or "").startswith("ok"):
                raise Undelivered("could not put the cursor in Claude's chat box")
            time.sleep(0.05)
        elif k == "whatsapp":
            view = self.whatsapp_view
            answer, end = None, time.time() + 3
            while time.time() < end:
                answer = prompt_focus.ask(f"wa-box {view}", timeout=2.0)
                if (answer or "").startswith("ok"):
                    break
                time.sleep(0.25)
            trace(f"send-check: cursor into WhatsApp's chat box: {answer or 'no answer'}")
            if not (answer or "").startswith("ok"):
                raise Undelivered("no chat is open in WhatsApp; pick one in the list" if kind == "show"
                                  else "the chat did not open in WhatsApp")
            time.sleep(0.1)

    def _paste_check(self, rule, hwnd, note):
        """Step 4: read the chat box back. True: your note is there. False: not seen. None: this cannot be read
        (a picture without a note, or an app that does not let us). Apps take a moment to show a paste (Discord: more than
        0.3 s, proven 2026-11-04: a false alarm made someone paste twice), so it keeps looking for about 2 seconds."""
        if not note:
            return None
        wanted = " ".join(note.split())[:40]
        answer = ""
        for _ in range(12):
            time.sleep(0.15)
            answer = (prompt_focus.ask(f"read {hwnd}" if rule["name"] == "Claude" else "focused", timeout=2.0) or "")
            if answer.startswith("error") or answer == "unreadable" or not answer:
                trace(f"paste-check: {rule['name']}: this box cannot be read back ({answer[:30]!r})")
                return None
            if wanted in " ".join(answer.split()):
                trace(f"paste-check: {rule['name']}: your note is in the chat box")
                return True
        trace(f"paste-check: {rule['name']}: your note was not seen in the chat box ({len(answer) - 5} characters there)")
        return False

    def _check_arrived(self, chat, since, tries):
        """Look whether Claude recorded a new message from you in that chat; say so if it did not."""
        found = next((c for c in claude_chats() if c["id"] == chat), None)
        if found is None:
            return
        busy = time.time() - found["active"] < 20  # Claude is still answering: your message waits in line
        if found["typed"] >= since:
            trace(f"send-check: arrived in '{found['title']}' after about {tries} s")
        elif tries < 10 or (busy and tries < 180):
            if tries == 10:
                trace(f"send-check: '{found['title']}' is busy answering; waiting until it takes your message")
            self.root.after(1000, self._check_arrived, chat, since, tries + 1)
        else:
            trace(f"send-check: did NOT arrive in '{found['title']}' (nothing new there after {tries} s)")
            self.tray.notify("Your message may not have reached Claude. It is in History if you want to send it again.")

    def _restore_clipboard(self, old):
        try:
            if isinstance(old, str):
                clipboard_set_text(self.owner, old)
            else:
                clipboard_set_image(self.owner, old)
        except RuntimeError:
            pass


def load_config():
    # (just installed: the settings it comes with)
    with open(CONFIG_PATH if CONFIG_PATH.exists() else HERE / "config.json", encoding="utf-8") as f:
        return json.load(f)


def save_config(cfg):
    """Keep the settings; the file is replaced in one go, so a crash cannot leave half a file."""
    try:
        temp = CONFIG_PATH.with_suffix(".tmp")
        temp.write_text(json.dumps(cfg, indent=2), encoding="utf-8")
        os.replace(temp, CONFIG_PATH)
    except OSError:
        traceback.print_exc()


def make_shortcut(link, arguments=""):
    """A shortcut that starts SnapNote without a console window."""
    target = PROGRAM if INSTALLED else Path(sys.executable).with_name("pythonw.exe")
    if not INSTALLED:
        arguments = f'"{HERE / "snapnote.py"}" {arguments}'.strip()
    script = ("$s = (New-Object -ComObject WScript.Shell).CreateShortcut($env:SN_LINK); "
              "$s.TargetPath = $env:SN_TARGET; $s.Arguments = $env:SN_ARGS; $s.WorkingDirectory = $env:SN_DIR; "
              "$s.IconLocation = $env:SN_ICON; $s.Description = 'SnapNote: screenshot + note to any chat app'; $s.Save()")
    env = dict(os.environ, SN_LINK=str(link), SN_TARGET=str(target), SN_ARGS=arguments,
               SN_DIR=str(PROGRAM.parent), SN_ICON=f"{ICON_ON},0")
    subprocess.run(["powershell", "-NoProfile", "-Command", script], env=env, check=True,
                   creationflags=subprocess.CREATE_NO_WINDOW)


def set_autostart(on):
    """Start with Windows: one shortcut in your own Startup folder. You can also see and switch it in Task Manager."""
    try:
        if on:
            make_shortcut(STARTUP_LINK, "--background")
        else:
            STARTUP_LINK.unlink(missing_ok=True)
        trace(f"setting: start with Windows {'on' if on else 'off'}")
    except (OSError, subprocess.SubprocessError):
        traceback.print_exc()


def check(cfg):
    """Show what SnapNote can see, without hooking the mouse or showing anything."""
    print(f"SnapNote {VERSION}, your files: {DATA}")
    root = tk.Tk()
    root.withdraw()
    print(f"Screen zoom: main {monitor_scale(10, 10):.2f}x, left {monitor_scale(-10, 700):.2f}x")
    vx, vy, vw, vh = virtual_screen()
    print(f"All monitors together: {vw}x{vh} starting at ({vx},{vy})")
    t = time.perf_counter()
    shot = ImageGrab.grab(all_screens=True)
    print(f"Screenshot: {shot.size[0]}x{shot.size[1]} in {(time.perf_counter() - t) * 1000:.0f} ms"
          + ("" if shot.size == (vw, vh) else "  <-- SIZE MISMATCH"))

    # The mouse watcher shares Python with the drawing code; measure the longest stall it would feel.
    stalls, stop = [0.0], threading.Event()

    def watch():
        last = time.perf_counter()
        while not stop.is_set():
            time.sleep(0.001)
            now = time.perf_counter()
            stalls[0] = max(stalls[0], now - last)
            last = now

    w = threading.Thread(target=watch, daemon=True)
    w.start()
    t = time.perf_counter()
    imgs = [ImageTk.PhotoImage(ImageEnhance.Brightness(shot).enhance(0.5)), ImageTk.PhotoImage(shot)]
    build = time.perf_counter() - t
    stop.set()
    w.join()
    print(f"Overlay images built in {build * 1000:.0f} ms; longest mouse stall {stalls[0] * 1000:.0f} ms")
    del imgs

    targets = Targets(build_destinations())
    choices = targets.choices()
    for rule, hwnd in choices:
        print(f"Found {rule['name']}: " + (f"'{window_title(hwnd)}'  ({window_exe_path(hwnd)})" if hwnd else "closed"))
    if not choices:
        print("No Claude or Codex window found.")
    root.destroy()


def already_running():
    """True if SnapNote is already on; that copy then shows an 'Already running' message.

    If the code changed since that copy started, it quits instead and this one takes over."""
    global _mutex
    _mutex = kernel32.CreateMutexW(None, False, "Local\\SnapNote")
    if ctypes.get_last_error() != 183:  # ERROR_ALREADY_EXISTS
        return False
    hwnd = user32.FindWindowW(Tray.CLASS, None)
    if not hwnd:
        return True
    user32.PostMessageW(hwnd, WM_ALREADY, 1 if "--background" in sys.argv else 0, 0)
    end = time.time() + 4
    while time.time() < end:
        time.sleep(0.1)
        if not user32.FindWindowW(Tray.CLASS, None):  # the old copy made way
            time.sleep(0.3)
            kernel32.CloseHandle(_mutex)
            _mutex = kernel32.CreateMutexW(None, False, "Local\\SnapNote")
            return False
    return True


def quit_running():
    """Close the SnapNote that is on now (for the installer: its files must be free). An open note goes to History."""
    hwnd = user32.FindWindowW(Tray.CLASS, None)
    if hwnd:
        user32.PostMessageW(hwnd, WM_STOP, 0, 0)
    end = time.time() + 8
    while user32.FindWindowW(Tray.CLASS, None) and time.time() < end:
        time.sleep(0.1)


def install():
    """Make SnapNote shortcuts (Start menu and this folder) that start it without a console window."""
    ensure_icons()
    start_menu = Path(os.environ["APPDATA"]) / "Microsoft" / "Windows" / "Start Menu" / "Programs" / "SnapNote.lnk"
    for link in (start_menu, HERE / "SnapNote.lnk"):
        make_shortcut(link)
        print(f"Shortcut made: {link}")


if __name__ == "__main__":
    config = load_config()
    if "--check" in sys.argv:
        check(config)
    elif "--install" in sys.argv:
        install()
    elif "--quit" in sys.argv:
        quit_running()
    elif not already_running():
        App(config).run()
