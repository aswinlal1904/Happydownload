"""Local HTTP API, Server-Sent Events telemetry stream, and static Web UI server."""

from __future__ import annotations

from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import mimetypes
import os
import shutil
import subprocess
import sys
import threading
import time
from typing import Any, Dict, Optional
from urllib.parse import urlparse

from . import __version__
from .engine import DownloadManager
from .extractor import get_capabilities, install_ffmpeg_portable
from .network import DownloadError
from .storage import get_filesystem_name


def _resolve_static_dir() -> str:
    local = os.path.join(os.path.dirname(os.path.abspath(__file__)), "static")
    if os.path.isdir(local):
        return local
    meipass = getattr(sys, "_MEIPASS", None)
    if meipass:
        cand = os.path.join(meipass, "happydownload", "static")
        if os.path.isdir(cand):
            return cand
    return local


STATIC_DIR = _resolve_static_dir()


def _disk_info(path: str) -> Dict[str, Any]:
    target = os.path.abspath(path)
    probe_dir = target
    while probe_dir and not os.path.exists(probe_dir):
        parent = os.path.dirname(probe_dir)
        if parent == probe_dir:
            break
        probe_dir = parent
    try:
        usage = shutil.disk_usage(probe_dir or ".")
        return {
            "path": target,
            "free_bytes": usage.free,
            "total_bytes": usage.total,
            "filesystem": get_filesystem_name(probe_dir or "."),
        }
    except OSError:
        return {"path": target, "free_bytes": 0, "total_bytes": 0, "filesystem": None}


_PICKER_LOCK = threading.Lock()


def _pick_folder_windows_modern(initial_dir: str) -> Optional[str]:
    """Open the real modern Windows File Explorer folder picker via COM IFileOpenDialog."""
    import ctypes
    from ctypes import wintypes

    class GUID(ctypes.Structure):
        _fields_ = [
            ("Data1", ctypes.c_uint32),
            ("Data2", ctypes.c_uint16),
            ("Data3", ctypes.c_uint16),
            ("Data4", ctypes.c_ubyte * 8),
        ]

    CLSID_FileOpenDialog = GUID(
        0xDC1C5A9C, 0xE88A, 0x4DDE,
        (ctypes.c_ubyte * 8)(0xA5, 0xA1, 0x60, 0xF8, 0x2A, 0x20, 0xAE, 0xF7),
    )
    IID_IFileOpenDialog = GUID(
        0xD57C7288, 0xD4AD, 0x4768,
        (ctypes.c_ubyte * 8)(0xBE, 0x02, 0x9D, 0x96, 0x95, 0x32, 0xD9, 0x60),
    )
    IID_IShellItem = GUID(
        0x43826D1E, 0xE718, 0x42EE,
        (ctypes.c_ubyte * 8)(0xBC, 0x55, 0xA1, 0xE2, 0x61, 0xC3, 0x7B, 0xFE),
    )

    COINIT_APARTMENTTHREADED = 0x2
    CLSCTX_INPROC_SERVER = 0x1
    FOS_PICKFOLDERS = 0x20
    FOS_FORCEFILESYSTEM = 0x40
    FOS_PATHMUSTEXIST = 0x800
    SIGDN_FILESYSPATH = 0x80058000
    HRESULT_CANCELLED = 0x800704C7
    WS_EX_TOPMOST = 0x00000008
    WS_POPUP = 0x80000000
    ASFW_ANY = 0xFFFFFFFF

    result_holder: Dict[str, Any] = {"path": None, "error": None}

    def _dialog_thread() -> None:
        ole32 = ctypes.WinDLL("ole32", use_last_error=True)
        shell32 = ctypes.WinDLL("shell32", use_last_error=True)
        user32 = ctypes.WinDLL("user32", use_last_error=True)
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

        ole32.CoInitializeEx.argtypes = [ctypes.c_void_p, wintypes.DWORD]
        ole32.CoInitializeEx.restype = ctypes.c_long
        ole32.CoUninitialize.argtypes = []
        ole32.CoUninitialize.restype = None
        ole32.CoCreateInstance.argtypes = [
            ctypes.POINTER(GUID), ctypes.c_void_p, wintypes.DWORD,
            ctypes.POINTER(GUID), ctypes.POINTER(ctypes.c_void_p),
        ]
        ole32.CoCreateInstance.restype = ctypes.c_long
        ole32.CoTaskMemFree.argtypes = [ctypes.c_void_p]
        ole32.CoTaskMemFree.restype = None

        shell32.SHCreateItemFromParsingName.argtypes = [
            ctypes.c_wchar_p, ctypes.c_void_p, ctypes.POINTER(GUID), ctypes.POINTER(ctypes.c_void_p),
        ]
        shell32.SHCreateItemFromParsingName.restype = ctypes.c_long

        user32.AllowSetForegroundWindow.argtypes = [wintypes.DWORD]
        user32.AllowSetForegroundWindow.restype = wintypes.BOOL
        user32.SetForegroundWindow.argtypes = [wintypes.HWND]
        user32.SetForegroundWindow.restype = wintypes.BOOL
        user32.CreateWindowExW.argtypes = [
            wintypes.DWORD, ctypes.c_wchar_p, ctypes.c_wchar_p, wintypes.DWORD,
            ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int,
            wintypes.HWND, wintypes.HMENU, wintypes.HINSTANCE, ctypes.c_void_p,
        ]
        user32.CreateWindowExW.restype = wintypes.HWND
        user32.DestroyWindow.argtypes = [wintypes.HWND]
        user32.DestroyWindow.restype = wintypes.BOOL
        kernel32.GetModuleHandleW.argtypes = [ctypes.c_wchar_p]
        kernel32.GetModuleHandleW.restype = wintypes.HINSTANCE

        def _com_release(ptr: ctypes.c_void_p) -> None:
            if ptr and ptr.value:
                vtbl = ctypes.cast(
                    ctypes.cast(ptr, ctypes.POINTER(ctypes.c_void_p)).contents,
                    ctypes.POINTER(ctypes.c_void_p),
                )
                release_fn = ctypes.WINFUNCTYPE(ctypes.c_ulong, ctypes.c_void_p)(vtbl[2])
                release_fn(ptr)

        hr_init = ole32.CoInitializeEx(None, COINIT_APARTMENTTHREADED)
        need_uninit = hr_init in (0, 1)
        owner_hwnd = None
        dlg_ptr = ctypes.c_void_p()
        folder_item = ctypes.c_void_p()
        result_item = ctypes.c_void_p()

        try:
            hr = ole32.CoCreateInstance(
                ctypes.byref(CLSID_FileOpenDialog),
                None,
                CLSCTX_INPROC_SERVER,
                ctypes.byref(IID_IFileOpenDialog),
                ctypes.byref(dlg_ptr),
            )
            if hr != 0 or not dlg_ptr.value:
                result_holder["error"] = f"CoCreateInstance failed: 0x{hr & 0xFFFFFFFF:08X}"
                return

            vtbl = ctypes.cast(
                ctypes.cast(dlg_ptr, ctypes.POINTER(ctypes.c_void_p)).contents,
                ctypes.POINTER(ctypes.c_void_p),
            )
            show_fn = ctypes.WINFUNCTYPE(ctypes.c_long, ctypes.c_void_p, wintypes.HWND)(vtbl[3])
            set_options_fn = ctypes.WINFUNCTYPE(ctypes.c_long, ctypes.c_void_p, wintypes.DWORD)(vtbl[9])
            get_options_fn = ctypes.WINFUNCTYPE(ctypes.c_long, ctypes.c_void_p, ctypes.POINTER(wintypes.DWORD))(vtbl[10])
            set_folder_fn = ctypes.WINFUNCTYPE(ctypes.c_long, ctypes.c_void_p, ctypes.c_void_p)(vtbl[12])
            set_title_fn = ctypes.WINFUNCTYPE(ctypes.c_long, ctypes.c_void_p, ctypes.c_wchar_p)(vtbl[17])
            get_result_fn = ctypes.WINFUNCTYPE(ctypes.c_long, ctypes.c_void_p, ctypes.POINTER(ctypes.c_void_p))(vtbl[20])

            opts = wintypes.DWORD(0)
            if get_options_fn(dlg_ptr, ctypes.byref(opts)) == 0:
                set_options_fn(dlg_ptr, opts.value | FOS_PICKFOLDERS | FOS_FORCEFILESYSTEM | FOS_PATHMUSTEXIST)

            set_title_fn(dlg_ptr, "Select Download Folder")

            # Walk up to an existing directory so Explorer opens directly at the current save location
            start_dir = os.path.abspath(initial_dir) if initial_dir else ""
            while start_dir and not os.path.isdir(start_dir):
                parent = os.path.dirname(start_dir)
                if parent == start_dir:
                    start_dir = ""
                    break
                start_dir = parent
            if start_dir:
                hr_item = shell32.SHCreateItemFromParsingName(
                    start_dir, None, ctypes.byref(IID_IShellItem), ctypes.byref(folder_item)
                )
                if hr_item == 0 and folder_item.value:
                    set_folder_fn(dlg_ptr, folder_item)

            user32.AllowSetForegroundWindow(ASFW_ANY)
            owner_hwnd = user32.CreateWindowExW(
                WS_EX_TOPMOST, "STATIC", "Happydownload", WS_POPUP,
                0, 0, 0, 0, None, None, kernel32.GetModuleHandleW(None), None,
            )
            if owner_hwnd:
                user32.SetForegroundWindow(owner_hwnd)

            hr_show = show_fn(dlg_ptr, owner_hwnd)
            if hr_show == 0:
                if get_result_fn(dlg_ptr, ctypes.byref(result_item)) == 0 and result_item.value:
                    item_vtbl = ctypes.cast(
                        ctypes.cast(result_item, ctypes.POINTER(ctypes.c_void_p)).contents,
                        ctypes.POINTER(ctypes.c_void_p),
                    )
                    get_display_name = ctypes.WINFUNCTYPE(
                        ctypes.c_long, ctypes.c_void_p, wintypes.DWORD, ctypes.POINTER(ctypes.c_void_p)
                    )(item_vtbl[5])
                    psz = ctypes.c_void_p()
                    if get_display_name(result_item, SIGDN_FILESYSPATH, ctypes.byref(psz)) == 0 and psz.value:
                        try:
                            result_holder["path"] = ctypes.wstring_at(psz.value)
                        finally:
                            ole32.CoTaskMemFree(psz)
            elif (hr_show & 0xFFFFFFFF) != HRESULT_CANCELLED:
                result_holder["error"] = f"IFileOpenDialog::Show failed: 0x{hr_show & 0xFFFFFFFF:08X}"
        except Exception as exc:
            result_holder["error"] = str(exc)
        finally:
            _com_release(result_item)
            _com_release(folder_item)
            _com_release(dlg_ptr)
            if owner_hwnd:
                try:
                    user32.DestroyWindow(owner_hwnd)
                except Exception:
                    pass
            if need_uninit:
                ole32.CoUninitialize()

    if not _PICKER_LOCK.acquire(blocking=False):
        return None
    try:
        t = threading.Thread(target=_dialog_thread, daemon=True, name="happydl-folder-picker")
        t.start()
        t.join(timeout=180.0)
        return result_holder["path"]
    finally:
        _PICKER_LOCK.release()


def _pick_folder_native(initial_dir: str) -> Optional[str]:
    """Open modern native File Explorer folder picker (COM IFileOpenDialog on Windows)."""
    if sys.platform == "win32":
        return _pick_folder_windows_modern(initial_dir)

    code = (
        "import tkinter as tk; from tkinter import filedialog; "
        "r = tk.Tk(); r.withdraw(); r.attributes('-topmost', True); "
        f"p = filedialog.askdirectory(initialdir={initial_dir!r}, title='Select Download Folder'); "
        "print(p or '')"
    )
    try:
        proc = subprocess.run(
            [sys.executable, "-c", code],
            capture_output=True,
            text=True,
            timeout=120,
        )
        chosen = proc.stdout.strip()
        return chosen if chosen else None
    except Exception:
        return None


def _open_in_explorer(dest_path: str, dest_dir: str) -> bool:
    try:
        if sys.platform == "win32":
            norm_path = os.path.normpath(dest_path) if dest_path else ""
            norm_dir = os.path.normpath(dest_dir) if dest_dir else ""
            if norm_path and os.path.exists(norm_path):
                # Prefer Shell COM SHOpenFolderAndSelectItems (reuses existing Explorer window & focuses it)
                ok_holder = [False]

                def _select_thread() -> None:
                    import ctypes
                    from ctypes import wintypes

                    ole32 = ctypes.WinDLL("ole32", use_last_error=True)
                    shell32 = ctypes.WinDLL("shell32", use_last_error=True)
                    user32 = ctypes.WinDLL("user32", use_last_error=True)

                    ole32.CoInitializeEx.argtypes = [ctypes.c_void_p, wintypes.DWORD]
                    ole32.CoInitializeEx.restype = ctypes.c_long
                    ole32.CoUninitialize.argtypes = []
                    ole32.CoUninitialize.restype = None
                    user32.AllowSetForegroundWindow.argtypes = [wintypes.DWORD]
                    user32.AllowSetForegroundWindow.restype = wintypes.BOOL
                    shell32.ILCreateFromPathW.argtypes = [ctypes.c_wchar_p]
                    shell32.ILCreateFromPathW.restype = ctypes.c_void_p
                    shell32.SHOpenFolderAndSelectItems.argtypes = [
                        ctypes.c_void_p, wintypes.UINT, ctypes.c_void_p, wintypes.DWORD
                    ]
                    shell32.SHOpenFolderAndSelectItems.restype = ctypes.c_long
                    shell32.ILFree.argtypes = [ctypes.c_void_p]
                    shell32.ILFree.restype = None

                    hr_init = ole32.CoInitializeEx(None, 0x2)
                    need_uninit = hr_init in (0, 1)
                    pidl = None
                    try:
                        user32.AllowSetForegroundWindow(0xFFFFFFFF)
                        pidl = shell32.ILCreateFromPathW(norm_path)
                        if pidl:
                            hr = shell32.SHOpenFolderAndSelectItems(pidl, 0, None, 0)
                            ok_holder[0] = (hr == 0)
                    except Exception:
                        ok_holder[0] = False
                    finally:
                        if pidl:
                            shell32.ILFree(pidl)
                        if need_uninit:
                            ole32.CoUninitialize()

                t = threading.Thread(target=_select_thread, daemon=True, name="happydl-open-explorer")
                t.start()
                t.join(timeout=5.0)
                if ok_holder[0]:
                    return True
                # Fallback: NO space after /select,
                subprocess.Popen(f'explorer.exe /select,"{norm_path}"')
                return True
            if norm_dir and os.path.exists(norm_dir):
                os.startfile(norm_dir)
                return True
            return False
        elif sys.platform == "darwin":
            subprocess.Popen(["open", dest_dir])
            return True
        else:
            subprocess.Popen(["xdg-open", dest_dir])
            return True
    except Exception:
        return False


class HappydownloadHTTPServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, server_address, RequestHandlerClass, manager: DownloadManager) -> None:
        super().__init__(server_address, RequestHandlerClass)
        self.manager = manager

    def handle_error(self, request, client_address) -> None:
        exc = sys.exc_info()[1]
        if isinstance(exc, (BrokenPipeError, ConnectionResetError, ConnectionAbortedError)):
            return
        if isinstance(exc, OSError) and (
            getattr(exc, "winerror", None) in (10053, 10054, 10058)
            or getattr(exc, "errno", None) in (32, 104)
        ):
            return
        super().handle_error(request, client_address)


class HappydownloadHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, format: str, *args) -> None:
        # Keep console output clean
        return

    @property
    def manager(self) -> DownloadManager:
        return self.server.manager  # type: ignore[attr-defined]

    def _send_json(self, status: int, payload: Any) -> None:
        body = json.dumps(payload).encode("utf-8")
        try:
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
            return

    def _read_json_body(self) -> Dict[str, Any]:
        length = int(self.headers.get("Content-Length", "0") or "0")
        if length <= 0:
            return {}
        raw = self.rfile.read(min(length, 1024 * 1024))
        if not raw:
            return {}
        return json.loads(raw.decode("utf-8"))

    def _serve_static(self, rel_path: str) -> None:
        if rel_path in ("", "/"):
            rel_path = "index.html"
        rel_path = rel_path.lstrip("/")
        safe_path = os.path.abspath(os.path.join(STATIC_DIR, rel_path))
        if not safe_path.startswith(os.path.abspath(STATIC_DIR)) or not os.path.isfile(safe_path):
            self._send_json(HTTPStatus.NOT_FOUND, {"error": "Not found"})
            return
        ctype, _ = mimetypes.guess_type(safe_path)
        if safe_path.lower().endswith(".ico"):
            ctype = "image/x-icon"
        elif safe_path.lower().endswith(".png"):
            ctype = "image/png"
        with open(safe_path, "rb") as f:
            data = f.read()
        content_type = ctype or "application/octet-stream"
        if content_type.startswith("text/") or "javascript" in content_type or "json" in content_type:
            content_type = f"{content_type}; charset=utf-8"
        try:
            self.send_response(HTTPStatus.OK)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(data)
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
            return

    def do_GET(self) -> None:
        parsed = urlparse(self.path)
        path = parsed.path

        if path == "/api/info":
            from . import RELEASE_HIGHLIGHTS, __author__

            last_ack = self.manager.settings.last_acknowledged_version
            self._send_json(
                HTTPStatus.OK,
                {
                    "version": __version__,
                    "author": __author__,
                    "release_highlights": list(RELEASE_HIGHLIGHTS),
                    "last_acknowledged_version": last_ack,
                    "show_whats_new": last_ack != __version__,
                    "default_download_dir": self.manager.default_download_dir,
                    "disk": _disk_info(self.manager.default_download_dir),
                    "settings": self.manager.get_settings(),
                    "orphans": self.manager.scan_orphans(),
                    "capabilities": get_capabilities(),
                },
            )
            return

        if path == "/api/settings":
            self._send_json(HTTPStatus.OK, {"settings": self.manager.get_settings()})
            return

        if path == "/api/orphans":
            self._send_json(HTTPStatus.OK, {"orphans": self.manager.scan_orphans()})
            return

        if path == "/api/downloads":
            tasks = self.manager.list_tasks()
            total_speed = sum(float(t["speed_bps"]) for t in tasks)
            self._send_json(
                HTTPStatus.OK,
                {
                    "downloads": tasks,
                    "total_speed_bps": total_speed,
                    "disk": _disk_info(self.manager.default_download_dir),
                    "settings": self.manager.get_settings(),
                    "orphans": self.manager.scan_orphans(),
                    "clipboard_candidate": self.manager.get_clipboard_candidate(),
                    "recent_completions": self.manager.get_recent_completions(),
                },
            )
            return

        if path == "/api/events":
            self._handle_sse()
            return

        self._serve_static(path)

    def do_POST(self) -> None:
        parsed = urlparse(self.path)
        path = parsed.path
        try:
            if path == "/api/probe":
                body = self._read_json_body()
                url = (body.get("url") or "").strip()
                if not url:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"error": "URL is required"})
                    return
                res = self.manager.probe(
                    url=url,
                    dest_dir=body.get("dest_dir") or None,
                    custom_headers=body.get("custom_headers") or None,
                )
                self._send_json(HTTPStatus.OK, res)
                return

            if path == "/api/pick-folder":
                body = self._read_json_body()
                initial = body.get("initial_dir") or self.manager.default_download_dir
                chosen = _pick_folder_native(initial)
                self._send_json(
                    HTTPStatus.OK,
                    {
                        "path": chosen,
                        "disk": _disk_info(chosen) if chosen else None,
                    },
                )
                return

            if path == "/api/disk-info":
                body = self._read_json_body()
                target = body.get("path") or self.manager.default_download_dir
                self._send_json(HTTPStatus.OK, _disk_info(target))
                return

            if path == "/api/downloads":
                body = self._read_json_body()
                url = (body.get("url") or "").strip()
                if not url:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"error": "URL is required"})
                    return
                tasks = self.manager.create_downloads_from_url(
                    url=url,
                    dest_dir=body.get("dest_dir") or None,
                    filename=body.get("filename") or None,
                    expected_sha256=body.get("expected_sha256") or None,
                    max_connections=int(body.get("max_connections") or 16),
                    initial_connections=int(body.get("initial_connections") or 8),
                    adaptive_enabled=bool(body.get("adaptive_enabled", True)),
                    speed_limit_bps=int(body.get("speed_limit_bps") or 0),
                    custom_headers=body.get("custom_headers") or None,
                    mirrors=body.get("mirrors") or None,
                    mode=body.get("mode") or None,
                    source_page_url=body.get("source_page_url") or None,
                    probe_first=bool(body.get("probe_first", True)),
                    audio_url=body.get("audio_url") or None,
                )
                self._send_json(
                    HTTPStatus.CREATED,
                    {
                        "download": tasks[0].to_dict(),
                        "downloads": [t.to_dict() for t in tasks],
                        "created_count": len(tasks),
                    },
                )
                return

            if path == "/api/downloads/batch":
                body = self._read_json_body()
                items = body.get("items") or []
                if not isinstance(items, list) or not items:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"error": "items array is required"})
                    return
                created_tasks = []
                errors = []
                for item in items:
                    u = (item.get("url") or "").strip()
                    if not u:
                        continue
                    try:
                        t_list = self.manager.create_downloads_from_url(
                            url=u,
                            dest_dir=item.get("dest_dir") or body.get("dest_dir") or None,
                            filename=item.get("filename") or None,
                            max_connections=int(item.get("max_connections") or body.get("max_connections") or 16),
                            adaptive_enabled=bool(item.get("adaptive_enabled", body.get("adaptive_enabled", True))),
                            speed_limit_bps=int(item.get("speed_limit_bps") or body.get("speed_limit_bps") or 0),
                            custom_headers=item.get("custom_headers") or body.get("custom_headers") or None,
                            mode=item.get("mode") or None,
                            source_page_url=item.get("source_page_url") or None,
                            probe_first=bool(item.get("probe_first", True)),
                            audio_url=item.get("audio_url") or None,
                        )
                        created_tasks.extend(t_list)
                    except Exception as exc:
                        errors.append(f"{u}: {exc}")
                if not created_tasks and errors:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"error": "; ".join(errors)})
                    return
                self._send_json(
                    HTTPStatus.CREATED,
                    {
                        "downloads": [t.to_dict() for t in created_tasks],
                        "created_count": len(created_tasks),
                        "errors": errors,
                    },
                )
                return

            if path == "/api/downloads/pause-all":
                cnt = self.manager.pause_all()
                self._send_json(HTTPStatus.OK, {"paused": cnt})
                return

            if path == "/api/downloads/resume-all":
                cnt = self.manager.resume_all()
                self._send_json(HTTPStatus.OK, {"resumed": cnt})
                return

            if path == "/api/downloads/retry-failed":
                cnt = self.manager.retry_failed()
                self._send_json(HTTPStatus.OK, {"retried": cnt})
                return

            if path == "/api/downloads/clear-completed":
                cnt = self.manager.clear_completed()
                self._send_json(HTTPStatus.OK, {"cleared": cnt})
                return

            if path == "/api/orphans/clean":
                res = self.manager.clean_orphans()
                self._send_json(HTTPStatus.OK, res)
                return

            if path == "/api/ffmpeg/install":
                ok, msg, ff_path = install_ffmpeg_portable()
                self._send_json(
                    HTTPStatus.OK if ok else HTTPStatus.BAD_REQUEST,
                    {
                        "ok": ok,
                        "message": msg,
                        "ffmpeg_path": ff_path,
                        "capabilities": get_capabilities(),
                    },
                )
                return

            if path == "/api/clipboard/dismiss":
                body = self._read_json_body()
                self.manager.dismiss_clipboard_candidate(body.get("url"))
                self._send_json(HTTPStatus.OK, {"ok": True})
                return

            if path == "/api/version/acknowledge":
                ack = self.manager.acknowledge_version(__version__)
                self._send_json(HTTPStatus.OK, {"ok": True, "acknowledged_version": ack})
                return

            # Action endpoints: /api/downloads/<id>/<action>
            parts = [p for p in path.split("/") if p]
            if len(parts) == 4 and parts[0] == "api" and parts[1] == "downloads":
                dl_id, action = parts[2], parts[3]
                if action == "pause":
                    ok = self.manager.pause(dl_id)
                    self._send_json(HTTPStatus.OK if ok else HTTPStatus.NOT_FOUND, {"ok": ok})
                    return
                if action == "resume":
                    ok = self.manager.resume(dl_id)
                    self._send_json(HTTPStatus.OK if ok else HTTPStatus.NOT_FOUND, {"ok": ok})
                    return
                if action == "cancel":
                    ok = self.manager.cancel(dl_id)
                    self._send_json(HTTPStatus.OK if ok else HTTPStatus.NOT_FOUND, {"ok": ok})
                    return
                if action == "delete":
                    body = self._read_json_body()
                    ok = self.manager.delete(dl_id, remove_file=bool(body.get("remove_file", False)))
                    self._send_json(HTTPStatus.OK if ok else HTTPStatus.NOT_FOUND, {"ok": ok})
                    return
                if action == "verify":
                    ok = self.manager.start_verify_async(dl_id)
                    self._send_json(HTTPStatus.OK if ok else HTTPStatus.BAD_REQUEST, {"ok": ok})
                    return
                if action == "update-url":
                    task = self.manager.get_task(dl_id)
                    if not task:
                        self._send_json(HTTPStatus.NOT_FOUND, {"error": "Not found"})
                        return
                    body = self._read_json_body()
                    new_url = (body.get("url") or "").strip()
                    add_mirror = bool(body.get("add_as_mirror", False))
                    probe = task.update_url(new_url, add_as_mirror=add_mirror)
                    self._send_json(
                        HTTPStatus.OK,
                        {
                            "ok": True,
                            "download": task.to_dict(),
                            "probe_filename": probe.filename,
                        },
                    )
                    return
                if action == "open-folder":
                    task = self.manager.get_task(dl_id)
                    if not task:
                        self._send_json(HTTPStatus.NOT_FOUND, {"ok": False})
                        return
                    ok = _open_in_explorer(task.record.dest_path, task.record.dest_dir)
                    self._send_json(HTTPStatus.OK, {"ok": ok})
                    return

            self._send_json(HTTPStatus.NOT_FOUND, {"error": "Endpoint not found"})
        except DownloadError as exc:
            self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
        except Exception as exc:
            self._send_json(HTTPStatus.INTERNAL_SERVER_ERROR, {"error": str(exc)})

    def do_PATCH(self) -> None:
        parsed = urlparse(self.path)
        if parsed.path == "/api/settings":
            try:
                body = self._read_json_body()
                updated = self.manager.update_settings(body)
                self._send_json(HTTPStatus.OK, {"settings": updated})
            except Exception as exc:
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
            return
        parts = [p for p in parsed.path.split("/") if p]
        if len(parts) == 3 and parts[0] == "api" and parts[1] == "downloads":
            dl_id = parts[2]
            task = self.manager.get_task(dl_id)
            if not task:
                self._send_json(HTTPStatus.NOT_FOUND, {"error": "Not found"})
                return
            try:
                body = self._read_json_body()
                task.update_config(
                    max_connections=body.get("max_connections"),
                    adaptive_enabled=body.get("adaptive_enabled"),
                    speed_limit_bps=body.get("speed_limit_bps"),
                )
                self._send_json(HTTPStatus.OK, {"download": task.to_dict()})
            except Exception as exc:
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
            return
        self._send_json(HTTPStatus.NOT_FOUND, {"error": "Not found"})

    def _handle_sse(self) -> None:
        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("Connection", "keep-alive")
        self.end_headers()
        tick_count = 0
        try:
            while True:
                tasks = self.manager.list_tasks()
                total_speed = sum(float(t["speed_bps"]) for t in tasks)
                payload_obj = {
                    "downloads": tasks,
                    "total_speed_bps": total_speed,
                    "settings": self.manager.get_settings(),
                    "clipboard_candidate": self.manager.get_clipboard_candidate(),
                    "recent_completions": self.manager.get_recent_completions(),
                }
                if tick_count % 6 == 0:
                    payload_obj["orphans"] = self.manager.scan_orphans()
                    payload_obj["disk"] = _disk_info(self.manager.default_download_dir)
                tick_count += 1
                payload = json.dumps(payload_obj)
                chunk = f"data: {payload}\n\n".encode("utf-8")
                self.wfile.write(chunk)
                self.wfile.flush()
                time.sleep(0.5)
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, OSError):
            return


def create_server(
    manager: DownloadManager,
    host: str = "127.0.0.1",
    port: int = 8765,
) -> HappydownloadHTTPServer:
    """Create the HTTP server, automatically picking a free port if preferred port is busy."""
    for candidate in (port, 0):
        try:
            return HappydownloadHTTPServer((host, candidate), HappydownloadHandler, manager)
        except OSError:
            continue
    return HappydownloadHTTPServer((host, 0), HappydownloadHandler, manager)

