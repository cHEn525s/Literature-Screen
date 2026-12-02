"""Run the external intake and review workflow in a disposable WebView2 project."""
import argparse
import json
import tempfile
import threading
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch

from PIL import Image, ImageDraw
import webview

import handoff_samples
import review_samples
import supplement_samples as samples
from deepseek_screening.common import write
from literature_screen import desktop_shell
from literature_screen.projects import ProjectRegistry
from literature_screen.supplement_store import classify_file, dossier, receive, save
from literature_screen.workspace import DesktopWorkspace
from project_window_smoke import FixtureProvider
from review_window_smoke import ReviewWindow, press


class Provider(FixtureProvider):
    def do_POST(self):
        request = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        self.server.calls += 1
        self.reply(200, samples.model_response(request))


def seed(ws, root):
    review_samples.populate(ws, root/"inputs")
    index = ws.index()
    index["records"][2]["doi"] = handoff_samples.DOI
    write(ws.index_path, index, immutable=False)
    for i in range(1,5):
        ws.review.decision(f"demo-{i}", {"state":"include" if i<4 else "pending"})

    image = Image.new("RGB",(2200,1100),"white")
    with image:
        plot = ImageDraw.Draw(image)
        plot.line([(190,120),(190,900),(1960,900)], fill="#23354f", width=6)
        for x,y,w,h in [(420,430,230,470),(830,290,230,610),(1240,540,230,360)]:
            plot.rectangle((x,y,x+w,y+h),fill="#1b5c7c")
        plot.text((190,70),"Fixture: Figure S2, measured response by group",fill="black",font_size=32)
        image.save(root/"article-S2-raw.png")
        image.save(root/"second-article.tif")
    pdf = review_samples.make_pdf(root/"outcome-layout.pdf","Synthetic trial layout", "10.1234/fixture", samples.RESULT)
    table = root/"original-table-S1.csv"
    table.write_text(samples.RESULT,"utf8")
    docs = [("demo-1",root/"article-S2-raw.png","unclear"), ("demo-1",pdf,None),
            ("demo-1",table,"mixed"), ("demo-2",root/"second-article.tif","unclear")]
    ids = []
    for sid, path, kind in docs:
        receive(ws,sid,path,"外部交接演示")
        item = dossier(ws,sid)["files"][-1]
        ids.append(item["sha256"])
        if kind:
            chunks = [{"classification":"mixed","classification_quote_spans":[{"quote":samples.RESULT}]}] if kind=="mixed" else []
            classify_file(ws,sid,item["sha256"],{
                "classification":kind,"classification_origin":"automatic","rules_sha256":ws.info()["rules_sha256"],
                "classification_evidence":"校验待核：引文需核对\n报告各组的观测结果，需核对图中分层。\nword/document.xml: 技术位置",
                "chunks":chunks})
    data = dossier(ws,"demo-1")
    data["references"] = [{"key":"fig","name":"figure-s2","label":"Figure S2 · 分组观测结果"},
                          {"key":"open","name":"额外图注.docx"}]
    data["resolutions"] = {"fig":{"hashes":[ids[0]]}}
    save(ws,data)
    return ids


def measure_dialog(ui):
    return ui.js("""(() => {
      const box=document.querySelector('#modalBox'), sc=box.querySelector('.handoff-scroll');
      const edge=()=>[box.querySelector('.handoff-summary').getBoundingClientRect().top,
                      box.querySelector('.modal-foot').getBoundingClientRect().top];
      const before=edge(); sc.scrollTop=1000;
      return {width:box.offsetWidth,height:box.offsetHeight,viewport:innerHeight,scroll:sc.scrollTop,
              stable:JSON.stringify(before)===JSON.stringify(edge())};
    })()""")


def assert_partition(ui):
    assert ui.js("""(() => {const counts=[...document.querySelectorAll('[data-sf]')].map(b=>Number(b.dataset.count));
      return counts.length===5 && counts[0]===counts.slice(1).reduce((a,b)=>a+b,0);})()""")


def exercise(ui, project, output, exported, opened, ids):
    ui.wait("document.querySelector('.stat-val')?.textContent==='4'")
    assert ui.js("!document.querySelector('#scansciBtn,#bgTaskText,#toggleScansciBtn')")
    size = ui.js("[innerWidth,innerHeight]")
    if size != [1306,823]:
        ui.window.resize(ui.window.width+1306-size[0],ui.window.height+823-size[1])
        ui.wait("innerWidth===1306 && innerHeight===823")
    ui.click('[data-view=supplements]')
    ui.wait("document.querySelector('#suppDetail')?.dataset.source==='demo-1'")
    assert ui.js("""(() => {const bar=document.querySelector('#projectTopbar');
      return bar.offsetHeight===52 &&
        [...bar.querySelectorAll('button')].map(button=>button.id).join(',')==='suppExport,suppHandoff,suppExternal,suppAi' &&
        document.querySelector('.supp-queue').offsetWidth===316 &&
        !document.querySelector('.supp-pipeline,#stepDetectBtn,#stepFetchBtn,#suppSingleFetch,#suppPreview');})()""")
    assert_partition(ui)
    assert ui.js("document.querySelectorAll('.channel-pill').length===3 && document.querySelector('#probeLog').hidden")
    assert ui.js("""(() => {const card=document.querySelector('.supp-file'), reason=card.querySelector('.supp-file-reason');
      return getComputedStyle(card).padding==='14px 16px' && card.innerText.includes('Figure S2') &&
             reason.textContent.includes('报告各组') && !/校验待核|word\\/document/.test(reason.textContent);})()""")
    ui.capture("01_审阅台浅色.png")
    ui.click('#suppExport')
    ui.wait("document.querySelector('#toastStack').textContent.includes('已导出')")
    assert [row["source_id"] for row in json.loads(exported.read_text("utf8"))] == ["demo-1","demo-3"]
    ui.click('#suppPending')
    ui.wait("document.querySelector('[data-sf=all]')?.dataset.count==='4'")
    ui.click('#suppPending')
    ui.wait("document.querySelector('[data-sf=all]')?.dataset.count==='3'")

    selected = lambda: ui.js("document.querySelector('.supp-file.selected').dataset.file")
    assert selected()==ids[0]
    ui.click('#suppHandoff')
    ui.wait("document.querySelector('.handoff-scroll tbody tr:nth-child(20)')")
    bounds = measure_dialog(ui)
    assert bounds["width"]==1120 and bounds["height"]<=bounds["viewport"]*.85+1 and bounds["scroll"] and bounds["stable"], bounds
    press(ui,"2")
    press(ui,"ArrowDown")
    assert selected()==ids[0] and not ui.js("document.querySelector('.decision-non_result[aria-pressed=true]')")
    ui.capture("02_宽屏交接.png")
    ui.click('#dialogConfirm')
    ui.wait("document.querySelectorAll('.handoff-scroll tbody tr').length===1")
    ui.click('#dialogConfirm')
    ui.wait("document.querySelector('#modalBackdrop').classList.contains('hidden')")
    ui.wait("document.querySelector('#projectTopbar').innerText.includes('3/3')")

    ui.click('#suppAi')
    ui.wait("document.querySelector('#suppLimit')?.value==='2'")
    ui.enter('#suppBudget','2')
    ui.click('#dialogConfirm')
    ui.wait("document.querySelector('#suppJob')?.textContent.includes('2/2') && !document.querySelector('#suppHandoff').disabled")
    ui.wait("document.querySelector('#suppAccept')?.textContent.includes('(2)')")
    ui.js("document.querySelector('#suppPending').focus()")
    press(ui,"2")
    press(ui,"ArrowDown")
    assert selected()==ids[0] and not ui.js("document.querySelector('.decision-non_result[aria-pressed=true]')")
    ui.js("document.activeElement.blur()")
    press(ui,"ArrowDown")
    assert selected()==ids[1]
    press(ui," ")
    assert opened.wait(8), "system default document handler was not called"
    assert not ui.js("document.querySelector('#suppLightbox[open]')")
    press(ui,"ArrowUp")
    assert selected()==ids[0]
    press(ui," ")
    ui.wait("document.querySelector('#suppLightbox[open] img')?.naturalWidth===2200")
    assert ui.js("document.querySelector('.supp-lightbox-foot').innerText.includes('报告各组')")
    ui.capture("03_高清大图.png")
    press(ui,"Escape")
    ui.wait("!document.querySelector('#suppLightbox')")
    ui.click('.supp-file.selected [data-original]')
    ui.wait("document.querySelector('#suppLightbox[open] img')")
    press(ui," ")
    ui.wait("!document.querySelector('#suppLightbox')")
    ui.click('.supp-file.selected [data-original]')
    ui.wait("document.querySelector('#suppLightbox[open] img')")
    press(ui,"1")
    ui.wait(f"document.querySelector('.supp-file.selected').dataset.file==='{ids[1]}'")
    ui.wait("!document.querySelector('#suppLightbox')")

    ui.click('[data-sf=incomplete]')
    ui.wait("document.querySelector('#suppIgnoreGaps')?.textContent.includes('1 项')")
    ui.click('#suppIgnoreGaps')
    ui.wait("document.querySelector('[data-sf=review]').classList.contains('active') && !document.querySelector('#suppIgnoreGaps')")
    assert_partition(ui)
    ui.click('#suppAccept')
    ui.wait("document.querySelector('#suppDetail').dataset.source==='demo-2'")
    assert selected()==ids[3]
    press(ui," ")
    ui.wait("document.querySelector('#suppLightbox[open] img')?.naturalWidth===2200")
    press(ui,"2")
    ui.wait("document.querySelector('#suppDetail').dataset.source==='demo-3'")
    ui.click('#themeToggleBtn')
    ui.wait("document.documentElement.dataset.theme==='dark'")
    assert ui.js("getComputedStyle(document.querySelector('.supp-file')).backgroundColor===getComputedStyle(document.querySelector('.supp-article')).backgroundColor")
    ui.capture("04_审阅台深色.png")
    before = ui.js("[innerWidth,innerHeight]")
    ui.window.resize(ui.window.width+980-before[0],ui.window.height+680-before[1])
    ui.wait("innerWidth===980 && innerHeight===680")
    assert ui.js("""(() => {const bar=document.querySelector('#projectTopbar'), inv=document.querySelector('#suppInventory');
      return bar.clientWidth>=bar.scrollWidth && inv.clientWidth>=inv.scrollWidth && bar.offsetHeight===52;})()""")
    ui.capture("05_紧凑窗口.png")
    assert_partition(ui)
    assert not ui.js("m2Errors"), ui.js("m2Errors")
    return {"project":project,"renderer":ui.window.gui.renderer,"handoff":bounds,
            "screenshots":sorted(p.name for p in output.glob("*.png")),"javascript_errors":ui.js("m2Errors")}


def main(output):
    output.mkdir(parents=True,exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="LS-review-") as tmp, ThreadingHTTPServer(("127.0.0.1",0),Provider) as server:
        root = Path(tmp)
        server.calls = 0
        thread = threading.Thread(target=server.serve_forever,daemon=True)
        thread.start()
        desk = DesktopWorkspace(root/"profile/pointer.json")
        desk.onboard({"workspace_dir":str(root/"work"),"provider":"custom","model":"本机附件验收",
                      "base_url":f"http://127.0.0.1:{server.server_port}/v1","input_rate":2,"output_rate":8})
        desk.save({"downloads_dir":str(root),"downloads_watch":False})
        reg = ProjectRegistry(desk.root)
        ws = reg.workspace(reg.create("补充材料审阅台验收","multi-rct-v1")["project_id"])
        ids = seed(ws,root)
        folder = root/"handoff"
        manifest,row = handoff_samples.make(folder,"cdn-found",ws.project_id,sid="demo-3")
        handoff_samples.write_rows(folder,manifest,[row]+[{**row,"source_id":f"fixture-{i}"} for i in range(23)])
        errors = []
        exported = root/"清单.json"
        opened = threading.Event()
        start = webview.start

        def picker(self, dialog_type, *args, **kwargs):
            if dialog_type==webview.FileDialog.SAVE:
                assert kwargs["save_filename"]=="补充材料待补清单.json"
                return str(exported)
            assert dialog_type==webview.FileDialog.FOLDER
            return [str(folder)]

        def external(path):
            assert path.suffix==".pdf" and path.is_relative_to(ws.project)
            opened.set()

        def observer():
            win = webview.windows[0]
            try:
                result = exercise(ReviewWindow(win,output),ws.project_id,output,exported,opened,ids)
                result["model_requests"] = server.calls
                assert server.calls==2
                assert dossier(ws,"demo-1")["gap_reviews"][0]["references"]==["open"]
                assert dossier(ws,"demo-1")["files"][2]["reviews"][-1]["adopted_ai"]
                assert dossier(ws,"demo-2")["files"][0]["classification"]=="non_result"
                write(output/"窗口回执.json",result,immutable=False)
            except Exception as error:
                errors.append(error)
            finally:
                win.destroy()
        try:
            with patch.multiple(desktop_shell,APP_NAME="LS-review-"+root.name,DesktopWorkspace=lambda:desk), \
                 patch.object(webview.Window,"create_file_dialog",picker), \
                 patch.object(desktop_shell.os,"startfile",external), \
                 patch.object(webview,"start",lambda **kwargs:start(observer,**kwargs)):
                desktop_shell.main(["--dev"])
        finally:
            server.shutdown()
            thread.join()
        if errors:
            raise errors[0]


if __name__=="__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("output",type=Path)
    main(parser.parse_args().output.resolve())

