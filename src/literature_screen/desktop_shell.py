"""Windows WebView2 entry point and native file/directory dialogs."""
import argparse
import base64
import ctypes
import os
import sys
import time
import webbrowser
from contextlib import contextmanager
from ctypes import wintypes
from pathlib import Path
from urllib.parse import urlsplit

from .desktop_server import DesktopServer
from .workspace import APP_NAME, DesktopWorkspace

WINDOW_TITLE = "Literature-Screen · 文献筛查台"
APP_ICON = Path(__file__).with_name("resources") / "app-icon.ico"
DOCUMENT_TYPES = {".pdf", ".docx", ".xlsx", ".csv", ".txt", ".md", ".yaml", ".zip",
                  ".doc", ".xls", ".ppt", ".rtf", ".pptx", ".jpg", ".jpeg", ".png", ".tif", ".tiff"}


@contextmanager
def single_instance():
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.CreateMutexW.argtypes = [wintypes.LPVOID, wintypes.BOOL, wintypes.LPCWSTR]
    kernel.CreateMutexW.restype = wintypes.HANDLE
    kernel.CloseHandle.argtypes = [wintypes.HANDLE]
    handle = kernel.CreateMutexW(None, False, "Local\\" + APP_NAME)
    error = ctypes.get_last_error()
    if not handle:
        raise ctypes.WinError(error)
    try:
        yield error != 183  # ERROR_ALREADY_EXISTS
    finally:
        kernel.CloseHandle(handle)


def activate_window():
    user = ctypes.WinDLL("user32", use_last_error=True)
    user.FindWindowW.argtypes = [wintypes.LPCWSTR, wintypes.LPCWSTR]
    user.FindWindowW.restype = wintypes.HWND
    user.ShowWindow.argtypes = [wintypes.HWND, ctypes.c_int]
    user.IsIconic.argtypes = [wintypes.HWND]
    user.SetForegroundWindow.argtypes = [wintypes.HWND]
    # A second launch can arrive before the first window is visible.
    for _ in range(100):
        window = user.FindWindowW(None, WINDOW_TITLE)
        if window:
            if user.IsIconic(window):
                user.ShowWindow(window, 9)  # SW_RESTORE
            user.SetForegroundWindow(window)
            return
        time.sleep(0.1)


class NativeBridge:
    def __init__(self, workspace, origin):
        self._workspace = workspace
        self._origin = origin
        self._window = None

    def _local_window(self):
        parts = urlsplit(self._window.get_current_url() or "")
        if f"{parts.scheme}://{parts.netloc}" != self._origin or parts.path not in ("", "/", "/index.html"):
            raise ValueError("此操作仅可在桌面窗口中使用。")
        return self._window

    def pick_directory(self):
        import webview
        result = self._local_window().create_file_dialog(webview.FileDialog.FOLDER)
        return str(result[0]) if result else None

    def pick_files(self, multiple=True, kind=""):
        import webview
        file_types = ("PDF 文件 (*.pdf)",) if kind == "pdf" else ()
        result = self._local_window().create_file_dialog(webview.FileDialog.OPEN, allow_multiple=multiple is True,
                                                         file_types=file_types)
        return [str(path) for path in result or ()]

    def open_external_file(self, path):
        self._local_window()
        file = Path(path).resolve()
        root = self._workspace.root
        if not root or not file.is_relative_to(root) or file.suffix.lower() not in DOCUMENT_TYPES or not file.is_file():
            raise ValueError("请选择工作区内的资料文件。")
        os.startfile(file)
        return True

    def pick_external_review_export(self, material="body"):
        import webview
        chosen = self._local_window().create_file_dialog(webview.FileDialog.SAVE, save_filename=("补充材料外部AI判读.zip" if material == "supplement" else "外部AI批量判读.zip"))
        if not chosen:
            return None
        dest = Path(chosen if isinstance(chosen, str) else chosen[0])
        return str(dest if dest.suffix else dest.with_suffix(".zip"))

    def save_export(self, name, encoded):
        import re
        import webview
        valid_zip = bool(re.fullmatch(r"外部验证包_[A-Za-z0-9_.-]{1,80}\.zip", str(name or "")))
        if name not in {"项目规则.yaml", "缺失PDF清单.xlsx", "补充材料待补清单.json"} and not valid_zip:
            raise ValueError("导出文件类型无效。")
        chosen = self._local_window().create_file_dialog(webview.FileDialog.SAVE, save_filename=name)
        if not chosen:
            return None
        dest = Path(chosen if isinstance(chosen, str) else chosen[0])
        if not dest.suffix:
            dest = dest.with_suffix(Path(name).suffix)
        if dest.suffix.lower() != Path(name).suffix:
            raise ValueError("请保留导出文件扩展名。")
        data = base64.b64decode(encoded, validate=True)
        try:
            with dest.open("xb") as output:
                output.write(data)
        except FileExistsError:
            raise ValueError("目标文件已存在，请另选新文件名。") from None
        return str(dest)

    def open_url(self, url):
        self._local_window()
        parts = urlsplit(url)
        if parts.scheme not in ("http", "https") or not parts.hostname or parts.username is not None:
            raise ValueError("请选择有效的网页链接。")
        return webbrowser.open(url, new=2)


def run(dev=False):
    import webview

    with single_instance() as primary:
        if not primary:
            activate_window()
            return
        workspace = DesktopWorkspace()
        with DesktopServer(workspace) as server:
            bridge = NativeBridge(workspace, server.origin)
            bounds = {"width": 1320, "height": 860, **workspace.bounds}
            theme = workspace.snapshot()["settings"].get("theme", "light")
            bg = "#10151c" if theme == "dark" else "#f8f9fb"
            url = f"{server.origin}/#token={server.token}" + ("&dev=1" if dev else "")
            window = webview.create_window(WINDOW_TITLE, url, js_api=bridge, min_size=(800, 540),
                                           text_select=True, background_color=bg, **bounds)
            bridge._window = window
            server.api.shutdown_callback = window.destroy

            def remember_bounds():
                workspace.save_bounds({key: int(getattr(window, key)) for key in ("width", "height", "x", "y")})

            window.events.closing += remember_bounds
            icon = str(APP_ICON) if APP_ICON.is_file() else None
            webview.start(gui="edgechromium", private_mode=True, icon=icon)


def main(argv=None):
    parser = argparse.ArgumentParser(prog="literature-screen", description="Literature-Screen 文献筛查台")
    parser.add_argument("--dev", action="store_true", help="直接加载本机界面资源，按 F5 刷新")
    parser.add_argument("--check-tls", action="store_true", help=argparse.SUPPRESS)
    args = parser.parse_args(argv)
    if sys.platform != "win32":
        parser.exit(1, "此桌面版本需要 Windows 和 Microsoft Edge WebView2。\n")
    if args.check_tls:
        import httpx

        try:
            with httpx.Client():
                return 0
        except (OSError, ValueError):
            return 1
    run(args.dev)
    return 0
