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
APP_VERSION = "1.4.0"

# A small JSON you host (a GitHub raw file works well):
#   {"version": "1.2.0", "url": "https://.../releases/latest", "notes": "..."}
UPDATE_MANIFEST_URL = "https://raw.githubusercontent.com/iMansoor/solo-lobby/main/version.json"

GAME_NAMES = {"rdr2.exe"}          # RDO runs as RDR2.exe too, so this covers both
CREATE_NO_WINDOW = 0x08000000
RULE_OUT = "SoloLobby solo (out)"
RULE_IN = "SoloLobby solo (in)"
CUT_SECONDS = 12   # fixed cut length: the most stable, tested value
EVERY_CHOICES = [1, 2, 3, 5, 10]

BLOCK_HINT = ("Blocks the game's UDP for a moment, so the others drop while you "
              "stay connected to Rockstar. Recommended.")
FREEZE_HINT = ("Pauses the game for 12 seconds instead. Don't click or press "
               "anything in the game until it's done, or it may crash.")
FREEZE_DURING = "Hands off the game until the countdown ends."
KEEP_HINT_OFF = "Re-cuts on a timer so you stay alone"
TOS_WARNING = ("Solo-session tools break Rockstar's Terms of Service. Your "
               "account can be suspended or banned. Use at your own risk.")

# "Report a problem" posts to a small relay (relay/worker.js on Cloudflare),
# which forwards to Discord. The Discord webhook is a secret held only by the
# relay, so nothing secret ships in this app. This URL is public on purpose: the
# relay rate-limits, caps size, and blocks @mentions.
REPORT_URL = "https://solo-lobby-report.sololobby.workers.dev"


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


KIND_NAME = {"problem": "problem report", "suggestion": "suggestion"}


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
    _INSTANCE_MUTEX = _kernel32.CreateMutexW(None, False, "Local\\SoloLobbySingleInstance")
    return ctypes.get_last_error() == 183          # ERROR_ALREADY_EXISTS


SHOW_MESSAGE_NAME = "SoloLobbyShowWindow"


def show_message_id() -> int:
    _user32.RegisterWindowMessageW.argtypes = [wintypes.LPCWSTR]
    _user32.RegisterWindowMessageW.restype = wintypes.UINT
    return _user32.RegisterWindowMessageW(SHOW_MESSAGE_NAME)


def show_running_copy() -> bool:
    """Opening the app while it already runs (maybe hidden in the tray) brings
    that window back instead of starting a second copy. True if it was found."""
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
    return bool(_user32.PostMessageW(hwnd, show_message_id(), 0, 0))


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


def download_verified(url: str, dest: str, sha256: str, progress=None) -> str:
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


def relaunch_as_admin() -> bool:
    try:
        if getattr(sys, "frozen", False):
            exe, params = sys.executable, ""
        else:
            exe, params = sys.executable, f'"{os.path.abspath(__file__)}"'
        rc = ctypes.windll.shell32.ShellExecuteW(None, "runas", exe, params, None, 1)
        return int(rc) > 32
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


DISPLAY_FONT_FILE = os.path.join("assets", "fonts", "BebasNeue-Regular.ttf")


def load_display_font() -> str:
    """Register the bundled display font (Bebas Neue, SIL Open Font License, so
    it may ship inside the app) and return its family for the stylesheet.
    Falls back to Segoe UI if the file is missing."""
    from PySide6.QtGui import QFontDatabase
    path = resource_path(DISPLAY_FONT_FILE)
    if os.path.exists(path):
        fid = QFontDatabase.addApplicationFont(path)
        fams = QFontDatabase.applicationFontFamilies(fid) if fid >= 0 else []
        if fams:
            return f"'{fams[0]}'"
    return "'Segoe UI'"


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
# The window (dark, Red Dead menu styling, English)
# --------------------------------------------------------------------------
def build_app():
    from PySide6.QtCore import QEvent, Qt, QTimer, Signal
    from PySide6.QtGui import QAction, QColor, QFont, QIcon, QPainter, QPixmap
    from PySide6.QtWidgets import (QApplication, QButtonGroup, QCheckBox,
                                   QComboBox, QFileDialog, QFrame, QHBoxLayout,
                                   QLabel, QMenu, QPushButton,
                                   QSystemTrayIcon, QVBoxLayout, QWidget)
    import urllib.request

    WM_HOTKEY = 0x0312
    HOTKEY_ID = 1

    THEME = """
        QWidget { background: #060606; color: #c6c6c6;
                  font-family: 'Segoe UI'; font-size: 14px; }
        QLabel#title { color: #ededed; font-family: DISPLAY;
                  font-size: 40px; font-weight: normal; letter-spacing: 3px; }
        QFrame#redrule { background: #cb0101; border: none; }
        QLabel#tos { color: #e9e9e9; font-size: 13px; }
        QLabel#warn { color: #cb0101; font-size: 13px; }
        QLabel#hdr { color: #ededed; font-family: DISPLAY; font-size: 21px;
                  font-weight: normal; letter-spacing: 3px; }
        QFrame#hair { background: #1c1c1c; border: none;
                  max-height: 1px; min-height: 1px; }
        QLabel#pill { font-size: 14px; font-weight: 700; }
        QLabel#path { color: #6e6e6e; font-size: 12px; }
        QLabel#value { color: #ededed; font-family: DISPLAY; font-size: 20px;
                  font-weight: normal; letter-spacing: 2px; }
        QLabel#status { color: #b5b5b5; font-size: 14px; }
        QLabel#status[level="good"] { color: #ffffff; font-size: 15px; font-weight: 700; }
        QLabel#status[level="bad"] { color: #e0433b; font-size: 14px; }
        QLabel#settitle { color: #9a9a9a; font-family: DISPLAY; font-size: 17px;
                  font-weight: normal; letter-spacing: 1px; }
        QComboBox#keepbox { min-height: 22px; max-height: 22px; }
        QPushButton#hkfield { background: #0e0e0e; border: 1px solid #2a2a2a;
                  border-radius: 4px; color: #dcdcdc; padding: 6px 10px;
                  font-size: 14px; text-align: left; }
        QPushButton#hkfield:hover { border-color: #444444; }
        QPushButton#hkfield[recording="true"] { border-color: #cb0101; color: #ffffff; }
        QLabel#hint { color: #8a8a8a; font-size: 12px; }
        QLabel#ver { color: #6a6a6a; font-size: 12px; letter-spacing: 1px; }
        QPushButton#tab { background: transparent; border: none;
                  border-bottom: 2px solid transparent; color: #7c7c7c;
                  padding: 6px 0px; font-family: DISPLAY; font-size: 21px;
                  font-weight: normal; letter-spacing: 2px; }
        QPushButton#tab:hover { color: #dcdcdc; }
        QPushButton#tab:checked { color: #ffffff; border-bottom: 2px solid #cb0101; }
        QPushButton#go { background: #b3b3b3; border: none; border-radius: 4px;
                  color: #0a0a0a; padding: 12px; font-family: DISPLAY; font-size: 25px;
                  font-weight: normal; letter-spacing: 3px; }
        QPushButton#go:hover { background: #c8c8c8; }
        QPushButton#go:pressed { background: #9a9a9a; }
        QPushButton#go:disabled { background: #1a1a1a; color: #565656; }
        QPushButton#send { background: #b3b3b3; border: 1px solid #b3b3b3; border-radius: 4px;
                  color: #0a0a0a; padding: 6px 22px; font-family: DISPLAY; font-size: 18px;
                  font-weight: normal; letter-spacing: 2px; }
        QPushButton#send:hover { background: #c8c8c8; border-color: #c8c8c8; }
        QPushButton#send:pressed { background: #9a9a9a; border-color: #9a9a9a; }
        QPushButton#sendalt { background: #0e0e0e; border: 1px solid #3a3a3a; border-radius: 4px;
                  color: #e0e0e0; padding: 6px 22px; font-family: DISPLAY; font-size: 18px;
                  font-weight: normal; letter-spacing: 2px; }
        QPushButton#sendalt:hover { border-color: #cb0101; color: #ffffff; }
        QPushButton#sendalt:pressed { background: #1c1c1c; }
        QPushButton#link:disabled { color: #4a4a4a; }
        QPushButton#link { background: transparent; border: none; color: #cb0101;
                  font-size: 13px; font-weight: 600; }
        QPushButton#link:hover { color: #e74038; }
        QPushButton#outline { background: #0e0e0e; border: 1px solid #3a3a3a;
                  border-radius: 4px; color: #e0e0e0; padding: 3px 12px;
                  font-family: DISPLAY; font-size: 17px; font-weight: normal;
                  letter-spacing: 1px; }
        QPushButton#outline:hover { border-color: #cb0101; color: #ffffff;
                  background: #141414; }
        QPushButton#outline:pressed { background: #1c1c1c; }
        QPushButton#outline[attention="true"] { border-color: #cb0101; color: #ffffff; }
        QLabel#dlgtitle { color: #ededed; font-family: DISPLAY; font-size: 30px;
                  font-weight: normal; letter-spacing: 2px; }
        QLabel#dlgver { color: #8f8f8f; font-size: 13px; }
        QLabel#note { color: #d6d6d6; font-size: 14px; }
        QLabel#bullet { color: #cb0101; font-size: 14px; }
        QComboBox { background: #0e0e0e; border: 1px solid #2a2a2a; border-radius: 4px;
                  padding: 6px 10px; color: #dcdcdc; min-height: 16px; }
        QComboBox:hover { border-color: #444444; }
        QComboBox::drop-down { border: none; width: 20px; }
        QComboBox QAbstractItemView { background: #0e0e0e; border: 1px solid #2a2a2a;
                  color: #dcdcdc; outline: none;
                  selection-background-color: #cb0101; selection-color: #ffffff; }
        QTextEdit { background: #0e0e0e; border: 1px solid #2a2a2a; border-radius: 4px;
                  color: #dcdcdc; padding: 8px; font-size: 14px; }
        QTextEdit:focus { border-color: #cb0101; }
        QCheckBox { color: #c8c8c8; spacing: 9px; font-size: 14px; }
        QCheckBox::indicator { width: 17px; height: 17px; border-radius: 3px;
                  border: 1px solid #333333; background: #0e0e0e; }
        QCheckBox::indicator:hover { border-color: #555555; }
        QCheckBox::indicator:checked { background: #cb0101; border-color: #cb0101; }
    """

    class BlipDot(QWidget):
        """A small red dot that gently pulses: "there's an update". Hidden and
        idle (no timer running) until an update is found."""
        def __init__(self, parent=None):
            super().__init__(parent)
            self.setFixedSize(16, 16)
            self._alpha, self._step = 255, -14
            self._timer = QTimer(self)
            self._timer.timeout.connect(self._tick)
            self.hide()

        def start(self):
            self.show()
            if not self._timer.isActive():
                self._timer.start(45)

        def stop(self):
            self._timer.stop()
            self.hide()

        def _tick(self):
            self._alpha += self._step
            if self._alpha <= 70 or self._alpha >= 255:
                self._step = -self._step
                self._alpha = max(70, min(255, self._alpha))
            self.update()

        def paintEvent(self, _e):
            p = QPainter(self)
            p.setRenderHint(QPainter.Antialiasing, True)
            c = QColor("#cb0101")
            c.setAlpha(self._alpha)
            p.setPen(Qt.NoPen)
            p.setBrush(c)
            p.drawEllipse(4, 4, 8, 8)
            p.end()

    class HotkeyField(QPushButton):
        """Click it, press the keys you want, done. Esc cancels, Backspace
        clears. While recording it holds the keyboard so the keys go here."""
        recorded = Signal(int, bool, bool, bool)   # vk (0 = cleared), ctrl, alt, shift
        cancelled = Signal()

        def __init__(self):
            super().__init__()
            self.setObjectName("hkfield")
            self.setCursor(Qt.PointingHandCursor)
            self.setFocusPolicy(Qt.StrongFocus)
            self.recording = False

        def _mark(self, on):
            self.recording = on
            self.setProperty("recording", on)
            self.style().unpolish(self)
            self.style().polish(self)

        def start(self):
            self._mark(True)
            self.setText("Press keys…")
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
                return                             # wait for the real key
            self.recorded.emit(vk, bool(mods & Qt.ControlModifier),
                               bool(mods & Qt.AltModifier), bool(mods & Qt.ShiftModifier))

        def focusOutEvent(self, e):
            if self.recording:
                self.cancelled.emit()
            super().focusOutEvent(e)

    class Window(QWidget):
        update_ready = Signal(bool, str, str, str)
        progress = Signal(int, str)        # remaining, verb word
        finished = Signal(str, str)        # message, level
        report_sent = Signal(bool, str)    # sent?, "problem" or "suggestion"
        update_progress = Signal(int)      # self-update download, percent
        update_done = Signal(bool, str)    # self-update swapped in?, reason if not

        def __init__(self):
            super().__init__()
            s = load_settings()
            self.method = s.get("method", "block")
            # Fixed, not a setting: 12s is the proven cut.
            self.seconds = CUT_SECONDS
            self.keep = bool(s.get("keep", False))
            self.every = int(s.get("every", 2))
            self.game_path = str(s.get("game_path", "") or "")
            self.hk_key = s.get("hk_key", "F6")
            self.hk_ctrl = bool(s.get("hk_ctrl", False))
            self.hk_alt = bool(s.get("hk_alt", False))
            self.hk_shift = bool(s.get("hk_shift", False))
            self.notified_version = str(s.get("notified_version", "") or "")
            self.tray_hint_shown = bool(s.get("tray_hint_shown", False))
            # The hotkey is stored as a key code; older settings kept a key
            # name like "F6", converted here.
            self.hk_vk = int(s.get("hk_vk", VK_KEYS.get(self.hk_key, 0)) or 0)
            self.hk_key = vk_name(self.hk_vk) if self.hk_vk else ""
            self._really_quitting = False
            self._show_msg_id = show_message_id()

            self._busy = False
            self._cancel = threading.Event()
            self._rules_for = None
            self._rules_on = False
            self._held_pid = None
            self._update_url = ""
            self._icon = app_icon()

            if is_admin():
                firewall_delete()        # clear any leftover rules from a crash

            self.setWindowTitle(APP_NAME)
            self.setWindowIcon(self._icon)
            self.setFixedWidth(456)
            self.setStyleSheet(THEME)
            self._build()
            self._build_tray()
            self.update_ready.connect(self._on_update_result)
            self.update_progress.connect(
                lambda p: self._status(f"Downloading update… {p}%"))
            self.update_done.connect(self._on_update_done)
            self._update_exe = ""
            self._update_sha = ""
            self._update_notes = []
            self._update_version = ""
            self._update_found = False
            self._silent_check = False
            # Check quietly a few seconds after start, then every 6 hours.
            QTimer.singleShot(4000, lambda: self._check_updates(silent=True))
            self._upd_timer = QTimer(self)
            self._upd_timer.timeout.connect(lambda: self._check_updates(silent=True))
            self._upd_timer.start(6 * 60 * 60 * 1000)
            self.progress.connect(self._on_progress)
            self.finished.connect(self._on_finished)
            self.report_sent.connect(self._on_report_sent)

            self._status_timer = QTimer(self)
            self._status_timer.timeout.connect(self._refresh_game)
            self._status_timer.start(2000)

            self._auto = QTimer(self)
            self._auto.timeout.connect(self._auto_fire)

            hotkey_ok = self._apply_hotkey()
            self._refresh_game()
            if self.keep:
                self._start_auto()
            self._refresh_keep_label()
            self._status(self._hotkey_message(hotkey_ok), "" if hotkey_ok else "bad")
            log.info("ready: method=%s keep=%s every=%smin hotkey=%s (%s)", self.method,
                     self.keep, self.every,
                     hotkey_text(self.hk_key, self.hk_ctrl, self.hk_alt, self.hk_shift),
                     "ok" if hotkey_ok else "TAKEN by another app")
            self._fit()

        def _fit(self):
            """Size the window to its content, so nothing is squeezed. Called at
            startup and whenever a section appears or disappears."""
            self.layout().activate()
            h = self.sizeHint().height()
            self.setMinimumHeight(h)
            self.resize(self.width(), h)

        # --------------------------------------------------------- layout
        def _header(self, text):
            w = QWidget()
            h = QHBoxLayout(w)
            h.setContentsMargins(0, 0, 0, 0)
            h.setSpacing(12)
            lbl = QLabel(text)
            lbl.setObjectName("hdr")
            line = QFrame()
            line.setObjectName("hair")
            line.setFixedHeight(1)
            h.addWidget(lbl, 0)
            h.addWidget(line, 1)
            return w

        def _build(self):
            root = QVBoxLayout(self)
            root.setContentsMargins(28, 24, 28, 20)
            root.setSpacing(0)

            title = QLabel("SOLO LOBBY")
            title.setObjectName("title")
            root.addWidget(title)
            root.addSpacing(9)
            rule = QFrame()
            rule.setObjectName("redrule")
            rule.setFixedSize(48, 3)
            root.addWidget(rule)

            root.addSpacing(18)
            warn = QLabel("⚠  " + TOS_WARNING)
            warn.setObjectName("tos")
            warn.setWordWrap(True)
            root.addWidget(warn)

            # ---- STATUS
            root.addSpacing(20)
            root.addWidget(self._header("STATUS"))
            root.addSpacing(11)
            grow = QHBoxLayout()
            self.lbl_game = QLabel("")
            self.lbl_game.setObjectName("pill")
            self.btn_pick = QPushButton("Browse")
            self.btn_pick.setObjectName("outline")
            self.btn_pick.setCursor(Qt.PointingHandCursor)
            self.btn_pick.clicked.connect(self._pick_exe)
            grow.addWidget(self.lbl_game, 1)
            grow.addWidget(self.btn_pick, 0)
            root.addLayout(grow)
            self.lbl_path = QLabel("")
            self.lbl_path.setObjectName("path")
            self.lbl_path.setWordWrap(True)
            root.addSpacing(3)
            root.addWidget(self.lbl_path)

            # ---- METHOD
            root.addSpacing(20)
            root.addWidget(self._header("METHOD"))
            root.addSpacing(4)
            tabs = QHBoxLayout()
            tabs.setSpacing(22)
            self.btn_block = QPushButton("NETWORK BLOCK")
            self.btn_freeze = QPushButton("FREEZE")
            for b in (self.btn_block, self.btn_freeze):
                b.setObjectName("tab")
                b.setCheckable(True)
                b.setCursor(Qt.PointingHandCursor)
                tabs.addWidget(b, 0)
            tabs.addStretch(1)
            grp = QButtonGroup(self)
            grp.setExclusive(True)
            grp.addButton(self.btn_block)
            grp.addButton(self.btn_freeze)
            self.btn_block.setChecked(self.method == "block")
            self.btn_freeze.setChecked(self.method != "block")
            self.btn_block.toggled.connect(self._method_changed)
            root.addLayout(tabs)
            self.lbl_hint = QLabel("")
            self.lbl_hint.setObjectName("hint")
            self.lbl_hint.setWordWrap(True)
            root.addSpacing(8)
            root.addWidget(self.lbl_hint)

            # ---- SETTINGS
            root.addSpacing(20)
            root.addWidget(self._header("SETTINGS"))
            root.addSpacing(12)

            # Each setting: a title with a short hint under it, and a control
            # on the right. Both controls share one size so they line up.
            self.cmb_keep = QComboBox()
            self.cmb_keep.setObjectName("keepbox")
            self.cmb_keep.addItem("Off", 0)
            for mn in EVERY_CHOICES:
                self.cmb_keep.addItem(f"Every {mn} min", mn)
            self._select_keep()
            self.cmb_keep.currentIndexChanged.connect(self._keep_choice)
            root.addLayout(self._setting_row(
                "Keep me solo", KEEP_HINT_OFF, self.cmb_keep))
            self.keep_hint = self._last_row_hint

            root.addSpacing(14)
            self.hk_field = HotkeyField()
            self.hk_field.setText(self._hotkey_label())
            self.hk_field.clicked.connect(self._start_hk_record)
            self.hk_field.recorded.connect(self._on_hk_recorded)
            self.hk_field.cancelled.connect(self._on_hk_cancelled)
            root.addLayout(self._setting_row(
                "Solo Now hotkey", "Click the box, then press your keys", self.hk_field))

            # ---- actions
            root.addSpacing(22)
            self.btn_go = QPushButton("SOLO NOW")
            self.btn_go.setObjectName("go")
            self.btn_go.setCursor(Qt.PointingHandCursor)
            self.btn_go.clicked.connect(self.fire_normal)
            root.addWidget(self.btn_go)

            # One status line under the button. It always keeps room for one
            # line (so the window doesn't jump), and wraps onto a second line
            # for a long message instead of cutting it off.
            root.addSpacing(10)
            self.lbl_status = QLabel("")
            self.lbl_status.setObjectName("status")
            self.lbl_status.setAlignment(Qt.AlignCenter)
            self.lbl_status.setWordWrap(True)
            self.lbl_status.setMinimumHeight(self.lbl_status.fontMetrics().height() + 2)
            root.addWidget(self.lbl_status)

            # ---- admin prompt (hidden when elevated)
            self.admin_box = QWidget()
            ab = QHBoxLayout(self.admin_box)
            ab.setContentsMargins(0, 8, 0, 0)
            self.lbl_admin = QLabel("")
            self.lbl_admin.setObjectName("warn")
            self.lbl_admin.setWordWrap(True)
            self.btn_admin = QPushButton("Restart as admin")
            self.btn_admin.setObjectName("link")
            self.btn_admin.setCursor(Qt.PointingHandCursor)
            self.btn_admin.clicked.connect(self._do_elevate)
            ab.addWidget(self.lbl_admin, 1)
            ab.addWidget(self.btn_admin, 0)
            root.addWidget(self.admin_box)

            # ---- footer
            root.addSpacing(12)
            foot = QHBoxLayout()
            foot.setSpacing(8)
            lbl_ver = QLabel(f"v{APP_VERSION}")
            lbl_ver.setObjectName("ver")
            self.btn_report = QPushButton("Report or suggest")
            self.btn_report.setObjectName("outline")
            self.btn_report.setCursor(Qt.PointingHandCursor)
            self.btn_report.clicked.connect(self._report_problem)
            self.btn_upd = QPushButton("Check for updates")
            self.btn_upd.setObjectName("outline")
            self.btn_upd.setCursor(Qt.PointingHandCursor)
            self.btn_upd.clicked.connect(self._on_update_button)
            self.blip = BlipDot()
            foot.addWidget(lbl_ver, 0, Qt.AlignVCenter)
            foot.addStretch(1)
            foot.addWidget(self.btn_report, 0, Qt.AlignVCenter)
            foot.addWidget(self.blip, 0, Qt.AlignVCenter)
            foot.addWidget(self.btn_upd, 0, Qt.AlignVCenter)
            root.addLayout(foot)

            self._method_hint()

        # ----------------------------------------------------------- tray
        def _build_tray(self):
            self._tray = None
            if not QSystemTrayIcon.isSystemTrayAvailable():
                return
            self._tray = QSystemTrayIcon(self._icon, self)
            self._tray.setToolTip(f"{APP_NAME}: solo public session")
            menu = QMenu()
            act_show = QAction("Show window", self)
            act_show.triggered.connect(self._show_window)
            act_go = QAction("Solo Now", self)
            act_go.triggered.connect(self.fire_normal)
            self.act_keep = QAction("Keep me solo", self)
            self.act_keep.setCheckable(True)
            self.act_keep.setChecked(self.keep)
            self.act_keep.triggered.connect(lambda c: self._set_keep_from_tray(bool(c)))
            act_quit = QAction("Quit", self)
            act_quit.triggered.connect(self._quit)
            for a in (act_show, act_go, self.act_keep):
                menu.addAction(a)
            menu.addSeparator()
            menu.addAction(act_quit)
            self._tray.setContextMenu(menu)
            self._tray.activated.connect(self._tray_activated)
            self._tray.messageClicked.connect(self._tray_message_clicked)
            self._tray.show()

        def _tray_activated(self, reason):
            if reason in (QSystemTrayIcon.Trigger, QSystemTrayIcon.DoubleClick):
                self._show_window()

        def _show_window(self):
            self.showNormal()
            self.raise_()
            self.activateWindow()

        # Minimize keeps the window on the taskbar; X hides it to the tray (see
        # closeEvent); the tray icon, or opening the app again, brings it back.

        def _quit(self):
            self._really_quitting = True
            try:
                self._tray.hide()
            except Exception:
                pass
            try:
                ctypes.windll.user32.UnregisterHotKey(int(self.winId()), HOTKEY_ID)
            except Exception:
                pass
            self._cancel.set()
            self.rescue()
            firewall_delete()
            QApplication.instance().quit()

        # ------------------------------------------------------- settings
        def _persist(self):
            save_settings({
                "method": self.method,
                "keep": self.keep, "every": self.every,
                "game_path": self.game_path, "hk_key": self.hk_key,
                "hk_ctrl": self.hk_ctrl, "hk_alt": self.hk_alt, "hk_shift": self.hk_shift,
                "notified_version": self.notified_version,
                "tray_hint_shown": self.tray_hint_shown, "hk_vk": self.hk_vk,
            })

        def _method_hint(self):
            self.lbl_hint.setText(BLOCK_HINT if self.btn_block.isChecked() else FREEZE_HINT)

        def _method_changed(self, _c):
            self.method = "block" if self.btn_block.isChecked() else "freeze"
            self._persist()
            self._method_hint()
            self._refresh_admin()
            log.info("method set to %s", self.method)

        def _setting_row(self, title, hint, control):
            row = QHBoxLayout()
            row.setSpacing(14)
            text = QVBoxLayout()
            text.setSpacing(2)
            t = QLabel(title)
            t.setObjectName("settitle")
            h = QLabel(hint)
            h.setObjectName("hint")
            text.addWidget(t)
            text.addWidget(h)
            row.addLayout(text, 1)
            control.setFixedSize(172, 36)
            row.addWidget(control, 0, Qt.AlignVCenter)
            self._last_row_hint = h            # so a row can update its hint later
            return row

        def _select_keep(self):
            """Show the current choice: Off, or the interval when it's on."""
            value = self.every if self.keep else 0
            idx = self.cmb_keep.findData(value)
            self.cmb_keep.blockSignals(True)
            self.cmb_keep.setCurrentIndex(idx if idx >= 0 else 0)
            self.cmb_keep.blockSignals(False)

        def _keep_choice(self, i):
            value = int(self.cmb_keep.itemData(i) or 0)
            self.keep = value > 0
            if value:
                self.every = value
            log.info("keep me solo %s", f"every {self.every} min" if self.keep else "off")
            self._persist()
            if self.keep:
                self._start_auto()
            else:
                self._auto.stop()
            self._refresh_keep_label()
            if hasattr(self, "act_keep"):
                self.act_keep.blockSignals(True)
                self.act_keep.setChecked(self.keep)
                self.act_keep.blockSignals(False)

        def _set_keep_from_tray(self, on):
            """Tray menu toggle: on uses the last interval, off turns it off."""
            idx = self.cmb_keep.findData(self.every if on else 0)
            self.cmb_keep.setCurrentIndex(idx if idx >= 0 else 0)

        def _refresh_keep_label(self):
            # Shown in the setting's own hint, not as an extra line under the
            # SOLO NOW button.
            self.keep_hint.setText(f"On: re-cutting every {self.every} min"
                                   if self.keep else KEEP_HINT_OFF)

        def _hotkey_label(self):
            return hotkey_text(self.hk_key, self.hk_ctrl, self.hk_alt, self.hk_shift)

        def _start_hk_record(self):
            if self.hk_field.recording:
                return
            # Let go of the current hotkey while recording, so pressing it
            # records it instead of starting a cut.
            try:
                ctypes.windll.user32.UnregisterHotKey(int(self.winId()), HOTKEY_ID)
            except Exception:
                pass
            self.hk_field.start()
            self._status("Press your keys now. Esc cancels, Backspace clears.")

        def _on_hk_cancelled(self):
            self.hk_field.stop(self._hotkey_label())
            ok = self._apply_hotkey()
            self._status(self._hotkey_message(ok), "" if ok else "bad")

        def _on_hk_recorded(self, vk, ctrl, alt, shift):
            if vk == 0:                                # Backspace: no hotkey
                self.hk_vk, self.hk_key = 0, ""
                self.hk_ctrl = self.hk_alt = self.hk_shift = False
                self.hk_field.stop(self._hotkey_label())
                self._apply_hotkey()
                self._persist()
                self._status("Solo Now hotkey removed.")
                log.info("hotkey removed")
                return
            problem = hotkey_check(vk, ctrl, alt, shift)
            if problem:                                # keep recording, try again
                self._status(problem, "bad")
                return
            previous = (self.hk_vk, self.hk_key, self.hk_ctrl, self.hk_alt, self.hk_shift)
            self.hk_vk, self.hk_key = vk, vk_name(vk)
            self.hk_ctrl, self.hk_alt, self.hk_shift = ctrl, alt, shift
            combo = self._hotkey_label()
            if not self._apply_hotkey():               # taken: keep the old one
                (self.hk_vk, self.hk_key, self.hk_ctrl,
                 self.hk_alt, self.hk_shift) = previous
                self._apply_hotkey()
                self.hk_field.stop(self._hotkey_label())
                self._status(f"{combo} is used by another app. Try a different one.", "bad")
                log.info("hotkey %s refused: taken by another app", combo)
                return
            self.hk_field.stop(combo)
            self._persist()
            self._status(f"Solo Now hotkey set to {combo}.")
            log.info("hotkey set to %s", combo)

        def _status(self, text, level=""):
            """One place for the status line, so its colour always matches the
            message (good = white with a check mark, bad = red)."""
            self.lbl_status.setProperty("level", level)
            self.lbl_status.style().unpolish(self.lbl_status)
            self.lbl_status.style().polish(self.lbl_status)
            self.lbl_status.setText(text)
            if hasattr(self, "btn_upd"):       # grow for a two-line message
                self._fit()

        def _pick_exe(self):
            path, _ = QFileDialog.getOpenFileName(
                self, "Select RDR2.exe", "", "RDR2 (RDR2.exe);;Executables (*.exe)")
            if path:
                self.game_path = path
                self._persist()
                self._refresh_game()

        # --------------------------------------------------------- hotkey
        def _apply_hotkey(self) -> bool:
            """Register the hotkey. False if another app already holds it, in
            which case the user is told rather than left pressing a dead key."""
            try:
                ctypes.windll.user32.UnregisterHotKey(int(self.winId()), HOTKEY_ID)
            except Exception:
                pass
            vk = self.hk_vk
            if not vk:
                return True
            mods = hotkey_mods(self.hk_ctrl, self.hk_alt, self.hk_shift)
            try:
                return bool(ctypes.windll.user32.RegisterHotKey(
                    int(self.winId()), HOTKEY_ID, mods, vk))
            except Exception:
                return False

        def _hotkey_message(self, ok: bool) -> str:
            if ok:
                return ""
            combo = hotkey_text(self.hk_key, self.hk_ctrl, self.hk_alt, self.hk_shift)
            return f"{combo} is used by another app. Pick a different hotkey."

        def nativeEvent(self, eventType, message):
            if eventType == b"windows_generic_MSG":
                try:
                    msg = wintypes.MSG.from_address(int(message))
                    if msg.message == WM_HOTKEY and msg.wParam == HOTKEY_ID:
                        self.fire_normal()
                        return True, 0
                    if msg.message == self._show_msg_id:   # app opened again
                        self._show_window()
                        return True, 0
                except Exception:
                    pass
            return super().nativeEvent(eventType, message)

        # ------------------------------------------------------ game state
        def _refresh_game(self):
            pid, path = find_game(self.game_path)
            if bool(pid) != getattr(self, "_was_on", None):
                log.info("game detected: %s" % path if pid else "game not detected")
                self._was_on = bool(pid)
            self._pid, self._exe = pid, path
            on = bool(pid)
            dot = "#dcdcdc" if on else "#cb0101"
            text = "RDR2 is running" if on else "RDR2 not detected"
            self.lbl_game.setText(
                f'<span style="color:{dot}">●</span>&nbsp;&nbsp;'
                f'<span style="color:#cfcfcf">{text}</span>')
            shown = path or self.game_path
            self.lbl_path.setText(shown if shown
                                  else "Can't find the game? Click Browse and pick your RDR2.exe.")
            self._refresh_admin()
            self._sync_buttons()

        def _refresh_admin(self):
            need = (not is_admin()) and self.method == "block"
            changed = self.admin_box.isVisibleTo(self) != need
            self.admin_box.setVisible(need)
            if need:
                self.lbl_admin.setText(
                    "⚠  Run as administrator for the network-block method.")
            if changed and hasattr(self, "lbl_status"):
                self._fit()

        def _sync_buttons(self):
            if not hasattr(self, "btn_go"):
                return
            live = bool(getattr(self, "_pid", 0)) and not self._busy
            self.btn_go.setEnabled(live)
            if not self._busy:
                self.btn_go.setText("SOLO NOW" if getattr(self, "_pid", 0)
                                    else "START RDR2 FIRST")

        def _do_elevate(self):
            release_instance_lock()            # let the elevated copy start
            if relaunch_as_admin():
                self._quit()
            else:
                already_running()              # stay the single copy

        # -------------------------------------------------------- the cut
        def fire_normal(self):
            self.fire(self.seconds)

        def fire(self, seconds):
            if self._busy:
                return
            method = self.method if (self.method == "freeze" or is_admin()) else "freeze"
            pid, exe = find_game(self.game_path)
            if not pid:
                self._status("Start RDR2 first.", "bad")
                return
            log.info("cut started: method=%s, %ss", method, seconds)
            self._busy = True
            self._cancel.clear()
            self._sync_buttons()
            threading.Thread(target=self._run, args=(seconds, method, pid, exe),
                             daemon=True).start()

        def _run(self, seconds, method, pid, exe):
            # Every path ends with exactly one `finished`, emitted only after the
            # game is unblocked/resumed. The window clears `_busy` when it gets
            # that signal, so a new cut can never overlap this one's cleanup.
            try:
                if method == "block":
                    self._do_block(seconds, exe)
                else:
                    self._do_freeze(seconds, pid)
            except Exception as exc:
                try:
                    self.rescue()              # unblock / resume no matter what
                except Exception:
                    pass
                self.finished.emit(f"Something went wrong: {exc}", "bad")

        def _do_block(self, seconds, exe):
            if not exe:
                self.finished.emit("Can't read the game's location. Try Freeze.", "bad")
                return
            # Reuse the rules if they are still there; if switching them on
            # fails (missing or changed), rebuild them once and try again.
            ok = self._rules_for == exe and firewall_enable(True)
            if not ok:
                ok = firewall_create(exe) and firewall_enable(True)
                self._rules_for = exe if ok else None
            if not ok:
                firewall_release()
                self.finished.emit(
                    "Couldn't turn on the network block. Try Freeze.", "bad")
                return
            self._rules_on = True
            for i in range(seconds, 0, -1):
                if self._cancel.is_set():
                    break
                self.progress.emit(i, "Blocking")
                time.sleep(1.0)
            released = firewall_enable(False)
            if not released:
                firewall_delete()              # never leave the game blocked
                self._rules_for = None
            self._rules_on = False
            self.finished.emit("You should be in a solo lobby now.", "good")

        def _do_freeze(self, seconds, pid):
            rc = suspend_pid(pid)
            if rc != 0:
                self.finished.emit(f"Suspend failed (0x{rc & 0xFFFFFFFF:08X}).", "bad")
                return
            self._held_pid = pid
            for i in range(seconds, 0, -1):
                if self._cancel.is_set():
                    break
                self.progress.emit(i, "Freezing")
                for _ in range(5):
                    hide_ghost_windows()
                    time.sleep(0.2)
            rc2 = resume_pid(pid)
            tries = 0
            while rc2 != 0 and tries < 40:
                time.sleep(0.25)
                rc2 = resume_pid(pid)
                tries += 1
            hide_ghost_windows()
            if rc2 != 0:
                self.finished.emit("RESUME FAILED - the game may still be frozen.", "bad")
                return
            self._held_pid = None
            self.finished.emit("You should be in a solo lobby now.", "good")

        def rescue(self):
            if self._held_pid is not None:
                resume_pid(self._held_pid)
                self._held_pid = None
            if self._rules_on:
                firewall_release()
                self._rules_on = False

        def _on_progress(self, remaining, verb):
            # While frozen, input sent to the game piles up and hits it all at
            # once on resume, which is what usually crashes it.
            self._status(FREEZE_DURING if verb == "Freezing" else "")
            self.btn_go.setText(f"{verb.upper()}…  {remaining}s")
            self.btn_go.setEnabled(False)

        def _on_finished(self, message, level):
            # The cut is over by the time this arrives; mark it here too, so the
            # button never stays stuck if this lands before the worker's cleanup.
            self._busy = False
            (log.info if level == "good" else log.warning)("cut finished: %s", message)
            if level == "good":
                self._status("✓  " + message, "good")
            else:
                self._status(message, "bad")
            self._sync_buttons()

        # ---------------------------------------------------- keep solo
        def _start_auto(self):
            self._auto.start(max(1, self.every) * 60_000)

        def _auto_fire(self):
            if self._busy:
                return
            if find_game(self.game_path)[0]:
                self.fire(self.seconds)

        # --------------------------------------------------- report a problem
        def _report_problem(self):
            from PySide6.QtWidgets import QDialog, QTextEdit
            if not REPORT_URL:
                self._status("Reporting isn't set up in this build.")
                return
            dlg = QDialog(self)
            dlg.setWindowTitle("Report or suggest")
            dlg.setWindowIcon(self._icon)
            dlg.setStyleSheet(THEME)
            dlg.setFixedWidth(432)
            v = QVBoxLayout(dlg)
            v.setContentsMargins(22, 20, 22, 18)
            v.setSpacing(12)

            # ---- what kind: a problem, or an idea
            tabs = QHBoxLayout()
            tabs.setSpacing(22)
            t_problem = QPushButton("PROBLEM")
            t_idea = QPushButton("SUGGESTION")
            for b in (t_problem, t_idea):
                b.setObjectName("tab")
                b.setCheckable(True)
                b.setCursor(Qt.PointingHandCursor)
                tabs.addWidget(b, 0)
            tabs.addStretch(1)
            kind_group = QButtonGroup(dlg)
            kind_group.setExclusive(True)
            kind_group.addButton(t_problem)
            kind_group.addButton(t_idea)
            t_problem.setChecked(True)
            v.addLayout(tabs)

            lbl = QLabel("")
            lbl.setObjectName("value")
            v.addWidget(lbl)
            txt = QTextEdit()
            txt.setFixedHeight(122)
            v.addWidget(txt)

            # ---- images: pick files, or paste a screenshot from the clipboard
            # Problem and Suggestion keep separate drafts (text and images),
            # so switching tabs never carries one into the other.
            drafts = {"problem": {"text": "", "images": []},
                      "suggestion": {"text": "", "images": []}}
            state = {"kind": "problem"}

            def cur():                     # images of the open tab: (name, bytes, mime)
                return drafts[state["kind"]]["images"]
            arow = QHBoxLayout()
            arow.setSpacing(16)
            btn_attach = QPushButton("+ Attach image…")
            btn_paste = QPushButton("Paste screenshot")
            btn_clear = QPushButton("Remove all")
            for b in (btn_attach, btn_paste, btn_clear):
                b.setObjectName("link")
                b.setCursor(Qt.PointingHandCursor)
            arow.addWidget(btn_attach)
            arow.addWidget(btn_paste)
            arow.addStretch(1)
            arow.addWidget(btn_clear)
            v.addLayout(arow)
            lbl_att = QLabel("")
            lbl_att.setObjectName("hint")
            lbl_att.setWordWrap(True)
            v.addWidget(lbl_att)

            def refresh(msg=""):
                if msg:
                    lbl_att.setText(msg)
                elif cur():
                    kb = sum(len(d) for _, d, _ in cur()) // 1024
                    lbl_att.setText(f"Attached: {', '.join(n for n, _, _ in cur())}"
                                    f"  ({kb} KB)")
                else:
                    lbl_att.setText(f"Optional: up to {MAX_IMAGES} images. Tip: "
                                    "Win+Shift+S, then Paste screenshot.")
                btn_clear.setVisible(bool(cur()))
                full = len(cur()) >= MAX_IMAGES
                btn_attach.setEnabled(not full)
                btn_paste.setEnabled(not full)

            def add(qimg):
                if qimg is None or qimg.isNull():
                    return False
                if len(cur()) >= MAX_IMAGES:
                    refresh(f"You can attach up to {MAX_IMAGES} images.")
                    return False
                enc = encode_image(qimg)
                if not enc:
                    refresh("That image is too large to send.")
                    return False
                data, ext, mime = enc
                # a neutral name - the original filename could hold personal info
                cur().append((f"image-{len(cur()) + 1}.{ext}", data, mime))
                return True

            def on_attach():
                from PySide6.QtGui import QImage
                paths, _ = QFileDialog.getOpenFileNames(
                    dlg, "Attach images", "",
                    "Images (*.png *.jpg *.jpeg *.bmp *.gif *.webp)")
                for p in paths[: MAX_IMAGES - len(cur())]:
                    add(QImage(p))
                refresh()

            def on_paste():
                img = QApplication.clipboard().image()
                if img.isNull():
                    refresh("No image on the clipboard. Take a screenshot first "
                            "(Win+Shift+S), then press Paste screenshot.")
                    return
                add(img)
                refresh()

            def on_clear():
                cur().clear()
                refresh()

            btn_attach.clicked.connect(on_attach)
            btn_paste.clicked.connect(on_paste)
            btn_clear.clicked.connect(on_clear)
            refresh()

            hint = QLabel("")
            hint.setObjectName("hint")
            hint.setWordWrap(True)
            v.addWidget(hint)

            def set_kind():
                new = "suggestion" if t_idea.isChecked() else "problem"
                if new != state["kind"]:
                    drafts[state["kind"]]["text"] = txt.toPlainText()
                    state["kind"] = new
                    txt.setPlainText(drafts[new]["text"])
                    refresh()
                if new == "suggestion":
                    lbl.setText("What's your idea?")
                    txt.setPlaceholderText("Suggest a feature or a change…")
                    hint.setText("Your app version is included. No names or "
                                 "personal info are sent.")
                else:
                    lbl.setText("What went wrong?")
                    txt.setPlaceholderText("Describe the problem and what you were "
                                           "doing…")
                    hint.setText("The app log, app version and Windows version are "
                                 "attached automatically. Names, user folders and "
                                 "personal info are removed first.")
            t_problem.toggled.connect(lambda _c: set_kind())
            set_kind()

            row = QHBoxLayout()
            row.addStretch(1)
            cancel = QPushButton("CANCEL")
            cancel.setObjectName("sendalt")
            cancel.setCursor(Qt.PointingHandCursor)
            send = QPushButton("SEND")
            send.setObjectName("send")
            send.setCursor(Qt.PointingHandCursor)
            cancel.clicked.connect(dlg.reject)
            send.clicked.connect(dlg.accept)
            row.addWidget(cancel)
            row.addSpacing(10)
            row.addWidget(send)
            v.addLayout(row)
            if dlg.exec() != QDialog.Accepted:
                return
            kind = state["kind"]
            images = cur()
            desc = txt.toPlainText().strip()
            if not desc and not images:
                return
            content = report_body(desc or "(no description - see attached image)",
                                  APP_VERSION, platform.platform(), self.method,
                                  is_admin(), bool(getattr(self, "_pid", 0)), kind)
            self._status(f"Sending your {KIND_NAME[kind]}…")
            threading.Thread(target=self._send_report,
                             args=(content, list(images), kind), daemon=True).start()

        def _send_report(self, content, images=None, kind="problem"):
            # The log helps with problems; an idea doesn't need it.
            attach_log = kind == "problem"
            log.info("sending %s (%d image(s)%s)", kind, len(images or []),
                     " + log" if attach_log else "")
            ok = post_report(REPORT_URL, content, images or None,
                             log_tail() if attach_log else b"")
            self.report_sent.emit(ok, kind)

        def _on_report_sent(self, ok, kind):
            name = KIND_NAME.get(kind, "report")
            (log.info if ok else log.warning)("%s %s", name, "sent" if ok else "could not be sent")
            if ok:
                self._status(f"✓  {name[0].upper() + name[1:]} sent. Thanks!", "good")
            else:
                self._status(f"Couldn't send your {name}. Try again later.", "bad")

        # ------------------------------------------------------- updates
        def _check_updates(self, silent=False):
            """silent=True is the automatic check: no status messages, just the
            blip (and one tray notice per version) if an update exists."""
            if not manifest_url() or getattr(self, "_checking", False):
                if not silent and not manifest_url():
                    self._status("No update source is set in this build.")
                return
            self._checking = True
            self._silent_check = silent
            if not silent:
                self._status("Checking…")
            threading.Thread(target=self._fetch_update, daemon=True).start()

        def _fetch_update(self):
            try:
                req = urllib.request.Request(
                    manifest_url(), headers={"User-Agent": "SoloLobby-Updater"})
                with urllib.request.urlopen(req, timeout=8) as resp:
                    data = json.loads(resp.read().decode("utf-8"))
                latest = str(data.get("version", ""))
                url = str(data.get("url", ""))
                self._update_exe = str(data.get("exe", "") or "")
                self._update_sha = str(data.get("sha256", "") or "")
                self._update_notes = release_notes(data.get("notes"))
                self.update_ready.emit(
                    True, "1" if is_newer(APP_VERSION, latest) else "", latest, url)
            except Exception as exc:
                log.warning("update check failed: %s", exc)
                self.update_ready.emit(False, "", "", "")

        def _on_update_result(self, ok, found, version, url):
            silent = self._silent_check
            self._checking = False
            if not ok:
                if not silent:
                    self._status("Could not check for updates.", "bad")
                return
            log.info("update check%s: latest is %s (%s)", " (automatic)" if silent else "",
                     version, "update available" if found else "up to date")
            if not found:
                self._update_found = False
                self.blip.stop()
                self._set_update_button(False)
                if not silent:
                    self._status("You have the latest version.")
                return
            self._update_url, self._update_version = url, version
            self._update_found = True
            self._set_update_button(True)
            self.blip.start()
            if not silent:
                self._show_whats_new()
                return
            if not self.lbl_status.text():
                self._status(f"Version {version} is available.")
            # One tray notice per version, so it never nags.
            if version != self.notified_version and getattr(self, "_tray", None):
                self._tray.showMessage(
                    APP_NAME, f"Version {version} is available. Click to see what's new.",
                    self._icon, 6000)
                self.notified_version = version
                self._persist()

        def _set_update_button(self, available):
            self.btn_upd.setText("Update available" if available else "Check for updates")
            self.btn_upd.setProperty("attention", bool(available))
            self.btn_upd.style().unpolish(self.btn_upd)
            self.btn_upd.style().polish(self.btn_upd)

        def _on_update_button(self):
            if self._update_found:
                self._show_whats_new()
            else:
                self._check_updates()

        def _tray_message_clicked(self):
            self._show_window()
            if self._update_found:
                QTimer.singleShot(250, self._show_whats_new)

        def _can_self_update(self):
            """In place when this is the real app and the release lists its exe
            and fingerprint; otherwise the button opens the release page."""
            testing = manifest_url() != UPDATE_MANIFEST_URL
            return bool(getattr(sys, "frozen", False) and self._update_sha
                        and exe_url_allowed(self._update_exe, testing))

        def _show_whats_new(self):
            from PySide6.QtWidgets import QDialog
            dlg = QDialog(self)
            dlg.setWindowTitle("Update available")
            dlg.setWindowIcon(self._icon)
            dlg.setStyleSheet(THEME)
            dlg.setFixedWidth(430)
            v = QVBoxLayout(dlg)
            v.setContentsMargins(26, 22, 26, 20)
            v.setSpacing(0)
            title = QLabel("WHAT'S NEW")
            title.setObjectName("dlgtitle")
            v.addWidget(title)
            v.addSpacing(8)
            rule = QFrame()
            rule.setObjectName("redrule")
            rule.setFixedSize(48, 3)
            v.addWidget(rule)
            v.addSpacing(10)
            ver = QLabel(f"Version {self._update_version}  ·  you have {APP_VERSION}")
            ver.setObjectName("dlgver")
            v.addWidget(ver)
            v.addSpacing(16)
            for line in (self._update_notes or ["Fixes and improvements."]):
                row = QHBoxLayout()
                row.setSpacing(10)
                dot = QLabel("■")
                dot.setObjectName("bullet")
                dot.setAlignment(Qt.AlignTop)
                text = QLabel(line)
                text.setObjectName("note")
                text.setWordWrap(True)
                row.addWidget(dot, 0, Qt.AlignTop)
                row.addWidget(text, 1)
                v.addLayout(row)
                v.addSpacing(8)
            v.addSpacing(14)
            buttons = QHBoxLayout()
            buttons.addStretch(1)
            later = QPushButton("LATER")
            later.setObjectName("sendalt")
            later.setCursor(Qt.PointingHandCursor)
            go = QPushButton("UPDATE NOW" if self._can_self_update() else "DOWNLOAD")
            go.setObjectName("send")
            go.setCursor(Qt.PointingHandCursor)
            later.clicked.connect(dlg.reject)
            go.clicked.connect(dlg.accept)
            buttons.addWidget(later)
            buttons.addSpacing(12)
            buttons.addWidget(go)
            v.addLayout(buttons)
            if dlg.exec() != QDialog.Accepted:
                return
            if self._can_self_update():
                self._start_self_update()
            elif self._update_url:
                webbrowser.open(self._update_url)

        def _start_self_update(self):
            if self._busy:
                self._status("Wait for the cut to finish, then update.", "bad")
                return
            self._busy = True                  # no cuts while updating
            self._sync_buttons()
            self.btn_upd.setEnabled(False)
            log.info("updating to %s", getattr(self, "_update_version", "?"))
            self._status("Downloading update… 0%")
            threading.Thread(target=self._run_self_update, daemon=True).start()

        def _run_self_update(self):
            exe = sys.executable
            new = exe + ".new"
            err = download_verified(self._update_exe, new, self._update_sha,
                                    self.update_progress.emit)
            if err:
                self.update_done.emit(False, err)
                return
            if not swap_in(exe, new):
                try:
                    os.remove(new)
                except Exception:
                    pass
                self.update_done.emit(False, "couldn't replace the app file")
                return

            # Start the new copy and only close once it confirms it's running.
            # It waits for this copy to close, then deletes the old file and
            # stray duplicates. If it never confirms, undo everything.
            marker = exe + STARTED_SUFFIX
            try:
                os.remove(marker)
            except Exception:
                pass
            try:
                proc = launch_new_copy(exe, [UPDATE_ARG, str(os.getpid()),
                                             str(os.getppid())])
            except Exception as exc:
                undo_swap(exe)
                self.update_done.emit(False, f"couldn't start the new version ({exc})")
                return
            deadline = time.time() + 30
            while time.time() < deadline:
                if os.path.exists(marker):
                    self.update_done.emit(True, "")
                    return
                if proc.poll() is not None:
                    break                      # it closed without confirming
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
            self.update_done.emit(False, "the new version didn't start")

        def _on_update_done(self, ok, reason):
            if ok:
                log.info("update installed, new version running; closing this one")
                self._quit()
                return
            log.warning("update failed: %s", reason)
            self._busy = False
            self._sync_buttons()
            self.btn_upd.setEnabled(True)
            self._status("Update failed, nothing was changed. Try again later.", "bad")

        # --------------------------------------------------------- closing
        def closeEvent(self, event):
            # X hides the window to the tray, so the hotkey and Keep me solo
            # keep working. Quit in the tray menu is what really exits.
            if not self._really_quitting and getattr(self, "_tray", None):
                event.ignore()
                self.hide()
                log.info("window closed to the tray")
                if not self.tray_hint_shown:
                    self._tray.showMessage(
                        APP_NAME,
                        "Still running in the tray, so your hotkey and Keep me solo "
                        "keep working. To exit, right-click this icon and choose Quit.",
                        self._icon, 8000)
                    self.tray_hint_shown = True
                    self._persist()
                return
            event.accept()
            if not self._really_quitting:      # no tray available: X exits
                QTimer.singleShot(0, self._quit)

    app = QApplication.instance() or QApplication(sys.argv)
    app.setApplicationName(APP_NAME)

    # Qt's own warnings (bad stylesheet, missing font, ...) go to the log too.
    from PySide6.QtCore import QtMsgType, qInstallMessageHandler

    def _qt_message(mode, _context, message):
        # QThreadStorage notes are harmless shutdown chatter from the worker
        # threads; leaving them out keeps reports readable.
        if mode != QtMsgType.QtDebugMsg and not message.startswith("QThreadStorage"):
            log.warning("qt: %s", message)
    qInstallMessageHandler(_qt_message)
    app.setWindowIcon(app_icon())
    app.setQuitOnLastWindowClosed(False)   # only Quit (tray menu) exits
    font = QFont("Segoe UI")
    font.setPointSize(10)
    app.setFont(font)
    # The stylesheet names the display font as DISPLAY; fill it in now that the
    # app exists and the bundled font can be registered.
    THEME = THEME.replace("DISPLAY", load_display_font())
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
        QApplication.instance() or QApplication(sys.argv)
        QMessageBox.information(
            None, APP_NAME,
            "Solo Lobby is already running. Look for it in the taskbar or "
            "the system tray.")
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
        win._status(f"✓  Updated to v{APP_VERSION}.", "good")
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
