"""Exercise the real Windows shell twice with an isolated pointer and loopback provider."""
import argparse
import ctypes
import io
import json
import os
import subprocess
import sys
import tempfile
import threading
import time
from ctypes import wintypes
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch

import webview
from PIL import Image

from literature_screen import desktop_shell
from literature_screen.workspace import DesktopWorkspace


class FixtureProvider(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def reply(self, status, body):
        data = json.dumps(body).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        assert self.path == "/v1/models"
        self.reply(200, {"data": [{"id": "fixture/manual"}, {"id": "fixture/other"}]})

    def do_POST(self):
        assert self.path == "/v1/chat/completions"
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        assert body["model"] == "fixture/manual" and "thinking" not in body and "extra_body" not in body
        self.server.efforts.append(body.get("reasoning_effort"))
        if "reasoning_effort" in body:
            self.reply(400, {"error": {"message": "unknown parameter: reasoning_effort"}})
        else:
            self.reply(200, {"choices": [{"message": {"content": "OK"}}]})


def until(predicate, description, timeout=15):
    limit = time.monotonic() + timeout
    while time.monotonic() < limit:
        if predicate():
            return
        time.sleep(0.1)
    raise AssertionError(description)


def cancel_own_dialog():
    user = ctypes.WinDLL("user32", use_last_error=True)
    user.FindWindowExW.argtypes = [wintypes.HWND, wintypes.HWND, wintypes.LPCWSTR, wintypes.LPCWSTR]
    user.FindWindowExW.restype = wintypes.HWND
    user.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
    user.IsWindowVisible.argtypes = [wintypes.HWND]
    user.PostMessageW.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]

    def cancel():
        handle = None
        while handle := user.FindWindowExW(None, handle, "#32770", None):
            pid = wintypes.DWORD()
            user.GetWindowThreadProcessId(handle, ctypes.byref(pid))
            if pid.value == os.getpid() and user.IsWindowVisible(handle):
                return user.PostMessageW(handle, 0x0010, 0, 0)  # WM_CLOSE, this test process only.
        return False

    until(cancel, "native picker did not appear")


def capture_window(window, filename):
    from Microsoft.Web.WebView2.Core import CoreWebView2CapturePreviewImageFormat
    from System import Func, Object
    from System.IO import MemoryStream

    time.sleep(0.35)
    # GDI window capture omits the GPU-composited WebView2 surface.
    control = window.native.browser.webview
    stream = MemoryStream()
    try:
        task = control.Invoke(Func[Object](lambda: control.CoreWebView2.CapturePreviewAsync(
            CoreWebView2CapturePreviewImageFormat.Png, stream)))
        task.GetAwaiter().GetResult()
        data = bytes(stream.ToArray())
        with Image.open(io.BytesIO(data)) as frame:
            colors = frame.convert("RGB").resize((80, 50)).getcolors(4000)
            assert colors and len(colors) > 35, "blank WebView2 capture"
        Path(filename).write_bytes(data)
    finally:
        stream.Dispose()


def exercise(window, phase, profile, output, provider):
    assert window.events.loaded.wait(25), "WebView2 did not load"
    assert window.gui.renderer == "edgechromium"
    js = window.run_js

    def ready(expression):
        until(lambda: js(expression), expression)

    def click(id_):
        js(f"document.getElementById('{id_}').click()")

    def change(id_, value):
        js(f"""(() => {{ const e = document.getElementById('{id_}'); e.value = {json.dumps(value)};
            for (const name of ['input','change']) e.dispatchEvent(new Event(name, {{bubbles:true}}));
        }})()""")

    def capture(name):
        capture_window(window, output / name)

    ready("typeof window.pywebview?.api?.pick_directory === 'function'")
    if phase == "restart":
        ready("document.getElementById('modelCombo').value === 'fixture/manual'")
        assert js("document.getElementById('modalBackdrop').classList.contains('hidden')")
        assert js("document.getElementById('apiKeyInp').value === ''")
        assert js("document.getElementById('defaultCapInp').value === '12.5'")
        assert js("document.getElementById('concurrencyInp').value === '500'")
        return

    ready("document.getElementById('modalTitle')?.textContent.includes('1/3')")
    assert not (profile / "pointer.json").exists()
    capture("首次启动.png")
    # A second normal entry point wakes this minimized window and exits without starting a server.
    window.minimize()
    subprocess.run([sys.executable, __file__, str(output), "--phase", "wake", "--profile", str(profile)],
                   timeout=20, check=True)
    until(lambda: str(window.native.WindowState) != "Minimized", "second launch did not restore the window")
    click("obBrowse")
    cancel_own_dialog()
    change("obDir", str(profile.parent / "演示工作区"))
    click("obForward")
    ready("document.getElementById('modalTitle')?.textContent.includes('2/3')")
    assert js("document.getElementById('obTestState').textContent === '尚未测试'")
    click("obForward")
    ready("document.getElementById('obPdf')?.textContent === '正常'")
    click("obBack")
    ready("Boolean(document.getElementById('obKey'))")
    click("obForward")
    click("obForward")
    ready("document.getElementById('workspaceInp').value.endsWith('演示工作区')")
    ready("document.getElementById('toastStack').childElementCount === 0")
    assert js("document.documentElement.scrollWidth === window.innerWidth")
    capture("设置与环境诊断.png")

    assert js("!document.getElementById('toggleScansciBtn')")
    change("providerSel", "custom")
    change("baseUrlInp", f"http://127.0.0.1:{provider.server_port}/v1")
    change("apiKeyInp", "local-smoke-only")
    click("fetchModelsBtn")
    ready("document.getElementById('modelCount').textContent.includes('2 项')")
    ready("document.getElementById('modelCombo').value === 'fixture/manual'")
    click("testApiBtn")
    ready("document.getElementById('apiState').textContent === '已连通'")
    js("document.querySelector('[data-eff=high]').click()")
    click("testApiBtn")
    ready("document.getElementById('apiState').textContent === '连接失败'")
    assert js("document.getElementById('toastStack').textContent.includes('不额外传参')")
    js("document.querySelector('[data-eff=default]').click()")
    click("testApiBtn")
    ready("document.getElementById('apiState').textContent === '已连通'")
    assert provider.efforts == [None, "high", None]
    change("defaultCapInp", "12.5")
    settings = profile.parent / "演示工作区" / "settings.json"
    until(lambda: json.loads(settings.read_bytes())["budget_cny"] == 12.5, "settings not persisted")
    assert js("document.getElementById('concurrencyInp').max === '500'")
    change("concurrencyInp", "500")
    until(lambda: json.loads(settings.read_bytes())["request_concurrency"] == 500, "concurrency not persisted")
    change("concurrencyInp", "501")
    assert js("document.getElementById('concurrencyInp').value === '500'")
    js("document.dispatchEvent(new KeyboardEvent('keydown', {key:'F5',bubbles:true}))")
    ready("document.getElementById('modelCombo')?.value === 'fixture/manual' && document.getElementById('apiState').textContent === '尚未测试'")
    assert not js("document.documentElement.innerHTML.includes('local-smoke-only')")


def phase_run(phase, profile, output):
    errors = []
    pointer = profile / "pointer.json"
    original_start = webview.start
    with ThreadingHTTPServer(("127.0.0.1", 0), FixtureProvider) as provider:
        provider.efforts = []
        thread = threading.Thread(target=provider.serve_forever, daemon=True)
        thread.start()

        def observe():
            window = webview.windows[0]
            try:
                exercise(window, phase, profile, output, provider)
            except Exception as error:
                errors.append(error)
            finally:
                window.destroy()

        try:
            with patch.object(webview, "start", lambda **kwargs: original_start(observe, **kwargs)):
                desktop_shell.main(["--dev"])
        finally:
            provider.shutdown()
            thread.join()
    if errors:
        raise errors[0]
    assert set(json.loads(pointer.read_bytes())["window_bounds"]) == {"width", "height", "x", "y"}
    print(phase + " passed", flush=True)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("output", type=Path)
    parser.add_argument("--phase", choices=("onboard", "restart", "wake"))
    parser.add_argument("--profile", type=Path)
    args = parser.parse_args()
    output = args.output.resolve()
    output.mkdir(parents=True, exist_ok=True)
    if args.phase:
        # Isolate both the local pointer and the Windows mutex/title so a user's
        # open workbench is never activated by the smoke test's duplicate launch.
        label = args.profile.parent.name
        with patch.multiple(desktop_shell, APP_NAME=f"{desktop_shell.APP_NAME}-{label}",
                            WINDOW_TITLE=f"{desktop_shell.WINDOW_TITLE} · {label}",
                            DesktopWorkspace=lambda: DesktopWorkspace(args.profile / "pointer.json")):
            if args.phase == "wake":
                desktop_shell.main(["--dev"])
            else:
                phase_run(args.phase, args.profile, output)
        return
    with tempfile.TemporaryDirectory(prefix="LS-m1-") as temp:
        profile = Path(temp) / "profile"
        for phase in ("onboard", "restart"):
            subprocess.run([sys.executable, __file__, str(output), "--phase", phase,
                            "--profile", str(profile)], check=True, timeout=120)


if __name__ == "__main__":
    main()
