"""Exercise the actual Windows shell, measured controls, attachment capture and classification."""
import argparse
import json
import tempfile
import threading
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch

import webview
from deepseek_screening.common import write
from literature_screen import desktop_shell
from literature_screen.projects import ProjectRegistry
from literature_screen.workspace import DesktopWorkspace
from project_window_smoke import FixtureProvider
from review_window_smoke import ReviewWindow, press, reader_ready
import review_samples
import supplement_samples as samples


class Provider(FixtureProvider):
    def do_POST(self):
        request = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        self.server.calls += 1
        self.reply(200, samples.model_response(request))


def exercise(ui, downloads, project, output, opened):
    ui.wait("document.querySelector('.stat-val')?.textContent==='4'")
    size = ui.js("[innerWidth,innerHeight]")
    if size != [1306,823]:
        ui.window.resize(ui.window.width+1306-size[0], ui.window.height+823-size[1])
        ui.wait("innerWidth===1306 && innerHeight===823")
    ui.click('[data-view=supplements]')
    ui.wait("document.querySelectorAll('#suppQueue .q-item').length===1")
    ui.click('#stepDetectBtn')
    ui.wait("document.querySelector('#existenceCard')?.innerText.includes('检出附件线索')")
    assert ui.js("document.querySelectorAll('#existenceCard .channel-card').length") == 3
    assert ui.js("!document.querySelector('#suppAddFileBtn') && [...document.querySelectorAll('#suppInventory [data-fill]')].every(b=>b.textContent==='补传此项')")
    ui.capture("03_四步协同与三路核查.png")
    ui.click('[data-out=publisher]')
    assert opened.wait(8), "publisher link was not opened after arming Downloads"
    (downloads/"下载捕获_补充结果.csv").write_text(samples.RESULT+" Additional data.",encoding="utf-8")
    ui.wait("document.querySelector('.capture-card')")
    ui.click('[data-view=screen]')
    reader_ready(ui)
    ui.js("document.activeElement.blur()")
    press(ui,"2")
    ui.wait("document.querySelectorAll('#excludePopover .reason-tag').length===16")
    ui.click('[data-tag=X02]')
    ui.js("document.querySelector('#excludePopover .tag-grid').scrollTop=10000")
    ui.wait("document.querySelector('#excludePopover .tag-grid').scrollTop>0")
    geometry = ui.js("""(() => {
      const rect = s => { const r=document.querySelector(s).getBoundingClientRect();
        return {x:r.x,y:r.y,w:r.width,h:r.height,right:r.right,bottom:r.bottom}; };
      const visible = s => { const e=document.querySelector(s), r=rect(s);
        return e.contains(document.elementFromPoint(r.x+r.w/2,r.y+r.h/2)) && r.y>=0 && r.bottom<=innerHeight; };
      const c=rect('.capture-card'), dock=rect('#decisionDock'), t=document.querySelector('#excludePopover .tag-grid');
      return {viewport:[innerWidth,innerHeight],capture:c,dock,popover:rect('#excludePopover'),
        tag_height:t.clientHeight,tag_content_height:t.scrollHeight,tag_scroll:t.scrollTop,
        centered:Math.abs(c.x+c.w/2-innerWidth/2)<2,disjoint:c.right<dock.x,
        visible:Object.fromEntries(['#excludePreview','#confirmExcludeBtn','#cancelExcludeBtn','#btnInclude',
          '#btnExclude','#btnPending','#noteInput','#excludePopover strong'].map(s=>[s,visible(s)]))};
    })()""")
    assert geometry["centered"] and geometry["disjoint"] and all(geometry["visible"].values()), geometry
    assert geometry["tag_height"]<=210 and geometry["tag_content_height"]>geometry["tag_height"]
    ui.capture("01_排除浮层与捕获卡.png")
    press(ui,"Escape")
    ui.wait("!document.querySelector('#excludePopover')")
    ui.capture("02_底部居中与裁决区.png")
    ui.click('.capture-card [data-act=supplement]')
    ui.wait("!document.querySelector('.capture-card')")
    ui.click('[data-view=supplements]')
    ui.wait("document.querySelector('#suppInventory')?.innerText.includes('下载捕获_补充结果.csv')")
    ui.click('#stepFetchBtn')
    ui.wait("document.querySelector('#suppJob')?.innerText.includes('自动抓取 1/1 · 完成') && document.querySelectorAll('#suppInventory [data-review]').length===3")
    ui.click('#stepAiBtn')
    ui.enter('#suppLimit','1')
    ui.enter('#suppBudget','1')
    ui.capture("04_附件内容判读双上限.png")
    ui.click('#dialogConfirm')
    ui.wait("document.querySelector('#suppJob')?.innerText.includes('达到份数上限')")
    ui.click('#stepAiBtn')
    ui.enter('#suppBudget','0.000001')
    ui.click('#dialogConfirm')
    ui.wait("document.querySelector('#suppJob')?.innerText.includes('人民币预算上限')")
    ui.click('#stepAiBtn')
    ui.enter('#suppBudget','2')
    ui.click('#dialogConfirm')
    ui.wait("document.querySelector('#suppInventory')?.innerText.includes('跳过 · 非结果')")
    ui.wait("!document.querySelector('#toastStack .toast')")
    ui.js("document.querySelector('#suppDetail').scrollTop=100000")
    ui.capture("05_归档与判读结果.png")
    ui.click('#suppPending')
    ui.wait("document.querySelectorAll('#suppQueue .q-item').length===2")
    ui.click('#suppQueue [data-sid=demo-2]')
    ui.wait("document.querySelector('#suppDetail h2')?.innerText.endsWith('cohort 2')")
    ui.click('#suppRedetectBtn')
    ui.wait("document.querySelector('#existenceCard')?.innerText.includes('附件待核实')")
    assert ui.js("document.querySelector('#suppAddFileBtn') && !document.querySelector('#suppInventory [data-missing]')")
    assert ui.js("document.querySelector('#stepManualFilterBtn').disabled && document.querySelector('#suppDoneBtn').disabled")
    ui.capture("06_附件待核实与单一上传入口.png")
    assert not ui.js("m2Errors"), ui.js("m2Errors")
    return {"project":project, "renderer":ui.window.gui.renderer, "geometry":geometry,
            "screenshots":sorted(p.name for p in output.glob("*.png")), "javascript_errors":ui.js("m2Errors")}


def main(output):
    output.mkdir(parents=True,exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="LS-m4-") as tmp, ThreadingHTTPServer(("127.0.0.1",0),Provider) as server:
        root=Path(tmp)
        downloads=root/"Downloads"
        downloads.mkdir()
        server.calls=0
        thread=threading.Thread(target=server.serve_forever,daemon=True)
        thread.start()
        desk=DesktopWorkspace(root/"profile/pointer.json")
        desk.onboard({"workspace_dir":str(root/"work"),"provider":"custom","model":"本机附件验收",
                      "base_url":f"http://127.0.0.1:{server.server_port}/v1","input_rate":2,"output_rate":8})
        desk.save({"downloads_dir":str(downloads),"downloads_watch":False})
        reg=ProjectRegistry(desk.root)
        ws=reg.workspace(reg.create("补充材料闭环验收","multi-rct-v1")["project_id"])
        review_samples.populate(ws,root/"inputs")
        for i,state in enumerate(("include","pending","exclude"),1):
            ws.review.decision(f"demo-{i}",{"state":state,"exclude_tags":["X02"] if state=="exclude" else []})
        errors=[]
        opened=threading.Event()
        start=webview.start
        def observer():
            win=webview.windows[0]
            try:
                result=exercise(ReviewWindow(win,output), downloads, ws.project_id, output, opened)
                result["model_requests"]=server.calls
                assert server.calls==3
                write(output/"窗口回执.json",result,immutable=False)
            except Exception as error:
                errors.append(error)
            finally:
                win.destroy()
        try:
            with samples.archives_online(), patch.multiple(desktop_shell,APP_NAME="LS-M4-"+root.name,DesktopWorkspace=lambda:desk), \
                 patch.object(desktop_shell.webbrowser,"open",side_effect=lambda *a,**k: opened.set() or True), \
                 patch.object(webview,"start",lambda **kwargs:start(observer,**kwargs)):
                desktop_shell.main(["--dev"])
        finally:
            server.shutdown()
            thread.join()
        if errors:
            raise errors[0]


if __name__=="__main__":
    parser=argparse.ArgumentParser()
    parser.add_argument("output",type=Path)
    main(parser.parse_args().output.resolve())

