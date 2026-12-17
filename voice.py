"""Hands-free voice for the Claude and Codex desktop apps.

Each chat on screen gets a small "Voice" button, laid over the app just left of its model chooser (the apps
themselves are not changed). Click one to pick that chat: voice talks to one chat at a time, Claude or
Codex. After a short silence, what you said is typed into the picked chat's message box and sent. It finds
the chat by the title shown in its pane and refuses rather than type anywhere else. Replies from the picked
chat arrive from hook.py and are read aloud with live captions, one after another.

Voice commands, said on their own: "stop listening", "start listening", "read the rest", "stop talking"
(and drop the queue), "end voice" (turns off the chat's Voice button), "start voice" (turns it back on for the
chat it was on), "switch to <chat name>" (moves voice to another open chat), "close voice" (closes the program). Sending a message also stops what is being read and drops the queue,
and the right arrow key skips the message being read.
"""
from __future__ import annotations

import argparse
import asyncio
import base64
import ctypes
import ctypes.wintypes as wt
import difflib
import json
import logging
import logging.handlers
import math
import os
import queue
import re
import secrets
import site
import socket
import struct
import subprocess
import sys
import threading
import time
import unicodedata
import urllib.request
import wave
import winreg
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

HERE = Path(__file__).resolve().parent
MODELS = HERE / "models"

# Speech recognition runs on the GPU with CUDA libraries that pip installed into the venv.
for _sp in site.getsitepackages():
    for _sub in ("nvidia/cublas/bin", "nvidia/cudnn/bin", "nvidia/cuda_nvrtc/bin"):
        _d = Path(_sp) / _sub
        if _d.is_dir():
            os.add_dll_directory(str(_d))
            os.environ["PATH"] = str(_d) + os.pathsep + os.environ["PATH"]

import faster_whisper
import hmac

import hook                                                  # hook.py: how a Claude transcript names its chat
import numpy as np
import onnxruntime as ort
import qrcode

# The installer puts in the CUDA build of onnxruntime on PCs with an NVIDIA card and the DirectML build
# everywhere else, so the runtime itself says which kind of PC this is.
NVIDIA = "CUDAExecutionProvider" in ort.get_available_providers()
# Speech recognition is Whisper large-v3-turbo on the graphics card either way: faster-whisper with CUDA on
# NVIDIA, the same model's ONNX export through DirectML elsewhere (whisper_dml.py, about 0.4 s a message).
import sounddevice as sd
import uiautomation as auto
import websockets
from urllib.parse import parse_qs, urlsplit
from websockets.asyncio.server import serve as ws_serve
from comtypes import COMError
from faster_whisper import WhisperModel, download_model
from kokoro_onnx import Kokoro
from PySide6.QtCore import QBuffer, QEvent, QObject, QPointF, QRectF, QSize, Qt, QTimer, Signal
from PySide6.QtGui import QAction, QColor, QCursor, QFont, QFontMetricsF, QGuiApplication, QIcon, QImage, QLinearGradient, QPainter, QPainterPath, QPen, QPixmap
from PySide6.QtWidgets import (QApplication, QComboBox, QHBoxLayout, QLabel, QMenu, QPushButton, QSlider,
                               QStyledItemDelegate, QSystemTrayIcon, QVBoxLayout, QWidget)

PORT = 47821                     # hook.py posts finished replies here
PHONE_PORT = 47822               # the phone page and its audio link (reached through `tailscale serve`)
PHONE_KEY = HERE / "phone.key"   # the secret the phone's address carries, made on first run
UPLOADS = HERE / "uploads"       # photos and files sent from the phone, kept under their own names
MAX_FILE = 25 << 20              # the largest file the phone may send (the page says so before sending)
PC_AUDIO = True                  # False (--phone-only, for checks): this PC's microphone and speakers are never used
RATE = 16000
CHUNK = 512                      # 32 ms frames, the size the voice-activity model takes
FRAME_S = CHUNK / RATE
MIN_SPEECH_S = 0.35              # anything shorter is a noise, not words
START_FRAMES = 3                 # frames of speech in a row that start a message
PRE_ROLL_FRAMES = 10             # audio kept from just before speech was detected
MAX_MESSAGE_S = 120
VAD_ON, VAD_OFF = 0.5, 0.35
BARGE_IN_S = 0.6                 # talking this long over the voice pauses it; it carries on if nothing is sent
# Your own settings, made from settings.example.json by the installer: the voice, its speed, words that speech
# recognition should expect, and names it tends to mishear.
SETTINGS = json.loads((HERE / "settings.json").read_text(encoding="utf-8"))
VOCAB = ", ".join(SETTINGS["words"]) + "."
def save_settings():
    """Write SETTINGS back to settings.json (the settings card changes them while voice runs)."""
    tmp = HERE / "settings.tmp"
    tmp.write_text(json.dumps(SETTINGS, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    tmp.replace(HERE / "settings.json")


def voice_lang(name):
    return "en-gb" if name.startswith("b") else "en-us"    # Kokoro names start a/b for American/British English


HEARD_AS = {re.compile(rf"\b{pattern}\b"): word for pattern, word in SETTINGS["heard_as"].items()}
HALLUCINATIONS = {"thank you", "thanks for watching", "thank you for watching", "you", "bye", "thank you so much"}

APPS = {"claude": {"exe": "claude.exe", "label": "Claude"},
        "codex": {"exe": "chatgpt.exe", "label": "Codex"}}

log = logging.getLogger("voice")


# ---------------------------------------------------------------- Windows input and windows

user32 = ctypes.WinDLL("user32", use_last_error=True)
kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
user32.GetForegroundWindow.restype = wt.HWND
user32.GetWindowThreadProcessId.argtypes = [wt.HWND, ctypes.POINTER(wt.DWORD)]
user32.GetWindowThreadProcessId.restype = wt.DWORD
user32.SetForegroundWindow.argtypes = [wt.HWND]
user32.BringWindowToTop.argtypes = [wt.HWND]
user32.IsIconic.argtypes = [wt.HWND]
user32.ShowWindow.argtypes = [wt.HWND, ctypes.c_int]
user32.AttachThreadInput.argtypes = [wt.DWORD, wt.DWORD, wt.BOOL]
user32.GetAsyncKeyState.argtypes = [ctypes.c_int]
user32.GetAsyncKeyState.restype = ctypes.c_short
VK_RIGHT, VK_SHIFT, VK_CONTROL, VK_MENU = 0x27, 0x10, 0x11, 0x12
user32.GetWindowLongW.argtypes = [wt.HWND, ctypes.c_int]
user32.SetWindowLongW.argtypes = [wt.HWND, ctypes.c_int, wt.LONG]
kernel32.OpenProcess.restype = wt.HANDLE
kernel32.QueryFullProcessImageNameW.argtypes = [wt.HANDLE, wt.DWORD, wt.LPWSTR, ctypes.POINTER(wt.DWORD)]


class KEYBDINPUT(ctypes.Structure):
    _fields_ = [("wVk", wt.WORD), ("wScan", wt.WORD), ("dwFlags", wt.DWORD), ("time", wt.DWORD), ("dwExtraInfo", ctypes.c_size_t)]


class MOUSEINPUT(ctypes.Structure):
    _fields_ = [("dx", wt.LONG), ("dy", wt.LONG), ("mouseData", wt.DWORD), ("dwFlags", wt.DWORD), ("time", wt.DWORD), ("dwExtraInfo", ctypes.c_size_t)]


class _INPUTUNION(ctypes.Union):
    _fields_ = [("ki", KEYBDINPUT), ("mi", MOUSEINPUT)]


class INPUT(ctypes.Structure):
    _fields_ = [("type", wt.DWORD), ("u", _INPUTUNION)]


user32.SendInput.argtypes = [wt.UINT, ctypes.POINTER(INPUT), ctypes.c_int]


def _key(vk=0, scan=0, flags=0):
    i = INPUT(type=1)
    i.u.ki = KEYBDINPUT(vk, scan, flags, 0, 0)
    return i


def _send(events):
    arr = (INPUT * len(events))(*events)
    if user32.SendInput(len(events), arr, ctypes.sizeof(INPUT)) != len(events):
        raise OSError(f"SendInput failed: {ctypes.get_last_error()}")


def type_text(text):
    units = struct.unpack(f"<{len(text.encode('utf-16-le')) // 2}H", text.encode("utf-16-le"))
    events = []
    for u in units:
        events += [_key(scan=u, flags=4), _key(scan=u, flags=4 | 2)]   # KEYEVENTF_UNICODE, + KEYUP
    for i in range(0, len(events), 64):
        _send(events[i:i + 64])
        time.sleep(0.004)


def wait_hands_free(limit=8.0):
    """Wait until no key or mouse button is held, so typing never mixes with yours (a held Shift or Ctrl would
    change what Enter does) and a drag isn't cut short by the window switch. Fails after `limit` seconds."""
    end = time.time() + limit
    while time.time() < end:
        if not any(user32.GetAsyncKeyState(vk) & 0x8000 for vk in range(1, 255)):
            return
        time.sleep(0.05)
    raise DeliveryError("Your keys were busy: say it again")


def press_enter():
    _send([_key(vk=0x0D), _key(vk=0x0D, flags=2)])


user32.OpenClipboard.argtypes = [wt.HWND]
user32.GetClipboardData.argtypes = [wt.UINT]
user32.GetClipboardData.restype = wt.HANDLE
user32.SetClipboardData.argtypes = [wt.UINT, wt.HANDLE]
user32.SetClipboardData.restype = wt.HANDLE
user32.EnumClipboardFormats.argtypes = [wt.UINT]
user32.EnumClipboardFormats.restype = wt.UINT
user32.RegisterClipboardFormatW.argtypes = [wt.LPCWSTR]
user32.RegisterClipboardFormatW.restype = wt.UINT
kernel32.GlobalAlloc.argtypes = [wt.UINT, ctypes.c_size_t]
kernel32.GlobalAlloc.restype = wt.HGLOBAL
kernel32.GlobalLock.argtypes = [wt.HGLOBAL]
kernel32.GlobalLock.restype = ctypes.c_void_p
kernel32.GlobalUnlock.argtypes = [wt.HGLOBAL]
kernel32.GlobalSize.argtypes = [wt.HGLOBAL]
kernel32.GlobalSize.restype = ctypes.c_size_t
CF_DIB, CF_HDROP = 8, 15
# Clipboard formats held as drawing handles rather than memory: Windows makes them again from the others.
GDI_FORMATS = {2, 3, 9, 14, 0x80, 0x82, 0x83, 0x8E} | set(range(0x300, 0x400))


class Clipboard:
    """The Windows clipboard, opened for one use: `with Clipboard() as cb:`."""

    def __enter__(self):
        for _ in range(40):                                  # another program may hold it for a moment
            if user32.OpenClipboard(None):
                return self
            time.sleep(0.025)
        raise DeliveryError("The clipboard is busy: send it again")

    def __exit__(self, *exc):
        user32.CloseClipboard()

    def read_all(self):
        """Everything on it, as [(format, bytes)]."""
        out, fmt = [], 0
        while fmt := user32.EnumClipboardFormats(fmt):
            if fmt in GDI_FORMATS:
                continue
            h = user32.GetClipboardData(fmt)
            if not h:
                continue                                     # promised by a program that then didn't give it
            p = kernel32.GlobalLock(h)
            if p:
                out.append((fmt, ctypes.string_at(p, kernel32.GlobalSize(h))))
                kernel32.GlobalUnlock(h)
        return out

    def write(self, items):
        """Replace what is on it with [(format, bytes)]."""
        user32.EmptyClipboard()
        for fmt, data in items:
            h = kernel32.GlobalAlloc(0x0002, max(1, len(data)))   # GMEM_MOVEABLE: the clipboard owns it from here
            ctypes.memmove(kernel32.GlobalLock(h), data, len(data))
            kernel32.GlobalUnlock(h)
            if not user32.SetClipboardData(fmt, h):
                raise OSError(f"SetClipboardData failed: {ctypes.get_last_error()}")


def file_drop(paths):
    """Clipboard contents that say "these files were copied", as File Explorer's Copy does."""
    names = "".join(str(p) + "\0" for p in paths) + "\0"
    dropfiles = struct.pack("<IiiII", 20, 0, 0, 0, 1)        # DROPFILES: names follow at byte 20, wide characters
    return [(CF_HDROP, dropfiles + names.encode("utf-16-le")),
            (user32.RegisterClipboardFormatW("Preferred DropEffect"), struct.pack("<I", 1))]   # copy, not move


_exe_cache: dict[int, str] = {}


def process_exe(pid):
    if pid not in _exe_cache:
        h = kernel32.OpenProcess(0x1000, False, pid)        # PROCESS_QUERY_LIMITED_INFORMATION
        name = ""
        if h:
            buf, n = ctypes.create_unicode_buffer(1024), wt.DWORD(1024)
            if kernel32.QueryFullProcessImageNameW(h, 0, buf, ctypes.byref(n)):
                name = Path(buf.value).name.lower()
            kernel32.CloseHandle(h)
        _exe_cache[pid] = name                               # "" = a process we may not inspect
    return _exe_cache[pid]


def bring_to_front(hwnd):
    if user32.IsIconic(hwnd):
        user32.ShowWindow(hwnd, 9)                           # SW_RESTORE
    fg = user32.GetForegroundWindow()
    if fg == hwnd:
        return
    fg_thread = user32.GetWindowThreadProcessId(fg, None)
    me = kernel32.GetCurrentThreadId()
    user32.AttachThreadInput(me, fg_thread, True)
    user32.BringWindowToTop(hwnd)
    user32.SetForegroundWindow(hwnd)
    user32.AttachThreadInput(me, fg_thread, False)


def composer_app(ctrl):
    """Which app's message box this control is: 'claude', 'codex' or None."""
    if ctrl.ControlTypeName != "EditControl":
        return None
    exe = process_exe(ctrl.ProcessId)
    if exe == "claude.exe" and ctrl.Name == "Prompt":
        return "claude"
    if exe == "chatgpt.exe" and "ProseMirror" in ctrl.ClassName.split() and "Codex" in ctrl.Name:   # not a ChatGPT chat
        return "codex"                                       # ("ProseMirror-focused" is added to the class while focused)
    return None


EnumWindowsProc = ctypes.WINFUNCTYPE(wt.BOOL, wt.HWND, wt.LPARAM)
user32.IsWindowVisible.argtypes = [wt.HWND]


def app_windows(exe):
    """Visible top-level windows of a program, listed by Windows itself (UI Automation fails on windows
    that close while it walks them)."""
    found = []

    def visit(hwnd, _):
        if user32.IsWindowVisible(hwnd):
            pid = wt.DWORD()
            user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
            if process_exe(pid.value) == exe:
                found.append(hwnd)
        return True

    user32.EnumWindows(EnumWindowsProc(visit), 0)
    return found


def find_all(root, pred, depth=60, limit=50, prune=None):
    """Every element under root that pred accepts, walked by hand (the library's own search stops at the first).
    Parts that prune accepts are not looked inside."""
    found = []

    def walk(c, d):
        for ch in c.GetChildren():
            if prune is not None and prune(ch):
                continue
            if pred(ch):
                found.append(ch)
                if len(found) >= limit:
                    return
            elif d < depth:
                walk(ch, d + 1)
            if len(found) >= limit:
                return

    walk(root, 0)
    return found


MORE_OPTIONS = "More options for "


def claude_chat_title(box):
    """The title of the Claude chat a message box belongs to. Every chat pane has its own title bar (the
    "Session tools" toolbar) holding a "More options for <title>" button; the box's chat is the one whose
    title bar shares the nearest container with it. Lists elsewhere in the pane that name other chats are
    ignored. None if that container holds no title bar or more than one."""
    a = box
    for _ in range(14):
        a = a.GetParentControl()
        if a is None:
            return None
        bars = find_all(a, lambda c: c.ControlTypeName == "ToolBarControl" and c.Name == "Session tools", depth=8, limit=2, prune=in_transcript)
        if bars:
            if len(bars) > 1:
                return None
            heads = find_all(bars[0], lambda c: c.ControlTypeName == "ButtonControl" and c.Name.startswith(MORE_OPTIONS), depth=6, limit=2)
            return heads[0].Name[len(MORE_OPTIONS):] if len(heads) == 1 else None
    return None


def press_send_now(box):
    """A message sent to a Claude chat while it is still replying is queued, and the queued message shows a
    "Send now" button that hands it over at once. Press it if it appears. Only the chat's own pane (the nearest
    container with exactly one title bar) is searched, so another chat's queue is never touched."""
    pane = box
    for _ in range(14):
        up = pane.GetParentControl()
        if up is None:
            return False
        bars = find_all(up, lambda c: c.ControlTypeName == "ToolBarControl" and c.Name == "Session tools", depth=8, limit=2, prune=in_transcript)
        if len(bars) > 1:
            return False                                     # went past the chat's own pane
        pane = up
        if bars:
            break
    for delay in (0.3, 0.6, 0.9):                            # the queued message appears a moment after sending
        time.sleep(delay)
        buttons = find_all(pane, lambda c: c.ControlTypeName == "ButtonControl" and c.Name == "Send now", depth=40, limit=10)
        if buttons:
            fg = user32.GetForegroundWindow()
            buttons[-1].GetInvokePattern().Invoke()          # the newest queued message: the one just sent
            # Pressing it gives the button the chat's focus; once it goes, the focus lands on the button below
            # the message and leaves it outlined. Hand the focus back to the message box, where it was.
            time.sleep(0.15)
            box.SetFocus()
            if fg and user32.GetForegroundWindow() != fg:
                bring_to_front(fg)                           # setting the focus must not take your window
            return True
    return False


def codex_chat_title(box):
    """The Codex thread a message box belongs to: the page it sits in is named after the open thread."""
    a = box
    while a is not None and a.ControlTypeName != "DocumentControl":
        a = a.GetParentControl()
    return a.Name if a is not None else None


def attachments(app, box):
    """How many files are attached in a message box, waiting to be sent. Each shows with a "Remove <name>" button:
    Claude's in the shelf above the box's own frame, Codex's inside it."""
    around = _box_around(box, "Add" if app == "claude" else "Dictate")
    if around is None:
        raise DeliveryError("The message box has changed: can't see its attachments")
    area = around[0].GetParentControl() if app == "claude" else around[0]
    return len(find_all(area, lambda c: c.ControlTypeName == "ButtonControl" and c.Name.startswith("Remove "), depth=10))


def chat_title(app, box):
    return claude_chat_title(box) if app == "claude" else codex_chat_title(box)


def open_chats(app):
    """Every chat on screen in an app, as (title, message box)."""
    chats = []
    for hwnd in app_windows(APPS[app]["exe"]):
        win = auto.ControlFromHandle(hwnd)
        for box in find_all(win, lambda c: composer_app(c) == app, prune=in_transcript):
            title = chat_title(app, box)
            if title:
                chats.append((title, box))
    return chats


def box_text(box):
    """What is typed in a message box, with its whitespace evened out ("" when empty). Both apps draw
    suggested text in the box that isn't typed: Codex in its "placeholder" line, Claude in a span classed
    "text-placeholder" (its ghost-text completion). The box reports those as its value, so the typed text is
    read from the box's text parts instead, leaving out anything the app marks as a placeholder.
    The app redraws the box as its text changes (as a message is sent, say), and a read that meets a part that
    has just gone is read again."""
    for attempt in range(5):
        try:
            return _read_box(box)
        except COMError:
            if attempt == 4:
                raise                                        # still failing: the box itself is gone
            time.sleep(0.05)


def _read_box(box):
    parts = []

    def walk(c):
        for ch in c.GetChildren():
            if any("placeholder" in token for token in ch.ClassName.split()):
                continue
            if ch.ControlTypeName == "TextControl":
                parts.append(ch.Name)
            else:
                walk(ch)

    walk(box)
    return " ".join(" ".join(parts).split())


# ---------------------------------------------------------------- finding chats on screen

GW_HWNDNEXT, GW_HWNDPREV = 2, 3
GWL_EXSTYLE = -20
WS_EX_TOPMOST, WS_EX_NOACTIVATE = 0x00000008, 0x08000000
SWP_NOSIZE, SWP_NOMOVE, SWP_NOACTIVATE, SWP_NOOWNERZORDER = 0x1, 0x2, 0x10, 0x200
user32.GetWindowRect.argtypes = [wt.HWND, ctypes.POINTER(wt.RECT)]
user32.GetWindow.argtypes = [wt.HWND, wt.UINT]
user32.GetWindow.restype = wt.HWND
user32.IsWindow.argtypes = [wt.HWND]
user32.SetWindowPos.argtypes = [wt.HWND, wt.HWND, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int, wt.UINT]
dwmapi = ctypes.WinDLL("dwmapi")
dwmapi.DwmGetWindowAttribute.argtypes = [wt.HWND, wt.DWORD, ctypes.c_void_p, wt.DWORD]


def window_rect(hwnd):
    r = wt.RECT()
    user32.GetWindowRect(hwnd, ctypes.byref(r))
    return r.left, r.top, r.right, r.bottom


def window_pid(hwnd):
    pid = wt.DWORD()
    user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
    return pid.value


def on_screen(hwnd):
    """Shown, not minimised, and not hidden by Windows (another virtual desktop)."""
    if not (user32.IsWindow(hwnd) and user32.IsWindowVisible(hwnd)) or user32.IsIconic(hwnd):
        return False
    cloaked = wt.DWORD()
    dwmapi.DwmGetWindowAttribute(hwnd, 14, ctypes.byref(cloaked), 4)       # DWMWA_CLOAKED
    return cloaked.value == 0


def in_transcript(c):
    """Claude's conversation itself: by far the biggest part of the window, and never holds what is looked for."""
    return "epitaxy-chat-panel-body" in c.ClassName


def _rect(c):
    r = c.BoundingRectangle
    return r.left, r.top, r.right, r.bottom


def _box_around(c, button):
    """The message box around a text field: its nearest container holding the named button."""
    a = c
    for _ in range(8):
        a = a.GetParentControl()
        if a is None:
            return None
        hits = find_all(a, lambda b: b.ControlTypeName == "ButtonControl" and b.Name == button, depth=6, limit=2)
        if hits:
            return (a, hits[0]) if len(hits) == 1 else None
    return None


def scan_claude_window(hwnd):
    """[(title, model chooser rect, message box rect)] for every chat pane in a Claude window. Each pane has a
    title bar (the "Session tools" toolbar, holding "More options for <title>") at the top, its message box
    (the "Prompt" field with the "Add" button) at the bottom and the model chooser ("Model: …") under that,
    so each belongs to the nearest title bar above it in the same column."""
    win = auto.ControlFromHandle(hwnd)
    items = find_all(win, lambda c: (c.ControlTypeName == "ToolBarControl" and c.Name == "Session tools")
                     or (c.ControlTypeName == "ButtonControl" and c.Name.startswith("Model: "))
                     or (c.ControlTypeName == "EditControl" and c.Name == "Prompt"), prune=in_transcript, limit=100)
    bars, models, boxes = [], [], []
    for c in items:
        if c.ControlTypeName == "ToolBarControl":
            heads = find_all(c, lambda h: h.ControlTypeName == "ButtonControl" and h.Name.startswith(MORE_OPTIONS), depth=6, limit=2)
            if len(heads) == 1:
                bars.append((heads[0].Name[len(MORE_OPTIONS):], _rect(c)))
        elif c.ControlTypeName == "ButtonControl":
            models.append(_rect(c))
        else:
            around = _box_around(c, "Add")
            if around:
                boxes.append(_rect(around[0]))

    def title_above(r):
        cx = (r[0] + r[2]) / 2
        above = [(b[1], title) for title, b in bars if b[0] <= cx < b[2] and b[3] <= r[1]]
        return max(above)[1] if above else None

    model_of, box_of = {}, {}
    for r in models:
        model_of.setdefault(title_above(r), []).append(r)
    for r in boxes:
        box_of.setdefault(title_above(r), []).append(r)
    titles = [t for t, _ in bars]
    return [(t, model_of[t][0], box_of[t][0]) for t in model_of
            if t is not None and titles.count(t) == 1 and len(model_of[t]) == 1 and len(box_of.get(t, [])) == 1]


def scan_codex_window(hwnd):
    """[(title, model chooser rect, message box rect)] for the Codex thread open in a ChatGPT window. The
    message box is the container of the text field holding "Dictate"; the model chooser is the button just
    left of "Dictate" in its bottom row."""
    win = auto.ControlFromHandle(hwnd)
    found = []
    for field in find_all(win, lambda c: composer_app(c) == "codex", limit=4):
        around = _box_around(field, "Dictate")
        if around is None:
            continue
        box, dictate = around
        d = _rect(dictate)
        row = [_rect(b) for b in find_all(box, lambda c: c.ControlTypeName == "ButtonControl", depth=8, limit=80)]
        row = [r for r in row if abs(r[1] - d[1]) <= 6 and r[2] <= d[0] + 2 and r != d]
        if row:
            found.append((codex_chat_title(field), max(row, key=lambda r: r[2]), _rect(box)))
    return found


def scan_chats():
    """Every chat on screen, with where its model selector is and the window it is in."""
    found = []
    for app, scan in (("claude", scan_claude_window), ("codex", scan_codex_window)):
        for hwnd in app_windows(APPS[app]["exe"]):
            before = window_rect(hwnd)
            chats = scan(hwnd)
            if window_rect(hwnd) != before:
                continue                                     # moved while being read: the next scan gets it
            for title, anchor, box in chats:
                found.append({"app": app, "title": title, "hwnd": hwnd, "win": before, "anchor": anchor, "box": box})
    return found


def window_app(hwnd):
    """'claude' or 'codex' if the window belongs to one of the apps, else None."""
    if not hwnd:
        return None
    exe = process_exe(window_pid(hwnd))
    return next((app for app, a in APPS.items() if a["exe"] == exe), None)


SENT = HERE / "sent.json"                                    # what voice sent lately, for hook.py's spoken-message note


def note_unheard(messages):
    """Note messages you didn't get to hear, for hook.py to mention to their chat with your next spoken message."""
    if not messages:
        return
    path = HERE / "unheard.json"
    notes = json.loads(path.read_text(encoding="utf-8")) if path.exists() else []
    now = time.time()
    notes = [n for n in notes if now - n["time"] < 3600]
    for app, session, text in messages:
        words = " ".join(spoken_parts(text)[0].split()[:20])
        if words:
            notes.append({"app": app, "session": session, "start": words, "time": now})
            log.info("not heard, noted for the chat: %s", words)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(notes, ensure_ascii=False), encoding="utf-8")
    tmp.replace(path)


def remember_sent(app, text):
    """Add a sent message to sent.json (the last 20 from the past ten minutes)."""
    now = time.time()
    sent = json.loads(SENT.read_text(encoding="utf-8")) if SENT.exists() else []
    sent = [e for e in sent if now - e["time"] < 600][-19:] + [{"app": app, "text": text, "time": now}]
    tmp = SENT.with_suffix(".tmp")
    tmp.write_text(json.dumps(sent), encoding="utf-8")
    os.replace(tmp, SENT)


class DeliveryError(Exception):
    pass


# ---------------------------------------------------------------- text the voice reads

def spoken_parts(reply):
    """A message cleaned for speech: what is read out (the whole message up to about 160 words, ending at a
    sentence) and the rest, kept for "read the rest"."""
    s = re.split(r"(?im)^\W*sources?\W*$", reply)[0]       # a "Sources:" list at the end is for reading only
    s = re.sub(r"(?m)^\s*(?:[-*+]|\d+[.)])?\s*\[[^\]]*\]\([^)]*\)\W*$", "", s)   # lines that are only a link
    s = re.sub(r"```.*?```", "\n", s, flags=re.S)
    s = re.sub(r"^\s*\|.*\|\s*$", "\n", s, flags=re.M)
    s = re.sub(r"<[^>]+>", " ", s)
    s = re.sub(r"!\[[^\]]*\]\([^)]*\)", " ", s)
    s = re.sub(r"\[([^\]]+)\]\([^)]*\)", r"\1", s)
    s = re.sub(r"https?://\S+", " ", s)
    s = re.sub(r"`([^`]*)`", lambda m: " " if re.search(r"[\\/{}()=<>]|\.\w{1,5}$", m.group(1)) or len(m.group(1)) > 24 else m.group(1), s)
    s = re.sub(r"^\s{0,3}#{1,6}\s*", "", s, flags=re.M)
    s = re.sub(r"^\s*(?:[-*+]|\d+[.)])\s+", "", s, flags=re.M)
    s = re.sub(r"[*_~>#]+", "", s)
    lines = [ln.strip() for ln in s.splitlines() if ln.strip()]
    text = " ".join(ln if re.search(r"[.!?:…]$", ln) else ln + "." for ln in lines)
    text = re.sub(r"\s+", " ", text).strip()
    if text.strip(" .…") == "":
        return "", ""
    sentences = re.split(r"(?<=[.!?…])\s+", text)
    head, i = [], 0
    while i < len(sentences) and (not head or len(" ".join(head + [sentences[i]]).split()) <= 160):
        head.append(sentences[i])
        i += 1
    words = " ".join(head).split()
    if len(words) > 160:
        words = words[:160] + ["…"]                          # one sentence longer than the limit
    rest = " ".join(" ".join(sentences[i:]).split()[:400])
    return " ".join(words), rest


def speech_chunks(text, size=30):
    """Whole sentences grouped into pieces of about `size` words, so speech starts before the whole message is made."""
    chunks, cur = [], []
    for sentence in re.split(r"(?<=[.!?…])\s+", text):
        if cur and len(" ".join(cur + [sentence]).split()) > size:
            chunks.append(" ".join(cur))
            cur = []
        cur.append(sentence)
    if cur:
        chunks.append(" ".join(cur))
    return chunks


SWITCH = re.compile(r"^(?:switch|go|change|move)(?: voice)? (?:over )?to (.+)$")
FILLER = set("""the a an and or of to for with in on at by from my our your that this it its is was were be we i you
one ones chat chats session sessions thread threads please where which what about thing stuff doing did working
talking discussing other last""".split())


def _fold(t):
    """Lower-case words without accents or punctuation, with names that are often misheard put right
    (settings.json "heard_as")."""
    t = unicodedata.normalize("NFKD", t).encode("ascii", "ignore").decode().lower()
    for pattern, word in HEARD_AS.items():
        t = pattern.sub(word, t)
    return re.sub(r"[^a-z0-9 ]", " ", t).split()


def _like(a, b):
    """Whether two words sound like the same word: close in spelling, or one the start of the other ("work",
    "workflow")."""
    short, long_ = sorted((a, b), key=len)
    return difflib.SequenceMatcher(None, a, b).ratio() >= 0.8 or (len(short) >= 4 and long_.startswith(short))


def match_chat(said, chats):
    """The open chat (app, title) that what was said points to, or None when none fits or two fit equally.
    Names don't have to be exact or whole: any of the title's words count ("the review one"), filler
    is ignored, and "Claude" or "Codex" also fits the app. At least half of the words that matter must fit."""
    words = [w for w in _fold(said) if w not in FILLER]
    if not words:
        return None
    scored = []
    for app, title in chats:
        names = [w for w in _fold(title) if w not in FILLER] + [app]
        hits = sum(any(_like(w, n) for n in names) for w in words)
        scored.append((hits, hits / len(words), (app, title)))
    scored.sort(reverse=True)
    best = scored[0] if scored else None
    if not best or best[0] == 0 or best[1] < 0.5 or (len(scored) > 1 and scored[1][:2] == best[:2]):
        return None
    return best[2]


def _norm(t):
    return re.sub(r"[^a-z0-9' ]", "", t.lower()).strip()


# ---------------------------------------------------------------- audio

class Vad:
    """Silero voice-activity model (the copy bundled with faster-whisper), one 32 ms frame at a time."""

    def __init__(self):
        opts = ort.SessionOptions()
        opts.intra_op_num_threads = opts.inter_op_num_threads = 1
        path = Path(faster_whisper.__file__).parent / "assets" / "silero_vad_v6.onnx"
        self.session = ort.InferenceSession(str(path), sess_options=opts, providers=["CPUExecutionProvider"])
        self.h = np.zeros((1, 1, 128), np.float32)
        self.c = np.zeros((1, 1, 128), np.float32)
        self.ctx = np.zeros(64, np.float32)

    def __call__(self, frame):
        x = np.concatenate([self.ctx, frame]).reshape(1, 576).astype(np.float32)
        prob, self.h, self.c = self.session.run(None, {"input": x, "h": self.h, "c": self.c})
        self.ctx = frame[-64:]
        return float(np.ravel(prob)[0])


def read_wav_16k(path):
    with wave.open(str(path), "rb") as w:
        sr, ch = w.getframerate(), w.getnchannels()
        a = np.frombuffer(w.readframes(w.getnframes()), np.int16).astype(np.float32) / 32768
    a = a.reshape(-1, ch).mean(axis=1)
    return np.interp(np.arange(0, len(a), sr / RATE), np.arange(len(a)), a).astype(np.float32)


def write_wav(path, samples, sr):
    with wave.open(str(path), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(sr)
        w.writeframes((np.clip(samples, -1, 1) * 32767).astype(np.int16).tobytes())


# ---------------------------------------------------------------- the voice

class Speaker:
    def __init__(self, bridge, save_dir=None):
        self.bridge = bridge
        if NVIDIA:
            ort.preload_dlls()                               # the CUDA libraries installed with onnxruntime-gpu
            session = ort.InferenceSession(str(MODELS / "kokoro-v1.0.onnx"), providers=["CUDAExecutionProvider"])
            if "CUDAExecutionProvider" not in session.get_providers():
                raise RuntimeError("the voice model didn't get the graphics card")  # on the processor it is 4x slower
        else:
            # Kokoro's model has an upsampling step DirectML rejects ("parameter is incorrect" on a
            # ConvTranspose, on any card), so away from NVIDIA the voice runs on the processor: about
            # 1.5 seconds to make 5 seconds of speech, and replies are made a piece at a time.
            session = ort.InferenceSession(str(MODELS / "kokoro-v1.0.onnx"), providers=["CPUExecutionProvider"])
        self.kokoro = Kokoro.from_session(session, str(MODELS / "voices-v1.0.bin"))
        self.q = queue.Queue()
        self.playing = False
        self.rest = ""
        self.last_said, self.last_said_at = "", 0.0
        self.listener = None
        self.save_dir = save_dir
        self.heard_lately = {}                               # message text -> when it came, so none is read twice
        self.cancelled = False                               # set by stop(): drop the rest of the message
        self.busy = False                                    # a message is being read (between pieces too)
        self.paused = False                                  # stopped by your voice: replay the piece unless you sent something
        self.current = None                                  # (app, session, text) of the message being read
        self.synth = ThreadPoolExecutor(1)                   # makes the next piece while one plays
        self.phone = None                                    # the Phone link; replies play there while a phone has voice on

    def say(self, app, session, text):
        """Queue a message to be read out. The same message can arrive twice (a Claude reply comes both while it
        is shown and when the turn ends); the second is dropped."""
        key, now = " ".join(text.split()), time.time()
        self.heard_lately = {k: t for k, t in self.heard_lately.items() if now - t < 600}
        if key in self.heard_lately:
            return False
        self.heard_lately[key] = now
        self.q.put((app, session, text))
        return True

    def stop(self):
        """Stop the message being read; the next one in the queue follows."""
        self.playing = False
        self.cancelled = True

    def pause(self):
        """Stop the piece being played because you started talking. If what you said turns out to be noise
        (nothing is sent), the piece is played again; a message you send clears it instead."""
        if self.playing:
            self.paused = True
            self.playing = False

    def clear(self, missed=False):
        """Stop the message being read and drop every message waiting. missed: you didn't choose to skip them
        (you sent a new message over them), so they are noted in unheard.json and the chat is told next time."""
        dropped = []
        while True:
            try:
                dropped.append(self.q.get_nowait())
            except queue.Empty:
                break
        if missed:
            if self.busy and self.current:
                dropped.insert(0, self.current)
            note_unheard([d for d in dropped if d[0] is not None])
        self.stop()

    def recently_said(self, heard):
        """True when what the mic heard is the voice itself (speakers instead of a headset)."""
        if not self.last_said or (not self.playing and time.time() - self.last_said_at > 8):
            return False
        h, s = _norm(heard), _norm(self.last_said)
        return bool(h) and (h in s or difflib.SequenceMatcher(None, h, s).ratio() > 0.6)

    def sample(self):
        """Read a sample in the voice and speed now set, straight away."""
        self.clear()
        self.q.put((None, "Sample", "This is how I'll sound reading your replies."))

    def read_rest(self):
        if self.rest:
            text, self.rest = self.rest, ""
            self.q.put((None, None, text))
        else:
            self.bridge.state.emit("error", {"text": "Nothing more to read"})

    def loop(self):
        while True:
            app, session, text = self.q.get()
            if app is None:                                  # "read the rest", or a sample from the settings card
                self._say_all(text, session or "Reading", "")
                continue
            first, rest = spoken_parts(text)
            if not first:
                continue                                     # a bare "…" reply: nothing to say
            self.rest = rest
            self.current = (app, session, text)
            self._say_all(first, session, APPS[app]["label"])
            self.current = None

    def _synth(self, text):
        name = SETTINGS["voice"]
        return self.kokoro.create(text, voice=name, speed=SETTINGS["speed"], lang=voice_lang(name))

    def _say_all(self, text, title, sub):
        """Say a message aloud piece by piece, making the next piece while the current one plays."""
        self.cancelled = False
        self.busy = True
        chunks = speech_chunks(text)
        nxt = self.synth.submit(self._synth, chunks[0])
        for i, chunk in enumerate(chunks):
            samples, sr = nxt.result()
            if i + 1 < len(chunks):
                nxt = self.synth.submit(self._synth, chunks[i + 1])
            if self.cancelled:
                break
            self._play(chunk, samples, sr, title, sub)
        self.busy = False
        self.bridge.state.emit("spoken", {})

    def watch_skip_key(self):
        """The right arrow key skips the message being read. It is only watched, never taken: the key still
        reaches the app in front, does nothing here while nothing is being read, and is left alone with Shift,
        Ctrl or Alt held (selecting text, jumping words)."""
        down = False
        while True:
            time.sleep(0.015)
            now = bool(user32.GetAsyncKeyState(VK_RIGHT) & 0x8000)
            if now and not down and self.busy and not any(user32.GetAsyncKeyState(k) & 0x8000
                                                              for k in (VK_SHIFT, VK_CONTROL, VK_MENU)):
                self.stop()
                log.info("skipped a message (right arrow)")
            down = now

    def _play(self, text, samples, sr, title, sub):
        """Play one piece, with its words captioned as they are heard."""
        self._wait_for_you()
        if self.save_dir:
            write_wav(Path(self.save_dir) / f"said-{int(time.time() * 1000)}.wav", samples, sr)
        hop = sr // 30
        env = [float(np.sqrt(np.mean(samples[i:i + hop] ** 2))) for i in range(0, len(samples), hop)]
        peak = max(env)
        env = [e / peak for e in env]
        voiced = [i for i, e in enumerate(env) if e > 0.06]
        t0, t1 = voiced[0] / 30, (voiced[-1] + 1) / 30
        # When each word is heard: spread over the speech by length, with room for the pauses at punctuation.
        words = text.split()
        weights = [len(w) + 1 + (5 if w[-1] in ".!?…:" else 2 if w[-1] in ",;" else 0) for w in words]
        times, done = [], 0
        for w in weights:
            times.append(t0 + (t1 - t0) * done / sum(weights))
            done += w
        self.last_said = text
        self.playing = True
        log.info("speaking %.1fs: %s", len(samples) / sr, text)
        self.bridge.state.emit("speaking", {"title": title, "sub": sub, "env": env, "start": time.time(),
                                            "words": list(zip(words, times))})
        while True:
            phone = self.phone if self.phone is not None and self.phone.audio else None
            if phone:                                        # a phone is connected: it plays there, not here
                phone.play(samples, sr, {"title": title, "sub": sub, "env": env, "words": list(zip(words, times))})
            elif PC_AUDIO:
                sd.play(samples, sr)
            end = time.time() + len(samples) / sr + 0.15
            while self.playing and time.time() < end:
                time.sleep(0.03)
            if phone:
                if time.time() < end:
                    phone.stop_audio()                       # skipped or talked over: cut it on the phone too
            elif PC_AUDIO:
                sd.stop()
            self.playing = False
            self.last_said_at = time.time()
            if not self.paused:
                return
            self.paused = False                              # you talked over it: wait to see whether you sent something
            self._wait_for_you()
            if self.cancelled:
                return                                       # you did: it was cleared
            log.info("carrying on after noise")
            self.playing = True
            self.bridge.state.emit("speaking", {"title": title, "sub": sub, "env": env, "start": time.time(),
                                                "words": list(zip(words, times))})

    def _wait_for_you(self):
        """Never talk over you, and wait while what you said is being turned into text and sent."""
        end = time.time() + 30
        while self.listener is not None and (self.listener.talking or self.listener.deciding) and time.time() < end:
            time.sleep(0.1)


# ---------------------------------------------------------------- the listener

class Listener:
    def __init__(self, bridge, speaker, model, input_wav=None, no_enter=False):
        self.bridge, self.speaker, self.model = bridge, speaker, model
        self.input_wav, self.no_enter = input_wav, no_enter
        self.chats = lambda: []                              # the open chats as (app, title), set once they are found
        self.work = queue.Queue()
        self.deciding = 0                                    # things you said that are still being turned into text and sent
        self.pending = False                                 # the one being handled now hasn't been released yet
        self.talking = False
        self.sleeping = False
        self.lock = threading.Lock()
        self.selected = None                                 # (app, title) of the one chat voice talks to
        self.box = None                                      # that chat's message box, as last found
        self.phone = None                                    # the Phone link; its microphone is used while it has voice on
        self.held = False                                    # you are typing on the phone: what the mic hears is dropped
        self.switched = False                                # the microphone changed (phone <-> PC) since the last frame

    def select(self, key):
        with self.lock:
            self.selected, self.box = key, None
        log.info("chat: %s", key)

    def chosen(self, app, title):
        with self.lock:
            return self.selected == (app, title)

    def _target_label(self):
        with self.lock:
            return self.selected[1] if self.selected else ""

    # Microphone -> messages.
    def frames(self):
        if self.input_wav:
            audio = np.concatenate([read_wav_16k(self.input_wav), np.zeros(RATE * 4, np.float32)])
            for i in range(0, len(audio) - CHUNK, CHUNK):
                time.sleep(FRAME_S)
                yield audio[i:i + CHUNK]
            return
        while True:
            self.switched = True                             # what was half heard came from the other microphone
            if self.phone_on():                              # a phone has voice on: its microphone, not this PC's
                while self.phone_on():
                    try:
                        yield self.phone.frames.get(timeout=0.2)
                    except queue.Empty:
                        pass
                continue
            if not PC_AUDIO:
                time.sleep(0.05)
                continue
            q = queue.Queue()
            with sd.InputStream(samplerate=RATE, blocksize=CHUNK, channels=1, dtype="float32",
                                callback=lambda data, n, t, status: q.put(data[:, 0].copy())):
                while not self.phone_on():
                    try:
                        yield q.get(timeout=0.2)
                    except queue.Empty:
                        pass

    def phone_on(self):
        return self.phone is not None and self.phone.audio

    def listen(self):
        while True:
            try:
                self._listen_once()
                if self.input_wav:
                    return
            except sd.PortAudioError:
                log.exception("microphone stopped")
                self.bridge.state.emit("error", {"text": "Microphone unavailable"})
                time.sleep(3)

    def _listen_once(self):
        vad = Vad()
        pre = deque(maxlen=PRE_ROLL_FRAMES)
        buf, run, silence, voiced, overlapped = [], 0, 0.0, 0.0, False
        for frame in self.frames():
            p = vad(frame)
            if self.held or self.switched:                   # typing on the phone, or another mic: drop anything half heard
                self.switched = False
                if self.talking:
                    self.talking, run = False, 0
                    pre.clear()
                    self.bridge.countdown.emit(0.0)
                    self.bridge.state.emit("idle", {})
                continue
            if not self.talking:
                pre.append(frame)
                run = run + 1 if p > VAD_ON else 0
                if run >= START_FRAMES:
                    self.talking = True
                    buf, silence, voiced, overlapped = list(pre), 0.0, run * FRAME_S, self.speaker.playing
                    if not self.sleeping:
                        self.bridge.state.emit("hearing", {"target": self._target_label()})
                continue
            buf.append(frame)
            if p < VAD_OFF:
                silence += FRAME_S
            else:
                silence, voiced = 0.0, voiced + FRAME_S
            overlapped |= self.speaker.playing
            if self.speaker.playing and voiced >= BARGE_IN_S:
                self.speaker.pause()
            if not self.sleeping:
                self.bridge.level.emit(min(1.0, float(np.sqrt(np.mean(frame ** 2))) * 14))
                self.bridge.countdown.emit(max(0.0, (silence - 0.3) / (SETTINGS["send_after"] - 0.3)))
            if silence >= SETTINGS["send_after"] or len(buf) * FRAME_S >= MAX_MESSAGE_S:
                keep = len(buf) - int(silence / FRAME_S) + 8
                self.talking, run = False, 0
                pre.clear()
                self.bridge.countdown.emit(0.0)
                if voiced >= MIN_SPEECH_S:
                    self.deciding += 1                       # the voice waits until this is handled
                    self.work.put((np.concatenate(buf[:keep]), voiced, overlapped))
                elif not self.sleeping:
                    self.bridge.state.emit("idle", {})

    # Messages -> text -> the chosen chat.
    def handle_loop(self):
        with auto.UIAutomationInitializerInThread():
            while True:
                item = self.work.get()
                if isinstance(item, dict):                   # a message sent from the phone: text, files or both
                    self.send_typed(item["text"], item["files"])
                    continue
                audio, voiced, overlapped = item
                if not self.sleeping:
                    self.bridge.state.emit("writing", {"target": self._target_label()})
                t0 = time.time()
                segments, _ = self.model.transcribe(audio, language="en", beam_size=5, vad_filter=False,
                                                    condition_on_previous_text=False, initial_prompt=VOCAB,
                                                    without_timestamps=True)
                text = " ".join(s.text.strip() for s in segments if s.no_speech_prob < 0.6).strip()
                log.info("heard %.1fs in %.2fs: %s", len(audio) / RATE, time.time() - t0, text)
                self.pending = True
                try:
                    self.handle(text, voiced, overlapped)
                except Exception:                            # logged and shown; the next thing you say still works
                    log.exception("couldn't act on what was heard: %r", text)
                    self.bridge.state.emit("error", {"text": "Something went wrong: say it again"})
                finally:
                    self.release()

    def send_typed(self, text, files):
        """Send a message from the phone (typed text, files from the phone, or both) to the picked chat, the same
        way as a spoken one."""
        with self.lock:
            key = self.selected
        log.info("sent from the phone: %s%s", text, "".join(f"\n  + {Path(f).name}" for f in files))
        if key is None:
            self.bridge.state.emit("error", {"text": "No chat picked"})
            return
        try:
            self.deliver(key, text, [readable_file(f) for f in files])
        except DeliveryError as e:
            log.error("not sent: %s", e)
            self.bridge.state.emit("error", {"text": str(e)})
        except Exception:
            log.exception("couldn't send what was typed: %r", text)
            self.bridge.state.emit("error", {"text": "Something went wrong: send it again"})

    def release(self):
        """What you said has been acted on: the voice may talk again."""
        if self.pending:
            self.pending = False
            self.deciding -= 1

    def handle(self, text, voiced, overlapped):
        n = _norm(text)
        if (not n or (n in HALLUCINATIONS and voiced < 1.5)
                or difflib.SequenceMatcher(None, n, _norm(VOCAB)).ratio() > 0.7
                or (overlapped and self.speaker.recently_said(text))):
            if not self.sleeping:
                self.bridge.state.emit("idle", {})
            return
        if n in ("stop listening", "stop listening please"):
            self.sleeping = True
            log.info("paused")
            self.bridge.state.emit("paused", {})
            return
        if n in ("start listening", "start listening please"):
            self.sleeping = False
            log.info("listening")
            self.bridge.state.emit("listening", {})
            return
        if n in ("close voice", "quit voice"):
            log.info("quit by voice")
            self.bridge.quit.emit()
            return
        if n in ("end voice", "end the voice", "and voice", "turn off voice", "turn voice off", "voice off"):  # "and": "end" misheard
            log.info("voice ended for this chat")
            self.speaker.clear()
            self.bridge.unpick.emit()                        # as if its Voice button were clicked off
            return
        m = SWITCH.match(n)
        if m:
            key = match_chat(m.group(1), self.chats())
            if key:                                          # otherwise it is an ordinary message ("switch to dark mode")
                log.info("switched by voice to %s", key)
                self.bridge.switch.emit(key)
                return
        if n in ("start voice", "start the voice", "start voice again", "turn on voice", "turn voice on", "voice on"):
            log.info("voice started again by voice")
            self.bridge.repick.emit()                        # back on the chat it was on before
            return
        if self.sleeping:
            return
        if n in ("read the rest", "read me the rest", "read the rest of it", "keep reading"):
            self.bridge.state.emit("idle", {})
            self.speaker.read_rest()
            return
        if n in ("stop talking", "be quiet", "quiet") or (n == "stop" and time.time() - self.speaker.last_said_at < 3):
            self.speaker.clear()
            log.info("stopped talking and cleared the queue")
            self.bridge.state.emit("idle", {})
            return
        with self.lock:
            key = self.selected
        if key is None:                                      # voice is off for every chat: only commands count
            log.info("not sent: no chat picked")
            self.bridge.state.emit("idle", {})
            return
        title = key[1]
        try:
            self.deliver(key, text)
        except DeliveryError as e:
            log.error("not sent: %s", e)
            self.bridge.state.emit("error", {"text": str(e)})

    def deliver(self, key, text, files=()):
        """Type text into the picked chat's message box and send it, with any files attached first: they are
        pasted into the box as File Explorer's Copy would leave them on the clipboard (both apps attach every
        kind of file that way, photos as pictures), and your clipboard is put back straight after. Every step
        is checked, and nothing is sent anywhere else: if the chat isn't on screen or something looks wrong, it
        stops and says why."""
        app, title = key
        t0 = time.time()
        with self.lock:
            box = self.box if self.selected == key else None
        if box is None or not self._shows(app, box, title):
            boxes = [b for t, b in open_chats(app) if t == title]
            if not boxes:
                raise DeliveryError(f"Not open: {title}")
            if len(boxes) > 1:
                raise DeliveryError(f"Two chats are called {title}")
            box = boxes[0]
            with self.lock:
                if self.selected == key:
                    self.box = box
        if box_text(box):
            raise DeliveryError(f"Unsent text already in {title}")
        if attachments(app, box):
            raise DeliveryError(f"Unsent attachments already in {title}")
        t_found = time.time()
        wait_hands_free()
        t_keys = time.time()
        prev = user32.GetForegroundWindow()
        hwnd = box.GetTopLevelControl().NativeWindowHandle
        try:
            bring_to_front(hwnd)
            box.SetFocus()
            time.sleep(0.12)
            if not self._has_focus(box):
                raise DeliveryError(f"Couldn't reach {title}")
            t_focus = time.time()
            if files:
                self._attach(app, box, title, files)
            type_text(text)
            want, end = " ".join(text.split()), time.time() + 1.5
            while box_text(box) != want and time.time() < end:  # the app shows typed text a moment later
                time.sleep(0.05)
            if box_text(box) != want:
                raise DeliveryError(f"Typing went wrong in {title}")
            if self.no_enter:
                return
            if not self._has_focus(box):
                raise DeliveryError(f"{title} lost focus before sending")
            t_typed = time.time()
            wait_hands_free(1.0)                             # a key you pressed meanwhile would change what Enter does
            press_enter()
            log.info("sent to %s in %.1fs (finding the chat %.1f, keys free %.1f, focus %.1f, attaching and typing %.1f): %s%s",
                     title, time.time() - t0, t_found - t0, t_keys - t_found, t_focus - t_keys, t_typed - t_focus, text,
                     f" + {len(files)} file{'s' if len(files) > 1 else ''}" if files else "")
            self.bridge.state.emit("sent", {"title": "Sent", "sub": ""})
        finally:
            if prev and prev != user32.GetForegroundWindow():
                time.sleep(0.08)
                bring_to_front(prev)                         # back to your window straight after Enter
        # the rest reads the app through accessibility only, so it needs no focus and runs after you have it back
        self.speaker.clear(missed=True)                      # replies before this message are stale; the chat hears what you missed
        self.release()                                       # the voice may talk again; the checks below don't need it to wait
        end = time.time() + 2
        while (box_text(box) or (files and attachments(app, box))) and time.time() < end:
            time.sleep(0.1)
        if box_text(box) or (files and attachments(app, box)):
            raise DeliveryError(f"{title} didn't take the message")
        if text:
            remember_sent(app, text)
        if app == "claude":
            try:
                log.info("pressed Send now" if press_send_now(box) else "no Send now button (the chat wasn't busy)")
            except COMError:                                 # the message is sent either way
                log.warning("couldn't look for Send now", exc_info=True)

    def _attach(self, app, box, title, files):
        """Paste files into the focused message box and wait until the app shows each of them in it."""
        with Clipboard() as cb:
            yours = cb.read_all()
            cb.write(file_drop(files))
        try:
            _send([_key(vk=VK_CONTROL), _key(vk=0x56), _key(vk=0x56, flags=2), _key(vk=VK_CONTROL, flags=2)])   # Ctrl+V
            end = time.time() + 10                           # the app reads each file before it shows
            while attachments(app, box) < len(files) and time.time() < end:
                time.sleep(0.1)
        finally:
            with Clipboard() as cb:
                cb.write(yours)
        shown = attachments(app, box)
        if shown != len(files):
            log.error("%d of %d files attached in %s: %s", shown, len(files), title, [f.name for f in files])
            raise DeliveryError(f"Only {shown} of {len(files)} files attached in {title}: not sent")
        log.info("attached %s", ", ".join(f.name for f in files))
        if not self._has_focus(box):
            raise DeliveryError(f"{title} lost focus while attaching")

    @staticmethod
    def _shows(app, box, title):
        """Whether a message box found earlier is still there and still belongs to the chat called title."""
        try:
            return chat_title(app, box) == title
        except COMError:
            return False                                     # the box is gone (pane closed or redrawn)

    @staticmethod
    def _has_focus(box):
        focused = auto.GetFocusedControl()
        return focused is not None and auto.ControlsAreSame(focused, box)



# ---------------------------------------------------------------- on screen

class Bridge(QObject):
    state = Signal(str, object)
    level = Signal(float)
    countdown = Signal(float)
    quit = Signal()
    unpick = Signal()                                        # "end voice": turn off the picked chat's Voice button
    repick = Signal()                                        # "start voice": turn it back on for the chat it was on
    switch = Signal(object)                                  # "switch to <chat>": pick that chat
    loaded = Signal(object)                                  # (speaker, listener) once the models are in
    phone_cmd = Signal(object)                               # something done on the phone page (skip, mute, pick, send, hold)


def ui_font(px, weight):
    f = QFont()
    f.setFamilies(["Segoe UI Variable Text", "Segoe UI"])
    f.setPixelSize(px)
    f.setWeight(weight)
    return f


class Pill(QWidget):
    """A capsule at the bottom of the screen: a faint line while idle, a dark pill while active.
    While a reply is read out, its words appear as they are spoken: the pill widens with them up to
    MAX_W, then the words wrap onto a second line. Words never move sideways: when a third line
    starts, the lines glide up one line together and the top one fades away."""

    W, H, PH, MAX_W = 760, 100, 36, 600
    BOX_GAP = {"claude": 14, "codex": 7}                     # above the message box (Codex's box has no inner margin)
    LINE_H, LINES = 21, 2
    BG, EDGE = QColor(24, 24, 27, 242), QColor(255, 255, 255, 26)
    FG, DIM = QColor(255, 255, 255, 236), QColor(255, 255, 255, 128)
    GREEN, RED, BLUE = QColor(48, 209, 88), QColor(255, 69, 58), QColor(100, 168, 255)
    EASE_S, SCROLL_EASE_S, WORD_IN_S, LINGER_MS = 0.085, 0.12, 0.22, 2000

    def __init__(self, bridge):
        super().__init__(None, Qt.Tool | Qt.FramelessWindowHint | Qt.WindowStaysOnTopHint
                         | Qt.WindowDoesNotAcceptFocus | Qt.WindowTransparentForInput | Qt.NoDropShadowWindowHint)
        self.setAttribute(Qt.WA_TranslucentBackground)
        self.setAttribute(Qt.WA_ShowWithoutActivating)
        self.resize(self.W, self.H)
        self.f_main, self.f_sub, self.f_cap = ui_font(13, QFont.DemiBold), ui_font(13, QFont.Normal), ui_font(15, QFont.Normal)
        self.mode, self.title, self.sub = "loading", "Starting voice", ""
        self.paused = False
        self.hover = False                                   # the mouse is over the pill (it can be clicked)
        self.hit = None                                      # the click area laid over the pill, once made
        self.levels = deque([0.0] * 5, maxlen=5)
        self.progress = 0.0
        self.speech = None                                   # the reply being read out
        self.where = None                                    # gives where the picked chat's message box is, once set
        self.max_w = self.MAX_W
        self.scroll = 0.0
        self.rect = self._target_rect()
        self.last_tick = time.time()
        self.hold = QTimer(self, singleShot=True, timeout=self._collapse)
        self.frame = QTimer(self, interval=16, timeout=self._tick)
        self.frame.start()
        bridge.state.connect(self.on_state)
        bridge.level.connect(self._set_level)
        bridge.countdown.connect(self._set_progress)

    def showEvent(self, e):
        hwnd = int(self.winId())
        ex = user32.GetWindowLongW(hwnd, -20)                # never take focus or clicks
        user32.SetWindowLongW(hwnd, -20, ex | 0x08000000 | 0x00000020 | 0x00000080)
        self._place()
        if self.hit:
            self.hit.show()

    def shape_on_screen(self):
        """The pill's shape in screen coordinates."""
        return self.rect.translated(self.x(), self.y())

    def _sync_hit(self):
        """Lay the click area over the pill's shape; the idle line gets a target big enough to hit."""
        if not self.hit:
            return
        r = self.shape_on_screen()
        if r.height() < 12:
            r = QRectF(r.center().x() - 40, r.center().y() - 12, 80, 24)
        g = r.toAlignedRect()
        if self.hit.geometry() != g:
            self.hit.setGeometry(g)

    def _wake(self):
        if not self.frame.isActive():
            self.last_tick = time.time()
            self.frame.start()

    def _set_level(self, v):
        self.levels.append(v)
        self._wake()

    def _set_progress(self, v):
        self.progress = v

    def _place(self):
        """Centred just above the picked chat's message box; with no chat picked (or it isn't showing), at the
        bottom centre of the mouse's monitor."""
        if self.follow():
            return
        screen = QGuiApplication.screenAt(QCursor.pos()) or QGuiApplication.primaryScreen()
        g = screen.availableGeometry()
        self.max_w = self.MAX_W
        self.move(g.center().x() - self.W // 2, g.bottom() - self.H - 6)

    def follow(self):
        """Keep the pill just above the picked chat's message box, wherever that is now. False if it isn't showing."""
        box = self.where() if self.where else None
        if not box:
            return False
        cx, top, width, app = box
        if self.mode != "speaking":                          # a reply being read keeps the width it was laid out for
            self.max_w = min(self.MAX_W, width)
        pos = (round(cx - self.W / 2), round(top - self.BOX_GAP[app] - (self.H - 16)))
        if (self.x(), self.y()) != pos:
            self.move(*pos)
            self._sync_hit()
        return True

    @property
    def expanded(self):
        return self.mode not in ("idle", "paused-line")

    # ---- the reply being read out

    def _speech_now(self):
        sp = self.speech
        return min(time.time(), sp["ended"]) - sp["start"] if sp["ended"] else time.time() - sp["start"]

    def _revealed(self):
        """(line, right edge) of the last word heard so far; line -1 before the first word."""
        sp, now = self.speech, self._speech_now()
        line, right = -1, 0.0
        for _word, t, x, ln, w in sp["words"]:
            if t > now:
                break
            line, right = ln, x + w
        return line, right

    def _caption_left(self, r):
        return r.left() + 14 + 22 + 10

    # ---- layout and motion

    def _target_rect(self):
        if self.mode == "speaking":
            line, right = self._revealed()
            if line <= 0:
                w, h = 14 + 22 + 10 + right + 18, self.PH
            else:
                w, h = self.max_w, self.LINES * self.LINE_H + 16
        elif self.expanded:
            w = 14 + 22 + 10 + QFontMetricsF(self.f_main).horizontalAdvance(self.title)
            if self.sub:
                w += 8 + QFontMetricsF(self.f_sub).horizontalAdvance(self.sub)
            w, h = min(self.max_w, w + 16), self.PH
        else:
            w, h = 44, 6
            return QRectF((self.W - w) / 2, self.H - 19 - h, w, h)   # the idle line sits a little higher
        return QRectF((self.W - w) / 2, self.H - 16 - h, w, h)

    def _tick(self):
        now = time.time()
        dt, self.last_tick = min(0.05, now - self.last_tick), now
        k = 1 - math.exp(-dt / self.EASE_S)
        t, r = self._target_rect(), self.rect
        self.rect = QRectF(r.x() + (t.x() - r.x()) * k, r.y() + (t.y() - r.y()) * k,
                           r.width() + (t.width() - r.width()) * k, r.height() + (t.height() - r.height()) * k)
        if self.mode == "speaking":
            goal = max(0, self._revealed()[0] - (self.LINES - 1)) * self.LINE_H
            self.scroll += (goal - self.scroll) * (1 - math.exp(-dt / self.SCROLL_EASE_S))
        settled = all(abs(a - b) < 0.2 for a, b in ((t.x(), self.rect.x()), (t.width(), self.rect.width()),
                                                    (t.y(), self.rect.y()), (t.height(), self.rect.height())))
        if settled and not self.expanded:
            self.rect = t
            self.frame.stop()                                # nothing moves while idle
        self._sync_hit()
        self.update()

    def _go(self, mode, title="", sub="", hold_ms=0):
        was = self.expanded
        title = QFontMetricsF(self.f_main).elidedText(title, Qt.ElideRight, 360)
        self.mode, self.title, self.sub = mode, title, sub
        if self.expanded and not was:
            self._place()
        self.hold.stop()
        if hold_ms:
            self.hold.start(hold_ms)
        self._wake()

    def _collapse(self):
        if self.speech and not self.speech["ended"]:
            self._go("speaking")                             # still reading a reply: show it again
        else:
            self._go("paused-line" if self.paused else "idle")

    def on_state(self, mode, info):
        if mode == "ready":                                  # the pill sits on the picked chat, so it needn't name it
            self._go("sent", "Voice on", info["hint"], 1600)
        elif mode == "hearing":
            self.progress = 0.0
            self._go("hearing", "Listening")
        elif mode == "writing":
            self._go("writing", "Writing")
        elif mode == "sent":
            self._go("sent", info["title"], info["sub"], 1300)
        elif mode == "speaking":
            if not self.expanded:
                self._place()                                # before laying out lines: the width depends on where
            room = self.max_w - (14 + 22 + 10) - 18
            fm = QFontMetricsF(self.f_cap)
            space, x, line, words = fm.horizontalAdvance(" "), 0.0, 0, []
            for word, t in info["words"]:                    # lay the reply out in lines before it starts
                w = fm.horizontalAdvance(word)
                if x > 0 and x + w > room:
                    line, x = line + 1, 0.0
                words.append((word, t, x, line, w))
                x += w + space
            self.speech = {"env": info["env"], "start": info["start"], "words": words, "ended": 0.0}
            self.scroll = 0.0
            self._go("speaking")
        elif mode == "spoken":
            self.speech["ended"] = time.time()
            if self.mode == "speaking":
                self.hold.start(self.LINGER_MS)              # leave the last words up long enough to read
        elif mode == "paused":
            self.paused = True
            self._go("paused", "Paused", "say \u201cstart listening\u201d", 1800)
        elif mode == "listening":
            self.paused = False
            self._go("sent", "Listening", "", 1100)
        elif mode == "error":
            self._go("error", info["text"], "", 3200)
        elif mode == "idle" and self.mode in ("hearing", "writing", "loading"):
            self._collapse()

    # ---- painting

    def paintEvent(self, e):
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        r = self.rect
        if r.height() < 12:                                  # the idle line
            p.setPen(QPen(QColor(0, 0, 0, 90), 1))
            p.setBrush(QColor(255, 255, 255, 235 if self.hover else 60 if self.paused else 170))
            p.drawRoundedRect(r, r.height() / 2, r.height() / 2)
            return
        rad = min(r.height() / 2, 18.0)
        p.setPen(Qt.NoPen)
        for grow, alpha in ((7, 14), (4, 24), (2, 36)):
            s = r.adjusted(-grow, -grow + 3, grow, grow + 3)
            p.setBrush(QColor(0, 0, 0, alpha))
            p.drawRoundedRect(s, rad + grow, rad + grow)
        p.setBrush(self.BG)
        p.setPen(QPen(self.EDGE, 1))
        p.drawRoundedRect(r, rad, rad)
        if r.height() < self.PH - 2 or not self.expanded:
            return
        clip = QPainterPath()
        clip.addRoundedRect(r, rad, rad)
        p.setClipPath(clip)
        gx, cy = r.left() + 14, r.center().y()
        self._glyph(p, gx, cy)
        if self.mode == "speaking":
            self._paint_caption(p, r)
            return
        x = gx + 22 + 10
        p.setFont(self.f_main)
        p.setPen(self.FG)
        p.drawText(QRectF(x, r.top(), r.right() - x - 14, r.height()), Qt.AlignVCenter | Qt.AlignLeft, self.title)
        if self.sub:
            x += QFontMetricsF(self.f_main).horizontalAdvance(self.title) + 8
            p.setFont(self.f_sub)
            p.setPen(self.DIM)
            p.drawText(QRectF(x, r.top(), r.right() - x - 14, r.height()), Qt.AlignVCenter | Qt.AlignLeft, self.sub)
        if self.mode == "hearing" and self.progress > 0:
            y, left, span = r.bottom() - 4, r.left() + rad, r.width() - 2 * rad
            p.setPen(QPen(QColor(255, 255, 255, 150), 2, Qt.SolidLine, Qt.RoundCap))
            p.drawLine(QPointF(left, y), QPointF(left + span * min(1.0, self.progress), y))

    def _paint_caption(self, p, r):
        sp = self.speech
        left, top = self._caption_left(r), r.top() + 8
        box = QRectF(left, top - 2, r.right() - 12 - left, r.height() - 12)
        if box.width() < 4:
            return
        p.save()
        p.setClipRect(box, Qt.IntersectClip)
        p.setFont(self.f_cap)
        p.setPen(self.FG)
        fm = QFontMetricsF(self.f_cap)
        base = (self.LINE_H + fm.ascent() - fm.descent()) / 2
        if r.height() < self.PH + 4:                         # one line: centre it in the capsule
            top = r.center().y() - self.LINE_H / 2
        now = self._speech_now()
        for word, t, wx, ln, ww in sp["words"]:
            if t > now:
                break
            y = ln * self.LINE_H - self.scroll               # this line's top, relative to the caption box
            if y < -self.LINE_H:
                continue                                     # glided out of view
            fade_up = max(0.0, min(1.0, 1 + y / (self.LINE_H * 0.7)))   # the top line fades as it leaves
            a = min(1.0, (now - t) / self.WORD_IN_S)
            ease = 1 - (1 - a) ** 3
            p.setOpacity(ease * fade_up)
            p.drawText(QPointF(left + wx, top + y + base + 3 * (1 - ease)), word)
        p.restore()

    def _bars(self, p, x, cy, values, color):
        p.setPen(Qt.NoPen)
        p.setBrush(color)
        for i, v in enumerate(values):
            h = 4 + 14 * max(0.0, min(1.0, v))
            p.drawRoundedRect(QRectF(x + i * 4.6, cy - h / 2, 2.8, h), 1.4, 1.4)

    def _glyph(self, p, x, cy):
        t = time.time()
        if self.mode == "hearing":
            self._bars(p, x, cy, list(self.levels), self.FG)
        elif self.mode == "speaking":
            env, k = self.speech["env"], int(self._speech_now() * 30)
            vals = [env[k - j] if 0 <= k - j < len(env) else 0.0 for j in (4, 2, 0, 1, 3)]
            self._bars(p, x, cy, vals, self.BLUE)
        elif self.mode in ("writing", "loading"):
            p.setPen(Qt.NoPen)
            for i in range(3):
                a = 0.35 + 0.65 * max(0.0, math.sin(t * 6 - i * 0.9))
                p.setBrush(QColor(255, 255, 255, int(255 * a)))
                p.drawEllipse(QPointF(x + 3 + i * 7, cy), 2.4, 2.4)
        elif self.mode == "sent":
            path = QPainterPath(QPointF(x + 3, cy))
            path.lineTo(x + 8, cy + 5)
            path.lineTo(x + 17, cy - 5)
            p.setPen(QPen(self.GREEN, 2.4, Qt.SolidLine, Qt.RoundCap, Qt.RoundJoin))
            p.setBrush(Qt.NoBrush)
            p.drawPath(path)
        elif self.mode == "paused":
            p.setPen(Qt.NoPen)
            p.setBrush(self.DIM)
            p.drawRoundedRect(QRectF(x + 5, cy - 6, 3.2, 12), 1.6, 1.6)
            p.drawRoundedRect(QRectF(x + 11, cy - 6, 3.2, 12), 1.6, 1.6)
        elif self.mode == "error":
            p.setPen(Qt.NoPen)
            p.setBrush(self.RED)
            p.drawEllipse(QPointF(x + 9, cy), 4, 4)


class PillHit(QWidget):
    """The part of the pill you can click. The pill itself lets every click through to the chat under it (its
    window is far bigger than the shape drawn), so this small window sits exactly over the shape instead.
    Clicking it opens the settings card."""

    def __init__(self, pill, on_click):
        super().__init__(None, Qt.Tool | Qt.FramelessWindowHint | Qt.WindowStaysOnTopHint
                         | Qt.WindowDoesNotAcceptFocus | Qt.NoDropShadowWindowHint)
        self.setAttribute(Qt.WA_TranslucentBackground)
        self.setAttribute(Qt.WA_ShowWithoutActivating)
        self.setCursor(Qt.PointingHandCursor)
        self.setToolTip("Voice settings")
        self.pill, self.on_click = pill, on_click

    def showEvent(self, e):
        hwnd = int(self.winId())
        user32.SetWindowLongW(hwnd, GWL_EXSTYLE, user32.GetWindowLongW(hwnd, GWL_EXSTYLE) | WS_EX_NOACTIVATE)

    def paintEvent(self, e):
        p = QPainter(self)
        p.fillRect(self.rect(), QColor(0, 0, 0, 1))          # Windows only sends clicks to pixels that aren't fully clear

    def enterEvent(self, e):
        self.pill.hover = True
        self.pill.update()

    def leaveEvent(self, e):
        self.pill.hover = False
        self.pill.update()

    def mouseReleaseEvent(self, e):
        if e.button() == Qt.LeftButton:
            self.on_click()


VOICE_GROUPS = {"af": "US woman", "am": "US man", "bf": "UK woman", "bm": "UK man"}


class VoiceRows(QStyledItemDelegate):
    """Draws the voice list as rounded rows: each lights up as the mouse comes onto it and fades as it
    leaves, and the voice in use is tinted blue with a tick."""

    H, FADE_S = 34, 0.09

    def __init__(self, combo):
        super().__init__(combo)
        self.combo, self.hovered, self.glow = combo, -1, {}
        self.f_name, self.f_group = ui_font(13, QFont.DemiBold), ui_font(12, QFont.Normal)
        self.last = time.time()
        self.timer = QTimer(self, interval=16, timeout=self._tick)
        view = combo.view()
        view.setMouseTracking(True)
        view.viewport().installEventFilter(self)

    def eventFilter(self, obj, e):
        if e.type() == QEvent.MouseMove:
            self._hover(self.combo.view().indexAt(e.position().toPoint()).row())
        elif e.type() in (QEvent.Leave, QEvent.Hide):
            self._hover(-1)
        return False

    def _hover(self, row):
        if row != self.hovered:
            self.hovered = row
            self.last = time.time()
            self.timer.start()

    def _tick(self):
        now = time.time()
        k = 1 - math.exp(-min(0.05, now - self.last) / self.FADE_S)
        self.last = now
        for row in set(self.glow) | {self.hovered}:
            target = 1.0 if row == self.hovered else 0.0
            g = self.glow.get(row, 0.0)
            g += (target - g) * k
            if abs(g - target) < 0.01:
                g = target
            if g == 0.0:
                self.glow.pop(row, None)
            else:
                self.glow[row] = g
        if all(g in (0.0, 1.0) for g in self.glow.values()):
            self.timer.stop()
        self.combo.view().viewport().update()

    def sizeHint(self, option, index):
        return QSize(option.rect.width(), self.H)

    def paint(self, p, option, index):
        p.save()
        p.setRenderHint(QPainter.Antialiasing)
        r = QRectF(option.rect).adjusted(4, 2, -4, -2)
        g = self.glow.get(index.row(), 0.0)
        chosen = index.row() == self.combo.currentIndex()
        p.setPen(Qt.NoPen)
        if chosen:
            p.setBrush(QColor(10, 132, 255, round(56 + 34 * g)))
        else:
            p.setBrush(QColor(255, 255, 255, round(22 * g)))
        p.drawRoundedRect(r, 7, 7)
        name, group = index.data().split("  \u00b7  ")
        p.setFont(self.f_name)
        p.setPen(QColor(255, 255, 255, 240 if chosen else round(200 + 40 * g)))
        p.drawText(r.adjusted(10, 0, 0, 0), Qt.AlignVCenter | Qt.AlignLeft, name)
        p.setFont(self.f_group)
        p.setPen(QColor(255, 255, 255, 150 if chosen else round(110 + 30 * g)))
        nx = r.left() + 10 + QFontMetricsF(self.f_name).horizontalAdvance(name) + 8
        p.drawText(QRectF(nx, r.top(), r.right() - nx, r.height()), Qt.AlignVCenter | Qt.AlignLeft, group)
        if chosen:                                           # a tick on the right
            p.setPen(QPen(QColor(100, 168, 255), 1.8, Qt.SolidLine, Qt.RoundCap, Qt.RoundJoin))
            x, y = r.right() - 16, r.center().y()
            p.drawPolyline([QPointF(x - 5, y), QPointF(x - 1.5, y + 3.5), QPointF(x + 5, y - 4)])
        p.restore()


class Chooser(QComboBox):
    """A drop-down with a thin chevron drawn on the right (the style sheet hides Qt's own arrow)."""

    def paintEvent(self, e):
        super().paintEvent(e)
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        p.setPen(QPen(QColor(255, 255, 255, 150), 1.5, Qt.SolidLine, Qt.RoundCap, Qt.RoundJoin))
        x, y = self.width() - 18, self.height() / 2
        p.drawPolyline([QPointF(x - 4, y - 2), QPointF(x, y + 2), QPointF(x + 4, y - 2)])

CARD_STYLE = """
QWidget { color: rgba(255,255,255,236); font-family: "Segoe UI Variable Text", "Segoe UI"; font-size: 13px; }
QLabel#title { font-weight: 600; }
QLabel#dim { color: rgba(255,255,255,128); }
QComboBox, QPushButton {
    background: rgba(255,255,255,15); border: 1px solid rgba(255,255,255,26); border-radius: 8px;
    padding: 6px 10px; min-height: 18px;
}
QComboBox:hover, QPushButton:hover { background: rgba(255,255,255,26); }
QPushButton:pressed { background: rgba(255,255,255,10); }
QComboBox::drop-down { border: none; width: 26px; }
QComboBox::down-arrow { image: none; border: none; width: 0; }
QComboBox QAbstractItemView {
    background: rgb(32,32,36); border: 1px solid rgba(255,255,255,26); border-radius: 8px; padding: 4px;
    outline: none; selection-background-color: transparent;
}
QComboBox QAbstractItemView::item { padding: 0; border: none; }
QWidget#segs { background: rgba(255,255,255,15); border: 1px solid rgba(255,255,255,26); border-radius: 9px; }
QPushButton#seg { background: transparent; border: none; border-radius: 7px; padding: 5px 0; color: rgba(255,255,255,170); }
QPushButton#seg:hover { background: rgba(255,255,255,20); color: rgba(255,255,255,236); }
QPushButton#seg:checked { background: rgba(10,132,255,80); color: white; font-weight: 600; }
QSlider::groove:horizontal { height: 4px; background: rgba(255,255,255,31); border-radius: 2px; }
QSlider::sub-page:horizontal { background: rgb(10,132,255); border-radius: 2px; }
QSlider::handle:horizontal { background: white; width: 14px; height: 14px; margin: -5px 0; border-radius: 7px; }
"""


class SettingsCard(QWidget):
    """A small card above the pill, drawn the same way: the voice, how fast it talks, and how long a pause
    sends what you said. Changes take effect at once and are saved to settings.json. Clicking anywhere else
    closes it."""

    W = 320

    def __init__(self, speaker):
        super().__init__(None, Qt.Popup | Qt.FramelessWindowHint | Qt.NoDropShadowWindowHint)
        self.setAttribute(Qt.WA_TranslucentBackground)
        self.setStyleSheet(CARD_STYLE)
        self.speaker = speaker
        self.setFixedWidth(self.W)
        col = QVBoxLayout(self)
        col.setContentsMargins(26, 22, 26, 24)               # room inside for the shadow around the card
        col.setSpacing(14)
        title = QLabel("Voice settings", objectName="title")
        col.addWidget(title)

        self.voice = Chooser()
        self.voice.setItemDelegate(VoiceRows(self.voice))
        names = sorted((n for n in speaker.kokoro.get_voices() if n[:2] in VOICE_GROUPS),
                       key=lambda n: (list(VOICE_GROUPS).index(n[:2]), n))
        for n in names:
            self.voice.addItem(f"{n[3:].capitalize()}  ·  {VOICE_GROUPS[n[:2]]}", n)
        self.voice.setCurrentIndex(names.index(SETTINGS["voice"]))
        self.voice.setMaxVisibleItems(12)
        self.voice.currentIndexChanged.connect(self._voice_changed)
        col.addLayout(self._row("Voice", self.voice))

        self.speed, self.speed_val = self._slider(80, 160, round(SETTINGS["speed"] * 100), 5)
        self.speed.valueChanged.connect(lambda v: self.speed_val.setText(f"{v / 100:.2f}×"))
        self.speed.sliderReleased.connect(self._speed_changed)
        self.speed.valueChanged.connect(lambda v: None if self.speed.isSliderDown() else self._speed_changed())
        self.speed_val.setText(f"{SETTINGS['speed']:.2f}×")
        col.addLayout(self._row("Speed", self.speed, self.speed_val))

        self.pause, self.pause_val = self._slider(10, 40, round(SETTINGS["send_after"] * 10), 1)
        self.pause.valueChanged.connect(self._pause_changed)
        self.pause_val.setText(f"{SETTINGS['send_after']:.1f} s")
        col.addLayout(self._row("Send after", self.pause, self.pause_val))

        hint = QLabel("How long you stay quiet before it sends", objectName="dim")
        hint.setWordWrap(True)
        col.addWidget(hint)

        segs = QWidget(objectName="segs")
        seg_row = QHBoxLayout(segs)
        seg_row.setContentsMargins(3, 3, 3, 3)
        seg_row.setSpacing(2)
        self.lengths = {}
        for key, label in (("short", "Short"), ("normal", "Normal"), ("detailed", "Detailed")):
            b = QPushButton(label, objectName="seg", checkable=True, autoExclusive=True)
            b.setCursor(Qt.PointingHandCursor)
            b.setChecked(SETTINGS["reply_length"] == key)
            b.clicked.connect(lambda _=False, k=key: self._length_changed(k))
            seg_row.addWidget(b, 1)
            self.lengths[key] = b
        col.addLayout(self._row("Replies", segs))
        note = QLabel("Only in voice mode", objectName="dim")
        note.setWordWrap(True)
        col.addWidget(note)

        sample = QPushButton("Play a sample")
        sample.setCursor(Qt.PointingHandCursor)
        sample.clicked.connect(speaker.sample)
        col.addWidget(sample)

    @staticmethod
    def _row(label, widget, value=None):
        row = QHBoxLayout()
        row.setSpacing(12)
        name = QLabel(label, objectName="dim")
        name.setFixedWidth(70)
        row.addWidget(name)
        row.addWidget(widget, 1)
        if value is not None:
            value.setFixedWidth(42)
            value.setAlignment(Qt.AlignRight | Qt.AlignVCenter)
            row.addWidget(value)
        return row

    @staticmethod
    def _slider(lo, hi, now, step):
        s = QSlider(Qt.Horizontal)
        s.setRange(lo, hi)
        s.setSingleStep(step)
        s.setPageStep(step * 2)
        s.setValue(now)
        s.setCursor(Qt.PointingHandCursor)
        return s, QLabel()

    def _voice_changed(self, i):
        SETTINGS["voice"] = self.voice.itemData(i)
        save_settings()
        log.info("voice set to %s", SETTINGS["voice"])
        self.speaker.sample()

    def _speed_changed(self):
        SETTINGS["speed"] = round(self.speed.value() / 100, 2)
        save_settings()
        log.info("speed set to %.2f", SETTINGS["speed"])
        self.speaker.sample()

    def _length_changed(self, key):
        SETTINGS["reply_length"] = key
        save_settings()
        log.info("reply length set to %s", key)

    def _pause_changed(self, v):
        SETTINGS["send_after"] = v / 10
        self.pause_val.setText(f"{v / 10:.1f} s")
        save_settings()

    def show_above(self, anchor):
        """Open centred above anchor (the pill's shape, in screen coordinates), kept on that screen."""
        self.adjustSize()
        screen = QGuiApplication.screenAt(anchor.center().toPoint()) or QGuiApplication.primaryScreen()
        g = screen.availableGeometry()
        x = round(anchor.center().x() - self.width() / 2)
        y = round(anchor.top() - self.height() + 10)       # +10: the card's own shadow margin
        self.move(max(g.left(), min(x, g.right() - self.width())), max(g.top(), y))
        self.show()

    def paintEvent(self, e):
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        r = QRectF(self.rect()).adjusted(12, 10, -12, -14)
        p.setPen(Qt.NoPen)
        for grow, alpha in ((7, 14), (4, 24), (2, 36)):     # the same soft shadow as the pill
            p.setBrush(QColor(0, 0, 0, alpha))
            p.drawRoundedRect(r.adjusted(-grow, -grow + 3, grow, grow + 3), 16 + grow, 16 + grow)
        p.setBrush(QColor(28, 28, 31))                       # solid, unlike the pill: it holds controls to read
        p.setPen(QPen(Pill.EDGE, 1))
        p.drawRoundedRect(r, 16, 16)


class Badge(QWidget):
    """The "Voice" button laid over a chat, just left of its model chooser. A separate small window of this
    program: the apps themselves are not changed. Clicking it picks that chat."""

    PAD = 9
    GAP = {"claude": 0, "codex": -6}                         # from the model chooser's edge (Codex's has a wider margin)

    def __init__(self, key, on_click):
        super().__init__(None, Qt.Tool | Qt.FramelessWindowHint | Qt.WindowDoesNotAcceptFocus | Qt.NoDropShadowWindowHint)
        self.setAttribute(Qt.WA_TranslucentBackground)
        self.setAttribute(Qt.WA_ShowWithoutActivating)
        self.setCursor(Qt.PointingHandCursor)
        self.key, self.on_click = key, on_click
        self.selected = self.hover = False
        self.font_ = ui_font(12, QFont.DemiBold)
        self.text_w = QFontMetricsF(self.font_).horizontalAdvance("Voice")
        self.fit(24)
        self._tip()

    def fit(self, h):
        w = int(self.PAD * 2 + 11 + 6 + self.text_w + 1)
        if (self.width(), self.height()) != (w, h):
            self.setFixedSize(w, h)

    def set_selected(self, on):
        if on != self.selected:
            self.selected = on
            self._tip()
            self.update()

    def _tip(self):
        self.setToolTip("Voice talks to this chat. Click to stop." if self.selected else "Talk to this chat by voice")

    def showEvent(self, e):
        hwnd = int(self.winId())
        user32.SetWindowLongW(hwnd, GWL_EXSTYLE, user32.GetWindowLongW(hwnd, GWL_EXSTYLE) | WS_EX_NOACTIVATE)
        super().showEvent(e)

    def enterEvent(self, e):
        self.hover = True
        self.update()

    def leaveEvent(self, e):
        self.hover = False
        self.update()

    def mousePressEvent(self, e):
        if e.button() == Qt.LeftButton:
            self.on_click(self.key)

    def paintEvent(self, e):
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        r = QRectF(self.rect()).adjusted(0.5, 0.5, -0.5, -0.5)
        rad = min(r.height() / 2, 8.0)
        if self.selected:
            p.setBrush(QColor(10, 132, 255, 66 if self.hover else 46))
            p.setPen(QPen(QColor(10, 132, 255, 170), 1))
            p.drawRoundedRect(r, rad, rad)
        elif self.hover:
            p.setPen(Qt.NoPen)
            p.setBrush(QColor(255, 255, 255, 20))
            p.drawRoundedRect(r, rad, rad)
        ink = QColor(255, 255, 255, 235 if self.selected else (205 if self.hover else 150))
        bars = QColor(10, 132, 255) if self.selected else ink
        cy = r.center().y()
        p.setPen(Qt.NoPen)
        p.setBrush(bars)
        for i, h in enumerate((5.0, 10.0, 7.0, 3.0) if not self.selected else (6.0, 11.0, 8.0, 4.0)):
            p.drawRoundedRect(QRectF(self.PAD + i * 3, cy - h / 2, 2, h), 1, 1)
        p.setFont(self.font_)
        p.setPen(ink)
        p.drawText(QRectF(self.PAD + 11 + 6, 0, self.text_w + 2, self.height()), Qt.AlignVCenter | Qt.AlignLeft, "Voice")


def to_logical(x, y):
    """A screen point in Windows pixels as Qt places windows, allowing for each screen's scaling."""
    for s in QGuiApplication.screens():
        g, dpr = s.geometry(), s.devicePixelRatio()
        if g.left() <= x < g.left() + g.width() * dpr and g.top() <= y < g.top() + g.height() * dpr:
            return int(g.left() + (x - g.left()) / dpr), int(g.top() + (y - g.top()) / dpr), dpr
    return None


class Badges(QObject):
    """Keeps a Voice button on every chat on screen. A background thread reads where the chats are about
    every two seconds while one of the apps is in front (less often otherwise, and at once when an app comes to
    the front or a window is resized); in between, each button follows
    its window as it moves, and stays just above that window in the stacking order, so other windows that
    cover the chat cover the button too."""

    scanned = Signal(object)

    def __init__(self, on_pick):
        super().__init__()
        self.on_pick, self.selected = on_pick, None
        self.found, self.badges = [], {}
        self.own_pid = os.getpid()
        self.wake = threading.Event()
        self.last_fg = None
        self.first_scan = None                               # called once the chats have first been found
        self.follow = None                                   # called each tick, to keep the pill on the picked chat
        self.scanned.connect(self._on_scan)
        threading.Thread(target=self._scan_loop, daemon=True).start()
        self.timer = QTimer(self)
        self.timer.timeout.connect(self._tick)
        self.timer.start(40)

    def set_selected(self, key):
        self.selected = key
        for k, b in self.badges.items():
            b.set_selected(k == key)

    def picked_box(self):
        """The picked chat's message box on screen, as (centre x, top, width, app) in Qt's coordinates, or None
        if it isn't showing."""
        for f in self.found:
            if (f["app"], f["title"]) == self.selected and on_screen(f["hwnd"]):
                now = window_rect(f["hwnd"])
                if (now[2] - now[0], now[3] - now[1]) != (f["win"][2] - f["win"][0], f["win"][3] - f["win"][1]):
                    return None                              # resized since it was read
                dx, dy = now[0] - f["win"][0], now[1] - f["win"][1]
                b = f["box"]
                left, right = to_logical(b[0] + dx, b[1] + dy), to_logical(b[2] + dx - 1, b[1] + dy)
                if left is None or right is None:
                    return None
                return (left[0] + right[0]) / 2, left[1], right[0] - left[0], f["app"]
        return None

    def _scan_loop(self):
        with auto.UIAutomationInitializerInThread():
            while True:
                try:
                    self.scanned.emit(scan_chats())
                except COMError:
                    log.info("a window changed while being read; reading again")   # it closed or redrew mid-walk
                front = window_app(user32.GetForegroundWindow())
                self.wake.wait(2.0 if front else 5.0)        # each read costs the apps ~0.7 s of work
                self.wake.clear()

    def _on_scan(self, found):
        first = not self.found and self.first_scan is not None
        self.found = found
        for f in found:
            key = (f["app"], f["title"])
            if key not in self.badges:
                b = Badge(key, self.on_pick)
                b.set_selected(key == self.selected)
                self.badges[key] = b
        if first:
            self.first_scan()
            self.first_scan = None

    def _tick(self):
        fg = user32.GetForegroundWindow()
        if fg != self.last_fg:
            self.last_fg = fg
            if window_app(fg):
                self.wake.set()                              # an app came to the front: read its layout now
        shown = set()
        for f in self.found:
            key, hwnd = (f["app"], f["title"]), f["hwnd"]
            b = self.badges[key]
            if key in shown or not on_screen(hwnd):
                continue
            now = window_rect(hwnd)
            if (now[2] - now[0], now[3] - now[1]) != (f["win"][2] - f["win"][0], f["win"][3] - f["win"][1]):
                self.wake.set()                              # resized: the layout moved, wait for a fresh read
                continue
            dx, dy = now[0] - f["win"][0], now[1] - f["win"][1]
            a = f["anchor"]
            spot = to_logical(a[0] + dx, a[1] + dy)
            if spot is None:
                continue
            x, y, dpr = spot
            h = round((a[3] - a[1]) / dpr)
            b.fit(h)
            pos = (x - Badge.GAP[f["app"]] - b.width(), y)
            if (b.x(), b.y()) != pos:
                b.move(*pos)
            if not b.isVisible():
                b.show()
            self._keep_above(b, hwnd)
            shown.add(key)
        for key, b in self.badges.items():
            if key not in shown and b.isVisible():
                b.hide()
        if self.follow:
            self.follow()

    def _keep_above(self, badge, owner):
        """Put the button directly above its chat's window when anything else has come between them."""
        bh = int(badge.winId())
        h = user32.GetWindow(bh, GW_HWNDNEXT)
        while h:
            if h == owner:
                return
            if user32.IsWindowVisible(h) and window_pid(h) != self.own_pid:
                break
            h = user32.GetWindow(h, GW_HWNDNEXT)
        above = user32.GetWindow(owner, GW_HWNDPREV)
        if above and user32.GetWindowLongW(above, GWL_EXSTYLE) & WS_EX_TOPMOST:
            above = None                                     # the chat's window is the top ordinary window
        user32.SetWindowPos(bh, above or 0, 0, 0, 0, 0, SWP_NOMOVE | SWP_NOSIZE | SWP_NOACTIVATE | SWP_NOOWNERZORDER)


def light_taskbar():
    with winreg.OpenKey(winreg.HKEY_CURRENT_USER, r"Software\Microsoft\Windows\CurrentVersion\Themes\Personalize") as k:
        return winreg.QueryValueEx(k, "SystemUsesLightTheme")[0] == 1


def app_icon(paused):
    """The tray shows the program's own icon (voice.ico); faded while listening is paused."""
    icon = QIcon(str(HERE / "voice.ico"))
    if not paused:
        return icon
    pm = icon.pixmap(64, 64)
    faded = QPixmap(pm.size())
    faded.fill(Qt.transparent)
    p = QPainter(faded)
    p.setOpacity(0.4)
    p.drawPixmap(0, 0, pm)
    p.end()
    return QIcon(faded)


class Tray(QSystemTrayIcon):
    def __init__(self, bridge, listener_ref, show_phone):
        super().__init__(app_icon(False))
        self.bridge, self.listener_ref = bridge, listener_ref
        menu = QMenu()
        self.talking = QAction("No chat picked", menu)
        self.talking.setEnabled(False)
        menu.addAction(self.talking)
        menu.addSeparator()
        self.toggle = QAction("Pause listening", menu)
        self.toggle.triggered.connect(self.flip)
        menu.addAction(self.toggle)
        menu.addAction("Phone address", show_phone)
        menu.addSeparator()
        menu.addAction("Turn off voice", bridge.quit.emit)
        self.setContextMenu(menu)
        self.menu = menu
        self.activated.connect(lambda reason: self.flip() if reason == QSystemTrayIcon.Trigger else None)
        bridge.state.connect(self.on_state)
        self.setToolTip("Voice: starting")

    def set_chat(self, key):
        self.talking.setText(f"Talking to {key[1]}" if key else "No chat picked")

    def flip(self):
        listener = self.listener_ref()
        if listener is None:
            return
        listener.sleeping = not listener.sleeping
        self.bridge.state.emit("paused" if listener.sleeping else "listening", {})

    def on_state(self, mode, info):
        if mode in ("paused", "listening", "ready"):
            paused = mode == "paused"
            self.setIcon(app_icon(paused))
            self.toggle.setText("Resume listening" if paused else "Pause listening")
            self.setToolTip("Voice: paused" if paused else "Voice: listening")


# ---------------------------------------------------------------- the phone

def phone_key():
    """The secret the phone's address carries (made on first run, kept in phone.key, which git ignores)."""
    if not PHONE_KEY.exists():
        PHONE_KEY.write_text(secrets.token_urlsafe(24), encoding="utf-8")
        log.info("made a new phone key")
    return PHONE_KEY.read_text(encoding="utf-8").strip()


def unique_path(folder, name):
    """folder/name made safe for Windows, with " (2)", " (3)"… added before the extension if it is taken."""
    name = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", Path(name.replace("\\", "/")).name).strip(" .") or "file"
    stem, ext = os.path.splitext(name)
    path, n = folder / name, 1
    while path.exists():
        n += 1
        path = folder / f"{stem} ({n}){ext}"
    return path


def readable_file(path):
    """A file from the phone as the apps can read it: a HEIC photo (an iPhone's own format) becomes a JPEG
    beside it, and the HEIC is deleted."""
    path = Path(path)
    if path.suffix.lower() not in (".heic", ".heif"):
        return path
    import pillow_heif
    from PIL import Image
    pillow_heif.register_heif_opener()
    with Image.open(path) as im:
        jpg = unique_path(path.parent, path.stem + ".jpg")
        im.convert("RGB").save(jpg, "JPEG", quality=92, exif=im.getexif())
    path.unlink()
    log.info("converted %s to %s", path.name, jpg.name)
    return jpg


def phone_image(raw):
    """An image for the phone's chat view, as a data URL no wider or taller than 1100 pixels."""
    img = QImage.fromData(raw)
    if img.isNull():
        raise ValueError("not an image")
    if max(img.width(), img.height()) > 1100:
        img = img.scaled(1100, 1100, Qt.KeepAspectRatio, Qt.SmoothTransformation)
    kind = "PNG" if img.hasAlphaChannel() else "JPEG"
    buf = QBuffer()
    buf.open(QBuffer.WriteOnly)
    img.save(buf, kind, 80)
    return f"data:image/{kind.lower()};base64," + base64.b64encode(bytes(buf.data())).decode()


def tool_line(name, inp):
    """A tool call as one short line: its name and what it was for."""
    name = name.split("__")[-1]                              # mcp__server__tool -> tool
    detail = next((inp[k] for k in ("description", "command", "file_path", "pattern", "url", "query", "prompt", "path")
                   if isinstance(inp.get(k), str) and inp[k].strip()), "")
    detail = detail.strip().splitlines()[0] if detail else ""
    if len(detail) > 90:
        detail = detail[:88] + "…"
    return f"{name} · {detail}" if detail else name


def claude_items(e):
    """What the phone shows for one Claude Code transcript entry."""
    if e.get("isSidechain") or e.get("isMeta") or e.get("isCompactSummary"):
        return []                                            # an agent's work, or text the app added itself
    role, content = e["type"], e["message"]["content"]
    if isinstance(content, str):
        content = [{"type": "text", "text": content}]
    out, texts, images = [], [], []
    for b in content:
        kind = b["type"]
        if kind == "text":
            text = b["text"].strip()
            if text and not (role == "user" and text.startswith("<")):   # tags the app puts in your turn
                texts.append(text)
        elif kind == "image":
            images.append(phone_image(base64.b64decode(b["source"]["data"])))
        elif kind == "tool_use":
            out.append({"role": "tool", "text": tool_line(b["name"], b["input"])})
        elif kind == "tool_result" and isinstance(b.get("content"), list):
            shots = [phone_image(base64.b64decode(s["source"]["data"])) for s in b["content"] if s.get("type") == "image"]
            if shots:
                out.append({"role": "tool", "images": shots})
    if texts or images:
        out.insert(0, {"role": role, "text": "\n\n".join(texts), "images": images})
    return out


def _local_image(path):
    p = Path(path)
    if not p.exists():
        return None
    return phone_image(p.read_bytes())


def codex_items(e):
    """What the phone shows for one line of a Codex thread's rollout file."""
    p = e.get("payload", {})
    if p.get("type") != "item_completed":
        return []
    it = p["item"]
    kind = it["type"]
    if kind == "UserMessage":
        text = "\n\n".join(c["text"].strip() for c in it["content"] if c["type"] == "text" and c["text"].strip())
        shots = [_local_image(c["path"]) for c in it["content"] if c["type"] == "local_image"]
        gone = shots.count(None)
        out = [{"role": "user", "text": text, "images": [s for s in shots if s]}]
        if gone:
            out.append({"role": "tool", "text": f"{gone} attached image{'s' if gone > 1 else ''} no longer on the PC"})
        return out
    if kind == "AgentMessage":
        text = "".join(c["text"] for c in it["content"] if c["type"] == "Text").strip()
        return [{"role": "assistant", "text": text, "images": []}] if text else []
    if kind == "CommandExecution":
        return [{"role": "tool", "text": tool_line("Shell", {"command": it["command"][-1]})}]
    if kind == "McpToolCall":
        return [{"role": "tool", "text": f"{it['server']} · {it['tool']}"}]
    if kind == "Extension":
        return [{"role": "tool", "text": tool_line(it["kind"], {"query": it.get("query") or ""})}]
    if kind == "FileChange":
        return [{"role": "tool", "text": "Edited " + ", ".join(Path(f).name for f in it["changes"])}]
    if kind == "ImageView":
        shot = _local_image(urllib.request.url2pathname(urlsplit(it["path"]).path))
        return [{"role": "tool", "images": [shot]} if shot else {"role": "tool", "text": "Viewed an image no longer on the PC"}]
    return []


def chat_items(app, line):
    """The chat view's items for one transcript line (none for most lines: they are bookkeeping)."""
    line = line.strip()
    if not line:
        return []
    if app == "claude" and b'"type":"user"' not in line and b'"type":"assistant"' not in line:
        return []
    if app == "codex" and b'"item_completed"' not in line:
        return []
    try:
        return (claude_items if app == "claude" else codex_items)(json.loads(line))
    except Exception:                                        # shown in the chat, not hidden
        log.exception("couldn't read a transcript line for the phone: %r", line[:200])
        return [{"role": "tool", "text": "A message here couldn't be read (see voice.log)"}]


def find_transcript(key):
    """The file a chat's conversation is saved in. A Claude chat: the transcript its hooks named (they post it to
    /transcript), or else the newest recent Claude Code transcript with the chat's title. A Codex thread: its
    rollout file, found through Codex's index of thread names."""
    app, title = key
    if app == "claude":
        if key in Reply.transcripts:
            return Path(Reply.transcripts[key])
        cutoff = time.time() - 3 * 86400
        files = [f for f in (Path.home() / ".claude" / "projects").glob("*/*.jsonl") if f.stat().st_mtime > cutoff]
        for f in sorted(files, key=lambda f: f.stat().st_mtime, reverse=True):
            entry, name = hook.claude_session(f)
            if name == title and entry in ("claude-desktop", "cli"):
                return f
        return None
    codex = Path(os.environ["CODEX_HOME"]) if "CODEX_HOME" in os.environ else Path.home() / ".codex"
    for line in reversed((codex / "session_index.jsonl").read_text(encoding="utf-8").splitlines()):
        item = json.loads(line)
        if item["thread_name"] == title:
            found = sorted((codex / "sessions").glob(f"*/*/*/rollout-*-{item['id']}.jsonl"))
            return found[-1] if found else None
    return None


def read_back(app, path, end, want=100):
    """About `want` chat items saved before byte `end` of a transcript, read backwards from there.
    Returns (items, offset of the first line read: 0 when the start was reached)."""
    items, pos, carry = [], end, b""
    with open(path, "rb") as f:
        while pos > 0 and len(items) < want:
            n = min(4 << 20, pos)
            pos -= n
            f.seek(pos)
            lines = (f.read(n) + carry).split(b"\n")
            carry = lines.pop(0) if pos > 0 else b""         # the first line may be cut: read it with the next chunk
            new = []
            for line in lines:
                new += chat_items(app, line)
            items = new + items
    return items, pos + len(carry)


class Feed:
    """Keeps the phone's chat view showing the picked chat: its recent messages when the phone connects or another
    chat is picked, each new one as it is saved, and older ones when the page scrolls to the top."""

    def __init__(self, phone):
        self.phone = phone
        self.gen = 0                                         # bumped when the view must start again
        self.wake = threading.Event()
        self.older = queue.Queue()
        threading.Thread(target=self._loop, daemon=True, name="phone feed").start()

    def restart(self):
        self.gen += 1
        self.wake.set()

    def more(self, chat, before):
        self.older.put((chat, before))
        self.wake.set()

    def _loop(self):
        gen, key, path, offset, tail, look_at = None, None, None, 0, b"", 0.0
        while True:
            self.wake.wait(0.4)
            self.wake.clear()
            if self.phone.ws is None:
                gen = None
                continue
            if gen != self.gen:                              # a new phone, or another chat picked
                gen, key, path, look_at = self.gen, self.phone.selected, None, 0.0
                if key is None:
                    self.phone.send_json({"type": "history", "chat": gen, "items": [], "more": 0,
                                          "note": "No chat picked"})
                    continue
            if key is None:
                continue
            if key[0] == "claude" and path is not None and key in Reply.transcripts and Path(Reply.transcripts[key]) != path:
                path = None                                  # the chat's hook named its transcript: follow that one
            if path is None:
                if time.time() < look_at:
                    continue
                path = find_transcript(key)
                if path is None:
                    if look_at == 0.0:
                        log.info("no saved conversation found for %s yet", key[1])
                        self.phone.send_json({"type": "history", "chat": gen, "items": [], "more": 0,
                                              "note": "This chat's messages show once it has saved one"})
                    look_at = time.time() + 5
                    continue
                end = path.stat().st_size                    # start after the last whole line
                with open(path, "rb") as f:
                    while end > 0:
                        f.seek(max(0, end - 65536))
                        chunk = f.read(end - max(0, end - 65536))
                        if b"\n" in chunk:
                            end -= len(chunk) - chunk.rindex(b"\n") - 1
                            break
                        end -= len(chunk)
                items, start = read_back(key[0], path, end)
                offset, tail = end, b""
                log.info("phone shows %s from %s (%d items)", key[1], path.name, len(items))
                self.phone.send_json({"type": "history", "chat": gen, "items": items, "more": start})
            while not self.older.empty():
                chat, before = self.older.get()
                if chat == gen:
                    items, start = read_back(key[0], path, before)
                    self.phone.send_json({"type": "older", "chat": gen, "items": items, "more": start})
            with open(path, "rb") as f:
                f.seek(offset)
                data = f.read()
            offset += len(data)
            *lines, tail = (tail + data).split(b"\n")
            items = [i for line in lines for i in chat_items(key[0], line)]
            if items:
                self.phone.send_json({"type": "append", "chat": gen, "items": items})


class Phone:
    """The phone page (phone.html) and its link, served on 127.0.0.1 only; `tailscale serve` gives it the HTTPS
    address an iPhone needs. The page and voice talk over one WebSocket: the phone's microphone comes in as 16 kHz
    16-bit audio, and voice's state, captions, reply speech and the picked chat's conversation go out. While the
    phone has voice on, its microphone and speaker take the place of this PC's. One phone at a time: a new one
    takes over. Every request but the page itself needs the key from phone.key."""

    def __init__(self, bridge, port):
        self.bridge, self.port = bridge, port
        self.key = phone_key()
        self.page = (HERE / "phone.html").read_text(encoding="utf-8")
        self.ws = None
        self.audio = False                                   # the phone's microphone and speaker are voice's now
        self.frames = queue.Queue()
        self.rest = np.zeros(0, np.float32)
        self.selected, self.chats, self.paused = None, [], False
        self.uploads = {}                                    # files arriving from the phone, by the page's id
        self.feed = Feed(self)
        self.loop = asyncio.new_event_loop()
        ready, failed = threading.Event(), []
        threading.Thread(target=self._run, args=(ready, failed), daemon=True, name="phone").start()
        ready.wait()
        if failed:
            raise failed[0]

    def _run(self, ready, failed):
        asyncio.set_event_loop(self.loop)
        self.loop.run_until_complete(self._serve(ready, failed))

    async def _serve(self, ready, failed):
        try:
            async with ws_serve(self._talk, "127.0.0.1", self.port, process_request=self._http, max_size=1 << 20):
                log.info("phone page on 127.0.0.1:%d", self.port)
                ready.set()
                await asyncio.Future()
        except OSError as e:
            failed.append(e)
            ready.set()

    def _key_ok(self, query):
        return hmac.compare_digest(parse_qs(query).get("k", [""])[0].encode(), self.key.encode())

    def _http(self, connection, request):
        url = urlsplit(request.path)
        if url.path == "/":
            r = connection.respond(200, self.page)
            del r.headers["Content-Type"]
            r.headers["Content-Type"] = "text/html; charset=utf-8"
            r.headers["Cache-Control"] = "no-store"
            return r
        if url.path == "/icon.png":                          # the home-screen icon (iOS fetches it without the key)
            r = connection.respond(200, "")
            r.body = (HERE / "icon.png").read_bytes()
            del r.headers["Content-Type"], r.headers["Content-Length"]
            r.headers["Content-Type"], r.headers["Content-Length"] = "image/png", str(len(r.body))
            r.headers["Cache-Control"] = "max-age=86400"
            return r
        if url.path == "/check":                             # lets the page tell a wrong key from a dropped link
            return connection.respond(200 if self._key_ok(url.query) else 403, "")
        if url.path == "/ws":
            if self._key_ok(url.query):
                return None                                  # on to the WebSocket
            log.warning("phone link refused: wrong key")
            return connection.respond(403, "")
        return connection.respond(404, "")

    async def _talk(self, ws):
        old, self.ws = self.ws, ws
        if old is not None:
            log.info("another phone took over")
            await old.close(4000, "Another phone took over")
        self.set_audio(False)
        log.info("phone connected")
        await ws.send(json.dumps({"type": "hello", "chats": self.chats, "selected": self.selected, "paused": self.paused}))
        self.feed.restart()
        try:
            async for msg in ws:
                if isinstance(msg, bytes):
                    self._heard(msg)
                else:
                    self._command(json.loads(msg))
        except websockets.ConnectionClosed:
            pass
        finally:
            if self.ws is ws:
                self.ws = None
                self._drop_uploads()
                self.set_audio(False)
                self.bridge.phone_cmd.emit({"type": "hold", "on": False})
                log.info("phone disconnected")

    def set_audio(self, on):
        if on == self.audio:
            return
        self.frames = queue.Queue()
        self.rest = np.zeros(0, np.float32)
        self.audio = on
        log.info("voice uses the phone's microphone and speaker" if on else "voice uses this PC's microphone and speakers")

    def _heard(self, data):
        if not self.audio:
            return
        self.rest = np.concatenate([self.rest, np.frombuffer(data, "<i2").astype(np.float32) / 32768])
        while len(self.rest) >= CHUNK:
            self.frames.put(self.rest[:CHUNK])
            self.rest = self.rest[CHUNK:]

    def _command(self, m):
        if m["type"] == "audio":
            self.set_audio(m["on"])
        elif m["type"] == "more":
            self.feed.more(m["chat"], m["before"])
        elif m["type"] in ("upload", "part"):
            self._receive(m)
        elif m["type"] == "send":
            paths = [self._finish(i) for i in m["files"]]
            if None not in paths:
                self.bridge.phone_cmd.emit({"type": "send", "text": m["text"], "files": paths})
        else:                                                # skip, mute, pick, hold: handled by the app
            self.bridge.phone_cmd.emit(m)

    # ---- files from the phone: "upload" names one, "part"s carry it in pieces, "send" hands it on with the message

    def _receive(self, m):
        if m["type"] == "upload":
            if m["size"] > MAX_FILE:
                return self._refuse(m["id"], f"{m['name']} is over {MAX_FILE >> 20} MB")
            UPLOADS.mkdir(exist_ok=True)
            path = unique_path(UPLOADS, m["name"])
            self.uploads[m["id"]] = {"path": path, "file": open(path, "wb"), "size": m["size"], "got": 0}
            log.info("receiving %s (%d bytes) from the phone", path.name, m["size"])
            return
        u = self.uploads.get(m["id"])
        if u is None or u["file"] is None:
            return                                           # already refused (and said so)
        data = base64.b64decode(m["data"])
        u["got"] += len(data)
        if u["got"] > u["size"]:
            return self._refuse(m["id"], f"{u['path'].name} came bigger than the phone said")
        u["file"].write(data)

    def _finish(self, fid):
        """The saved file for an upload, or None (said on the phone) if it didn't all arrive."""
        u = self.uploads.pop(fid, None)
        if u is None:
            log.error("the phone sent a message with a file it never started sending")
            self.bridge.state.emit("error", {"text": "A file didn't arrive: not sent"})
            return None
        if u["file"] is None:
            return None                                      # refused while arriving, and said so then
        u["file"].close()
        if u["got"] != u["size"]:
            u["path"].unlink()
            log.error("%s arrived short: %d of %d bytes", u["path"].name, u["got"], u["size"])
            self.bridge.state.emit("error", {"text": f"{u['path'].name} didn't all arrive: not sent"})
            return None
        return str(u["path"])

    def _refuse(self, fid, why):
        log.error("file from the phone refused: %s", why)
        u = self.uploads.get(fid)
        if u is not None and u["file"] is not None:
            u["file"].close()
            u["path"].unlink()
        self.uploads[fid] = {"file": None}
        self.bridge.state.emit("error", {"text": why})

    def _drop_uploads(self):
        """The phone went before sending: its half-received files are deleted."""
        for u in self.uploads.values():
            if u["file"] is not None:
                u["file"].close()
                u["path"].unlink()
                log.info("dropped %s: the phone went before sending it", u["path"].name)
        self.uploads = {}

    # ---- to the phone (from any thread)

    def _post(self, *messages):
        ws = self.ws
        if ws is None:
            return

        async def send():
            try:
                for m in messages:
                    await ws.send(m)
            except websockets.ConnectionClosed:
                pass
        asyncio.run_coroutine_threadsafe(send(), self.loop)

    def send_json(self, obj):
        self._post(json.dumps(obj))

    def play(self, samples, sr, info):
        """Send one piece of speech, with its captions, to be played on the phone."""
        pcm = (np.clip(samples, -1, 1) * 32767).astype("<i2").tobytes()
        self._post(json.dumps({"type": "audio", "sr": sr, **info}), pcm)

    def stop_audio(self):
        self._post(json.dumps({"type": "stop"}))

    def on_state(self, mode, info):
        if mode in ("paused", "listening"):
            self.paused = mode == "paused"
        if mode == "speaking" and self.audio:
            return                                           # the phone gets the speech itself, with its captions
        self.send_json({"type": "state", "mode": mode, "info": info})

    def on_level(self, v):
        if self.ws is not None:
            self.send_json({"type": "level", "v": round(v, 3)})

    def on_countdown(self, v):
        if self.ws is not None:
            self.send_json({"type": "countdown", "v": round(v, 3)})

    def set_chats(self, selected, chats):
        changed = selected != self.selected
        if not changed and chats == self.chats:
            return
        self.selected, self.chats = selected, chats
        self.send_json({"type": "chats", "chats": chats, "selected": selected})
        if changed:
            self.feed.restart()


def tailscale_address():
    """(this PC's Tailscale name, None) or (None, why there isn't one)."""
    exe = Path(os.environ["ProgramFiles"]) / "Tailscale" / "tailscale.exe"
    if not exe.exists():
        return None, "Tailscale isn't installed on this PC"
    run = subprocess.run([str(exe), "status", "--json"], capture_output=True, timeout=8,
                         creationflags=subprocess.CREATE_NO_WINDOW)
    status = json.loads(run.stdout)
    if status["BackendState"] != "Running":
        return None, "Tailscale isn't signed in on this PC"
    return status["Self"]["DNSName"].rstrip("."), None


class QrCode(QWidget):
    def __init__(self, text, size=196):
        super().__init__()
        qr = qrcode.QRCode(border=2, error_correction=qrcode.constants.ERROR_CORRECT_M)
        qr.add_data(text)
        qr.make(fit=True)
        self.m = qr.get_matrix()
        self.setFixedSize(size, size)

    def paintEvent(self, e):
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        p.setPen(Qt.NoPen)
        p.setBrush(QColor(255, 255, 255))
        p.drawRoundedRect(QRectF(self.rect()), 10, 10)
        cell = self.width() / len(self.m)
        p.setRenderHint(QPainter.Antialiasing, False)
        p.setBrush(QColor(0, 0, 0))
        for y, row in enumerate(self.m):
            for x, on in enumerate(row):
                if on:
                    p.drawRect(QRectF(x * cell, y * cell, cell + 0.5, cell + 0.5))


class PhoneCard(QWidget):
    """The phone's address with its key, as text and as a code for the iPhone's camera; opened from the tray."""

    def __init__(self, port, key):
        super().__init__(None, Qt.Popup | Qt.FramelessWindowHint | Qt.NoDropShadowWindowHint)
        self.setAttribute(Qt.WA_TranslucentBackground)
        self.setStyleSheet(CARD_STYLE)
        self.setFixedWidth(SettingsCard.W)
        col = QVBoxLayout(self)
        col.setContentsMargins(26, 22, 26, 24)
        col.setSpacing(12)
        col.addWidget(QLabel("Phone", objectName="title"))
        name, why = tailscale_address()
        serve = f"tailscale serve --bg {port}"
        if name is None:
            text = QLabel(f"{why}. Install Tailscale on this PC and the iPhone, sign in to the same account on "
                          f"both, then run this once in a terminal:", objectName="dim")
            text.setWordWrap(True)
            col.addWidget(text)
            cmd = QLabel(serve)
            cmd.setTextInteractionFlags(Qt.TextSelectableByMouse)
            col.addWidget(cmd)
            return
        url = f"https://{name}/?k={key}"
        hint = QLabel("Scan with the iPhone's camera and open it in Safari.", objectName="dim")
        hint.setWordWrap(True)
        col.addWidget(hint)
        col.addWidget(QrCode(url), 0, Qt.AlignHCenter)
        link = QLabel(url)
        link.setWordWrap(True)
        link.setTextInteractionFlags(Qt.TextSelectableByMouse)
        col.addWidget(link)
        note = QLabel(f"Needs “{serve}” run once on this PC.", objectName="dim")
        note.setWordWrap(True)
        col.addWidget(note)
        copy = QPushButton("Copy address")
        copy.setCursor(Qt.PointingHandCursor)
        copy.clicked.connect(lambda: (QGuiApplication.clipboard().setText(url), copy.setText("Copied")))
        col.addWidget(copy)

    def show_near(self, point):
        self.adjustSize()
        screen = QGuiApplication.screenAt(point) or QGuiApplication.primaryScreen()
        g = screen.availableGeometry()
        self.move(max(g.left(), min(point.x() - self.width() // 2, g.right() - self.width())),
                  max(g.top(), min(point.y() - self.height(), g.bottom() - self.height())))
        self.show()

    paintEvent = SettingsCard.paintEvent


# ---------------------------------------------------------------- wiring

CHAT_FILE = HERE / "chat.json"                               # the chat picked last time


class OnlyServer(ThreadingHTTPServer):
    """Holds the reply port alone. The standard server lets a second copy share the port on Windows, so a second
    voice would start and type everything twice; an exclusive port makes it fail and quit instead."""
    allow_reuse_address = False

    def server_bind(self):
        self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        super().server_bind()


class Reply(BaseHTTPRequestHandler):
    """Messages from hook.py. /say: a whole message. /part: a piece of a Claude message as it is shown
    (message_id, index, final, delta); the message is read once its last piece is in."""

    speaker = listener = None
    parts = {}
    transcripts = {}                                         # (app, session) -> its Claude Code transcript file
    lock = threading.Lock()

    def do_POST(self):
        if self.path == "/transcript":
            data = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            self.send_response(204)
            self.end_headers()
            Reply.transcripts[(data["app"], data["session"])] = data["path"]
            return
        if self.path not in ("/say", "/part") or Reply.speaker is None:
            self.send_response(503 if self.path in ("/say", "/part") else 404)
            self.end_headers()
            return
        data = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        self.send_response(204)
        self.end_headers()
        if not Reply.listener.chosen(data["app"], data["session"]):
            log.info("not read out: a message from %s chat %s, which isn't picked", data["app"], data["session"])
            return
        if self.path == "/say":
            Reply.speaker.say(data["app"], data["session"], data["text"])
            return
        log.info("piece %d%s of message %s", data["index"], " (last)" if data["final"] else "", data["message_id"][:8])
        with Reply.lock:
            pieces = Reply.parts.setdefault(data["message_id"], {})
            pieces[data["index"]] = data["delta"]
            if data["final"]:
                pieces["last"] = data["index"]
            last = pieces.get("last")
            if last is None or any(i not in pieces for i in range(last + 1)):
                return                                       # pieces still to come (hooks may finish out of order)
            text = "".join(pieces[i] for i in range(last + 1))
            del Reply.parts[data["message_id"]]
        Reply.speaker.say(data["app"], data["session"], text)

    def log_message(self, *args):
        pass


def watch_transcript(listener, speaker):
    """Read the picked Claude chat's messages from its transcript as each is saved. The app's hook hands a
    message over only once everything after it in the same reply (such as a command being written out) is
    done, which can be many seconds later; the transcript has each message as soon as it is finished. The
    same message arriving later from the hook is dropped as a repeat."""
    path, offset, tail = None, 0, b""
    while True:
        time.sleep(0.1)
        with listener.lock:
            key = listener.selected
        want = Reply.transcripts.get(key) if key and key[0] == "claude" else None
        if want != path:
            path, tail = want, b""
            offset = Path(path).stat().st_size if path else 0   # only what is written from now on
            if path:
                log.info("following the transcript of %s", key[1])
        if not path:
            continue
        with open(path, "rb") as f:
            f.seek(offset)
            data = f.read()
        offset += len(data)
        *lines, tail = (tail + data).split(b"\n")
        for line in lines:
            if b'"type":"assistant"' not in line:
                continue
            entry = json.loads(line)
            if entry.get("isSidechain"):
                continue                                     # an agent's work, not said to you
            for block in entry["message"]["content"]:
                if block.get("type") == "text" and block["text"].strip():
                    if speaker.say("claude", key[1], block["text"]):
                        log.info("from the transcript: %s", block["text"][:60])


MIC_SWITCHES = [  # Windows' microphone privacy switches, outermost first: (where, the switch's name in Settings)
    (winreg.HKEY_LOCAL_MACHINE, "", "Microphone access"),
    (winreg.HKEY_CURRENT_USER, "", "Let apps access your microphone"),
    (winreg.HKEY_CURRENT_USER, "\\NonPackaged", "Let desktop apps access your microphone"),
]


def mic_blocked():
    """The name of the first Windows privacy switch that keeps the microphone from this program, or None.
    When one is off, Windows hands over silence instead of failing, so voice would just never hear you."""
    base = r"Software\Microsoft\Windows\CurrentVersion\CapabilityAccessManager\ConsentStore\microphone"
    for hive, sub, name in MIC_SWITCHES:
        try:
            with winreg.OpenKey(hive, base + sub) as k:
                if winreg.QueryValueEx(k, "Value")[0] == "Deny":
                    return name
        except FileNotFoundError:
            continue                                         # never set: Windows' default, which allows it
    return None


def start(bridge, args):
    blocked = mic_blocked()
    if blocked and not args.input_wav:
        log.error("microphone blocked by Windows: %s is off", blocked)
        bridge.state.emit("error", {"text": f"Turn on \"{blocked}\" in Settings > Privacy & security > Microphone"})
        time.sleep(12)
        bridge.quit.emit()
        return
    try:
        if NVIDIA:
            model_dir = download_model("large-v3-turbo", cache_dir=str(MODELS), local_files_only=True)
            model = WhisperModel(model_dir, device="cuda", compute_type="float16")
        else:
            import whisper_dml
            model = whisper_dml.DmlWhisper(str(MODELS / whisper_dml.SUBFOLDER))
            log.info("speech recognition on %s", model.encoder_provider)
            model.transcribe(np.zeros(RATE, np.float32))  # DirectML compiles on the first call; do it now, not on your first message
        speaker = Speaker(bridge, args.save_speech)
        listener = Listener(bridge, speaker, model, args.input_wav, args.no_enter)
        speaker.listener = listener
    except Exception as e:
        log.exception("voice failed to start")
        bridge.state.emit("error", {"text": f"Voice couldn't start: {type(e).__name__}"})
        time.sleep(4)
        bridge.quit.emit()
        return
    bridge.loaded.emit((speaker, listener))


def main():
    threading.excepthook = lambda a: log.error("thread %s stopped", a.thread.name if a.thread else "?",
                                               exc_info=(a.exc_type, a.exc_value, a.exc_traceback))
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--chat", metavar="APP=TITLE", help='talk to this chat from the start, e.g. claude="My chat" (for checks)')
    ap.add_argument("--input-wav", help="use this recording instead of the microphone (for checks)")
    ap.add_argument("--no-enter", action="store_true", help="type into the message box but don't send (for checks)")
    ap.add_argument("--save-speech", help="also save what the voice says as WAV files in this folder (for checks)")
    ap.add_argument("--quit-after", type=float, help="quit after this many seconds (for checks)")
    ap.add_argument("--port", type=int, default=PORT, help="the port hook.py posts replies to (another for checks)")
    ap.add_argument("--phone-port", type=int, default=PHONE_PORT, help="the port the phone page is served on")
    ap.add_argument("--log", default=str(HERE / "voice.log"), help="where the log goes (another file for checks)")
    ap.add_argument("--phone-only", action="store_true", help="never use this PC's microphone or speakers (for checks)")
    args = ap.parse_args()
    global PC_AUDIO
    PC_AUDIO = not args.phone_only

    log.setLevel(logging.INFO)
    handler = logging.handlers.RotatingFileHandler(args.log, maxBytes=1_000_000, backupCount=1, encoding="utf-8")
    handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
    log.addHandler(handler)

    try:
        server = OnlyServer(("127.0.0.1", args.port), Reply)
    except OSError:
        log.info("already running")
        return 0
    threading.Thread(target=server.serve_forever, daemon=True).start()

    app = QApplication(sys.argv)
    app.setQuitOnLastWindowClosed(False)
    bridge = Bridge()
    bridge.quit.connect(app.quit)
    try:
        phone = Phone(bridge, args.phone_port)
    except OSError:
        log.exception("couldn't serve the phone page on port %d", args.phone_port)
        raise
    bridge.state.connect(phone.on_state)
    bridge.level.connect(phone.on_level)
    bridge.countdown.connect(phone.on_countdown)
    bridge.unpick.connect(lambda: use(None, remember=not args.chat, announce=True))

    def repick():
        if state["selected"]:
            bridge.state.emit("sent", {"title": "Voice on", "sub": ""})
        elif state["last"]:
            use(state["last"], remember=not args.chat, announce=True)
        else:
            bridge.state.emit("error", {"text": "No chat to go back to: click Voice on one"})
    bridge.repick.connect(repick)
    def switch(key):
        use(key, remember=not args.chat, announce=False)
        bridge.state.emit("sent", {"title": "Voice on", "sub": key[1] if len(key[1]) <= 40 else key[1][:38] + "…"})
    bridge.switch.connect(switch)
    state = {"listener": None, "selected": None, "last": None}   # last: the chat picked most recently
    pill = Pill(bridge)
    card = {}

    def open_settings():
        if state["listener"] is None:
            return                                           # still starting: the voices aren't loaded yet
        if "card" not in card:
            card["card"] = SettingsCard(state["listener"].speaker)
        card["card"].show_above(pill.shape_on_screen())

    pill.hit = PillHit(pill, open_settings)

    def show_phone():
        card["phone"] = PhoneCard(args.phone_port, phone.key)
        card["phone"].show_near(QCursor.pos())

    tray = Tray(bridge, lambda: state["listener"], show_phone)
    tray.show()

    def open_chat_keys():
        return list(dict.fromkeys((f["app"], f["title"]) for f in badges.found))

    def phone_cmd(m):                                        # something done on the phone page
        listener = state["listener"]
        if m["type"] == "hold":
            if listener is not None:
                listener.held = m["on"]
            return
        if listener is None:
            bridge.state.emit("error", {"text": "Voice is still starting"})
            return
        if m["type"] == "skip":
            if listener.speaker.busy:
                listener.speaker.stop()
                log.info("skipped a message (phone)")
        elif m["type"] == "mute":
            tray.flip()
        elif m["type"] == "pick":
            key = tuple(m["chat"])
            if key in open_chat_keys():
                switch(key)
            else:
                bridge.state.emit("error", {"text": f"Not open: {key[1]}"})
        elif m["type"] == "send":
            if m["text"].strip() or m["files"]:
                listener.work.put({"text": m["text"].strip(), "files": m["files"]})
        else:
            raise ValueError(f"unknown phone command {m['type']!r}")
    bridge.phone_cmd.connect(phone_cmd)

    def use(key, remember, announce):
        state["selected"] = key
        if key:
            state["last"] = key
        badges.set_selected(key)
        tray.set_chat(key)
        phone.set_chats(key, open_chat_keys())
        if state["listener"]:
            state["listener"].select(key)
        if remember:
            if key:
                CHAT_FILE.write_text(json.dumps(key), encoding="utf-8")
            elif CHAT_FILE.exists():
                CHAT_FILE.unlink()
        if announce:
            bridge.state.emit("sent", {"title": "Voice on" if key else "Voice off", "sub": "" if key else "click Voice on a chat"})

    def pick(key):                                           # a Voice button was clicked
        use(None if state["selected"] == key else key, remember=not args.chat, announce=True)

    def loaded(parts):
        speaker, listener = parts
        state["listener"] = Reply.listener = listener
        speaker.phone = listener.phone = phone
        listener.chats = lambda: [(f["app"], f["title"]) for f in badges.found]
        Reply.speaker = speaker
        listener.select(state["selected"])
        for target in (speaker.loop, speaker.watch_skip_key, listener.handle_loop, listener.listen,
                       lambda: watch_transcript(listener, speaker)):
            threading.Thread(target=target, daemon=True).start()
        log.info("ready")
        bridge.state.emit("ready", {"hint": "" if state["selected"] else "click Voice on a chat"})

    badges = Badges(pick)
    badges.scanned.connect(lambda found: phone.set_chats(state["selected"], open_chat_keys()))
    pill.where, badges.follow, badges.first_scan = badges.picked_box, pill.follow, pill.show
    bridge.loaded.connect(loaded)
    if args.chat:
        use(tuple(args.chat.split("=", 1)), remember=False, announce=False)
    elif CHAT_FILE.exists():
        use(tuple(json.loads(CHAT_FILE.read_text(encoding="utf-8"))), remember=False, announce=False)
    if args.quit_after:
        QTimer.singleShot(int(args.quit_after * 1000), app.quit)
    threading.Thread(target=start, args=(bridge, args), daemon=True).start()
    code = app.exec()
    server.shutdown()
    log.info("stopped")
    return code


if __name__ == "__main__":
    sys.exit(main())
