"""Exercise milestone 2 in Windows WebView2, with native pickers and an actual Downloads file."""
import argparse
import base64
import ctypes
import json
import os
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from ctypes import wintypes
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch

import webview
from PIL import Image

import m2_samples as sample
from window_smoke import FixtureProvider, capture_window, until
from literature_screen import desktop_shell
from literature_screen.litdesk_importer import pdf_identity
from literature_screen.projects import ProjectRegistry, file_digest
from literature_screen.workspace import DesktopWorkspace


class RulesFixture(FixtureProvider):
    def do_POST(self):
        assert self.path == "/v1/chat/completions"
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        assert body["model"] == "规则解析演示模型" and "thinking" not in body
        response = sample.model_response(body)
        self.server.requests.append(body["model"])
        self.reply(200, response)


def fill_native_picker(path):
    """Select the test path only in this process's visible Windows file dialog."""
    import clr
    from System.Runtime.InteropServices import RuntimeEnvironment
    wpf = Path(RuntimeEnvironment.GetRuntimeDirectory()) / "WPF"
    for assembly in ("UIAutomationTypes", "UIAutomationClient"):
        clr.AddReference(str(wpf / (assembly + ".dll")))
    from System import IntPtr
    from System.Runtime.InteropServices import COMException
    from System.Windows.Automation import AutomationElement as Element, ControlType, InvokePattern, PropertyCondition, TreeScope, ValuePattern

    user = ctypes.WinDLL("user32", use_last_error=True)
    user.FindWindowExW.argtypes = [wintypes.HWND, wintypes.HWND, wintypes.LPCWSTR, wintypes.LPCWSTR]
    user.FindWindowExW.restype = wintypes.HWND
    user.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
    user.IsWindowVisible.argtypes = [wintypes.HWND]
    def ours():
        handle = None
        while handle := user.FindWindowExW(None, handle, "#32770", None):
            pid = wintypes.DWORD()
            user.GetWindowThreadProcessId(handle, ctypes.byref(pid))
            if pid.value == os.getpid() and user.IsWindowVisible(handle):
                return handle
    until(ours,"own native file dialog did not appear")
    root = Element.FromHandle(IntPtr(ours()))
    def find_fields():
        try:
            edits = root.FindAll(TreeScope.Descendants,PropertyCondition(Element.ControlTypeProperty,ControlType.Edit))
            buttons = root.FindAll(TreeScope.Descendants,PropertyCondition(Element.AutomationIdProperty,"1"))
            edit = next((x for x in edits if x.Current.ClassName=="Edit" and (
                    x.Current.AutomationId in ("1001","1148") or any(t in x.Current.Name for t in ("文件","File name","Folder:")))),None)
            button = next((x for x in buttons if any(t in x.Current.Name for t in
                          ("打开","保存","选择文件夹","Open","Save","Select Folder"))),None)
            if edit and button:
                return edit,button
        except COMException:
            return None
    fields = []
    def capture_fields():
        pair = find_fields()
        if pair:
            fields.extend(pair)
        return pair

    try:
        until(capture_fields,"file-name control did not appear",12)
    except AssertionError:
        edits = root.FindAll(TreeScope.Descendants,PropertyCondition(Element.ControlTypeProperty,ControlType.Edit))
        controls = root.FindAll(TreeScope.Descendants,PropertyCondition(Element.AutomationIdProperty,"1"))
        raise AssertionError("Picker controls: " + str([(x.Current.Name,x.Current.ClassName,x.Current.AutomationId)
                             for x in [*edits,*controls] if x.Current.ClassName])) from None
    edit,button = fields
    print("Picker edit:",edit.Current.Name,edit.Current.AutomationId,"button:",button.Current.Name,flush=True)
    edit.GetCurrentPattern(ValuePattern.Pattern).SetValue(str(path.resolve()))
    time.sleep(.15)
    if button.GetSupportedPatterns() and InvokePattern.Pattern in button.GetSupportedPatterns():
        button.GetCurrentPattern(InvokePattern.Pattern).Invoke()
    else:
        user.GetDlgItem.argtypes = [wintypes.HWND, ctypes.c_int]
        user.GetDlgItem.restype = wintypes.HWND
        user.PostMessageW.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
        dialog = ours()
        assert dialog and user.PostMessageW(dialog,0x0111,1,user.GetDlgItem(dialog,1))  # WM_COMMAND / IDOK
    until(lambda: not ours(),"native picker did not accept the path")


class Window:
    def __init__(self, window, output):
        self.window, self.output = window,output
        assert window.events.loaded.wait(30) and window.gui.renderer=="edgechromium"
        self.js=window.run_js
        self.wait("typeof window.pywebview?.api?.pick_directory === 'function'")
        self.js("window.m2Errors=[]; window.m2Toasts=[]; new MutationObserver(()=>m2Toasts.push(document.querySelector('#toastStack').innerText)).observe(document.querySelector('#toastStack'),{childList:true}); window.addEventListener('error', e=>m2Errors.push(e.message)); window.addEventListener('unhandledrejection', e=>m2Errors.push(String(e.reason)))")

    def wait(self,expr, seconds=25):
        try:
            until(lambda:self.js(expr),expr,seconds)
        except AssertionError:
            excerpt = self.js("[document.body.innerText.slice(-250), m2Toasts, m2Errors]")
            raise AssertionError(f"{expr}\nVisible: {excerpt}") from None

    def click(self,selector):
        s=json.dumps(selector)
        self.wait(f"Boolean(document.querySelector({s}) && !document.querySelector({s}).disabled)")
        self.js(f"document.querySelector({s}).click()")

    def enter(self,selector,value):
        self.js(f"""(() => {{const e=document.querySelector({json.dumps(selector)});e.value={json.dumps(value)};
            e.dispatchEvent(new Event('input',{{bubbles:true}}));e.dispatchEvent(new Event('change',{{bubbles:true}}));}})()""")

    def capture(self,name):
        self.wait("document.documentElement.scrollWidth === window.innerWidth")
        capture_window(self.window,self.output/name)

    def drop(self,selector,path):
        encoded=base64.b64encode(path.read_bytes()).decode("ascii")
        self.js(f"""(() => {{ const bytes=Uint8Array.from(atob('{encoded}'),c=>c.charCodeAt(0));
         const dt=new DataTransfer();dt.items.add(new File([bytes],{json.dumps(path.name)}));
         document.querySelector({json.dumps(selector)}).dispatchEvent(new DragEvent('drop',{{dataTransfer:dt,bubbles:true,cancelable:true}}));}})()""")


def real(ui, desk, source):
    ui.wait("document.querySelector('.stat-val')?.textContent==='2,483'")
    ui.capture("01_第三批入库.png")
    ui.click('[data-filter=anomaly]')
    ui.wait("document.querySelector('.intake-table')?.textContent.includes('wrong_attachment')")
    ui.capture("02_正文异常.png")
    ui.click("#importLitDeskBtn")
    fill_native_picker(source)
    ui.wait("document.querySelector('.tree-box')?.textContent.includes('1,761')")
    ui.capture("03_交接包预览.png")
    ui.click("#dialogConfirm")
    ui.wait("document.querySelector('#toastStack').textContent.includes('复用 2,483')",90)
    assert ui.js("document.querySelectorAll('.stat-val')[2].textContent")== "880"
    ui.click("[data-view=rules]")
    ui.wait("document.querySelectorAll('[data-edit]').length===16")
    ui.wait("!document.querySelector('#toastStack .toast')")
    ui.capture("04_项目规则.png")
    assert not ui.js("window.m2Errors")
    return {"renderer":ui.window.gui.renderer,"viewport":ui.js("[innerWidth,innerHeight]"),
            "native_folder_picker":True,"gui_repeat_reused":2483,"anomaly_queue_contains":"wrong_attachment",
            "rule_rows":16,"javascript_errors":[]}


def synthetic(ui,desk,tmp,provider):
    ui.wait("!document.getElementById('manageProjects').disabled")
    ui.click("#manageProjects"); ui.click("#newProject")
    ui.enter("#projectName","消化道肿瘤 · 演示")
    ui.click("#dialogConfirm")
    ui.wait("document.querySelector('.stat-val')?.textContent==='0'")
    registry=ProjectRegistry(desk.root)
    ws=registry.workspace(registry.selected())
    ui.click("#manageProjects"); ui.click("#renameProject")
    ui.enter("#projectName","消化道肿瘤 · 真机演示")
    ui.click("#dialogConfirm")
    ui.wait("document.getElementById('projectSelect').selectedOptions[0]?.textContent.includes('真机演示')")
    xlsx=sample.workbook(tmp/"演示清单.xlsx")
    ui.click("#importXlsxBtn")
    fill_native_picker(xlsx)
    ui.wait("document.getElementById('modalTitle')?.textContent==='核对导入清单'")
    ui.click("#dialogConfirm")
    ui.wait("document.querySelector('.stat-val')?.textContent==='1'")
    ui.click('[data-view=rules]')
    ui.wait("document.querySelectorAll('[data-edit]').length===16")
    original=file_digest(ws.project/"rules/active_rules.yaml")
    doc=sample.word(tmp/"课题组规则.docx")
    ui.drop("#ruleDrop",doc)
    ui.click("#dialogConfirm")
    ui.wait("document.querySelector('.diff-item')?.textContent.includes('I01')")
    assert original==file_digest(ws.project/"rules/active_rules.yaml")
    ui.wait("!document.querySelector('#toastStack .toast')")
    ui.capture("05_Word规则差异.png")
    ui.click("#dialogCancel")
    assert original==file_digest(ws.project/"rules/active_rules.yaml")
    md=tmp/"同一份规则.md"
    md.write_text("# 课题组修订\n"+sample.CLAUSE,encoding="utf-8")
    ui.drop("#ruleDrop",md)
    ui.click("#dialogConfirm")
    ui.wait("document.querySelector('.diff-item')?.textContent.includes('I01')")
    ui.click("#dialogConfirm")
    ui.wait("document.querySelector('[data-edit=I01]')?.textContent.includes('确诊消化道')")
    assert original!=file_digest(ws.project/"rules/active_rules.yaml") and len(provider.requests)==2
    ui.click("#exportYamlBtn")
    exported=tmp/"规则分享.yaml"
    fill_native_picker(exported)
    until(exported.is_file,"YAML not saved")
    assert file_digest(exported)==file_digest(ws.project/"rules/active_rules.yaml")
    ui.click("#tplLung")
    ui.wait("document.querySelector('.diff-item')?.textContent.includes('I01')")
    ui.click("#dialogConfirm")
    ui.wait("document.querySelector('[data-edit=I01]')?.textContent.includes('肺癌')")
    ui.click("#importYamlBtn"); fill_native_picker(exported)
    ui.wait("document.querySelector('.diff-item')?.textContent.includes('I01')")
    ui.click("#dialogConfirm")
    ui.wait("document.querySelector('[data-edit=I01]')?.textContent.includes('确诊消化道')")
    ui.click('[data-edit=X11]')
    ui.enter("#clauseText","演示条款调整，仅在核对后生效。")
    ui.click("#dialogConfirm")
    ui.wait("document.querySelector('.diff-item')?.textContent.includes('X11')")
    ui.click("#dialogConfirm")
    ui.wait("document.querySelector('[data-edit=X11]')?.textContent.includes('演示条款调整')")
    ui.click('[data-view=intake]')
    ui.wait("document.querySelector('.stat-val')?.textContent==='1'")
    assert ui.js("!document.querySelector('#bgTaskText') && !document.querySelector('#scansciBtn')")
    downloads=Path.home()/"Downloads"
    name="LS-验收-"+uuid.uuid4().hex[:12]
    partial=downloads/(name+".pdf.part")
    captured=downloads/(name+".pdf")
    assert downloads.is_dir() and not partial.exists() and not captured.exists()
    try:
        ui.wait("!document.querySelector('#toastStack .toast')")
        sample.pdf(partial)
        time.sleep(1.2)
        assert not ui.js("document.querySelector('.capture-card')?.innerText.includes('"+name+"')")
        partial.rename(captured)
        ui.wait("document.querySelector('.capture-card')?.textContent.includes('"+name+"')")
        assert not ws.records()[0]["pdf_sha256"]
        ui.capture("06_Downloads捕获.png")
        ui.click(".capture-card [data-act=body]")
        ui.wait("document.querySelectorAll('.stat-val')[1]?.textContent==='1'")
        assert ws.records()[0]["pdf_sha256"]==file_digest(captured)
    finally:
        for file in (partial,captured):
            if file.resolve().parent==downloads.resolve() and file.name.startswith(name):
                file.unlink(missing_ok=True)
    pdf_folder = tmp / "正文 PDF"
    pdf_folder.mkdir()
    sha = ws.records()[0]["pdf_sha256"]
    same = pdf_folder / "01-已入库.pdf"
    same.write_bytes((ws.project / "library/objects" / (sha + ".pdf")).read_bytes())
    invalid = pdf_folder / "02-损坏.pdf"
    invalid.write_bytes(b"invalid PDF")
    sample.pdf(pdf_folder / "03-sample-1.pdf", "Sediment deposits along a volcanic ridge", "10.1234/unrelated")
    release = threading.Event()
    inspect = pdf_identity.inspect_pdf

    def hold_pdf(path, config):
        if path == invalid:
            assert release.wait(25), "PDF import progress did not appear"
        return inspect(path, config)

    with patch.object(pdf_identity, "inspect_pdf", hold_pdf):
        try:
            ui.click("#pdfFolderBtn")
            fill_native_picker(pdf_folder)
            ui.wait("document.querySelector('#pdfImportStatus')?.textContent.includes('1 / 3')")
            ui.wait("document.querySelector('#pdfFolderBtn')?.disabled")
        finally:
            release.set()
        ui.wait("document.querySelector('#pdfImportStatus')?.textContent.includes('未导入 1 份')")
        ui.click("#pdfImportResult")
        ui.wait("document.querySelector('.modal-body')?.textContent.includes('文件内容不是 PDF')")
        ui.wait("document.querySelector('[data-pdf-record=sample-1]')?.textContent.includes('核对候选文献')")
        ui.click("[data-pdf-record=sample-1]")
        ui.wait("document.querySelector('[data-view=screen]')?.getAttribute('aria-current') === 'page'")
        ui.click("[data-view=intake]")
    assert ws.records()[0]["pdf_sha256"] == sha
    ui.click("#dropPdfBtn")
    fill_native_picker(same)
    ui.wait("document.querySelector('#pdfImportStatus')?.textContent.includes('已处理 1 份 PDF · 已存在 1 份')")

    ui.click("#manageProjects");ui.click("#newProject")
    ui.enter("#projectName","独立空批次");ui.click("#dialogConfirm")
    ui.wait("document.querySelector('.stat-val')?.textContent==='0'")
    second=registry.selected()
    ui.enter("#projectSelect",ws.project_id)
    ui.wait("document.querySelector('.stat-val')?.textContent==='1'")
    ui.enter("#projectSelect",second)
    ui.wait("document.querySelector('.stat-val')?.textContent==='0'")
    ui.click("#manageProjects");ui.click("#deleteProject");ui.click("#dialogConfirm")
    ui.enter("#confirmName","错误名称");ui.click("#dialogConfirm")
    ui.wait("document.querySelector('#modalError')?.textContent.includes('全名')")
    ui.enter("#confirmName","独立空批次");ui.click("#dialogConfirm")
    ui.wait("document.querySelector('.stat-val')?.textContent==='1'")
    assert len(registry.list())==1 and not ui.js("window.m2Errors")
    return {"renderer":ui.window.gui.renderer,"viewport":ui.js("[innerWidth,innerHeight]"),
            "project_create_rename_switch_delete":True,"excel_native_picker":True,"body_sha256":ws.records()[0]["pdf_sha256"],
            "word_md_parse_http_calls":len(provider.requests),"provider":"loopback OpenAI-compatible fixture",
            "word_cancel_unchanged":True,"md_confirm_changed":True,"yaml_native_export_import":True,"manual_edit":"X11",
            "native_pdf_folder_progress_and_results":True,"native_pdf_file_reused":True,
            "downloads_folder":str(downloads),"capture_unchanged_until_click":True,"captured_test_file_removed":True,
            "javascript_errors":[]}


def run(args,temp):
    errors=[]
    with ThreadingHTTPServer(("127.0.0.1",0), RulesFixture) as provider:
        provider.requests=[]
        thread=threading.Thread(target=provider.serve_forever,daemon=True)
        thread.start()
        desk=DesktopWorkspace(temp/"profile/pointer.json")
        if args.phase=="actual":
            desk.onboard({"workspace_dir":str(args.workspace.resolve())})
        else:
            desk.onboard({"workspace_dir":str(temp/"space"), "provider":"custom","model":"规则解析演示模型",
                          "base_url":f"http://127.0.0.1:{provider.server_port}/v1"})
        start=webview.start
        pick_directory=desktop_shell.NativeBridge.pick_directory
        def observed_directory(bridge):
            result=pick_directory(bridge)
            print("Native folder:",result,flush=True)
            return result
        def observe():
            window=webview.windows[0]
            try:
                ui=Window(window,args.output)
                result=real(ui,desk,args.source) if args.phase=="actual" else synthetic(ui,desk,temp,provider)
                (args.output/(args.phase+".json")).write_text(json.dumps(result,ensure_ascii=False,indent=2),"utf-8")
            except Exception as exc:
                errors.append(exc)
            finally:
                window.destroy()
        try:
            with patch.multiple(desktop_shell,APP_NAME="LS-M2-"+temp.name,WINDOW_TITLE="Literature-Screen · 里程碑 2 真机演示",
                                DesktopWorkspace=lambda:desk), patch.object(desktop_shell.NativeBridge,"pick_directory",observed_directory), patch.object(webview,"start",lambda **kw:start(observe,**kw)):
                desktop_shell.main(["--dev"])
        finally:
            provider.shutdown()
            thread.join()
    if errors: raise errors[0]


def main():
    parser=argparse.ArgumentParser()
    for name in ("workspace","source","output"):
        parser.add_argument(name,type=Path)
    parser.add_argument("--phase",choices=("actual","synthetic"))
    args=parser.parse_args()
    args.workspace,args.source,args.output=(p.resolve() for p in (args.workspace,args.source,args.output))
    args.output.mkdir(parents=True,exist_ok=True)
    if args.phase:
        with tempfile.TemporaryDirectory(prefix="LS-m2-") as tmp:
            run(args,Path(tmp))
    else:
        for phase in ("actual","synthetic"):
            subprocess.run([sys.executable,__file__,str(args.workspace),str(args.source),str(args.output),"--phase",phase],
                           check=True,timeout=220)
        frames=[]
        for path in sorted(args.output.glob("[0-9][0-9]_*.png")):
            with Image.open(path) as img:
                frame=img.convert("RGB")
                frame.thumbnail((1200,860),Image.Resampling.LANCZOS)
                frames.append(frame)
        frames[0].save(args.output/"里程碑2真机演示.gif",save_all=True,append_images=frames[1:],
                       duration=[3200]*len(frames),loop=0,optimize=True)


if __name__=="__main__":
    main()
