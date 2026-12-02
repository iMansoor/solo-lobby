"""Solo Lobby - a quiet public session in Red Dead Online.

Acts only on YOUR OWN game, on YOUR OWN PC. Two ways to cut the peer links,
both ported from the proven Solo Lobby in RDO Companion:

  Network block (default)  Firewall-blocks the game's UDP for a few seconds.
                           The game keeps running and stays connected to
                           Rockstar, so the other players time out and drop
                           while you stay in the session. Needs admin (this
                           build asks for it).
  Freeze                   Suspends the game process. No admin needed, but a
                           suspend long enough to drop peers trips Windows'
                           "not responding" detection, so freeze mode hides
                           that ghost window on a loop while it runs.

Cut length is fixed at 12s, the most stable value: long enough for the other
players to time out and drop, short enough that your own Rockstar session
survives. It is deliberately not a setting. Matchmaking slowly backfills the
lobby afterwards, which is what "Keep me solo" (re-cut on a timer) is for.

Tools that put you in a solo public session are against Rockstar's Terms of
Service and can get the account banned - the app says so and does nothing
without a click.

One file, so it builds to a single small .exe. Pure logic (version compare,
the firewall arguments, the report body, the hotkey math) sits at the top and
is covered by selftest.py; the Windows calls and the window follow.
"""
from __future__ import annotations

import atexit
import ctypes
import json
import os
import platform
import re
import subprocess
import sys
import threading
import time
import webbrowser
from ctypes import wintypes

APP_NAME = "Solo Lobby"
APP_VERSION = "1.5.0"

# A small JSON you host (a GitHub raw file works well):
#   {"version": "1.2.0", "url": "https://.../releases/latest", "notes": "..."}
UPDATE_MANIFEST_URL = "https://raw.githubusercontent.com/iMansoor/solo-lobby/main/version.json"

GAME_NAMES = {"rdr2.exe"}          # RDO runs as RDR2.exe too, so this covers both
CREATE_NO_WINDOW = 0x08000000
RULE_OUT = "SoloLobby solo (out)"
RULE_IN = "SoloLobby solo (in)"
CUT_SECONDS = 12   # fixed cut length: the most stable, tested value

# "Report a problem" posts to a small relay (relay/worker.js on Cloudflare),
# which forwards to Discord. The Discord webhook is a secret held only by the
# relay, so nothing secret ships in this app. This URL is public on purpose: the
# relay rate-limits, caps size, and blocks @mentions.
REPORT_URL = "https://solo-lobby-report.sololobby.workers.dev"


# --------------------------------------------------------------------------
# Languages. Every UI text lives in assets/i18n/en.json and ar.json, looked up
# by key with tr(). English is the default. In Arabic, counts use Arabic-Indic
# digits (ar_num) and Latin words inside a sentence (Rockstar, v1.5.0, F6) are
# wrapped in Unicode isolates so punctuation lands on the right side. The log
# and the report body sent to the developer stay in English.
# --------------------------------------------------------------------------
LANG = "en"
_STRINGS: dict = {}
FSI, PDI = "⁨", "⁩"
_LATIN_RUN = re.compile(r"[A-Za-z0-9][A-Za-z0-9.+_'%/\-]*(?: [A-Za-z0-9][A-Za-z0-9.+_'%/\-]*)*")


def load_strings(folder: str) -> None:
    for code in ("en", "ar"):
        try:
            with open(os.path.join(folder, f"{code}.json"), encoding="utf-8") as fh:
                _STRINGS[code] = json.load(fh)
        except Exception:
            _STRINGS[code] = {}


def ar_num(value) -> str:
    """Western digits to Arabic-Indic (pure, tested)."""
    return str(value).translate(str.maketrans("0123456789", "٠١٢٣٤٥٦٧٨٩"))


def ar_minutes(n: int) -> str:
    """The Arabic word for "minutes" that goes with n (pure, tested)."""
    if n == 1:
        return "دقيقة واحدة"
    if n == 2:
        return "دقيقتان"
    return "دقائق" if 3 <= n <= 10 else "دقيقة"


def isolate_latin(text: str) -> str:
    """Wrap each run of Latin text in FSI..PDI (pure, tested)."""
    return _LATIN_RUN.sub(lambda m: FSI + m.group(0) + PDI, text)


def num(value) -> str:
    """A count or time in the current language's digits."""
    return ar_num(value) if LANG == "ar" else str(value)


def tr(key: str, **values) -> str:
    table = _STRINGS.get(LANG) or {}
    text = table.get(key) or (_STRINGS.get("en") or {}).get(key) or key
    if values:
        try:
            text = text.format(**values)
        except Exception:
            pass
    return isolate_latin(text) if LANG == "ar" else text


# --------------------------------------------------------------------------
# Pure helpers (no side effects) - tested in selftest.py
# --------------------------------------------------------------------------
def parse_version(v: str) -> tuple:
    nums = [int(n) for n in re.findall(r"\d+", v or "")][:3]
    return tuple(nums + [0] * (3 - len(nums)))


def is_newer(current: str, latest: str) -> bool:
    return parse_version(latest) > parse_version(current)


def release_notes(notes) -> list:
    """The "notes" from version.json as a list of short lines. Accepts a list of
    strings or one string (one note per line, leading "-" or "*" dropped).
    Pure, tested."""
    if isinstance(notes, str):
        notes = notes.splitlines()
    if not isinstance(notes, (list, tuple)):
        return []
    out = []
    for n in notes:
        line = str(n).strip().lstrip("-*• ").strip()
        if line:
            out.append(line)
    return out[:12]


def report_body(description: str, version: str, winver: str, method: str,
                admin: bool, detected: bool, kind: str = "problem") -> str:
    """The Discord message a problem report or a suggestion becomes. The
    free-text part is capped so it cannot blow past Discord's 2000-char limit,
    and a short tag line carries the version/OS/state - nothing personal."""
    desc = (description or "").strip()[:1500]
    tags = (f"v{version} · {winver} · method={method} · "
            f"{'admin' if admin else 'non-admin'} · "
            f"RDR2 {'detected' if detected else 'not detected'}")
    heading = ("Solo Lobby suggestion" if kind == "suggestion"
               else "Solo Lobby problem report")
    return f"**{heading}**\n{desc}\n`{tags}`"


MAX_IMAGES = 3                     # per report
MAX_IMAGE_BYTES = 3 * 1024 * 1024  # per image, after re-encoding
MAX_IMAGE_SIDE = 1920              # longest edge; bigger screenshots are scaled


LOG_FILENAME = "solo-lobby-log.txt"   # name of the log attached to reports


def scrub(text: str, home: str, user: str, pc: str) -> str:
    """Blank out anything that identifies the person: their user folder path,
    Windows username and PC name. Applied to every log line before it is
    written, and again to the log before it is sent. Pure (tested)."""
    if home:
        for form in (home, home.replace("\\", "/")):   # C:\Users\x and C:/Users/x
            text = re.sub(re.escape(form), "%USERPROFILE%", text, flags=re.I)
    for name, tag in ((user, "<user>"), (pc, "<pc>")):
        if name and len(name) >= 3:
            text = re.sub(r"(?<![A-Za-z0-9])" + re.escape(name) + r"(?![A-Za-z0-9])",
                          tag, text, flags=re.I)
    return text


def build_multipart(content: str, images, boundary: str, log: bytes = b"") -> bytes:
    """A multipart/form-data body: one "content" text field, one "file" part per
    image (`images` is a list of (filename, bytes, mime)), and optionally one
    "log" text part. Pure, so it is tested without touching the network."""
    crlf = b"\r\n"
    b = boundary.encode("ascii")
    out = [b"--" + b, b'Content-Disposition: form-data; name="content"',
           b"Content-Type: text/plain; charset=utf-8", b"", content.encode("utf-8")]
    for name, data, mime in images:
        out += [b"--" + b,
                f'Content-Disposition: form-data; name="file"; filename="{name}"'.encode("utf-8"),
                f"Content-Type: {mime}".encode("ascii"), b"", data]
    if log:
        out += [b"--" + b,
                f'Content-Disposition: form-data; name="log"; filename="{LOG_FILENAME}"'.encode("ascii"),
                b"Content-Type: text/plain; charset=utf-8", b"", log]
    out += [b"--" + b + b"--", b""]
    return crlf.join(out)


def encode_image(qimage):
    """Re-encode an image for a report: scale down huge screenshots and save it
    fresh, which also strips any metadata (camera/GPS info) the original file
    carried. PNG for crisp screenshots; JPEG only if the PNG is too big.
    Returns (bytes, ext, mime), or None if it still will not fit."""
    from PySide6.QtCore import QBuffer, QByteArray, QIODevice, Qt
    img = qimage
    if max(img.width(), img.height()) > MAX_IMAGE_SIDE:
        img = img.scaled(MAX_IMAGE_SIDE, MAX_IMAGE_SIDE, Qt.KeepAspectRatio,
                         Qt.SmoothTransformation)

    def save(fmt, quality=-1):
        ba = QByteArray()
        buf = QBuffer(ba)
        buf.open(QIODevice.WriteOnly)
        img.save(buf, fmt, quality)
        buf.close()
        return bytes(ba)

    data = save("PNG")
    if len(data) <= MAX_IMAGE_BYTES:
        return data, "png", "image/png"
    data = save("JPG", 85)
    if len(data) <= MAX_IMAGE_BYTES:
        return data, "jpg", "image/jpeg"
    return None


def post_report(url: str, content: str, images=None, log: bytes = b"") -> bool:
    """POST one report to the relay, with optional images as (name, bytes,
    mime) and the app log. True on success (the relay answers 204)."""
    import urllib.request
    import uuid
    try:
        headers = {"User-Agent": "SoloLobby", "X-SoloLobby": "1"}
        if images or log:
            boundary = "SoloLobby" + uuid.uuid4().hex
            data = build_multipart(content, images or [], boundary, log)
            headers["Content-Type"] = f"multipart/form-data; boundary={boundary}"
        else:
            data = json.dumps({"content": content}).encode("utf-8")
            headers["Content-Type"] = "application/json"
        req = urllib.request.Request(url, data=data, headers=headers)
        with urllib.request.urlopen(req, timeout=40) as resp:
            return 200 <= resp.status < 300
    except Exception:
        return False


def fw_rule_name(direction: str) -> str:
    return RULE_OUT if direction == "out" else RULE_IN


def fw_create_args(exe: str, direction: str) -> str:
    """netsh arguments to add ONE disabled UDP block rule for the game. UDP is
    the key: the peer links are UDP, but the keep-alive to Rockstar is not, so
    blocking only UDP drops the other players without disconnecting you from the
    server. Created disabled, then switched on for the few seconds of the cut."""
    return (f'advfirewall firewall add rule name="{fw_rule_name(direction)}" '
            f'dir={direction} action=block program="{exe}" protocol=UDP enable=no')


def fw_enable_args(direction: str, on: bool) -> str:
    return (f'advfirewall firewall set rule name="{fw_rule_name(direction)}" '
            f'new enable={"yes" if on else "no"}')


def fw_delete_args(direction: str) -> str:
    return f'advfirewall firewall delete rule name="{fw_rule_name(direction)}"'


VK_KEYS = {
    "F1": 0x70, "F2": 0x71, "F3": 0x72, "F4": 0x73, "F5": 0x74, "F6": 0x75,
    "F7": 0x76, "F8": 0x77, "F9": 0x78, "F10": 0x79, "F11": 0x7A, "F12": 0x7B,
    "Insert": 0x2D, "Home": 0x24, "End": 0x23,
    "Page Up": 0x21, "Page Down": 0x22,
}
MOD_ALT, MOD_CONTROL, MOD_SHIFT, MOD_NOREPEAT = 0x0001, 0x0002, 0x0004, 0x4000


def hotkey_mods(ctrl: bool, alt: bool, shift: bool) -> int:
    m = MOD_NOREPEAT
    if ctrl:
        m |= MOD_CONTROL
    if alt:
        m |= MOD_ALT
    if shift:
        m |= MOD_SHIFT
    return m


def hotkey_text(key: str, ctrl: bool, alt: bool, shift: bool) -> str:
    if not key:
        return "None"
    parts = []
    if ctrl:
        parts.append("Ctrl")
    if alt:
        parts.append("Alt")
    if shift:
        parts.append("Shift")
    parts.append(key)
    return "+".join(parts)


# Recorded hotkeys. Keys that are safe on their own (they don't do anything in
# the game); every other key needs Ctrl, Alt or Shift, or the hotkey would
# swallow that key while playing (a plain "W" would stop you walking).
SAFE_ALONE_VKS = set(range(0x70, 0x88)) | {0x2D, 0x24, 0x23, 0x21, 0x22, 0x13, 0x91}
MODIFIER_VKS = {0x10, 0x11, 0x12, 0x14, 0x5B, 0x5C, 0x90, 0xA0, 0xA1, 0xA2, 0xA3, 0xA4, 0xA5}
_VK_NAMES = {
    0x2D: "Insert", 0x24: "Home", 0x23: "End", 0x21: "Page Up", 0x22: "Page Down",
    0x13: "Pause", 0x91: "Scroll Lock", 0x20: "Space", 0x09: "Tab", 0x0D: "Enter",
    0x25: "Left", 0x26: "Up", 0x27: "Right", 0x28: "Down", 0x2E: "Delete",
    0x08: "Backspace", 0xC0: "`", 0xBD: "-", 0xBB: "=", 0xDB: "[", 0xDD: "]",
    0xDC: "\\", 0xBA: ";", 0xDE: "'", 0xBC: ",", 0xBE: ".", 0xBF: "/",
    0x6A: "Num *", 0x6B: "Num +", 0x6D: "Num -", 0x6E: "Num .", 0x6F: "Num /",
}


def vk_name(vk: int) -> str:
    """A readable name for a Windows virtual-key code (pure, tested)."""
    if 0x70 <= vk <= 0x87:
        return f"F{vk - 0x6F}"
    if 0x30 <= vk <= 0x39 or 0x41 <= vk <= 0x5A:
        return chr(vk)
    if 0x60 <= vk <= 0x69:
        return f"Num {vk - 0x60}"
    return _VK_NAMES.get(vk, f"Key {vk}")


def hotkey_check(vk: int, ctrl: bool, alt: bool, shift: bool) -> str:
    """"" if this combination is a sensible hotkey, otherwise why not (pure)."""
    if not vk or vk in MODIFIER_VKS:
        return "Press a key together with Ctrl, Alt or Shift, not just those alone."
    if not (ctrl or alt or shift) and vk not in SAFE_ALONE_VKS:
        return (f"{vk_name(vk)} on its own would block that key in your game. "
                "Hold Ctrl, Alt or Shift with it.")
    return ""


# --------------------------------------------------------------------------
# Windows plumbing
# --------------------------------------------------------------------------
_kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
_ntdll = ctypes.WinDLL("ntdll")
_user32 = ctypes.WinDLL("user32", use_last_error=True)

TH32CS_SNAPPROCESS = 0x00000002
PROCESS_SUSPEND_RESUME = 0x0800
PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
SW_HIDE = 0


class PROCESSENTRY32(ctypes.Structure):
    _fields_ = [
        ("dwSize", wintypes.DWORD),
        ("cntUsage", wintypes.DWORD),
        ("th32ProcessID", wintypes.DWORD),
        ("th32DefaultHeapID", ctypes.POINTER(ctypes.c_ulong)),
        ("th32ModuleID", wintypes.DWORD),
        ("cntThreads", wintypes.DWORD),
        ("th32ParentProcessID", wintypes.DWORD),
        ("pcPriClassBase", ctypes.c_long),
        ("dwFlags", wintypes.DWORD),
        ("szExeFile", ctypes.c_char * 260),
    ]


def _setup_ctypes() -> None:
    _kernel32.CreateToolhelp32Snapshot.restype = wintypes.HANDLE
    _kernel32.CreateToolhelp32Snapshot.argtypes = [wintypes.DWORD, wintypes.DWORD]
    _kernel32.Process32First.argtypes = [wintypes.HANDLE, ctypes.POINTER(PROCESSENTRY32)]
    _kernel32.Process32Next.argtypes = [wintypes.HANDLE, ctypes.POINTER(PROCESSENTRY32)]
    _kernel32.OpenProcess.restype = wintypes.HANDLE
    _kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    _kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    _kernel32.QueryFullProcessImageNameW.argtypes = [
        wintypes.HANDLE, wintypes.DWORD, wintypes.LPWSTR, ctypes.POINTER(wintypes.DWORD)]
    _ntdll.NtSuspendProcess.argtypes = [wintypes.HANDLE]
    _ntdll.NtSuspendProcess.restype = wintypes.LONG
    _ntdll.NtResumeProcess.argtypes = [wintypes.HANDLE]
    _ntdll.NtResumeProcess.restype = wintypes.LONG


_setup_ctypes()


def _enum_processes():
    """Yield (pid, lowercase exe name) for every running process."""
    snap = _kernel32.CreateToolhelp32Snapshot(TH32CS_SNAPPROCESS, 0)
    if not snap or snap == wintypes.HANDLE(-1).value:
        return
    entry = PROCESSENTRY32()
    entry.dwSize = ctypes.sizeof(PROCESSENTRY32)
    try:
        if not _kernel32.Process32First(snap, ctypes.byref(entry)):
            return
        while True:
            yield entry.th32ProcessID, entry.szExeFile.decode("latin-1", "ignore").lower()
            if not _kernel32.Process32Next(snap, ctypes.byref(entry)):
                break
    finally:
        _kernel32.CloseHandle(snap)


def process_path(pid: int) -> str:
    h = _kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
    if not h:
        return ""
    try:
        buf = ctypes.create_unicode_buffer(32768)
        size = wintypes.DWORD(len(buf))
        if _kernel32.QueryFullProcessImageNameW(h, 0, buf, ctypes.byref(size)):
            return buf.value
        return ""
    finally:
        _kernel32.CloseHandle(h)


def find_game(manual_path: str = "") -> tuple[int, str]:
    """(pid, exe path) of the running game, or (0, ""). Matches RDR2.exe (which
    is both RDR2 and RDO), and also whatever the user picked by hand, so an odd
    install or launcher name still works once they point at the exe once."""
    names = set(GAME_NAMES)
    if manual_path:
        names.add(os.path.basename(manual_path).lower())
    for pid, name in _enum_processes():
        if name in names:
            return pid, (process_path(pid) or manual_path)
    return 0, ""


def pid_alive(pid: int) -> bool:
    """Cheap check that one process still runs (no full process scan)."""
    if not pid:
        return False
    h = _kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
    if not h:
        return False
    try:
        code = wintypes.DWORD()
        _kernel32.GetExitCodeProcess.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
        return bool(_kernel32.GetExitCodeProcess(h, ctypes.byref(code))) and code.value == 259
    finally:
        _kernel32.CloseHandle(h)


# ---- suspend / resume (freeze) + the ghost-window hider
_SUSPENDED: set[int] = set()


def suspend_pid(pid: int) -> int:
    h = _kernel32.OpenProcess(PROCESS_SUSPEND_RESUME, False, pid)
    if not h:
        return -1
    try:
        rc = int(_ntdll.NtSuspendProcess(h))
        if rc == 0:
            _SUSPENDED.add(pid)
        return rc
    finally:
        _kernel32.CloseHandle(h)


def resume_pid(pid: int) -> int:
    h = _kernel32.OpenProcess(PROCESS_SUSPEND_RESUME, False, pid)
    if not h:
        _SUSPENDED.discard(pid)
        return -1
    try:
        rc = int(_ntdll.NtResumeProcess(h))
        _SUSPENDED.discard(pid)
        return rc
    finally:
        _kernel32.CloseHandle(h)


def resume_all() -> None:
    for pid in list(_SUSPENDED):
        try:
            resume_pid(pid)
        except Exception:
            pass


_ENUM_PROC = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)


def hide_ghost_windows() -> None:
    """Hide the '(Not Responding)' ghost window Windows paints over a suspended
    app, so freeze mode does not flash one up."""
    def cb(hwnd, _lparam):
        buf = ctypes.create_unicode_buffer(64)
        _user32.GetClassNameW(hwnd, buf, 64)
        if buf.value == "Ghost" and _user32.IsWindowVisible(hwnd):
            _user32.ShowWindow(hwnd, SW_HIDE)
        return True
    try:
        _user32.EnumWindows(_ENUM_PROC(cb), 0)
    except Exception:
        pass


# ---- firewall (network block): UDP only, create disabled, toggle on/off
def _netsh(args: str) -> int:
    try:
        p = subprocess.run(f"netsh {args}", shell=True, capture_output=True,
                           timeout=12, creationflags=CREATE_NO_WINDOW)
        return p.returncode
    except Exception:
        return -1


def firewall_create(exe: str) -> bool:
    _netsh(fw_delete_args("out"))
    _netsh(fw_delete_args("in"))
    a = _netsh(fw_create_args(exe, "out"))
    b = _netsh(fw_create_args(exe, "in"))
    return a == 0 and b == 0


def firewall_enable(on: bool) -> bool:
    """Switch both rules on or off. True only if Windows accepted both (netsh
    fails if the rules no longer exist, e.g. another app removed them)."""
    a = _netsh(fw_enable_args("out", on))
    b = _netsh(fw_enable_args("in", on))
    return a == 0 and b == 0


def firewall_release() -> None:
    """Make sure the game is never left blocked: switch the rules off, and if
    that fails for any reason, delete them outright."""
    if not firewall_enable(False):
        firewall_delete()


# One copy at a time: a second copy would clear the first one's firewall rules
# at startup and both would fight over the hotkey.
_INSTANCE_MUTEX = None


def already_running() -> bool:
    global _INSTANCE_MUTEX
    _kernel32.CreateMutexW.restype = wintypes.HANDLE
    _kernel32.CreateMutexW.argtypes = [wintypes.LPVOID, wintypes.BOOL, wintypes.LPCWSTR]
    # Global: one copy for the whole PC, even across Windows users, because
    # the firewall rules are shared. 183 = it exists; 5 = it exists and
    # belongs to another user's copy.
    _INSTANCE_MUTEX = _kernel32.CreateMutexW(None, False, "Global\\SoloLobbySingleInstance")
    err = ctypes.get_last_error()
    return err == 183 or (not _INSTANCE_MUTEX and err == 5)


SHOW_MESSAGE_NAME = "SoloLobbyShowWindow"


def show_message_id() -> int:
    _user32.RegisterWindowMessageW.argtypes = [wintypes.LPCWSTR]
    _user32.RegisterWindowMessageW.restype = wintypes.UINT
    return _user32.RegisterWindowMessageW(SHOW_MESSAGE_NAME)


def show_running_copy() -> bool:
    """Opening the app while it already runs (maybe hidden in the tray) brings
    that window back instead of starting a second copy. True if it was found
    (in this Windows session). The message is our own registered one and is
    sent to every window, so only Solo Lobby's main window reacts, even when
    a dialog of it has the same title."""
    _user32.FindWindowW.argtypes = [wintypes.LPCWSTR, wintypes.LPCWSTR]
    _user32.FindWindowW.restype = wintypes.HWND
    _user32.PostMessageW.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM,
                                     wintypes.LPARAM]
    hwnd = _user32.FindWindowW(None, APP_NAME)
    if not hwnd:
        return False
    try:
        _user32.AllowSetForegroundWindow(wintypes.DWORD(-1 & 0xFFFFFFFF))
    except Exception:
        pass
    return bool(_user32.PostMessageW(wintypes.HWND(0xFFFF), show_message_id(), 0, 0))


def release_instance_lock() -> None:
    global _INSTANCE_MUTEX
    if _INSTANCE_MUTEX:
        _kernel32.CloseHandle(_INSTANCE_MUTEX)
        _INSTANCE_MUTEX = None


# --------------------------------------------------------------------------
# Self-update: download the new exe, check its fingerprint, swap it in place
# of the running one (same path, so pins and shortcuts keep working), restart,
# and let the new copy delete the old one plus stray duplicates.
# --------------------------------------------------------------------------
UPDATE_ARG = "--after-update"          # new copy: "<pid> <pid>" of the old one
MANIFEST_ARG = "--manifest"            # testing only: use another version.json
_DUPLICATE_NAME = re.compile(r"^SoloLobby( ?\(\d+\))?\.exe$", re.I)


RELEASE_DOWNLOADS = "https://github.com/iMansoor/solo-lobby/releases/download/"


def manifest_url() -> str:
    """The update file to read. Normally the public version.json; a local file
    can be passed with --manifest for testing an update before publishing."""
    args = sys.argv[1:]
    if MANIFEST_ARG in args:
        i = args.index(MANIFEST_ARG)
        if i + 1 < len(args) and args[i + 1].lower().startswith("file:///"):
            return args[i + 1]
    return UPDATE_MANIFEST_URL


def exe_url_allowed(url: str, testing: bool) -> bool:
    """Updates may only come from this project's own GitHub releases (or a
    local file while testing with --manifest). Pure, tested."""
    url = (url or "").strip()
    if url.startswith(RELEASE_DOWNLOADS) and url.lower().endswith(".exe"):
        return True
    return testing and url.lower().startswith("file:///")


def is_duplicate_name(name: str) -> bool:
    """SoloLobby.exe, SoloLobby (1).exe, SoloLobby(2).exe ... (pure, tested)."""
    return bool(_DUPLICATE_NAME.match(name or ""))


def file_description(path: str) -> str:
    """The FileDescription stored in an exe ("Solo Lobby" for this app), so a
    file is only ever deleted when it really is Solo Lobby."""
    import struct
    try:
        ver = ctypes.WinDLL("version")
        size = ver.GetFileVersionInfoSizeW(path, None)
        if not size:
            return ""
        buf = ctypes.create_string_buffer(size)
        if not ver.GetFileVersionInfoW(path, 0, size, buf):
            return ""
        ptr, length = ctypes.c_void_p(), wintypes.UINT()
        if not ver.VerQueryValueW(buf, r"\VarFileInfo\Translation",
                                  ctypes.byref(ptr), ctypes.byref(length)):
            return ""
        lang, cp = struct.unpack("<HH", ctypes.string_at(ptr, 4))
        key = rf"\StringFileInfo\{lang:04x}{cp:04x}\FileDescription"
        if not ver.VerQueryValueW(buf, key, ctypes.byref(ptr), ctypes.byref(length)):
            return ""
        return ctypes.wstring_at(ptr, length.value).rstrip("\0")
    except Exception:
        return ""


def download_verified(url: str, dest: str, sha256: str, progress=None, cancel=None) -> str:
    """Download `url` to `dest` and check its SHA-256. Returns "" on success or
    a short reason on failure (and then `dest` is removed)."""
    import hashlib
    import urllib.request
    h = hashlib.sha256()
    try:
        req = urllib.request.Request(url, headers={"User-Agent": "SoloLobby-Updater"})
        with urllib.request.urlopen(req, timeout=30) as resp, open(dest, "wb") as out:
            total = int(resp.headers.get("Content-Length") or 0)
            done = 0
            while True:
                if cancel is not None and cancel.is_set():
                    raise InterruptedError("cancelled")
                chunk = resp.read(256 * 1024)
                if not chunk:
                    break
                out.write(chunk)
                h.update(chunk)
                done += len(chunk)
                if progress and total:
                    progress(int(done * 100 / total))
        if h.hexdigest().lower() != (sha256 or "").strip().lower():
            raise ValueError("the download didn't match its fingerprint")
        return ""
    except Exception as exc:
        try:
            os.remove(dest)
        except Exception:
            pass
        return str(exc) or "download failed"


def swap_in(exe: str, new: str) -> bool:
    """Put `new` where `exe` is. The running exe is renamed to <exe>.old
    (Windows allows renaming a running program) and the new file takes its
    name. On any failure everything is put back as it was."""
    old = exe + ".old"
    try:
        if os.path.exists(old):
            os.remove(old)
    except Exception:
        return False
    try:
        os.rename(exe, old)
    except Exception:
        return False
    try:
        os.rename(new, exe)
        return True
    except Exception:
        try:
            os.rename(old, exe)                # put the old one back
        except Exception:
            pass
        return False


def undo_swap(exe: str) -> None:
    """If the new copy could not be started, restore the old one."""
    old = exe + ".old"
    try:
        if os.path.exists(old):
            if os.path.exists(exe):
                os.remove(exe)
            os.rename(old, exe)
    except Exception:
        pass


STARTED_SUFFIX = ".started"            # the new copy's "I'm alive" note


def launch_new_copy(exe: str, args):
    """Start `exe` as a brand-new, independent program. A packaged (PyInstaller)
    app passes hidden variables to anything it starts; without clearing them the
    new copy thinks it is a helper of this one and refuses to run ("parent
    process has different executable"). PYINSTALLER_RESET_ENVIRONMENT is
    PyInstaller's official switch for exactly this case."""
    env = {k: v for k, v in os.environ.items()
           if not k.upper().startswith(("_PYI_", "_MEI"))}
    env["PYINSTALLER_RESET_ENVIRONMENT"] = "1"
    return subprocess.Popen([exe] + list(args), env=env, close_fds=True,
                            creationflags=0x00000008 | 0x00000200)


def remove_leftovers(exe: str) -> list:
    """On any start: tidy files an interrupted update may have left next to the
    app (<exe>.new / .started, and <exe>.old if it really is Solo Lobby)."""
    removed = []
    for suffix in (".new", STARTED_SUFFIX):
        try:
            os.remove(exe + suffix)
            removed.append(os.path.basename(exe + suffix))
        except Exception:
            pass
    old = exe + ".old"
    if os.path.exists(old) and file_description(old) == APP_NAME:
        try:
            os.remove(old)
            removed.append(os.path.basename(old))
        except Exception:
            pass
    return removed


def wait_for_pids(pids, timeout_ms: int = 15000) -> None:
    SYNCHRONIZE = 0x00100000
    _kernel32.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
    for pid in pids:
        h = _kernel32.OpenProcess(SYNCHRONIZE, False, pid)
        if h:
            _kernel32.WaitForSingleObject(h, timeout_ms)
            _kernel32.CloseHandle(h)


def cleanup_after_update(exe: str) -> list:
    """Run by the NEW copy after an update: delete the replaced exe (<exe>.old)
    and any other copies of Solo Lobby in the same folder (SoloLobby (1).exe,
    ...). Only files that identify themselves as Solo Lobby are touched."""
    removed = []
    old = exe + ".old"
    for _ in range(40):                        # the old copy may still be closing
        if not os.path.exists(old):
            break
        try:
            os.remove(old)
            removed.append(os.path.basename(old))
            break
        except Exception:
            time.sleep(0.25)
    folder = os.path.dirname(exe)
    me = os.path.normcase(os.path.abspath(exe))
    try:
        names = os.listdir(folder)
    except Exception:
        names = []
    for name in names:
        path = os.path.join(folder, name)
        if os.path.normcase(os.path.abspath(path)) == me or not is_duplicate_name(name):
            continue
        if file_description(path) != APP_NAME:
            continue
        try:
            os.remove(path)
            removed.append(name)
        except Exception:
            pass
    return removed


def firewall_delete() -> None:
    _netsh(fw_delete_args("out"))
    _netsh(fw_delete_args("in"))


def is_admin() -> bool:
    try:
        return bool(ctypes.windll.shell32.IsUserAnAdmin())
    except Exception:
        return False


def resume_all_and_unblock() -> None:
    resume_all()
    try:
        firewall_delete()
    except Exception:
        pass


atexit.register(resume_all_and_unblock)


# --------------------------------------------------------------------------
# Settings
# --------------------------------------------------------------------------
def settings_path() -> str:
    base = os.environ.get("APPDATA") or os.path.expanduser("~")
    folder = os.path.join(base, "SoloLobby")
    try:
        os.makedirs(folder, exist_ok=True)
    except Exception:
        folder = base
    return os.path.join(folder, "settings.json")


def load_settings() -> dict:
    try:
        with open(settings_path(), encoding="utf-8") as fh:
            return json.load(fh)
    except Exception:
        return {}


def save_settings(data: dict) -> None:
    try:
        with open(settings_path(), "w", encoding="utf-8") as fh:
            json.dump(data, fh, indent=2)
    except Exception:
        pass


# --------------------------------------------------------------------------
# Log catcher
#
# solo_lobby.log  - what the app did: start, cuts and their results, errors,
#                   and any unhandled error (with its traceback). Rotates at
#                   512 KB, keeping one older file.
# crash.log       - written by Python's faulthandler if the app dies hard.
# running.flag    - present while the app runs; if it is still there at the
#                   next start, the previous session ended abnormally.
# Every line is scrubbed of the user's folder, username and PC name before it
# is written. "Report a problem" attaches the recent part automatically.
# --------------------------------------------------------------------------
import logging                    # noqa: E402
import logging.handlers           # noqa: E402

LOG_NAME = "solo_lobby.log"
CRASH_NAME = "crash.log"
RUN_FLAG = "running.flag"
log = logging.getLogger("solo")
log.addHandler(logging.NullHandler())
_CRASH_FILE = None


def log_dir() -> str:
    return os.path.dirname(settings_path())


def scrub_local(text: str) -> str:
    return scrub(text, os.path.expanduser("~"), os.environ.get("USERNAME", ""),
                 os.environ.get("COMPUTERNAME", ""))


class _ScrubFormatter(logging.Formatter):
    def format(self, record):
        return scrub_local(super().format(record))


class _LogStream:
    """Stand-in for stdout/stderr in the windowed exe (which has none), so any
    stray output ends up in the log instead of vanishing."""
    def __init__(self, level):
        self.level, self.buf = level, ""

    def write(self, s):
        self.buf += str(s)
        while "\n" in self.buf:
            line, self.buf = self.buf.split("\n", 1)
            if line.strip():
                log.log(self.level, line.rstrip())

    def flush(self):
        pass


def setup_logging() -> None:
    global _CRASH_FILE
    d = log_dir()
    try:
        handler = logging.handlers.RotatingFileHandler(
            os.path.join(d, LOG_NAME), maxBytes=512 * 1024, backupCount=1,
            encoding="utf-8")
    except Exception:
        return                                 # logging must never stop the app
    handler.setFormatter(_ScrubFormatter("%(asctime)s %(levelname)-7s %(message)s",
                                         "%Y-%m-%d %H:%M:%S"))
    log.addHandler(handler)
    log.setLevel(logging.INFO)
    log.propagate = False

    flag = os.path.join(d, RUN_FLAG)
    unclean = os.path.exists(flag)
    try:
        open(flag, "w").close()
    except Exception:
        pass

    # A crash dump left by an earlier run is moved into the main log with the
    # time it happened (crash.log itself has no timestamps), then cleared.
    previous_crash = ""
    crash = os.path.join(d, CRASH_NAME)
    try:
        if os.path.exists(crash) and os.path.getsize(crash) > 0:
            when = time.strftime("%Y-%m-%d %H:%M:%S",
                                 time.localtime(os.path.getmtime(crash)))
            with open(crash, encoding="utf-8", errors="replace") as fh:
                body = fh.read()[-20_000:].strip()
            previous_crash = f"{when}\n{body}"
        import faulthandler
        _CRASH_FILE = open(crash, "w", encoding="utf-8")      # start empty
        faulthandler.enable(file=_CRASH_FILE)
    except Exception:
        pass

    sys.excepthook = lambda t, v, tb: log.error("unhandled error", exc_info=(t, v, tb))
    threading.excepthook = lambda a: log.error(
        "unhandled error in a background task",
        exc_info=(a.exc_type, a.exc_value, a.exc_traceback))
    if sys.stderr is None:
        sys.stderr = _LogStream(logging.WARNING)
    if sys.stdout is None:
        sys.stdout = _LogStream(logging.INFO)
    log.info("start: Solo Lobby v%s | %s | admin=%s",
             APP_VERSION, platform.platform(), is_admin())
    if unclean:
        log.warning("previous session did not close normally "
                    "(crash, force-close or power loss)")
    if previous_crash:
        log.error("the app crashed in a previous session at %s", previous_crash)


_CLEAN_EXIT_DONE = False


def mark_clean_exit() -> None:
    global _CLEAN_EXIT_DONE
    if _CLEAN_EXIT_DONE:
        return
    _CLEAN_EXIT_DONE = True
    try:
        log.info("exit: closed normally")
        os.remove(os.path.join(log_dir(), RUN_FLAG))
    except Exception:
        pass


def log_tail(max_bytes: int = 200_000) -> bytes:
    """The recent part of the log (plus any crash dump) for a problem report,
    scrubbed again just in case."""
    parts = []
    for name, limit in ((CRASH_NAME, max_bytes // 4), (LOG_NAME, max_bytes)):
        try:
            with open(os.path.join(log_dir(), name), "rb") as fh:
                fh.seek(0, 2)
                fh.seek(max(0, fh.tell() - limit))
                data = fh.read().decode("utf-8", "replace")
        except Exception:
            continue
        if data.strip():
            parts.append(f"===== {name} =====\n{data}")
    return scrub_local("\n".join(parts)).encode("utf-8")


# --------------------------------------------------------------------------
# Logo - "no other players", the figures in cowboy hats. Drawn in code so the
# window, the tray and the .exe all share one mark.
# --------------------------------------------------------------------------
def draw_badge(size: int):
    from PySide6.QtCore import QPointF, QRectF, Qt
    from PySide6.QtGui import (QBrush, QColor, QImage, QPainter, QPainterPath,
                               QPen)
    import math

    s = float(size)
    img = QImage(size, size, QImage.Format_ARGB32)
    img.fill(Qt.transparent)
    p = QPainter(img)
    p.setRenderHint(QPainter.Antialiasing, True)
    cx, cy = s * 0.5, s * 0.5
    R = s * 0.43

    def cowboy(fx, fy, h, col):
        p.setPen(Qt.NoPen)
        p.setBrush(QBrush(col))
        p.drawEllipse(QRectF(fx - 1.15 * h, fy + 0.5 * h, 2.3 * h, 2.3 * h))  # torso
        p.drawEllipse(QPointF(fx, fy), h, h)                                   # head
        brim_y = fy - 0.82 * h
        brim = QPainterPath()
        brim.addRoundedRect(
            QRectF(fx - 1.7 * h, brim_y - 0.08 * h, 3.4 * h, 0.42 * h),
            0.21 * h, 0.21 * h)
        p.drawPath(brim)
        crown = QPainterPath()
        crown.addRoundedRect(
            QRectF(fx - 0.56 * h, brim_y - 1.35 * h, 1.12 * h, 1.4 * h),
            0.5 * h, 0.42 * h)
        p.drawPath(crown)

    grey = QColor("#b3b3b3")
    cowboy(cx, cy - s * 0.045, s * 0.118, grey)
    cowboy(cx - s * 0.17, cy + s * 0.055, s * 0.103, grey)
    cowboy(cx + s * 0.17, cy + s * 0.055, s * 0.103, grey)

    red = QColor("#cb0101")
    w = s * 0.085
    pen = QPen(red)
    pen.setWidthF(w)
    p.setPen(pen)
    p.setBrush(Qt.NoBrush)
    p.drawEllipse(QPointF(cx, cy), R, R)
    d = R - w * 0.5
    off = d * math.sqrt(0.5)
    cap = QPen(red)
    cap.setWidthF(w)
    cap.setCapStyle(Qt.RoundCap)
    p.setPen(cap)
    p.drawLine(QPointF(cx - off, cy - off), QPointF(cx + off, cy + off))
    p.end()
    return img


def badge_icon(size: int = 256):
    from PySide6.QtGui import QIcon, QPixmap
    return QIcon(QPixmap.fromImage(draw_badge(size)))


def resource_path(rel: str) -> str:
    """Path to a bundled file, both in dev and inside the PyInstaller .exe."""
    base = getattr(sys, "_MEIPASS", os.path.dirname(os.path.abspath(__file__)))
    return os.path.join(base, rel)


def app_icon():
    """The real app icon (assets/icon.png, made from appicon.png), falling back
    to the drawn mark if the file is missing."""
    from PySide6.QtGui import QIcon
    p = resource_path(os.path.join("assets", "icon.png"))
    if os.path.exists(p):
        ic = QIcon(p)
        if not ic.isNull():
            return ic
    return badge_icon(256)


# --------------------------------------------------------------------------
# Design tokens (the one place for colours) and the stylesheet
# --------------------------------------------------------------------------
TOKENS = {
    "bg": "#0A0A0A", "titlebar": "#000000", "text": "#F2F2F2", "text-2": "#BDBDBD",
    "text-3": "#8A8A8A", "rule": "#2A2A2A", "row-line": "#1C1C1C", "outline": "#3A3A3A",
    "arrow-border": "#2E2E2E", "red": "#B5121B", "red-border": "#D42A33",
    "red-brush": "#C8102E", "red-text": "#E0434F", "red-dark": "#4A0A12",
    "amber": "#E8B04A", "disabled-bg": "#141414", "disabled-fg": "#777777",
}

# Per language: English headings in Bebas Neue, body in Inter. Arabic headings
# and body in Cairo (bold for headings), a little smaller, never letter-spaced (spacing
# breaks the joined letters apart).
LANG_STYLE = {
    "en": {"display": "bebas", "body": "inter", "dw": "normal", "fs_section": "22px", "fs_tab": "26px",
           "fs_set": "18px", "fs_sel": "18px", "fs_ghost": "16px", "fs_ftitle": "18px",
           "fs_dlg": "30px", "fs_head": "22px", "ls1": "1px", "ls2": "2px",
           "solo_px": 42, "solo_ls": 3, "gap": 16},
    "ar": {"display": "cairo", "body": "cairo", "dw": "700", "fs_section": "19px", "fs_tab": "20px",
           "fs_set": "16px", "fs_sel": "15px", "fs_ghost": "14px", "fs_ftitle": "15px",
           "fs_dlg": "24px", "fs_head": "18px", "ls1": "0px", "ls2": "0px",
           "solo_px": 30, "solo_ls": 0, "gap": 14},
}

FONTS: dict = {}

BRUSH_SVG = (b'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 120 8" '
             b'preserveAspectRatio="none"><path d="M1 4.5C20 2 38 5.5 60 3.2S100 1.6 119 '
             b'3.8L118 6.6C96 5 72 7.6 50 6.2S16 7.2 2 7.4Z" fill="#C8102E"/></svg>')

EVERY_CHOICES = [2, 5, 10, 15]


def load_fonts() -> dict:
    """Register the bundled fonts once (never from the web) and return the
    family names for the stylesheet."""
    from PySide6.QtGui import QFontDatabase

    def add(name):
        path = resource_path(os.path.join("assets", "fonts", name))
        if os.path.exists(path):
            fid = QFontDatabase.addApplicationFont(path)
            fams = QFontDatabase.applicationFontFamilies(fid) if fid >= 0 else []
            if fams:
                return fams[0]
        return ""
    fams = {"bebas": add("BebasNeue-Regular.ttf") or "Segoe UI"}
    inter = [add(f) for f in ("Inter-Regular.ttf", "Inter-SemiBold.ttf", "Inter-Bold.ttf")]
    fams["inter"] = inter[0] or "Segoe UI"
    cairo = [add(f) for f in ("Cairo-Regular.ttf", "Cairo-Bold.ttf")]
    fams["cairo"] = cairo[0] or "Segoe UI"
    return fams


_QSS_CACHE: dict = {}


def make_qss() -> str:
    """The stylesheet for the current language (read from disk once)."""
    if LANG in _QSS_CACHE:
        return _QSS_CACHE[LANG]
    try:
        with open(resource_path(os.path.join("assets", "ui.qss")), encoding="utf-8") as fh:
            qss = fh.read()
    except Exception:
        return ""
    st = LANG_STYLE[LANG]
    values = dict(TOKENS)
    values.update({k: str(v) for k, v in st.items()})
    values.update({k: f"'{v}'" for k, v in FONTS.items()})
    values["display"] = f"'{FONTS.get(st['display'], 'Segoe UI')}'"
    values["body"] = f"'{FONTS.get(st['body'], 'Segoe UI')}'"
    qss = qss.replace("font-family: $display;", "font-family: $display; font-weight: $dw;")
    _QSS_CACHE[LANG] = re.sub(r"\$([a-z0-9_-]+)", lambda m: values.get(m.group(1), m.group(0)), qss)
    return _QSS_CACHE[LANG]


def minutes_text(n: int, caps: bool) -> str:
    """"5 MIN" / "every 5 min" in English; "٥ دقائق" in Arabic."""
    if LANG == "ar":
        return "دقيقتان" if n == 2 else f"{ar_num(n)} {ar_minutes(n)}"
    return f"{n} MIN" if caps else f"{n} min"


def _tone(freq: float, ms: int = 70, volume: float = 0.16) -> bytes:
    """A short, soft sine blip as WAV bytes (for the hotkey cue)."""
    import math
    import struct
    rate = 22050
    n = int(rate * ms / 1000)
    frames = b"".join(
        struct.pack("<h", int(32767 * volume * math.sin(2 * math.pi * freq * i / rate)
                              * (1 - i / n)))
        for i in range(n))
    return (b"RIFF" + struct.pack("<I", 36 + len(frames)) + b"WAVEfmt "
            + struct.pack("<IHHIIHH", 16, 1, 1, rate, rate * 2, 2, 16)
            + b"data" + struct.pack("<I", len(frames)) + frames)


_CUES: dict = {}


def play_cue(kind: str) -> None:
    import winsound
    if kind not in _CUES:
        _CUES[kind] = _tone(880 if kind == "start" else 1320)
    data = _CUES[kind]
    threading.Thread(target=lambda: winsound.PlaySound(data, winsound.SND_MEMORY),
                     daemon=True).start()


# --------------------------------------------------------------------------
# The window: Red Dead menu styling, English and Arabic
# --------------------------------------------------------------------------
def build_app():
    import html
    import math
    from PySide6.QtCore import QByteArray, QEvent, QObject, QRectF, QPointF, Qt, QTimer, Signal
    from PySide6.QtGui import (QAction, QColor, QFont, QFontMetrics, QGuiApplication,
                               QIcon, QImage, QKeySequence, QPainter, QPainterPath, QPen,
                               QPixmap, QPolygonF)
    from PySide6.QtSvg import QSvgRenderer
    from PySide6.QtWidgets import (QAbstractButton, QApplication, QButtonGroup, QDialog,
                                   QFileDialog, QFrame, QHBoxLayout, QLabel, QMenu,
                                   QPlainTextEdit, QProgressBar, QPushButton, QSizePolicy,
                                   QStackedWidget, QSystemTrayIcon,
                                   QVBoxLayout, QWidget, QWidgetAction)
    import urllib.request

    WM_HOTKEY = 0x0312
    HOTKEY_ID = 1
    T = TOKENS

    def rtl() -> bool:
        return LANG == "ar"

    def para(text: str, rich: str = "") -> str:
        """Paragraph text; Arabic gets more line height so nothing is clipped."""
        body = rich or html.escape(text)
        if rtl():   # Cairo is already tall; it needs direction, not extra height
            return f'<div dir="rtl" align="right">{body}</div>'
        return f'<div style="line-height:125%">{body}</div>'

    def repolish(w):
        w.style().unpolish(w)
        w.style().polish(w)
        w.update()

    def ghost(key=""):
        b = QPushButton()
        b.setObjectName("ghost")
        b.setCursor(Qt.PointingHandCursor)
        b.setFocusPolicy(Qt.TabFocus)
        return b

    # ------------------------------------------------------------ widgets
    class BrushLine(QWidget):
        """The red brush-stroke underline (one SVG, stretched). Mirrored in
        Arabic."""
        def __init__(self, height=7):
            super().__init__()
            self._r = QSvgRenderer(QByteArray(BRUSH_SVG))
            try:
                self._r.setAspectRatioMode(Qt.IgnoreAspectRatio)
            except Exception:
                pass
            self.setFixedHeight(height)
            self.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)
            self.setMinimumWidth(10)
            self.setAttribute(Qt.WA_TranslucentBackground)

        def paintEvent(self, _e):
            p = QPainter(self)
            p.setRenderHint(QPainter.Antialiasing, True)
            if rtl():
                p.translate(self.width(), 0)
                p.scale(-1, 1)
            self._r.render(p, QRectF(0, 0, self.width(), self.height()))
            p.end()

    class Diamond(QWidget):
        def __init__(self, size=8, color="#F2F2F2"):
            super().__init__()
            self._c = QColor(color)
            self._s = size
            self.setFixedSize(size + 6, size + 6)

        def set_color(self, c):
            self._c = QColor(c)
            self.update()

        def paintEvent(self, _e):
            p = QPainter(self)
            p.setRenderHint(QPainter.Antialiasing, True)
            cx, cy, r = self.width() / 2, self.height() / 2, self._s / 2 * 1.25
            p.setPen(Qt.NoPen)
            p.setBrush(self._c)
            p.drawPolygon(QPolygonF([QPointF(cx, cy - r), QPointF(cx + r, cy),
                                     QPointF(cx, cy + r), QPointF(cx - r, cy)]))
            p.end()

    class Triangle(QWidget):
        """The amber warning triangle."""
        def __init__(self, size=15):
            super().__init__()
            self.setFixedSize(size, size)

        def paintEvent(self, _e):
            p = QPainter(self)
            p.setRenderHint(QPainter.Antialiasing, True)
            w, h = self.width(), self.height()
            p.setPen(Qt.NoPen)
            p.setBrush(QColor(T["amber"]))
            p.drawPolygon(QPolygonF([QPointF(w / 2, 1), QPointF(w - 0.5, h - 1),
                                     QPointF(0.5, h - 1)]))
            p.setBrush(QColor("#0A0A0A"))
            p.drawRect(QRectF(w / 2 - 0.9, h * 0.36, 1.8, h * 0.32))
            p.drawRect(QRectF(w / 2 - 0.9, h * 0.75, 1.8, 1.8))
            p.end()

    class Spinner(QWidget):
        def __init__(self, size=12):
            super().__init__()
            self.setFixedSize(size, size)
            self._a = 0
            self._t = QTimer(self)
            self._t.timeout.connect(self._tick)

        def showEvent(self, e):
            self._t.start(60)
            super().showEvent(e)

        def hideEvent(self, e):
            self._t.stop()
            super().hideEvent(e)

        def _tick(self):
            self._a = (self._a + 30) % 360
            self.update()

        def paintEvent(self, _e):
            p = QPainter(self)
            p.setRenderHint(QPainter.Antialiasing, True)
            pen = QPen(QColor(T["text-2"]))
            pen.setWidthF(1.6)
            pen.setCapStyle(Qt.RoundCap)
            p.setPen(pen)
            r = QRectF(1.5, 1.5, self.width() - 3, self.height() - 3)
            p.drawArc(r, -self._a * 16, 270 * 16)
            p.end()

    class ElideLabel(QLabel):
        """A one-line label that shortens itself with "…" to fit (at the end,
        or in the middle for file paths), keeping the full text as a tooltip."""
        def __init__(self, mode=Qt.ElideRight):
            super().__init__()
            self._full = ""
            self._mode = mode
            self.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
            self.setMinimumWidth(20)

        def set_full(self, text, tip=False):
            self._full = text or ""
            self.setToolTip(self._full if tip else "")
            self._elide()

        def resizeEvent(self, e):
            super().resizeEvent(e)
            self._elide()

        def changeEvent(self, e):
            super().changeEvent(e)
            if e.type() in (QEvent.FontChange, QEvent.StyleChange):
                self._elide()

        def _elide(self):
            fm = self.fontMetrics()
            super().setText(fm.elidedText(self._full, self._mode, max(10, self.width())))

    class SectionHeader(QWidget):
        """STATUS ─────────"""
        def __init__(self):
            super().__init__()
            h = QHBoxLayout(self)
            h.setContentsMargins(0, 0, 0, 0)
            h.setSpacing(12)
            self.label = QLabel()
            self.label.setObjectName("section")
            line = QFrame()
            line.setObjectName("rule")
            line.setFixedHeight(1)
            h.addWidget(self.label, 0, Qt.AlignVCenter)
            h.addWidget(line, 1, Qt.AlignVCenter)

    class BrushTabs(QWidget):
        """Text tabs; the selected one is white with the brush underline."""
        changed = Signal(int)

        def __init__(self, count, spacing=22, segmented=False):
            super().__init__()
            self.segmented = segmented
            h = QHBoxLayout(self)
            h.setContentsMargins(0, 0, 0, 0)
            h.setSpacing(8 if segmented else spacing)
            self.group = QButtonGroup(self)
            self.group.setExclusive(True)
            self.buttons, self.brushes = [], []
            for i in range(count):
                col = QVBoxLayout()
                col.setSpacing(0)
                b = QPushButton()
                b.setObjectName("seg" if segmented else "tab")
                b.setFixedHeight(46 if segmented else 34)
                b.setCheckable(True)
                b.setCursor(Qt.PointingHandCursor)
                b.setFocusPolicy(Qt.TabFocus)
                br = BrushLine(7)
                sp = br.sizePolicy()
                sp.setRetainSizeWhenHidden(True)
                br.setSizePolicy(sp)
                col.addWidget(b)
                if segmented:
                    br.hide()
                else:
                    col.addWidget(br)
                h.addLayout(col, 1 if segmented else 0)
                self.group.addButton(b, i)
                self.buttons.append(b)
                self.brushes.append(br)
            if not segmented:
                h.addStretch(1)
            self.group.idClicked.connect(self._clicked)

        def _clicked(self, i):
            self._show(i)
            self.changed.emit(i)

        def _show(self, i):
            if self.segmented:
                return
            for j, br in enumerate(self.brushes):
                br.setVisible(j == i)

        def set_current(self, i):
            self.buttons[i].setChecked(True)
            self._show(i)

        def current(self):
            return self.group.checkedId()

        def set_texts(self, texts):
            for b, t in zip(self.buttons, texts):
                b.setText(t)

        def set_locked(self, locked):
            for b in self.buttons:
                b.setEnabled(not locked)

    class ChevronButton(QPushButton):
        """A square arrow box; the chevron is drawn, so it is centred and
        identical in every language and font."""
        def __init__(self, direction):
            super().__init__()
            self.direction = direction

        def paintEvent(self, e):
            super().paintEvent(e)
            p = QPainter(self)
            p.setRenderHint(QPainter.Antialiasing, True)
            if not self.isEnabled():
                c = QColor("#3A3A3A")
            elif self.underMouse() or self.hasFocus():
                c = QColor(T["text"])
            else:
                c = QColor(T["text-2"])
            pen = QPen(c, 1.6)
            pen.setCapStyle(Qt.SquareCap)
            p.setPen(pen)
            cx, cy, d = self.width() / 2, self.height() / 2, 3.5
            x = cx + d / 2 * self.direction
            p.drawPolyline(QPolygonF([QPointF(x - d * self.direction, cy - d),
                                      QPointF(x, cy),
                                      QPointF(x - d * self.direction, cy + d)]))
            p.end()

    class ArrowSelector(QWidget):
        """RDR2-style ‹ VALUE ›. In Arabic the "previous" arrow sits on the
        right and points right."""
        changed = Signal(int)

        def __init__(self, width=150):
            super().__init__()
            self.setFixedSize(width, 28)
            self.setLayoutDirection(Qt.LeftToRight)   # ‹ less  more ›, in both languages
            h = QHBoxLayout(self)
            h.setContentsMargins(0, 0, 0, 0)
            h.setSpacing(0)
            self.prev, self.next = ChevronButton(-1), ChevronButton(1)
            for b in (self.prev, self.next):
                b.setObjectName("arrow")
                b.setFixedSize(28, 28)
                b.setCursor(Qt.PointingHandCursor)
                b.setFocusPolicy(Qt.TabFocus)
            self.value = QLabel()
            self.value.setObjectName("selval")
            self.value.setAlignment(Qt.AlignCenter)
            h.addWidget(self.prev)
            h.addWidget(self.value, 1)
            h.addWidget(self.next)
            self.items, self.index = [], 0
            self.prev.clicked.connect(lambda: self._step(-1))
            self.next.clicked.connect(lambda: self._step(1))
            self.glyphs()

        def glyphs(self):
            self.prev.update()
            self.next.update()

        def set_items(self, items, index=None):
            self.items = list(items)
            if index is not None:
                self.index = index
            self.index = max(0, min(self.index, len(self.items) - 1))
            self.value.setText(self.items[self.index] if self.items else "")

        def _step(self, d):
            if not self.items:
                return
            self.index = (self.index + d) % len(self.items)
            self.value.setText(self.items[self.index])
            self.changed.emit(self.index)

    class ToggleSwitch(QAbstractButton):
        """An ON/OFF switch: the knob slides right for on (left in Arabic).
        Square-cornered to match the menu style. Same small API as the arrow
        selector (index, set_items, changed)."""
        changed = Signal(int)

        def __init__(self):
            super().__init__()
            self.setCheckable(True)
            self.setFixedSize(46, 24)
            self.setCursor(Qt.PointingHandCursor)
            self.setFocusPolicy(Qt.TabFocus)
            self._pos = 0.0
            self._anim = QTimer(self)
            self._anim.timeout.connect(self._step)
            self.items = []
            self.toggled.connect(lambda c: (self._anim.start(12), self.changed.emit(int(c))))

        @property
        def index(self):
            return 1 if self.isChecked() else 0

        def set_items(self, items, index=None):
            self.items = list(items)
            if index is not None:
                self.blockSignals(True)
                self.setChecked(bool(index))
                self.blockSignals(False)
                self._pos = 1.0 if index else 0.0
                self.update()
            self.setToolTip(self.items[self.index] if self.items else "")

        def glyphs(self):
            self.update()

        def _step(self):
            target = 1.0 if self.isChecked() else 0.0
            self._pos += (target - self._pos) * 0.35
            if abs(target - self._pos) < 0.02:
                self._pos = target
                self._anim.stop()
            self.setToolTip(self.items[self.index] if self.items else "")
            self.update()

        def sizeHint(self):
            return self.size()

        def paintEvent(self, _e):
            p = QPainter(self)
            p.setRenderHint(QPainter.Antialiasing, True)
            W, H = self.width(), self.height()
            on = self._pos
            enabled = self.isEnabled()
            track = QColor(T["red"]) if on > 0.5 else QColor("#141414")
            border = QColor(T["red-border"]) if on > 0.5 else QColor(
                T["text"] if self.underMouse() else T["arrow-border"])
            if not enabled:
                track, border = QColor("#111111"), QColor("#222222")
            p.setPen(QPen(border, 1))
            p.setBrush(track)
            p.drawRoundedRect(QRectF(0.5, 0.5, W - 1, H - 1), 2, 2)
            k = H - 8
            x = 4 + (W - 8 - k) * (1 - on if rtl() else on)
            p.setPen(Qt.NoPen)
            p.setBrush(QColor("#FFFFFF") if enabled else QColor("#444444"))
            p.drawRoundedRect(QRectF(x, 4, k, k), 1, 1)
            if self.hasFocus():
                p.setPen(QPen(QColor(T["text"]), 2))
                p.setBrush(Qt.NoBrush)
                p.drawRect(QRectF(-0, 0, W, H).adjusted(1, 1, -1, -1))
            p.end()

    class HotkeyField(QPushButton):
        """Click it, press the key you want. Esc or a click elsewhere cancels,
        Backspace clears. It holds the keyboard while recording."""
        recorded = Signal(int, bool, bool, bool)
        cancelled = Signal()

        def __init__(self):
            super().__init__()
            self.setObjectName("keyfield")
            self.setFixedSize(110, 34)
            self.setCursor(Qt.PointingHandCursor)
            self.setFocusPolicy(Qt.StrongFocus)
            self.recording = False

        def _mark(self, on):
            self.recording = on
            self.setProperty("recording", on)
            repolish(self)

        def start(self):
            self._mark(True)
            self.setText(tr("hotkey.capture"))
            self.setFocus()
            self.grabKeyboard()

        def stop(self, text):
            if self.recording:
                self.releaseKeyboard()
            self._mark(False)
            self.setText(text)

        def keyPressEvent(self, e):
            if not self.recording:
                return super().keyPressEvent(e)
            key, mods = e.key(), e.modifiers()
            if key == Qt.Key_Escape:
                self.cancelled.emit()
                return
            if key == Qt.Key_Backspace and not mods:
                self.recorded.emit(0, False, False, False)
                return
            vk = int(e.nativeVirtualKey())
            if key in (Qt.Key_Control, Qt.Key_Shift, Qt.Key_Alt, Qt.Key_Meta) \
                    or vk in MODIFIER_VKS:
                return
            self.recorded.emit(vk, bool(mods & Qt.ControlModifier),
                               bool(mods & Qt.AltModifier), bool(mods & Qt.ShiftModifier))

        def focusOutEvent(self, e):
            if self.recording:
                self.cancelled.emit()
            super().focusOutEvent(e)

    class PrimaryButton(QPushButton):
        """SOLO NOW: idle / working / done / nogame, painted by hand so the
        progress fill and the keycap sit inside it."""
        def __init__(self):
            super().__init__()
            self.setFixedHeight(72)
            self.setCursor(Qt.PointingHandCursor)
            self.setFocusPolicy(Qt.TabFocus)
            self.state = "nogame"
            self.label = ""
            self.keycap = ""
            self.progress = 0.0

        def set_view(self, state, label, keycap="", progress=0.0):
            self.state, self.label, self.keycap, self.progress = state, label, keycap, progress
            self.setEnabled(state != "nogame")
            self.setCursor(Qt.ArrowCursor if state == "working" else Qt.PointingHandCursor)
            self.update()

        def enterEvent(self, e):
            self.update()
            super().enterEvent(e)

        def leaveEvent(self, e):
            self.update()
            super().leaveEvent(e)

        def paintEvent(self, _e):
            p = QPainter(self)
            p.setRenderHint(QPainter.Antialiasing, True)
            p.setRenderHint(QPainter.TextAntialiasing, True)
            W, H = self.width(), self.height()
            st = self.state
            hover = self.underMouse()
            if st == "idle":
                bg, border, fg = QColor("#C8C8C8" if hover else "#B3B3B3"), QColor("#B3B3B3"), QColor("#0A0A0A")
            elif st == "working":
                bg, border, fg = QColor("#1A1A1A"), QColor("#2E2E2E"), QColor(T["text"])
            elif st == "done":
                bg, border, fg = QColor("#1C1C1C" if hover else "#141414"), QColor(T["text"]), QColor(T["text"])
            else:
                bg, border, fg = QColor(T["disabled-bg"]), QColor("#262626"), QColor(T["disabled-fg"])
            path = QPainterPath()
            path.addRoundedRect(QRectF(0.5, 0.5, W - 1, H - 1), 2, 2)
            p.fillPath(path, bg)
            if st == "working" and self.progress > 0:
                fw = (W - 2) * min(1.0, self.progress)
                x = W - 1 - fw if rtl() else 1
                p.fillRect(QRectF(x, 1, fw, H - 2), QColor("#3A3A3A"))
            pen = QPen(border)
            pen.setWidthF(1)
            p.setPen(pen)
            p.setBrush(Qt.NoBrush)
            p.drawPath(path)
            if self.hasFocus():
                ring = QPen(QColor("#0A0A0A" if st == "idle" else T["text"]))
                ring.setWidthF(2)
                p.setPen(ring)
                p.drawRoundedRect(QRectF(4, 4, W - 8, H - 8), 1, 1)

            st_ = LANG_STYLE[LANG]
            font = QFont(FONTS.get(st_["display"], "Segoe UI"))
            font.setPixelSize(st_["solo_px"])
            if rtl():
                font.setWeight(QFont.Bold)
            font.setLetterSpacing(QFont.AbsoluteSpacing, st_["solo_ls"])
            fm = QFontMetrics(font)
            tw = fm.horizontalAdvance(self.label)
            kw = kh = 0
            kfont = None
            if self.keycap and st == "idle":
                kfont = QFont(FONTS.get("inter", "Segoe UI"))
                kfont.setPixelSize(15)
                kfont.setWeight(QFont.DemiBold)
                kw = QFontMetrics(kfont).horizontalAdvance(self.keycap) + 20
                kh = 30
            gap = 18 if kfont else 0
            total = tw + gap + kw
            x0 = (W - total) / 2
            if rtl():
                kx, tx = x0, x0 + kw + gap
            else:
                tx, kx = x0, x0 + tw + gap
            p.setFont(font)
            p.setPen(fg)
            ty = 0 if rtl() else 2
            p.drawText(QRectF(tx, ty, tw + 2, H), Qt.AlignVCenter | Qt.AlignLeft, self.label)
            if kfont:
                kpen = QPen(QColor("#0A0A0A"))
                kpen.setWidthF(1.5)
                p.setPen(kpen)
                p.drawRoundedRect(QRectF(kx, (H - kh) / 2, kw, kh), 2, 2)
                p.setFont(kfont)
                p.drawText(QRectF(kx, (H - kh) / 2, kw, kh), Qt.AlignCenter, self.keycap)
            p.end()

    def bubble_icon():
        pm = QPixmap(36, 36)
        pm.fill(Qt.transparent)
        p = QPainter(pm)
        p.setRenderHint(QPainter.Antialiasing, True)
        pen = QPen(QColor(T["text"]))
        pen.setWidthF(1.5)
        p.setPen(pen)
        p.setBrush(Qt.NoBrush)
        path = QPainterPath()
        path.addRoundedRect(QRectF(9, 10, 18, 13), 2, 2)
        p.drawPath(path)
        p.drawPolyline(QPolygonF([QPointF(13, 23), QPointF(12, 28), QPointF(18, 23)]))
        p.end()
        return QIcon(pm)

    class FooterBar(QWidget):
        """Version and update state, always 52px, pinned to the bottom."""
        action = Signal()
        link = Signal()
        report = Signal()

        def __init__(self):
            super().__init__()
            self.setFixedHeight(52)
            h = QHBoxLayout(self)
            h.setContentsMargins(0, 0, 0, 0)
            h.setSpacing(10)
            left = QVBoxLayout()
            left.setSpacing(3)
            left.setContentsMargins(0, 0, 0, 0)
            r1 = QHBoxLayout()
            r1.setSpacing(7)
            self.diamond = Diamond(8, T["red-text"])
            self.check = QLabel("✓")
            self.check.setObjectName("fcheck")
            self.tri = Triangle(14)
            self.ver = QLabel(f"v{APP_VERSION}")
            self.ver.setFixedWidth(60)
            self.ver.setLayoutDirection(Qt.LeftToRight)
            self.ver.setObjectName("fver")
            self.title = ElideLabel()
            self.title.setObjectName("ftitle")
            self.pct = QLabel()
            self.pct.setObjectName("fpct")
            for w in (self.diamond, self.check, self.tri):
                r1.addWidget(w, 0, Qt.AlignVCenter)
            r1.addWidget(self.ver, 0, Qt.AlignVCenter)
            r1.addWidget(self.title, 1, Qt.AlignVCenter)
            r1.addWidget(self.pct, 0, Qt.AlignVCenter)
            r1.addStretch(0)
            left.addStretch(1)
            left.addLayout(r1)
            self.row2 = QStackedWidget()
            self.row2.setFixedHeight(18)
            sub = QWidget()
            sh = QHBoxLayout(sub)
            sh.setContentsMargins(0, 0, 0, 0)
            sh.setSpacing(6)
            self.spin = Spinner(11)
            self.sub = ElideLabel()
            self.sub.setObjectName("fsub")
            sh.addWidget(self.spin, 0, Qt.AlignVCenter)
            sh.addWidget(self.sub, 1)
            self.linkbtn = QPushButton()
            self.linkbtn.setObjectName("link")
            self.linkbtn.setCursor(Qt.PointingHandCursor)
            self.linkbtn.setFocusPolicy(Qt.TabFocus)
            self.linkbtn.clicked.connect(self.link)
            lw = QWidget()
            lh = QHBoxLayout(lw)
            lh.setContentsMargins(0, 0, 0, 0)
            lh.addWidget(self.linkbtn, 0)
            lh.addStretch(1)
            pw = QWidget()
            ph = QVBoxLayout(pw)
            ph.setContentsMargins(0, 7, 0, 0)
            self.bar = QProgressBar()
            self.bar.setRange(0, 100)
            self.bar.setTextVisible(False)
            ph.addWidget(self.bar)
            ph.addStretch(1)
            for w in (sub, lw, pw):
                self.row2.addWidget(w)
            left.addWidget(self.row2)
            left.addStretch(1)
            h.addLayout(left, 1)
            self.btn_report = QPushButton()
            self.btn_report.setCursor(Qt.PointingHandCursor)
            self.btn_report.setFocusPolicy(Qt.TabFocus)
            self.btn_report.clicked.connect(self.report)
            self._bubble = bubble_icon()
            self.btn_act = QPushButton()
            self.btn_act.setCursor(Qt.PointingHandCursor)
            self.btn_act.setFocusPolicy(Qt.TabFocus)
            self.btn_act.clicked.connect(self.action)
            h.addWidget(self.btn_report, 0, Qt.AlignVCenter)
            h.addWidget(self.btn_act, 0, Qt.AlignVCenter)
            self.state, self.info = "none", {}

        def set_state(self, state, **info):
            self.state, self.info = state, info
            self.render_state()

        def render_state(self):
            s, i = self.state, self.info
            v = i.get("v", "")
            for w in (self.diamond, self.check, self.tri, self.ver, self.pct):
                w.hide()
            self.title.hide()
            self.spin.hide()
            compact = s in ("available", "downloading", "ready", "failed")
            if compact:
                self.btn_report.setObjectName("iconbtn")
                self.btn_report.setText("")
                self.btn_report.setIcon(self._bubble)
                self.btn_report.setIconSize(self._bubble.availableSizes()[0]
                                            if self._bubble.availableSizes() else self.btn_report.iconSize())
                self.btn_report.setFixedSize(36, 36)
                self.btn_report.setToolTip(tr("footer.report"))
            else:
                self.btn_report.setObjectName("ghost")
                self.btn_report.setIcon(QIcon())
                self.btn_report.setMinimumSize(0, 0)
                self.btn_report.setMaximumSize(16777215, 16777215)
                self.btn_report.setFixedSize(156, 32)
                self.btn_report.setText(tr("footer.report"))
                self.btn_report.setToolTip("")
            repolish(self.btn_report)
            act = None
            self.row2.setVisible(s != "none")    # version alone: centred
            if s in ("none", "checking"):
                self.ver.setVisible(s == "none")
                self.row2.setCurrentIndex(0)
                if s == "checking":
                    self.spin.show()
                    self.sub.set_full(tr("footer.checking"))
                else:
                    self.sub.set_full("")        # just the version: nothing to say
            elif s == "available":
                self.diamond.show()
                self.title.show()
                self.title.set_full(tr("footer.available", v=v), tip=True)
                self.linkbtn.setText(tr("footer.whatsnew"))
                self.row2.setCurrentIndex(1)
                act = ("primarysm", tr("footer.update"))
            elif s == "downloading":
                self.title.show()
                self.pct.show()
                self.title.set_full(tr("footer.downloading", v=v), tip=True)
                self.pct.setText(num(f"{i.get('pct', 0)}") + ("٪" if rtl() else "%"))
                self.bar.setValue(int(i.get("pct", 0)))
                self.row2.setCurrentIndex(2)
                act = ("ghost", tr("footer.cancel"))
            elif s == "ready":
                self.check.show()
                self.title.show()
                self.title.set_full(tr("footer.ready", v=v), tip=True)
                self.sub.set_full(tr("footer.readySub"))
                self.row2.setCurrentIndex(0)
                act = ("primarysm", tr("footer.restart"))
            elif s == "failed":
                self.tri.show()
                self.title.show()
                self.title.set_full(tr("footer.failed"), tip=True)
                self.linkbtn.setText(tr("footer.manual"))
                self.row2.setCurrentIndex(1)
                act = ("ghost", tr("footer.retry"))
            if act:
                self.btn_act.setObjectName(act[0])
                self.btn_act.setText(act[1])
                self.btn_act.setFixedSize(96, 32)
                repolish(self.btn_act)
                self.btn_act.show()
            else:
                self.btn_act.hide()
            busy = bool(i.get("busy"))
            if s == "ready":
                self.btn_act.setEnabled(not busy)
                self.btn_act.setToolTip(tr("footer.busy") if busy else "")
            else:
                self.btn_act.setEnabled(True)
                self.btn_act.setToolTip("")

    class TraySoloRow(QWidget):
        """The red SOLO NOW row at the top of the tray menu."""
        clicked = Signal()

        def __init__(self, text, key):
            super().__init__()
            self.setObjectName("traysolo")
            self.setAttribute(Qt.WA_StyledBackground, True)
            self.setCursor(Qt.PointingHandCursor)
            h = QHBoxLayout(self)
            h.setContentsMargins(12, 4, 12, 4)
            a = QLabel(text)
            a.setObjectName("traysolotext")
            b = QLabel(key)
            b.setObjectName("traykey")
            h.addWidget(a)
            h.addStretch(1)
            h.addSpacing(30)
            h.addWidget(b)

        def mouseReleaseEvent(self, e):
            if e.button() == Qt.LeftButton:
                self.clicked.emit()

    class EnterClicks(QObject):
        """Enter/Return presses the focused button, like Space does."""
        def eventFilter(self, obj, ev):
            if ev.type() == QEvent.KeyPress and ev.key() in (Qt.Key_Return, Qt.Key_Enter) \
                    and isinstance(obj, QAbstractButton) and obj.isEnabled() \
                    and not isinstance(obj, HotkeyField):
                obj.animateClick()
                return True
            return False

    # ------------------------------------------------------------- window
    class Window(QWidget):
        finished = Signal(str, str)            # level (good/bad/aborted), message
        report_sent = Signal(bool, str)
        update_checked = Signal(bool, object)
        update_progress = Signal(int)
        update_downloaded = Signal(bool, str)
        update_installed = Signal(bool, str)

        def __init__(self):
            super().__init__()
            global LANG
            s = load_settings()
            self.lang = LANG = "ar" if s.get("lang") == "ar" else "en"   # English by default
            self.method = s.get("method", "block") if s.get("method") in ("block", "freeze") else "block"
            self.seconds = CUT_SECONDS
            # Keep me solo only works with Network Block: repeated freezes
            # can crash the game.
            self.keep = bool(s.get("keep", False)) and s.get("method", "block") != "freeze"
            every = int(s.get("every", 5) or 5)
            self.every = min(EVERY_CHOICES, key=lambda c: abs(c - every))
            self.game_path = str(s.get("game_path", "") or "")
            self.hk_key = s.get("hk_key", "F6")
            self.hk_ctrl = bool(s.get("hk_ctrl", False))
            self.hk_alt = bool(s.get("hk_alt", False))
            self.hk_shift = bool(s.get("hk_shift", False))
            self.hk_vk = int(s.get("hk_vk", VK_KEYS.get(self.hk_key, 0)) or 0)
            self.hk_key = vk_name(self.hk_vk) if self.hk_vk else ""
            self.sound = bool(s.get("sound", False))
            self.warn_dismissed = bool(s.get("warn_dismissed", False))
            self.notified_version = str(s.get("notified_version", "") or "")
            self._really_quitting = False
            self._show_msg_id = show_message_id()

            self.state = "nogame"
            self._busy = False
            self._cancel = threading.Event()
            self._worker = None
            self._rules_for = None
            self._rules_on = False
            self._held_pid = None
            self._from_hotkey = False
            self._cut_started = 0.0
            self._hint_msg = None              # (text, level) shown instead of the hint
            self._pid, self._exe = 0, ""
            self._next_cut = time.time() + self.every * 60 if self.keep else 0
            self._icon = app_icon()
            self._report_dlg = None

            # update state
            self.upd_state = "none"
            self._upd = {"version": "", "url": "", "exe": "", "sha": "", "notes": []}
            self._upd_checking = False
            self._upd_check_failed = False
            self._upd_fail_step = ""
            self._dl_cancel = threading.Event()
            self._new_file = ""
            self._installing = False
            self._hk_err_key = "hotkey.taken"

            if is_admin():
                firewall_delete()              # clear leftovers from a crash

            QApplication.instance().setLayoutDirection(
                Qt.RightToLeft if rtl() else Qt.LeftToRight)
            self.setWindowTitle(APP_NAME)
            self.setWindowIcon(self._icon)
            self.setFixedWidth(460)
            self.setStyleSheet(make_qss())
            self._build()
            self._build_tray()

            self.finished.connect(self._on_finished)
            self.report_sent.connect(self._on_report_sent)
            self.update_checked.connect(self._on_update_checked)
            self.update_progress.connect(self._on_update_progress)
            self.update_downloaded.connect(self._on_update_downloaded)
            self.update_installed.connect(self._on_update_installed)

            self._game_timer = QTimer(self)
            self._game_timer.timeout.connect(self._refresh_game)
            self._game_timer.start(2500)
            self._tick_timer = QTimer(self)
            self._tick_timer.timeout.connect(self._tick)
            self._tick_timer.start(1000)      # cheap: returns at once unless Keep me solo is on
            self._anim = QTimer(self)
            self._anim.timeout.connect(self._animate)
            self._done_timer = QTimer(self)
            self._done_timer.setSingleShot(True)
            self._done_timer.timeout.connect(self._done_expired)
            self._msg_timer = QTimer(self)
            self._msg_timer.setSingleShot(True)
            self._msg_timer.timeout.connect(self._clear_msg)

            hotkey_ok = self._apply_hotkey()
            if not hotkey_ok:
                self._show_hk_error(tr("hotkey.taken"))
            self._refresh_game()
            self._retranslate()
            QTimer.singleShot(3000, self._check_updates)
            self._upd_timer = QTimer(self)
            self._upd_timer.timeout.connect(self._check_updates)
            self._upd_timer.start(6 * 60 * 60 * 1000)
            log.info("ready: lang=%s method=%s keep=%s every=%smin hotkey=%s (%s)",
                     self.lang, self.method, self.keep, self.every,
                     hotkey_text(self.hk_key, self.hk_ctrl, self.hk_alt, self.hk_shift),
                     "ok" if hotkey_ok else "TAKEN by another app")

        # ---------------------------------------------------------- layout
        # Every block has a fixed height and nothing is ever shown or hidden
        # in the window, so the window keeps one size in both languages, on
        # every click. Messages share the one line under SOLO NOW.
        def _gap(self, root, size=14):
            root.addSpacing(size)

        def _row(self, control, indent=0):
            w = QWidget()
            w.setFixedHeight(48)
            h = QHBoxLayout(w)
            h.setContentsMargins(0, 0, 0, 0)
            h.setSpacing(12)
            if indent:
                h.addSpacing(indent)
            t = QLabel()
            t.setObjectName("settitle")
            h.addWidget(t, 1, Qt.AlignVCenter)
            h.addWidget(control, 0, Qt.AlignVCenter)
            return w, t

        def _rowline(self):
            f = QFrame()
            f.setObjectName("rowline")
            f.setFixedHeight(1)
            return f

        def _build(self):
            root = QVBoxLayout(self)
            root.setContentsMargins(28, 18, 28, 12)
            root.setSpacing(0)

            # ---- header: wordmark + brush (left), language switch (right)
            head = QWidget()
            head.setFixedHeight(64)
            head.setLayoutDirection(Qt.LeftToRight)
            hh = QHBoxLayout(head)
            hh.setContentsMargins(0, 0, 0, 0)
            hh.setSpacing(12)
            col = QVBoxLayout()
            col.setSpacing(0)
            self.wordmark = QLabel("SOLO LOBBY")
            self.wordmark.setObjectName("wordmark")
            self.wordmark.setSizePolicy(QSizePolicy.Fixed, QSizePolicy.Fixed)
            col.addWidget(self.wordmark)
            self.logo_brush = BrushLine(8)
            col.addWidget(self.logo_brush)
            col.addStretch(1)
            hh.addLayout(col, 0)
            hh.addStretch(1)
            sw = QWidget()
            sw.setSizePolicy(QSizePolicy.Fixed, QSizePolicy.Fixed)
            sh = QHBoxLayout(sw)
            sh.setContentsMargins(0, 8, 0, 0)
            sh.setSpacing(8)
            self.btn_en = QPushButton("EN")
            self.btn_ar = QPushButton("عربي")
            sep = QFrame()
            sep.setObjectName("langsep")
            sep.setFixedSize(1, 14)
            for b, code in ((self.btn_en, "en"), (self.btn_ar, "ar")):
                b.setObjectName("langbtn")
                b.setProperty("lang", code)
                b.setFixedSize(40, 26)
                b.setCursor(Qt.PointingHandCursor)
                b.setFocusPolicy(Qt.TabFocus)
                b.clicked.connect(lambda _c=False, c=code: self._set_lang(c))
            sh.addWidget(self.btn_en)
            sh.addWidget(sep, 0, Qt.AlignVCenter)
            sh.addWidget(self.btn_ar)
            sw.setFixedSize(40 + 1 + 40 + 16, 34)
            hh.addWidget(sw, 0, Qt.AlignTop)
            root.addWidget(head)

            # ---- Terms of Service warning: a bar at the top until GOT IT
            self.warn_bar = QFrame()
            self.warn_bar.setObjectName("warnbar")
            self.warn_bar.setFixedHeight(78)
            wb = QHBoxLayout(self.warn_bar)
            wb.setContentsMargins(14, 10, 12, 10)
            wb.setSpacing(12)
            wb.addWidget(Triangle(16), 0, Qt.AlignVCenter)
            self.warn_text = QLabel()
            self.warn_text.setObjectName("warntext")
            self.warn_text.setWordWrap(True)
            wb.addWidget(self.warn_text, 1)
            self.warn_ok = QPushButton()
            self.warn_ok.setObjectName("primarysm")
            self.warn_ok.setFixedSize(78, 30)
            self.warn_ok.setCursor(Qt.PointingHandCursor)
            self.warn_ok.clicked.connect(self._dismiss_tos)
            wb.addWidget(self.warn_ok, 0, Qt.AlignVCenter)
            self.warn_gap = QWidget()
            self.warn_gap.setFixedHeight(12)
            root.addWidget(self.warn_gap)
            root.addWidget(self.warn_bar)
            if self.warn_dismissed:
                self.warn_bar.hide()
                self.warn_gap.hide()

            # ---- STATUS
            self._gap(root)
            self.hdr_status = SectionHeader()
            root.addWidget(self.hdr_status)
            root.addSpacing(6)
            stw = QWidget()
            stw.setFixedHeight(46)
            st = QHBoxLayout(stw)
            st.setContentsMargins(0, 0, 0, 0)
            st.setSpacing(8)
            self.game_dot = Diamond(8)
            self.lbl_game = QLabel()
            self.lbl_game.setObjectName("gamestate")
            stcol = QVBoxLayout()
            stcol.setSpacing(0)
            top = QHBoxLayout()
            top.setSpacing(6)
            top.addWidget(self.game_dot, 0, Qt.AlignVCenter)
            top.addWidget(self.lbl_game, 1)
            stcol.addLayout(top)
            self.lbl_path = ElideLabel(Qt.ElideMiddle)
            self.lbl_path.setObjectName("path")
            self.lbl_path.setCursor(Qt.PointingHandCursor)
            self._path_shown = False
            self.lbl_path.mouseReleaseEvent = lambda _e: self._toggle_path()
            self.lbl_path.setFixedHeight(16)
            stcol.addWidget(self.lbl_path)
            st.addLayout(stcol, 1)
            self.btn_browse = ghost()
            self.btn_browse.setFixedSize(96, 32)
            self.btn_browse.clicked.connect(self._pick_exe)
            st.addWidget(self.btn_browse, 0, Qt.AlignVCenter)
            root.addWidget(stw)

            # ---- METHOD
            self._gap(root)
            self.hdr_method = SectionHeader()
            root.addWidget(self.hdr_method)
            root.addSpacing(4)
            self.tabs = BrushTabs(2, segmented=True)
            self.tabs.setFixedHeight(46)
            self.tabs.set_current(0 if self.method == "block" else 1)
            self.tabs.changed.connect(self._method_changed)
            root.addWidget(self.tabs)

            # ---- SETTINGS
            self._gap(root)
            self.hdr_settings = SectionHeader()
            root.addWidget(self.hdr_settings)
            root.addSpacing(2)
            self.hk_field = HotkeyField()
            self.hk_field.clicked.connect(self._start_hk_record)
            self.hk_field.recorded.connect(self._on_hk_recorded)
            self.hk_field.cancelled.connect(self._on_hk_cancelled)
            self.row_hk, self.t_hk = self._row(self.hk_field)
            root.addWidget(self.row_hk)
            root.addWidget(self._rowline())
            self.sel_sound = ToggleSwitch()
            self.sel_sound.changed.connect(lambda _i: self._sound_toggled())
            self.row_sound, self.t_sound = self._row(self.sel_sound)
            root.addWidget(self.row_sound)
            root.addWidget(self._rowline())
            self.sel_keep = ToggleSwitch()
            self.sel_keep.changed.connect(lambda _i: self._keep_toggled())
            self.row_keep, self.t_keep = self._row(self.sel_keep)
            root.addWidget(self.row_keep)
            root.addWidget(self._rowline())
            self.sel_every = ArrowSelector()
            self.sel_every.changed.connect(self._every_changed)
            self.row_every, self.t_every = self._row(self.sel_every, indent=14)
            root.addWidget(self.row_every)
            self.row_every.setEnabled(self.keep)
            self.row_keep.setEnabled(self.method == "block")

            # ---- SOLO NOW + its one message line
            self._gap(root, 16)
            self.btn_solo = PrimaryButton()
            self.btn_solo.clicked.connect(lambda: self.fire("button"))
            root.addWidget(self.btn_solo)
            root.addSpacing(4)
            self.lbl_hint = ElideLabel()
            self.lbl_hint.setObjectName("hint")
            self.lbl_hint.setAlignment(Qt.AlignCenter)
            self.lbl_hint.setFixedHeight(24)
            root.addWidget(self.lbl_hint)

            # ---- footer
            root.addSpacing(2)
            line = QFrame()
            line.setObjectName("rule")
            line.setFixedHeight(1)
            root.addWidget(line)
            root.addSpacing(4)
            self.footer = FooterBar()
            self.footer.action.connect(self._footer_action)
            self.footer.link.connect(self._footer_link)
            self.footer.report.connect(self._report_problem)
            root.addWidget(self.footer)


        def showEvent(self, e):
            super().showEvent(e)
            # No button starts with a focus ring; Tab brings it.
            self.setFocusPolicy(Qt.ClickFocus)
            QTimer.singleShot(0, self.setFocus)

        def _fit(self):
            """One fixed size, set once. Every part has a fixed height, so it
            is the same in English and Arabic and never changes later."""
            if getattr(self, "_sized", False):
                return
            self.layout().activate()
            self.setFixedSize(460, self.sizeHint().height())
            self._sized = True

        # ------------------------------------------------------- language
        def _set_lang(self, code):
            global LANG
            if self._busy or code == self.lang:
                return
            self.lang = LANG = code
            log.info("language set to %s", code)
            self._persist()
            QApplication.instance().setLayoutDirection(
                Qt.RightToLeft if rtl() else Qt.LeftToRight)
            self._hint_msg = None
            self.setStyleSheet(make_qss())
            self._retranslate()

        def _retranslate(self):
            ar = rtl()
            self.warn_text.setText(para(tr("warn.text")))
            self.warn_ok.setText(tr("warn.ok"))
            for b, code in ((self.btn_en, "en"), (self.btn_ar, "ar")):
                b.setProperty("active", code == self.lang)
                repolish(b)
            self.hdr_status.label.setText(tr("status.title"))
            self.hdr_method.label.setText(tr("method.title"))
            self.hdr_settings.label.setText(tr("settings.title"))
            self.btn_browse.setText(tr("status.browse"))
            self.tabs.set_texts([tr("method.net"), tr("method.freeze")])
            self.tabs.buttons[0].setToolTip(tr("method.net.desc"))
            self.tabs.buttons[1].setToolTip(tr("method.freeze.desc"))
            # The explanations live in tooltips, not on screen.
            for row, title, tip in ((self.row_keep, "keep.title", "keep.desc"),
                                    (self.row_every, "keep.every", ""),
                                    (self.row_hk, "hotkey.title", "hotkey.desc"),
                                    (self.row_sound, "sound.title", "sound.desc")):
                row.setToolTip(tr(tip) if tip else "")
            if self.method == "freeze":
                self.row_keep.setToolTip(tr("keep.blockOnly"))
            self.t_keep.setText(tr("keep.title"))
            self.t_every.setText(tr("keep.every"))
            self.t_hk.setText(tr("hotkey.title"))
            self.t_sound.setText(tr("sound.title"))
            for sel in (self.sel_keep, self.sel_every, self.sel_sound):
                sel.glyphs()
            self.sel_keep.set_items([tr("keep.off"), tr("keep.on")], 1 if self.keep else 0)
            self.sel_every.set_items([tr("keep.min", n=minutes_text(n, True) if ar else n)
                                      for n in EVERY_CHOICES],
                                     EVERY_CHOICES.index(self.every))
            self.sel_sound.set_items([tr("keep.off"), tr("keep.on")], 1 if self.sound else 0)
            if not self.hk_field.recording:
                self.hk_field.setText(self._hotkey_label())
            self.lbl_path.setAlignment((Qt.AlignRight if ar else Qt.AlignLeft) | Qt.AlignAbsolute)
            self._method_desc()
            self._refresh_game(force=True)
            self._render_solo()
            self._render_footer()
            self._fit()

        # --------------------------------------------------------- warning
        def _dismiss_tos(self):
            """GOT IT: hide the warning bar for good; the window gets shorter
            by exactly the bar's height, once."""
            h = self.warn_bar.height() + self.warn_gap.height()
            self.warn_bar.hide()
            self.warn_gap.hide()
            self.warn_dismissed = True
            self._persist()
            if getattr(self, "_sized", False):
                self.setFixedSize(self.width(), self.height() - h)

        # -------------------------------------------------------- settings
        def _persist(self):
            save_settings({
                "lang": self.lang, "method": self.method,
                "keep": self.keep, "every": self.every, "sound": self.sound,
                "warn_dismissed": self.warn_dismissed,
                "game_path": self.game_path, "hk_key": self.hk_key, "hk_vk": self.hk_vk,
                "hk_ctrl": self.hk_ctrl, "hk_alt": self.hk_alt, "hk_shift": self.hk_shift,
                "notified_version": self.notified_version,
            })

        def _method_desc(self):
            # The explanation is the button's tooltip; the screen stays clean.
            if (not is_admin()) and self.method == "block" and hasattr(self, "lbl_hint"):
                self._message(tr("admin.need"), "bad")

        def _method_changed(self, i):
            if self._busy:
                self.tabs.set_current(0 if self.method == "block" else 1)
                return
            self.method = "block" if i == 0 else "freeze"
            self.row_keep.setEnabled(self.method == "block")
            if self.method == "freeze" and self.keep:
                self._set_keep(False)            # no repeated freezes
            self._persist()
            self._method_desc()
            self.row_keep.setToolTip(tr("keep.blockOnly" if self.method == "freeze"
                                        else "keep.desc"))
            log.info("method set to %s", self.method)

        def _keep_toggled(self):
            self.keep = self.sel_keep.index == 1
            self.row_every.setEnabled(self.keep)
            self._next_cut = time.time() + self.every * 60 if self.keep else 0
            log.info("keep me solo %s", f"every {self.every} min" if self.keep else "off")
            self._persist()
            self._render_solo()

        def _every_changed(self, i):
            self.every = EVERY_CHOICES[i]
            if self.keep:
                self._next_cut = time.time() + self.every * 60
            log.info("keep me solo every %s min", self.every)
            self._persist()
            self._render_solo()

        def _set_keep(self, on):
            self.sel_keep.set_items(self.sel_keep.items, 1 if on else 0)
            self._keep_toggled()

        def _sound_toggled(self):
            self.sound = self.sel_sound.index == 1
            self._persist()

        def _pick_exe(self):
            start = os.path.dirname(self._exe or self.game_path or "")
            path, _ = QFileDialog.getOpenFileName(
                self, tr("browse.title"), start, "RDR2.exe (RDR2.exe);;*.exe")
            if not path:
                return
            if os.path.basename(path).lower() != "rdr2.exe":
                self._message(tr("browse.wrong"), "bad")
                return
            self.game_path = path
            self._persist()
            self._refresh_game(force=True)

        # ---------------------------------------------------------- hotkey
        def _hotkey_label(self):
            if not self.hk_vk:
                return tr("hotkey.none")
            return hotkey_text(self.hk_key, self.hk_ctrl, self.hk_alt, self.hk_shift)

        def _show_hk_error(self, text, key="hotkey.taken"):
            self._hk_err_key = key
            if hasattr(self, "lbl_hint"):
                self._message(text, "bad")

        def _hide_hk_error(self):
            if self._hint_msg and self._hint_msg[1] == "bad":
                self._clear_msg()

        def _start_hk_record(self):
            if self.hk_field.recording:
                return
            try:
                ctypes.windll.user32.UnregisterHotKey(int(self.winId()), HOTKEY_ID)
            except Exception:
                pass
            self.hk_field.start()

        def _on_hk_cancelled(self):
            self.hk_field.stop(self._hotkey_label())
            if not self._apply_hotkey():
                self._show_hk_error(tr("hotkey.taken"))

        def _on_hk_recorded(self, vk, ctrl, alt, shift):
            if vk == 0:                                 # Backspace: no hotkey
                self.hk_vk, self.hk_key = 0, ""
                self.hk_ctrl = self.hk_alt = self.hk_shift = False
                self.hk_field.stop(self._hotkey_label())
                self._apply_hotkey()
                self._persist()
                self._hide_hk_error()
                self._render_solo()
                log.info("hotkey removed")
                return
            if hotkey_check(vk, ctrl, alt, shift):      # keep recording
                self._show_hk_error(tr("hotkey.needMod"), "hotkey.needMod")
                return
            previous = (self.hk_vk, self.hk_key, self.hk_ctrl, self.hk_alt, self.hk_shift)
            self.hk_vk, self.hk_key = vk, vk_name(vk)
            self.hk_ctrl, self.hk_alt, self.hk_shift = ctrl, alt, shift
            combo = self._hotkey_label()
            if not self._apply_hotkey():                # taken: keep the old one
                (self.hk_vk, self.hk_key, self.hk_ctrl,
                 self.hk_alt, self.hk_shift) = previous
                self._apply_hotkey()
                self.hk_field.stop(self._hotkey_label())
                self._show_hk_error(tr("hotkey.taken"))
                log.info("hotkey %s refused: taken by another app", combo)
                return
            self.hk_field.stop(combo)
            self._persist()
            self._hide_hk_error()
            self._render_solo()
            log.info("hotkey set to %s", combo)

        def _apply_hotkey(self) -> bool:
            try:
                ctypes.windll.user32.UnregisterHotKey(int(self.winId()), HOTKEY_ID)
            except Exception:
                pass
            if not self.hk_vk:
                return True
            mods = hotkey_mods(self.hk_ctrl, self.hk_alt, self.hk_shift)
            try:
                return bool(ctypes.windll.user32.RegisterHotKey(
                    int(self.winId()), HOTKEY_ID, mods, self.hk_vk))
            except Exception:
                return False

        def nativeEvent(self, eventType, message):
            if eventType == b"windows_generic_MSG":
                try:
                    msg = wintypes.MSG.from_address(int(message))
                    if msg.message == WM_HOTKEY and msg.wParam == HOTKEY_ID:
                        self.fire("hotkey")
                        return True, 0
                    if msg.message == self._show_msg_id:
                        self._show_window()
                        return True, 0
                except Exception:
                    pass
            return super().nativeEvent(eventType, message)

        # ------------------------------------------------------ game state
        def _refresh_game(self, force=False):
            # While the game runs, only that one process is checked (cheap);
            # the full process scan happens only while looking for the game.
            if not force and self._pid and pid_alive(self._pid):
                return
            force = True
            pid, path = find_game(self.game_path)
            if bool(pid) != getattr(self, "_was_on", None):
                log.info("game detected: %s" % path if pid else "game not detected")
                self._was_on = bool(pid)
            self._pid, self._exe = pid, path
            on = bool(pid)
            self.game_dot.set_color(T["text"] if on else "#555555")
            self.lbl_game.setText(tr("status.running" if on else "status.stopped"))
            self.lbl_game.setProperty("off", not on)
            repolish(self.lbl_game)
            shown = path or self.game_path
            if shown and not self._path_shown:      # hidden until clicked
                self.lbl_path.setLayoutDirection(Qt.RightToLeft if rtl() else Qt.LeftToRight)
                self.lbl_path.set_full(tr("status.showPath"))
            elif shown:
                self.lbl_path.setLayoutDirection(Qt.LeftToRight)
                self.lbl_path.set_full(shown, tip=True)
            else:
                self.lbl_path.setLayoutDirection(Qt.RightToLeft if rtl() else Qt.LeftToRight)
                self.lbl_path.set_full(tr("status.noPath"))
            if not self._busy:
                if not on:
                    self._set_state("nogame")
                elif self.state == "nogame":
                    self._set_state("idle")

        def _toggle_path(self):
            self._path_shown = not self._path_shown
            self._refresh_game(force=True)

        def _set_state(self, state):
            self.state = state
            if state != "done":
                self._done_timer.stop()
            self._render_solo()
            self._render_footer()

        def _render_solo(self):
            st = self.state
            if st == "working":
                elapsed = time.time() - self._cut_started
                rem = max(1, math.ceil(self.seconds - elapsed))
                self.btn_solo.set_view("working", tr("solo.working", n=num(rem)),
                                       progress=elapsed / max(1, self.seconds))
            elif st == "done":
                self.btn_solo.set_view("done", "✓  " + tr("solo.done"))
            elif st == "nogame":
                self.btn_solo.set_view("nogame", tr("solo.noGame"))
            else:
                key = hotkey_text(self.hk_key, self.hk_ctrl, self.hk_alt, self.hk_shift) \
                    if self.hk_vk else ""
                self.btn_solo.set_view("idle", tr("solo.idle"), key)
            self.btn_solo.setToolTip(tr("hint.noGame") if st == "nogame" else "")
            self._render_hint()

        def _render_hint(self):
            level = ""
            if self._hint_msg:
                text, level = self._hint_msg
            elif self.state == "working":
                text = tr("hint.working")
            elif self.state in ("done", "nogame"):
                text = ""                      # the button already says it
            elif self.keep and self._next_cut:
                left = max(0, int(self._next_cut - time.time()))
                text = tr("hint.next", mmss=num(f"{left // 60}:{left % 60:02d}"))
            else:
                text = ""
            self.lbl_hint.setProperty("level", level)
            repolish(self.lbl_hint)
            self.lbl_hint.set_full(text)

        def _message(self, text, level, ms=10000):
            self._hint_msg = (text, level)
            self._render_hint()
            self._msg_timer.start(ms)

        def _clear_msg(self):
            self._hint_msg = None
            self._render_hint()

        def _done_expired(self):
            if self.state == "done":
                self._set_state("idle")

        def _tick(self):
            if self.keep and self.method == "block" and self._next_cut and not self._busy:
                if time.time() >= self._next_cut:
                    self._next_cut = time.time() + self.every * 60
                    if self._pid:
                        self.fire("auto")
                        return
                if self.state == "idle" and not self._hint_msg:
                    self._render_hint()

        def _animate(self):
            if self.state == "working":
                self._render_solo()

        # --------------------------------------------------------- the cut
        def fire_normal(self):
            self.fire("button")

        def fire(self, source="button"):
            if self._busy or self._installing:
                return
            pid, exe = find_game(self.game_path)
            if not pid:
                self._refresh_game()
                return
            method = self.method if (self.method == "freeze" or is_admin()) else "freeze"
            log.info("cut started (%s): method=%s, %ss", source, method, self.seconds)
            self._busy = True
            self._cancel.clear()
            self._from_hotkey = source == "hotkey"
            if self._from_hotkey and self.sound:
                play_cue("start")
            self._hint_msg = None
            self._msg_timer.stop()
            self._cut_started = time.time()
            self.tabs.set_locked(True)
            self.btn_en.setEnabled(False)
            self.btn_ar.setEnabled(False)
            self._set_state("working")
            self._anim.start(50)
            self._tray_working(True)
            self._worker = threading.Thread(target=self._run,
                                            args=(self.seconds, method, pid, exe), daemon=True)
            self._worker.start()

        def _game_gone(self, pid):
            return not pid_alive(pid)

        def _run(self, seconds, method, pid, exe):
            # Every path ends with exactly one `finished`, sent only after the
            # game is unblocked/resumed.
            try:
                if method == "block":
                    self._do_block(seconds, exe, pid)
                else:
                    self._do_freeze(seconds, pid)
            except Exception as exc:
                try:
                    self.rescue()
                except Exception:
                    pass
                self.finished.emit("bad", tr("err.generic", err=exc))

        def _do_block(self, seconds, exe, pid):
            if not exe:
                self.finished.emit("bad", tr("err.location"))
                return
            ok = self._rules_for == exe and firewall_enable(True)
            if not ok:
                ok = firewall_create(exe) and firewall_enable(True)
                self._rules_for = exe if ok else None
            if not ok:
                firewall_release()
                self.finished.emit("bad", tr("err.block"))
                return
            self._rules_on = True
            aborted = False
            try:
                for _ in range(seconds):
                    if self._cancel.is_set():
                        break
                    if self._game_gone(pid):
                        aborted = True
                        break
                    time.sleep(1.0)
            finally:
                if not firewall_enable(False):
                    firewall_delete()          # never leave the game blocked
                    self._rules_for = None
                self._rules_on = False
            self.finished.emit("aborted" if aborted else "good", "")

        def _do_freeze(self, seconds, pid):
            rc = suspend_pid(pid)
            if rc != 0:
                self.finished.emit("bad", tr("err.suspend", code=f"0x{rc & 0xFFFFFFFF:08X}"))
                return
            self._held_pid = pid
            aborted = False
            try:
                for _ in range(seconds):
                    if self._cancel.is_set():
                        break
                    if self._game_gone(pid):
                        aborted = True
                        break
                    for _ in range(5):
                        hide_ghost_windows()
                        time.sleep(0.2)
            finally:
                rc2 = resume_pid(pid)
                tries = 0
                while rc2 != 0 and tries < 40 and not aborted:
                    time.sleep(0.25)
                    rc2 = resume_pid(pid)
                    tries += 1
                hide_ghost_windows()
            if rc2 != 0 and not aborted:
                self.finished.emit("bad", tr("err.resume"))
                return
            self._held_pid = None
            self.finished.emit("aborted" if aborted else "good", "")

        def rescue(self):
            if self._held_pid is not None:
                resume_pid(self._held_pid)
                self._held_pid = None
            if self._rules_on:
                firewall_release()
                self._rules_on = False

        def _on_finished(self, level, message):
            self._busy = False
            self._anim.stop()
            self.tabs.set_locked(False)
            self.btn_en.setEnabled(True)
            self.btn_ar.setEnabled(True)
            self._tray_working(False)
            log.info("cut finished: %s %s", level, message) if level != "bad" \
                else log.warning("cut finished: %s", message)
            if self.keep:
                self._next_cut = time.time() + self.every * 60
            if level == "good":
                self._set_state("done")
                self._done_timer.start(60_000)
            else:
                self._refresh_game()
                if self._pid:
                    self._set_state("idle")
                if level == "bad":
                    self._message(message, "bad")
            if self._from_hotkey and self.sound and level == "good":
                play_cue("done")
            self._from_hotkey = False

        # ------------------------------------------------------------ tray
        def _build_tray(self):
            self._tray = None
            if not QSystemTrayIcon.isSystemTrayAvailable():
                return
            self._tray = QSystemTrayIcon(self._icon, self)
            self._tray.setToolTip(APP_NAME)
            self._menu = QMenu()
            self._menu.aboutToShow.connect(self._fill_tray_menu)
            self._fill_tray_menu()
            self._tray.setContextMenu(self._menu)
            self._tray.activated.connect(self._tray_activated)
            self._tray.messageClicked.connect(self._tray_message_clicked)
            self._tray.show()

        def _fill_tray_menu(self):
            m = self._menu
            m.clear()
            m.setLayoutDirection(Qt.RightToLeft if rtl() else Qt.LeftToRight)
            m.setStyleSheet(make_qss())
            head = QWidget()
            hl = QHBoxLayout(head)
            hl.setContentsMargins(10, 4, 12, 4)
            hl.setSpacing(6)
            on = bool(self._pid)
            hl.addWidget(Diamond(8, T["text"] if on else "#555555"), 0, Qt.AlignVCenter)
            mname = tr("method.net" if self.method == "block" else "method.freeze")
            if not rtl():
                mname = mname.title()
            hlab = QLabel(tr("tray.status", method=mname) if on else tr("status.stopped"))
            hlab.setObjectName("trayhead")
            hl.addWidget(hlab, 1)
            wa = QWidgetAction(m)
            wa.setDefaultWidget(head)
            wa.setEnabled(False)
            m.addAction(wa)
            m.addSeparator()
            key = hotkey_text(self.hk_key, self.hk_ctrl, self.hk_alt, self.hk_shift) \
                if self.hk_vk else ""
            row = TraySoloRow(tr("tray.solo"), key)
            row.clicked.connect(lambda: (m.close(), self.fire("tray")))
            sa = QWidgetAction(m)
            sa.setDefaultWidget(row)
            m.addAction(sa)
            every = minutes_text(self.every, False) if rtl() else self.every
            keep = QAction(tr("tray.keep") + "\t" + tr("tray.every", n=every), m)
            keep.setCheckable(True)
            keep.setChecked(self.keep)
            keep.setEnabled(self.method == "block")
            keep.triggered.connect(lambda c: self._set_keep(bool(c)))
            m.addAction(keep)
            op = QAction(tr("tray.open"), m)
            op.triggered.connect(self._show_window)
            m.addAction(op)
            m.addSeparator()
            q = QAction(tr("tray.quit"), m)
            q.triggered.connect(self._quit)
            m.addAction(q)

        def _tray_working(self, on):
            if not getattr(self, "_tray", None):
                return
            if not on:
                self._tray.setIcon(self._icon)
                return
            pm = self._icon.pixmap(32, 32)
            p = QPainter(pm)
            p.setRenderHint(QPainter.Antialiasing, True)
            p.setPen(QPen(QColor("#000000"), 2))
            p.setBrush(QColor(T["red-brush"]))
            p.drawEllipse(QRectF(19, 19, 12, 12))
            p.end()
            self._tray.setIcon(QIcon(pm))

        def _tray_activated(self, reason):
            if reason in (QSystemTrayIcon.Trigger, QSystemTrayIcon.DoubleClick):
                self._show_window()

        def _show_window(self):
            self.showNormal()
            self.raise_()
            self.activateWindow()

        def _tray_message_clicked(self):
            self._show_window()
            if self.upd_state == "available":
                QTimer.singleShot(250, self._show_whats_new)

        def _quit(self):
            self._really_quitting = True
            try:
                if self._tray:
                    self._tray.hide()
            except Exception:
                pass
            try:
                ctypes.windll.user32.UnregisterHotKey(int(self.winId()), HOTKEY_ID)
            except Exception:
                pass
            # Stop a running cut and wait (max 15s) until the game is back to
            # normal before leaving.
            self._cancel.set()
            if self._worker is not None and self._worker.is_alive():
                self._worker.join(15)
            self.rescue()
            firewall_delete()
            if self.upd_state == "ready" and self._new_file and getattr(sys, "frozen", False):
                ok = swap_in(sys.executable, self._new_file)    # install on exit
                log.info("update installed on exit: %s", ok)
            QApplication.instance().quit()

        def closeEvent(self, event):
            if not self._really_quitting and getattr(self, "_tray", None):
                event.ignore()
                self.hide()
                log.info("window closed to the tray")
                return
            event.accept()
            if not self._really_quitting:
                QTimer.singleShot(0, self._quit)

        # --------------------------------------------------------- updates
        def _render_footer(self):
            if not hasattr(self, "footer"):
                return
            info = {"v": self._upd["version"], "busy": self._busy,
                    "failed": self._upd_check_failed}
            if self.upd_state == "downloading":
                info["pct"] = getattr(self, "_dl_pct", 0)
            self.footer.set_state(self.upd_state, **info)

        def _set_upd(self, state):
            self.upd_state = state
            self._render_footer()

        def _check_updates(self):
            if self._upd_checking or self.upd_state in ("downloading", "ready"):
                return
            if not manifest_url():
                return
            self._upd_checking = True
            if self.upd_state in ("none", "failed"):
                self._set_upd("checking")
            threading.Thread(target=self._fetch_update, daemon=True).start()

        def _fetch_update(self):
            try:
                req = urllib.request.Request(
                    manifest_url(), headers={"User-Agent": "SoloLobby-Updater"})
                with urllib.request.urlopen(req, timeout=8) as resp:
                    data = json.loads(resp.read().decode("utf-8"))
                self.update_checked.emit(True, data)
            except Exception as exc:
                log.warning("update check failed: %s", exc)
                self.update_checked.emit(False, None)

        def _on_update_checked(self, ok, data):
            self._upd_checking = False
            if not ok:
                self._upd_check_failed = True
                if self.upd_state in ("checking", "failed"):
                    if self._upd_fail_step == "check":
                        self._set_upd("failed")
                    else:
                        self._set_upd("none")
                return
            self._upd_check_failed = False
            latest = str(data.get("version", ""))
            found = is_newer(APP_VERSION, latest)
            log.info("update check: latest is %s (%s)", latest,
                     "update available" if found else "up to date")
            if not found:
                self._set_upd("none")
                return
            self._upd = {
                "version": latest, "url": str(data.get("url", "") or ""),
                "exe": str(data.get("exe", "") or ""), "sha": str(data.get("sha256", "") or ""),
                "notes": release_notes(data.get("notes")),
                "notes_ar": release_notes(data.get("notes_ar")),
            }
            self._set_upd("available")
            if latest != self.notified_version and getattr(self, "_tray", None):
                self._tray.showMessage(APP_NAME, tr("tray.update", v=latest), self._icon, 6000)
                self.notified_version = latest
                self._persist()

        def _can_self_update(self):
            testing = manifest_url() != UPDATE_MANIFEST_URL
            return bool(getattr(sys, "frozen", False) and self._upd["sha"]
                        and exe_url_allowed(self._upd["exe"], testing))

        def _footer_action(self):
            s = self.upd_state
            if s == "available":
                self._start_download()
            elif s == "downloading":
                self._dl_cancel.set()
            elif s == "ready":
                self._restart_into_update()
            elif s == "failed":
                if self._upd_fail_step == "check":
                    self._check_updates()
                else:
                    self._start_download()

        def _footer_link(self):
            if self.upd_state == "available":
                self._show_whats_new()
            elif self.upd_state == "failed":
                webbrowser.open(self._upd.get("url") or
                                "https://github.com/iMansoor/solo-lobby/releases/latest")

        def _start_download(self):
            if not self._can_self_update():
                if self._upd.get("url"):
                    webbrowser.open(self._upd["url"])
                return
            self._dl_cancel.clear()
            self._dl_pct = 0
            self._set_upd("downloading")
            log.info("downloading update %s", self._upd["version"])
            threading.Thread(target=self._download, daemon=True).start()

        def _download(self):
            new = sys.executable + ".new"
            err = download_verified(self._upd["exe"], new, self._upd["sha"],
                                    self.update_progress.emit, self._dl_cancel)
            self.update_downloaded.emit(not err, err or new)

        def _on_update_progress(self, pct):
            if self.upd_state == "downloading":
                self._dl_pct = pct
                self._render_footer()

        def _on_update_downloaded(self, ok, detail):
            if ok:
                self._new_file = detail
                log.info("update downloaded, ready to install")
                self._set_upd("ready")
            elif self._dl_cancel.is_set():
                log.info("update download cancelled")
                self._set_upd("available")
            else:
                log.warning("update download failed: %s", detail)
                self._upd_fail_step = "download"
                self._set_upd("failed")

        def _restart_into_update(self):
            if self._busy or self._installing:
                return
            self._installing = True
            self.footer.btn_act.setEnabled(False)
            self._persist()
            threading.Thread(target=self._install, daemon=True).start()

        def _install(self):
            exe, new = sys.executable, self._new_file
            if not swap_in(exe, new):
                self.update_installed.emit(False, "couldn't replace the app file")
                return
            marker = exe + STARTED_SUFFIX
            try:
                os.remove(marker)
            except Exception:
                pass
            try:
                proc = launch_new_copy(exe, [UPDATE_ARG, str(os.getpid()), str(os.getppid())])
            except Exception as exc:
                undo_swap(exe)
                self.update_installed.emit(False, f"couldn't start the new version ({exc})")
                return
            deadline = time.time() + 30
            while time.time() < deadline:
                if os.path.exists(marker):
                    self.update_installed.emit(True, "")
                    return
                if proc.poll() is not None:
                    break
                time.sleep(0.2)
            subprocess.run(["taskkill", "/F", "/T", "/PID", str(proc.pid)],
                           capture_output=True, creationflags=CREATE_NO_WINDOW)
            time.sleep(1.0)
            undo_swap(exe)
            for suffix in (STARTED_SUFFIX, ".new"):
                try:
                    os.remove(exe + suffix)
                except Exception:
                    pass
            self.update_installed.emit(False, "the new version didn't start")

        def _on_update_installed(self, ok, reason):
            self._installing = False
            if ok:
                log.info("update installed, new version running; closing this one")
                self._new_file = ""
                self.upd_state = "none"
                self._quit()
                return
            log.warning("update failed: %s", reason)
            self._new_file = ""
            self._upd_fail_step = "download"
            self._set_upd("failed")

        def _show_whats_new(self):
            dlg = QDialog(self)
            dlg.setWindowTitle(tr("whatsnew.title"))
            dlg.setWindowIcon(self._icon)
            dlg.setStyleSheet(make_qss())
            dlg.setFixedWidth(420)
            v = QVBoxLayout(dlg)
            v.setContentsMargins(26, 22, 26, 20)
            v.setSpacing(0)
            title = QLabel(tr("whatsnew.title"))
            title.setObjectName("dlgtitle")
            v.addWidget(title)
            br = BrushLine(7)
            br.setFixedWidth(70)
            v.addWidget(br)
            v.addSpacing(10)
            ver = QLabel(tr("whatsnew.ver", v=self._upd["version"], cur=APP_VERSION))
            ver.setObjectName("dlgver")
            v.addWidget(ver)
            v.addSpacing(14)
            notes = (self._upd.get("notes_ar") if rtl() else None) or self._upd.get("notes") \
                or [tr("whatsnew.fallback")]
            for line in notes:
                row = QHBoxLayout()
                row.setSpacing(10)
                dot = Diamond(6, T["red-brush"])
                text = QLabel(para(line))
                text.setObjectName("note")
                text.setWordWrap(True)
                row.addWidget(dot, 0, Qt.AlignTop)
                row.addWidget(text, 1)
                v.addLayout(row)
                v.addSpacing(6)
            v.addSpacing(14)
            buttons = QHBoxLayout()
            buttons.addStretch(1)
            later = ghost()
            later.setText(tr("whatsnew.later"))
            later.clicked.connect(dlg.reject)
            go = QPushButton(tr("footer.update"))
            go.setObjectName("primarysm")
            go.setCursor(Qt.PointingHandCursor)
            go.clicked.connect(dlg.accept)
            buttons.addWidget(later)
            buttons.addSpacing(10)
            buttons.addWidget(go)
            v.addLayout(buttons)
            if dlg.exec() == QDialog.Accepted and self.upd_state == "available":
                self._start_download()

        # -------------------------------------------------- report / suggest
        def _report_problem(self):
            if self._report_dlg is not None:
                self._report_dlg.raise_()
                self._report_dlg.activateWindow()
                return
            if not REPORT_URL:
                return
            dlg = ReportDialog(self)
            self._report_dlg = dlg
            try:
                dlg.exec()
            finally:
                self._report_dlg = None

        def _send_report(self, content, images, kind):
            attach_log = kind == "problem"
            log.info("sending %s (%d image(s)%s)", kind, len(images or []),
                     " + log" if attach_log else "")
            ok = post_report(REPORT_URL, content, images or None,
                             log_tail() if attach_log else b"")
            log.info("%s %s", kind, "sent" if ok else "could not be sent")
            self.report_sent.emit(ok, kind)

        def _on_report_sent(self, ok, kind):
            if self._report_dlg is not None:
                self._report_dlg.sent(ok)

    class ReportDialog(QDialog):
        """Problem / suggestion, each with its own draft (text and up to 3
        images). Compact and fixed in size; one small line carries the hint,
        notes and errors, and success shows on the SEND button itself."""
        def __init__(self, win):
            super().__init__(win)
            self.win = win
            self.setWindowTitle(tr("report.title"))
            self.setWindowIcon(win._icon)
            self.setStyleSheet(make_qss())
            self.setFixedWidth(440)
            self.drafts = {"problem": {"text": "", "images": []},
                           "suggestion": {"text": "", "images": []}}
            self.kind = "problem"
            self.sending = False
            self.confirming = False
            v = QVBoxLayout(self)
            v.setContentsMargins(22, 16, 22, 16)
            v.setSpacing(0)
            self.tabs = BrushTabs(2)
            self.tabs.set_texts([tr("report.problem"), tr("report.suggestion")])
            self.tabs.set_current(0)
            self.tabs.changed.connect(self._switch)
            v.addWidget(self.tabs)
            v.addSpacing(10)
            self.txt = QPlainTextEdit()
            self.txt.setFixedHeight(140)
            self.txt.textChanged.connect(self._update_send)
            self.txt.installEventFilter(self)
            v.addWidget(self.txt)
            v.addSpacing(10)
            arow = QHBoxLayout()
            arow.setSpacing(8)
            self.b_attach = QPushButton(tr("report.attach"))
            self.b_paste = QPushButton(tr("report.paste"))
            for b in (self.b_attach, self.b_paste):
                b.setObjectName("dashed")
                b.setFixedHeight(32)
                b.setCursor(Qt.PointingHandCursor)
                b.setFocusPolicy(Qt.TabFocus)
                arow.addWidget(b)
            arow.addStretch(1)
            self.thumbs = QHBoxLayout()           # small previews, same row
            self.thumbs.setSpacing(6)
            arow.addLayout(self.thumbs)
            self.b_attach.clicked.connect(self._attach)
            self.b_paste.clicked.connect(self._paste)
            v.addLayout(arow)
            v.addSpacing(6)
            self.note = QLabel()
            self.note.setObjectName("dlgnote")
            self.note.setFixedHeight(18)
            v.addWidget(self.note)
            v.addSpacing(12)
            rule = QFrame()
            rule.setObjectName("rule")
            rule.setFixedHeight(1)
            v.addWidget(rule)
            v.addSpacing(12)
            self.bottom = QStackedWidget()
            self.bottom.setFixedHeight(34)
            p0 = QWidget()
            b0 = QHBoxLayout(p0)
            b0.setContentsMargins(0, 0, 0, 0)
            b0.setSpacing(8)
            b0.addStretch(1)
            self.b_cancel = ghost()
            self.b_cancel.setText(tr("report.cancel"))
            self.b_cancel.setFixedSize(96, 34)
            self.b_cancel.clicked.connect(self.reject)
            self.b_send = QPushButton(tr("report.send"))
            self.b_send.setObjectName("primarysm")
            self.b_send.setFixedSize(110, 34)
            self.b_send.setCursor(Qt.PointingHandCursor)
            self.b_send.setFocusPolicy(Qt.TabFocus)
            self.b_send.clicked.connect(self._send)
            b0.addWidget(self.b_cancel)
            b0.addWidget(self.b_send)
            p1 = QWidget()
            b1 = QHBoxLayout(p1)
            b1.setContentsMargins(0, 0, 0, 0)
            b1.setSpacing(8)
            q = QLabel(tr("report.discard"))
            q.setObjectName("note")
            keep = ghost()
            keep.setText(tr("report.discard.no"))
            keep.setFixedHeight(34)
            keep.clicked.connect(self._keep_writing)
            drop = QPushButton(tr("report.discard.yes"))
            drop.setObjectName("primarysm")
            drop.setFixedHeight(34)
            drop.setCursor(Qt.PointingHandCursor)
            drop.setFocusPolicy(Qt.TabFocus)
            drop.clicked.connect(self._discard)
            b1.addWidget(q, 1)
            b1.addWidget(keep)
            b1.addWidget(drop)
            self.bottom.addWidget(p0)
            self.bottom.addWidget(p1)
            v.addWidget(self.bottom)
            self._apply_kind()
            QTimer.singleShot(0, self.txt.setFocus)

        # tabs and drafts
        def _cur(self):
            return self.drafts[self.kind]

        def _switch(self, i):
            new = "suggestion" if i == 1 else "problem"
            if new == self.kind or self.sending:
                self.tabs.set_current(0 if self.kind == "problem" else 1)
                return
            self._cur()["text"] = self.txt.toPlainText()
            self.kind = new
            self.txt.setPlainText(self._cur()["text"])
            self._apply_kind()

        def _apply_kind(self):
            idea = self.kind == "suggestion"
            self.txt.setPlaceholderText(tr("report.ph.idea" if idea else "report.ph.problem"))
            for b in (self.b_attach, self.b_paste):
                b.setToolTip(tr("report.hint"))
            self._set_note("")
            self._render_thumbs()
            self._update_send()

        def _set_note(self, text, level=""):
            # The one small line: the image tip when there's nothing to say.
            text = text or tr("report.privacy.idea" if self.kind == "suggestion"
                              else "report.privacy.problem")
            self.note.setProperty("level", level)
            repolish(self.note)
            self.note.setText(text)

        def _update_send(self):
            self.b_send.setEnabled(bool(self.txt.toPlainText().strip()) and not self.sending)

        # images
        def _render_thumbs(self):
            while self.thumbs.count():
                it = self.thumbs.takeAt(0)
                if it.widget():
                    it.widget().deleteLater()
            for idx, (_name, data, _mime) in enumerate(self._cur()["images"]):
                img = QImage.fromData(data)
                pm = QPixmap.fromImage(img).scaled(44, 32, Qt.KeepAspectRatioByExpanding,
                                                   Qt.SmoothTransformation)
                box = QLabel()
                box.setFixedSize(44, 32)
                box.setPixmap(pm.copy(max(0, (pm.width() - 44) // 2),
                                      max(0, (pm.height() - 32) // 2), 44, 32))
                box.setStyleSheet(f"border: 1px solid {T['outline']};")
                x = QPushButton("✕", box)
                x.setObjectName("thumbx")
                x.setFixedSize(14, 14)
                x.move(44 - 15, 1)
                x.setCursor(Qt.PointingHandCursor)
                x.setToolTip(tr("report.remove"))
                x.clicked.connect(lambda _c=False, i=idx: self._remove(i))
                self.thumbs.addWidget(box)
            full = len(self._cur()["images"]) >= MAX_IMAGES
            for b in (self.b_attach, self.b_paste):
                b.setEnabled(not full and not self.sending)
                b.setToolTip(tr("report.max") if full else tr("report.hint"))

        def _remove(self, i):
            imgs = self._cur()["images"]
            if 0 <= i < len(imgs):
                imgs.pop(i)
                for n, (name, data, mime) in enumerate(imgs):
                    imgs[n] = (f"image-{n + 1}.{name.rsplit('.', 1)[-1]}", data, mime)
            self._render_thumbs()

        def _add(self, qimg):
            if qimg is None or qimg.isNull():
                return False
            if len(self._cur()["images"]) >= MAX_IMAGES:
                self._set_note(tr("report.max"))
                return False
            enc = encode_image(qimg)
            if not enc:
                self._set_note(tr("report.tooBig"), "bad")
                return False
            data, ext, mime = enc
            imgs = self._cur()["images"]
            imgs.append((f"image-{len(imgs) + 1}.{ext}", data, mime))
            return True

        def _attach(self):
            paths, _ = QFileDialog.getOpenFileNames(
                self, tr("report.attachTitle"), "", "Images (*.png *.jpg *.jpeg *.webp)")
            self._set_note("")
            for p in paths[: MAX_IMAGES - len(self._cur()["images"])]:
                try:
                    if os.path.getsize(p) > 5 * 1024 * 1024:
                        self._set_note(tr("report.tooBig"), "bad")
                        continue
                except Exception:
                    continue
                self._add(QImage(p))
            self._render_thumbs()

        def _paste(self):
            img = QApplication.clipboard().image()
            if img.isNull():
                self._set_note(tr("report.noImage"))
                return
            self._set_note("")
            self._add(img)
            self._render_thumbs()

        def eventFilter(self, obj, ev):
            # Ctrl+V in the text box pastes a screenshot if the clipboard has
            # one; plain text still pastes as text.
            if obj is self.txt and ev.type() == QEvent.KeyPress \
                    and ev.matches(QKeySequence.Paste) \
                    and not QApplication.clipboard().image().isNull():
                self._paste()
                return True
            return super().eventFilter(obj, ev)

        def keyPressEvent(self, e):
            if e.matches(QKeySequence.Paste):
                self._paste()
                return
            super().keyPressEvent(e)

        # closing, with one "discard?" check
        def _dirty(self):
            self._cur()["text"] = self.txt.toPlainText()
            return any(d["text"].strip() or d["images"] for d in self.drafts.values())

        def reject(self):
            if self.sending:
                return
            if self.confirming or not self._dirty():
                super().reject()
                return
            self.confirming = True
            self.bottom.setCurrentIndex(1)

        def _keep_writing(self):
            self.confirming = False
            self.bottom.setCurrentIndex(0)
            self.txt.setFocus()

        def _discard(self):
            self.confirming = True
            super().reject()

        def closeEvent(self, e):
            if self.sending:
                e.ignore()
                return
            if not self.confirming and self._dirty():
                e.ignore()
                self.reject()
                return
            super().closeEvent(e)

        # sending
        def _lock(self, on):
            self.sending = on
            self.txt.setReadOnly(on)
            self.tabs.set_locked(on)
            self.b_cancel.setEnabled(not on)
            self._render_thumbs()
            self.b_send.setText(tr("report.sending") if on else tr("report.send"))
            self._update_send()

        def _send(self):
            desc = self.txt.toPlainText().strip()
            if not desc or self.sending:
                return
            self._set_note("")
            self._lock(True)
            content = report_body(desc, APP_VERSION, platform.platform(), self.win.method,
                                  is_admin(), bool(self.win._pid), self.kind)
            threading.Thread(target=self.win._send_report,
                             args=(content, list(self._cur()["images"]), self.kind),
                             daemon=True).start()

        def sent(self, ok):
            if ok:
                self.sending = False
                self.b_send.setText("✓  " + tr("report.sent"))
                self.b_send.setEnabled(False)
                self._set_note("")
                self.confirming = True
                QTimer.singleShot(1500, self.accept)
            else:
                self._lock(False)
                self._set_note(tr("report.failed"), "bad")

    # ------------------------------------------------------------ the app
    try:
        QGuiApplication.setHighDpiScaleFactorRoundingPolicy(
            Qt.HighDpiScaleFactorRoundingPolicy.PassThrough)
    except Exception:
        pass
    app = QApplication.instance() or QApplication(sys.argv)
    app.setApplicationName(APP_NAME)
    from PySide6.QtCore import QtMsgType, qInstallMessageHandler

    def _qt_message(mode, _context, message):
        if mode != QtMsgType.QtDebugMsg and not message.startswith("QThreadStorage"):
            log.warning("qt: %s", message)
    qInstallMessageHandler(_qt_message)
    app.setWindowIcon(app_icon())
    app.setQuitOnLastWindowClosed(False)
    FONTS.update(load_fonts())
    load_strings(resource_path(os.path.join("assets", "i18n")))
    font = QFont(FONTS.get("inter", "Segoe UI"))
    font.setPixelSize(13)
    app.setFont(font)
    app._enter_clicks = EnterClicks()
    app.installEventFilter(app._enter_clicks)
    win = Window()
    return app, win


def main() -> int:
    # Started by an update: wait until the old copy has fully closed first.
    updated = False
    if UPDATE_ARG in sys.argv[1:]:
        updated = True
        try:                                   # tell the old copy we're alive
            open(sys.executable + STARTED_SUFFIX, "w").close()
        except Exception:
            pass
        i = sys.argv.index(UPDATE_ARG)
        pids = [int(a) for a in sys.argv[i + 1:i + 3] if a.isdigit()]
        wait_for_pids(pids)
    if already_running():
        if show_running_copy():                # bring the open copy to the front
            return 0
        from PySide6.QtWidgets import QApplication, QMessageBox
        global LANG
        LANG = "ar" if load_settings().get("lang") == "ar" else "en"
        load_strings(resource_path(os.path.join("assets", "i18n")))
        QApplication.instance() or QApplication(sys.argv)
        QMessageBox.information(
            None, APP_NAME,
            tr("already"))
        return 0
    setup_logging()
    if getattr(sys, "frozen", False):
        if updated:
            removed = cleanup_after_update(sys.executable)
            remove_leftovers(sys.executable)
            log.info("updated to v%s; removed old copies: %s", APP_VERSION,
                     ", ".join(removed) or "none")
        else:
            leftovers = remove_leftovers(sys.executable)
            if leftovers:
                log.info("removed leftovers of an interrupted update: %s",
                         ", ".join(leftovers))
    app, win = build_app()
    if updated:
        win._message("✓  " + tr("updated", v=APP_VERSION), "good")
    win.show()
    code = app.exec()

    # The window is closed and the event loop has stopped. Finish the cleanup
    # here, then leave immediately. Letting Python dismantle the Qt objects one
    # by one at exit can abort on some PCs ("Fatal Python error: Aborted" right
    # after a normal close), so that teardown is skipped on purpose.
    try:
        resume_all_and_unblock()           # never leave the game frozen/blocked
    except Exception:
        pass
    mark_clean_exit()
    release_instance_lock()
    try:
        import faulthandler
        faulthandler.disable()
        if _CRASH_FILE:
            _CRASH_FILE.close()
    except Exception:
        pass
    logging.shutdown()                     # flush the log to disk
    os._exit(code)


if __name__ == "__main__":
    sys.exit(main())
