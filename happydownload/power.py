"""Windows power management, clipboard link detection, notifications, and schedule helpers."""

from __future__ import annotations

import ctypes
from datetime import datetime
import os
import re
import subprocess
import sys
import threading
from typing import Optional
from urllib.parse import quote, urlparse
from xml.sax.saxutils import escape as xml_escape

ES_CONTINUOUS = 0x80000000
ES_SYSTEM_REQUIRED = 0x00000001

CF_UNICODETEXT = 13

_MEDIA_OR_ARCHIVE_EXTS = {
    ".mkv", ".mp4", ".avi", ".mov", ".wmv", ".flv", ".webm", ".m4v", ".ts", ".iso",
    ".zip", ".rar", ".7z", ".tar", ".gz", ".xz", ".bin", ".exe", ".msi", ".dmg",
}
_URL_RE = re.compile(r"^https?://[^\s<>\"']+$", re.IGNORECASE)

_sleep_lock = threading.Lock()
_sleep_prevented = False


def set_prevent_sleep(active: bool) -> bool:
    """Prevent or allow Windows idle sleep while massive downloads are active."""
    global _sleep_prevented
    if sys.platform != "win32":
        return False
    with _sleep_lock:
        if active == _sleep_prevented:
            return True
        try:
            flags = ES_CONTINUOUS | ES_SYSTEM_REQUIRED if active else ES_CONTINUOUS
            res = ctypes.windll.kernel32.SetThreadExecutionState(ctypes.c_uint(flags))
            if res:
                _sleep_prevented = active
                return True
        except Exception:
            pass
        return False


def execute_power_action(action: str) -> bool:
    """Trigger post-completion power action ('sleep' or 'shutdown') on Windows."""
    if sys.platform != "win32":
        return False
    act = (action or "none").lower().strip()
    try:
        if act == "sleep":
            subprocess.Popen(
                ["rundll32.exe", "powrprof.dll,SetSuspendState", "0,1,0"],
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            return True
        if act == "shutdown":
            # 30-second grace window so user can run `shutdown /a` if needed
            subprocess.Popen(
                ["shutdown", "/s", "/t", "30", "/c", "Happydownload completed all downloads."],
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            return True
    except Exception:
        return False
    return False


def read_clipboard_text() -> Optional[str]:
    """Read current Unicode text from the Windows clipboard without spawning subprocesses."""
    if sys.platform != "win32":
        return None
    user32 = ctypes.windll.user32
    kernel32 = ctypes.windll.kernel32
    user32.OpenClipboard.argtypes = [ctypes.c_void_p]
    user32.OpenClipboard.restype = ctypes.c_int
    user32.GetClipboardData.argtypes = [ctypes.c_uint]
    user32.GetClipboardData.restype = ctypes.c_void_p
    user32.CloseClipboard.restype = ctypes.c_int
    kernel32.GlobalLock.argtypes = [ctypes.c_void_p]
    kernel32.GlobalLock.restype = ctypes.c_void_p
    kernel32.GlobalUnlock.argtypes = [ctypes.c_void_p]
    kernel32.GlobalUnlock.restype = ctypes.c_int

    if not user32.OpenClipboard(None):
        return None
    try:
        handle = user32.GetClipboardData(CF_UNICODETEXT)
        if not handle:
            return None
        ptr = kernel32.GlobalLock(handle)
        if not ptr:
            return None
        try:
            return ctypes.wstring_at(ptr)
        finally:
            kernel32.GlobalUnlock(handle)
    except Exception:
        return None
    finally:
        try:
            user32.CloseClipboard()
        except Exception:
            pass


def extract_download_url_candidate(text: Optional[str]) -> Optional[str]:
    """Return URL if clipboard text looks like a public HTTP/HTTPS video page or file link."""
    if not text:
        return None
    candidate = text.strip()
    if len(candidate) > 2048 or "\n" in candidate or not _URL_RE.match(candidate):
        return None
    parsed = urlparse(candidate)
    host = (parsed.hostname or "").lower()
    if not host or host in ("127.0.0.1", "localhost", "::1"):
        return None
    return candidate


def _resolve_static_asset(filename: str) -> Optional[str]:
    """Locate a bundled static asset (e.g. logo.png, favicon.ico) in source, pip, or frozen .exe."""
    candidates = [
        os.path.join(os.path.dirname(os.path.abspath(__file__)), "static", filename),
    ]
    meipass = getattr(sys, "_MEIPASS", None)
    if meipass:
        candidates.append(os.path.join(meipass, "happydownload", "static", filename))
    for path in candidates:
        if os.path.isfile(path):
            return os.path.abspath(path)
    return None


def _path_to_file_uri(path: str) -> str:
    norm = os.path.abspath(path).replace("\\", "/")
    if len(norm) >= 2 and norm[1] == ":":
        drive = norm[:2]
        rest = quote(norm[2:], safe="/")
        return f"file:///{drive}{rest}"
    return f"file://{quote(norm, safe='/')}"


def show_desktop_notification(title: str, message: str) -> None:
    """Display a non-blocking Windows Toast notification with the Happydownload logo."""
    if sys.platform != "win32":
        return
    xml_title = xml_escape(title[:80])
    xml_msg = xml_escape(message[:200])
    safe_title = title.replace("'", "''")[:80]
    safe_msg = message.replace("'", "''")[:200]

    logo_png = _resolve_static_asset("logo.png")
    favicon_ico = _resolve_static_asset("favicon.ico")
    logo_uri_xml = xml_escape(_path_to_file_uri(logo_png)) if logo_png else ""
    img_node = f'<image placement="appLogoOverride" src="{logo_uri_xml}"/>' if logo_uri_xml else ""
    toast_xml = (
        '<toast>'
        '<visual>'
        '<binding template="ToastGeneric">'
        f'{img_node}'
        f'<text>{xml_title}</text>'
        f'<text>{xml_msg}</text>'
        '</binding>'
        '</visual>'
        '</toast>'
    )
    toast_xml_ps = toast_xml.replace("'", "''")
    ico_ps = favicon_ico.replace("'", "''") if favicon_ico else ""

    icon_setup = (
        f"if (Test-Path '{ico_ps}') {{ $n.Icon = New-Object System.Drawing.Icon('{ico_ps}') }} "
        "else { $n.Icon = [System.Drawing.SystemIcons]::Information }; "
        if ico_ps
        else "$n.Icon = [System.Drawing.SystemIcons]::Information; "
    )

    ps_script = (
        "try { "
        "[Windows.UI.Notifications.ToastNotificationManager, Windows.UI.Notifications, ContentType = WindowsRuntime] | Out-Null; "
        "[Windows.Data.Xml.Dom.XmlDocument, Windows.Data.Xml.Dom.XmlDocument, ContentType = WindowsRuntime] | Out-Null; "
        "$xml = New-Object Windows.Data.Xml.Dom.XmlDocument; "
        f"$xml.LoadXml('{toast_xml_ps}'); "
        "$toast = [Windows.UI.Notifications.ToastNotification]::new($xml); "
        "$appId = '{1AC14E77-02E7-4E5D-B744-2EB1AE5198B7}\\WindowsPowerShell\\v1.0\\powershell.exe'; "
        "[Windows.UI.Notifications.ToastNotificationManager]::CreateToastNotifier($appId).Show($toast); "
        "} catch { "
        "Add-Type -AssemblyName System.Windows.Forms; "
        "Add-Type -AssemblyName System.Drawing; "
        "$n = New-Object System.Windows.Forms.NotifyIcon; "
        f"{icon_setup}"
        "$n.Visible = $true; "
        f"$n.ShowBalloonTip(5000, '{safe_title}', '{safe_msg}', [System.Windows.Forms.ToolTipIcon]::Info); "
        "Start-Sleep -Seconds 6; $n.Dispose() "
        "}"
    )
    try:
        subprocess.Popen(
            ["powershell", "-NoProfile", "-WindowStyle", "Hidden", "-Command", ps_script],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except Exception:
        pass


def _parse_hhmm(val: str) -> int:
    try:
        parts = val.strip().split(":")
        h = max(0, min(23, int(parts[0])))
        m = max(0, min(59, int(parts[1]))) if len(parts) > 1 else 0
        return h * 60 + m
    except Exception:
        return 0


def is_in_full_speed_window(
    start_hhmm: str,
    end_hhmm: str,
    now_dt: Optional[datetime] = None,
) -> bool:
    """Check whether current local time falls inside `[start, end)` (supports overnight windows)."""
    dt = now_dt or datetime.now()
    cur = dt.hour * 60 + dt.minute
    start = _parse_hhmm(start_hhmm)
    end = _parse_hhmm(end_hhmm)
    if start == end:
        return True
    if start < end:
        return start <= cur < end
    # Overnight window e.g. 23:00 -> 07:00
    return cur >= start or cur < end

