"""Real WebView2 adjudication acceptance. All decisions and model calls use synthetic records."""
import argparse
import json
import math
import shutil
import statistics
import subprocess
import sys
import tempfile
import threading
import time
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch

import webview
from PIL import Image
from deepseek_screening.common import read, write
from literature_screen import body_health, desktop_shell, litdesk_importer
from literature_screen.projects import ProjectRegistry, file_digest
from literature_screen.workspace import DesktopWorkspace
from project_window_smoke import Window, FixtureProvider
from window_smoke import until
import review_samples as sample


class ScreeningFixture(FixtureProvider):
    def do_POST(self):
        assert self.path == "/v1/chat/completions"
        request = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        assert request["model"] == "本地验收模型"
        self.server.calls += 1
        bad = self.server.fail_next > 0
        if bad:
            self.server.fail_next -= 1
        self.reply(200, sample.completion(request, bad=bad))


class ReviewWindow(Window):
    def wait(self, expr, seconds=25):
        # WebView2 serializes a DOM node as an empty object across its Python bridge.
        super().wait(f"Boolean({expr})", seconds)


def press(ui, key, ctrl=False):
    """Deliver trusted Chromium keyboard input targeted at this specific WebView2."""
    from System import Func, Object
    control = ui.window.native.browser.webview
    name,vkey = {"1":("Digit1",49),"2":("Digit2",50),"3":("Digit3",51),"j":("KeyJ",74),"k":("KeyK",75),
                 "c":("KeyC",67),
                 " ":("Space",32),"p":("KeyP",80),"ArrowDown":("ArrowDown",40),"ArrowUp":("ArrowUp",38),
                 "z":("KeyZ",90),"Enter":("Enter",13),"Escape":("Escape",27)}[key]
    for kind in ("keyDown","keyUp"):
        payload = json.dumps({"type":kind,"key":key,"code":name,"windowsVirtualKeyCode":vkey,"modifiers":2 if ctrl else 0})
        task = control.Invoke(Func[Object](lambda: control.CoreWebView2.CallDevToolsProtocolMethodAsync(
            "Input.dispatchKeyEvent",payload)))
        task.GetAwaiter().GetResult()


def reader_ready(ui, page=1):
    ui.wait(f"document.querySelector('.physical-page')?.dataset.page === '{page}' && document.querySelector('.physical-page').naturalWidth > 0")


def actual(ui, ws):
    index = file_digest(ws.index_path)
    logs = {p.relative_to(ws.project).as_posix():file_digest(p) for p in (ws.project/"screening/decisions").rglob("*.json")}
    rows = ws.records()
    assert len(rows)==2483
    ui.click("[data-view=screen]")
    ui.click("#queueChips [data-filter=all]")
    ui.wait("document.querySelector('#reviewCount')?.textContent.includes('2,483') && document.querySelector('.q-item')")
    # Scroll top-to-bottom in native animation frames, waiting for the requested row to enter the DOM.
    ui.js("""window.scrollStats=null; (async () => {
      const queue=document.querySelector('#reviewQueue'), canvas=document.querySelector('#queueCanvas');
      const durations=[], frame=()=>new Promise(resolve=>requestAnimationFrame(resolve));
      let peak=0;
      for(let i=0;i<=40;i++){
        const offset=Math.round((queue.scrollHeight-queue.clientHeight)*i/40);
        const started=performance.now();
        queue.scrollTop=offset;
        const wanted=Math.floor(queue.scrollTop/84);
        await frame();
        for(let n=0; !canvas.querySelector('[data-index="'+wanted+'"]'); n++){
          if(n>180) throw Error('队列滚动超时 '+wanted);
          await frame();
        }
        await frame();
        durations.push(performance.now()-started);
        peak=Math.max(peak,canvas.children.length);
      }
      window.scrollStats={durations,peak,lastVisible:canvas.lastElementChild.dataset.index};
    })().catch(e=>window.scrollStats={error:String(e)})""")
    ui.wait("window.scrollStats!==null",60)
    stats = ui.js("window.scrollStats")
    assert "error" not in stats and int(stats["lastVisible"])==2482 and stats["peak"]<30,stats
    ui.capture("01_真实队列末页.png")
    pos = next(i for i in range(len(rows)-1) if rows[i]["body_status"]=="ready" and rows[i+1]["body_status"]=="ready")
    sid = rows[pos]["source_id"]
    ui.js(f"document.querySelector('#reviewQueue').scrollTop={pos*84}")
    ui.click('[data-sid="'+sid+'"]')
    ui.wait(f"document.querySelector('.physical-page')?.dataset.sourceId==='{sid}'")
    reader_ready(ui)
    ui.wait("document.querySelectorAll('.rule-cell').length===16")
    ui.capture("02_第三批真实PDF.png")
    ui.click("#pgNext")
    reader_ready(ui,2)
    next_page = ws.project/"screening/cache/render"/rows[pos+1]["pdf_sha256"]/"p1_1.25.png"
    until(next_page.is_file,"next physical page prefetch",15)
    full = ui.window.width, ui.window.height
    ui.window.resize(820,640)
    ui.wait("innerWidth <= 1000 && document.querySelector('#btnPending').getBoundingClientRect().right <= innerWidth")
    ui.click("#toggleQueueBtn")
    ui.wait("getComputedStyle(document.querySelector('.queue-pane')).visibility === 'visible'")
    narrow = ui.js("[innerWidth,innerHeight]")
    ui.click("#toggleQueueBtn")
    ui.wait("getComputedStyle(document.querySelector('.queue-pane')).visibility === 'hidden'")
    ui.window.resize(*full)
    ui.wait("innerWidth > 1000")
    assert file_digest(ws.index_path)==index and logs=={p.relative_to(ws.project).as_posix():file_digest(p)
        for p in (ws.project/"screening/decisions").rglob("*.json")}
    result = {"renderer":ui.window.gui.renderer, "viewport":ui.js("[innerWidth,innerHeight]"), "records":2483,
              "scroll_positions":len(stats["durations"]), "peak_row_nodes":stats["peak"], "last_index":int(stats["lastVisible"]),
              "scroll_to_paint_median_ms":round(statistics.median(stats["durations"]),2),
              "scroll_to_paint_p95_ms":round(sorted(stats["durations"])[math.ceil(.95*len(stats["durations"]))-1],2),
              "scroll_to_paint_max_ms":round(max(stats["durations"]),2),"physical_pdf_pages_checked":[1,2],
              "source_id":sid,"next_source_id":rows[pos+1]["source_id"],"next_page_pre_rendered":True,
              "compact_viewport":narrow,"compact_queue_toggle":True,
              "index_sha256":index,"decision_files_before_after":len(logs),"javascript_errors":ui.js("m2Errors")}
    assert not result["javascript_errors"]
    write(ws.directory("outputs/里程碑3队列验证")/"真机虚拟队列.json",result,immutable=False)
    return result


def synthetic(ui, ws, temp, provider):
    ui.click("[data-view=screen]")
    ui.click("#queueChips [data-filter=all]")
    ui.wait("document.querySelector('[data-filter=all] .queue-chip-count').textContent==='4'")
    reader_ready(ui)
    ui.click("#aiBatchBtn")
    ui.wait("document.querySelector('#aiLimit')?.value==='100'")
    ui.enter("#aiLimit","2")
    ui.enter("#aiBudget","2")
    ui.capture("03_AI双限.png")
    ui.click("#dialogConfirm")
    ui.wait("document.querySelector('#aiRunInfo')?.textContent.includes('达到篇数上限') && document.querySelector('.quote-card[data-quote]')")
    ui.click('[data-quote="0"]')
    reader_ready(ui,2)
    ui.wait("document.querySelector('.reader-quote mark')?.textContent === " + json.dumps(sample.QUOTE))
    ui.capture("04_引文跳页高亮.png")
    ui.js("document.activeElement.blur()")
    press(ui,"1")
    ui.wait("document.querySelector('.q-item.selected')?.dataset.sid==='demo-2' && !document.querySelector('#decisionDock').hidden")
    press(ui,"2")
    ui.wait("document.querySelector('[data-tag=X02]')?.classList.contains('selected')")
    ui.capture("05_排除标签与回填.png")
    press(ui,"Enter")
    ui.wait("document.querySelector('.q-item.selected')?.dataset.sid==='demo-3' && !document.querySelector('#decisionDock').hidden")
    press(ui,"z",True)
    ui.wait("document.querySelector('.q-item.selected')?.dataset.sid==='demo-2' && !document.querySelector('#decisionDock').hidden")
    press(ui,"2")
    ui.wait("document.querySelector('#excludePopover')")
    press(ui,"Escape")
    ui.wait("!document.querySelector('#excludePopover')")
    press(ui,"j")
    ui.wait("document.querySelector('.q-item.selected')?.dataset.sid==='demo-3' && !document.querySelector('#decisionDock').hidden")
    press(ui,"k")
    ui.wait("document.querySelector('.q-item.selected')?.dataset.sid==='demo-2' && !document.querySelector('#decisionDock').hidden")
    ui.enter("#noteInput","演示项目人工待核")
    ui.click("#syncNoteChk")
    ui.js("document.activeElement.blur()")
    press(ui,"3")
    ui.wait("document.querySelector('.q-item.selected')?.dataset.sid==='demo-3' && !document.querySelector('#decisionDock').hidden")
    ui.click("#aiBatchBtn")
    ui.enter("#aiBudget","0.000001")
    ui.click("#dialogConfirm")
    ui.wait("document.querySelector('#aiRunInfo')?.textContent.includes('超过预算')")
    ui.click("#aiRunInfo")
    ui.wait("document.querySelector('#modalTitle')?.textContent==='AI 批量初筛'")
    ui.capture("06_预算停机.png")
    ui.click("#dialogCancel")
    # Show the durable history after a genuine browser refresh/rebootstrap.
    errors_before_reload = ui.js("m2Errors")
    ui.js("location.reload()")
    ui.wait("document.querySelector('[data-view=intake].active')")
    ui.click("[data-view=screen]")
    ui.click('#queueChips [data-filter=manual_pending]')
    ui.wait("document.querySelector('#noteInput')?.value==='演示项目人工待核'")
    ui.click('#decisionHistory summary')
    ui.capture("07_重开后裁决历史.png")
    reopened = ProjectRegistry(ws.project.parent.parent).workspace(ws.project_id)
    first, second = (reopened.review.detail(f"demo-{i}") for i in (1,2))
    actions = [(e["action"],e["after"]["state"]) for e in reversed(second["history"])]
    assert first["current"]["state"]=="include" and actions==[("decide","exclude"),("undo","unreviewed"),("decide","pending")]
    assert second["current"]["sync_note"] and second["current"]["note"]=="演示项目人工待核"
    assert provider.calls==2
    ui.click('#queueChips [data-filter=all]')
    ui.click('[data-sid="demo-4"]')
    font_confirm = f'[data-body-issue="{body_health.FONT}"][data-body-key="C"]'
    ui.wait("document.querySelector(" + json.dumps(font_confirm) + ")")
    ui.js("""window.bodyHealthPosts = 0;
      const fetchRequest = window.fetch.bind(window);
      window.fetch = (path, options) => {
        if (path.endsWith('/body-health') && options?.method === 'POST') ++bodyHealthPosts;
        return fetchRequest(path, options);
      };
      document.querySelector('#noteInput').focus();""")
    press(ui,"c")
    assert ui.js("bodyHealthPosts") == 0
    ui.js("document.activeElement.blur()")
    press(ui,"c")
    ui.wait("document.querySelector('#evidence').textContent.includes('正文已复核，可用于 AI 初筛')")
    assert ui.js("bodyHealthPosts") == 1
    fourth = reopened.review.detail("demo-4")
    confirmations = [event for event in fourth["body_health"]["history"] if event["action"]=="confirm"]
    assert len(confirmations)==1 and confirmations[0]["issues"]==[body_health.FONT]
    assert fourth["body_health"]["ai_eligible"]
    result={"renderer":ui.window.gui.renderer, "model_endpoint":"localhost fixture", "model_requests":provider.calls,
            "pdf_highlight_page":2, "preselected_tags":["X02"],"keys":["1","2","Enter","Ctrl+Z","2","Esc","J","K","3"],
            "persisted_states":[first["current"],second["current"]],"second_record_history":actions,
            "budget_stop":read(ws.project/"screening/ai-run.json"),"project_id":ws.project_id,
            "project_folder":ws.project.name,"reload_verified":True,"javascript_errors":errors_before_reload + ui.js("window.m2Errors || []")}
    result["font_review_single_key"] = {"key":"C","requests":1,"saved_confirmation":confirmations[0]["issues"][0]}
    assert not result["javascript_errors"]
    write(ws.directory("outputs/里程碑3验收")/"真机裁决回执.json",result,immutable=False)
    return result


def retry_queue(ui, ws, provider):
    ui.click("[data-view=screen]")
    option = "#aiScope option[value=retry_ai]"
    chip = "#queueChips [data-filter=retry_ai] .queue-chip-count"
    ui.wait(f"document.querySelector('{chip}')?.textContent === '0'")
    ui.click("#aiBatchBtn")
    ui.wait(f"document.querySelector('{option}')?.disabled")
    provider.fail_next = 2
    ui.enter("#aiLimit", "2")
    ui.enter("#aiBudget", "2")
    ui.click("#dialogConfirm")
    ui.wait(f"document.querySelector('{chip}')?.textContent === '2'")
    ui.click("#aiBatchBtn")
    ui.wait(f"document.querySelector('{option}')?.textContent.includes('2 篇')")
    ui.enter("#aiScope", "retry_ai")
    ui.wait("document.querySelector('#aiLimit')?.value === '2' && document.querySelector('#dialogConfirm')?.textContent === '开始重跑'")
    ui.enter("#aiBudget", "2")
    ui.click("#dialogConfirm")
    ui.wait(f"document.querySelector('{chip}')?.textContent === '0'")
    job = read(ws.project / "screening/ai-run.json")
    assert job["success"] == job["target"] == 2 and provider.calls == 4
    assert not ui.js("window.m2Errors")
    return {"renderer": ui.window.gui.renderer, "model_requests": provider.calls, "retried": job["success"]}


def run(args, temp):
    errors=[]
    with ThreadingHTTPServer(("127.0.0.1",0),ScreeningFixture) as provider:
        provider.calls=0
        provider.fail_next=0
        server = threading.Thread(target=provider.serve_forever,daemon=True)
        server.start()
        desk = DesktopWorkspace(temp/"profile/pointer.json")
        if args.phase=="actual":
            desk.onboard({"workspace_dir":str(args.workspace)})
            reg=ProjectRegistry(desk.root)
            ws=reg.workspace(args.project)
            assert reg.selected()==args.project
        else:
            desk.onboard({"workspace_dir":str(temp/"demo"),"provider":"custom","model":"本地验收模型",
                          "base_url":f"http://127.0.0.1:{provider.server_port}/v1","input_rate":2,"output_rate":8})
            reg=ProjectRegistry(desk.root)
            ws=reg.workspace(reg.create("里程碑3裁决演示","multi-rct-v1")["project_id"])
            sample.populate(ws,ws.directory("inputs/演示原件"))
            if args.phase == "synthetic":
                row = ws.review.base("demo-4")
                encoding = sample.make_pdf(temp/"encoding.pdf",row["title"],row["doi"],"Proportion was /H1234 12.")
                litdesk_importer.import_pdfs(ws,[encoding],"demo-4")
        start = webview.start
        def observe():
            window=webview.windows[0]
            try:
                ui=ReviewWindow(window,args.output)
                if args.phase == "retry-queue":
                    result = retry_queue(ui, ws, provider)
                else:
                    result=actual(ui,ws) if args.phase=="actual" else synthetic(ui,ws,temp,provider)
                write(args.output/(args.phase+".json"),result,immutable=False)
            except Exception as exc:
                errors.append(exc)
            finally:
                window.destroy()
        try:
            with patch.multiple(desktop_shell,APP_NAME="LS-M3-"+temp.name, WINDOW_TITLE="Literature-Screen · 里程碑 3 真机演示",
                    DesktopWorkspace=lambda:desk),patch.object(webview,"start",lambda **kw:start(observe,**kw)):
                desktop_shell.main(["--dev"])
        finally:
            provider.shutdown()
            server.join()
        if errors:
            raise errors[0]
        if args.phase=="synthetic":
            retained=args.output.parent/"演示工作区/projects"/ws.project.name
            retained.parent.mkdir(parents=True,exist_ok=True)
            shutil.copytree(ws.project,retained)
            ProjectRegistry(retained.parent.parent).select(ws.project_id)


def main():
    parser=argparse.ArgumentParser()
    parser.add_argument("workspace",type=Path)
    parser.add_argument("project")
    parser.add_argument("output",type=Path)
    parser.add_argument("--phase",choices=("actual","synthetic","retry-queue"))
    args=parser.parse_args()
    args.workspace=args.workspace.resolve()
    args.output=args.output.resolve()
    args.output.mkdir(parents=True,exist_ok=True)
    if args.phase:
        with tempfile.TemporaryDirectory(prefix="LS-m3-") as temp:
            run(args,Path(temp))
    else:
        for phase in ("actual","synthetic","retry-queue"):
            subprocess.run([sys.executable,__file__,str(args.workspace),args.project,str(args.output),"--phase",phase],
                           check=True,timeout=220)
        frames=[]
        for path in sorted(args.output.glob("[0-9][0-9]_*.png")):
            with Image.open(path) as img:
                frame=img.convert("RGB")
                frame.thumbnail((1200,860),Image.Resampling.LANCZOS)
                frames.append(frame)
        assert len(frames)==7
        frames[0].save(args.output/"里程碑3真机演示.gif",save_all=True,append_images=frames[1:],
                       duration=3100,loop=0,optimize=True)


if __name__=="__main__":
    main()
