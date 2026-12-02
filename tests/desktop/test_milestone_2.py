import io
import json
import threading
import time

import httpx
import pytest
from openpyxl import load_workbook

import m2_samples as sample
from deepseek_screening.common import read, write
from literature_screen import litdesk_importer as intake, rule_word_parser as rules
from literature_screen.desktop_server import DesktopAPI
from literature_screen.downloads_watcher import DownloadsWatcher
from literature_screen.projects import file_digest
from literature_screen.workspace import DesktopWorkspace


@pytest.fixture
def api(tmp_path):
    desktop = DesktopWorkspace(tmp_path / "profile/pointer.json")
    desktop.onboard({"workspace_dir": str(tmp_path / "desk"), "provider":"custom",
                     "base_url":"http://127.0.0.1:12345/v1", "model":"fixture", "effort":"high"})
    return DesktopAPI(desktop)


@pytest.fixture
def project(api):
    reg = api.project_api.registry()
    return reg.workspace(reg.create("演示/批次", "multi-rct-v1")["project_id"])


def pack(tmp_path):
    root = tmp_path / "交接"
    (root / "正文PDF").mkdir(parents=True)
    source = sample.pdf(root / "正文PDF/test.pdf")
    base = {"schema_version":"1.0", "work_id":"W1", "source_id":"same-sheet", "title":sample.TITLE,
            "status":"obtained", "pdf_path":"正文PDF/test.pdf", "pdf_sha256":file_digest(source),
            "doi":sample.DOI,"pmid":None, "reason_code":None}
    rows = []
    for idx, changes in enumerate(({}, {"work_id":"W2"},
            {"status":"review","reason_code":"wrong_attachment","pdf_path":None,"pdf_sha256":None},
            {"status":"missing","reason_code":"not_found","pdf_path":None,"pdf_sha256":None}), 1):
        rows.append({**base, **changes, "locator":{"source_record_no":f"r{idx}","row":idx+1,"sheet":"S"}})
    manifest = root / intake.MANIFEST
    manifest.write_text("\n".join(json.dumps(row) for row in rows), encoding="utf-8")
    return root, rows


def test_project_lifecycle_fixed_directory_and_two_confirmations(api, project):
    reg = api.project_api.registry()
    pid = project.project_id
    other = reg.create("演示/批次", "lung-rct-v1")
    assert other["project_id"] != pid and reg.selected() == other["project_id"]
    name = project.project.name
    assert name == "演示_批次__" + pid
    api.dispatch("PATCH", "projects/" + pid, {"name":"第二个显示名"})
    api.dispatch("POST", "projects/" + pid + "/select", {})
    assert DesktopAPI(api.workspace).bootstrap()["active_project"] == pid and reg.workspace(pid).project.name == name
    for args in ((False,"第二个显示名"), (True,"旧名")):
        with pytest.raises(ValueError):
            reg.delete(pid,*args)
    project.busy = True
    with pytest.raises(ValueError,match="运行"):
        reg.delete(pid,True,"第二个显示名")
    project.busy = False
    reg.delete(pid, True, "第二个显示名")
    assert not project.project.exists() and [p["project_id"] for p in reg.list()] == [other["project_id"]]
    assert reg.selected() == other["project_id"]


def test_pack_real_pdf_checks_dedup_and_review_stability(project,tmp_path):
    root,_ = pack(tmp_path)
    first = intake.import_pack(project,root)
    assert (first["added"],first["ready"],first["missing"],first["anomaly"]) == (4,2,1,1)
    assert len(list((project.project/"library/objects").glob("*.pdf"))) == 1
    rows = project.records()
    assert rows[2]["anomaly_reason"] == "wrong_attachment"
    check = read(project.project/"screening/checks"/(rows[0]["check_id"]+".json"))
    assert check["file_sha256"] == rows[0]["pdf_sha256"] and check["page_count"] == 2
    index = project.index()
    index["records"][0].update(decision_status="include", ai_status="include", ai_rules_sha256=project.info()["rules_sha256"],
                                ai_pdf_sha256=rows[0]["pdf_sha256"])
    write(project.index_path, index, immutable=False)
    assert not project.records()[0]["ai_needs_review"]
    event = project.directory("screening/decisions/r1")/"fixture.json"
    write(event,{"fixture":True, "decision":"include"})
    hashes = (file_digest(project.index_path),file_digest(event))
    assert intake.import_pack(project,root)["reused"] == 4
    assert hashes == (file_digest(project.index_path),file_digest(event))
    replacement = sample.pdf(tmp_path/"new.pdf", title="A completely different synthetic study report")
    intake.import_pdfs(project,[replacement],"r1")
    assert project.records()[0]["ai_needs_review"] and project.records()[0]["decision_status"] == "include"
    assert project.records()[0]["body_status"] == "anomaly"
    new_sha=file_digest(replacement)
    intake.import_pack(project,root)
    assert project.records()[0]["pdf_sha256"] == new_sha and file_digest(event) == hashes[1]


@pytest.mark.parametrize("error",["duplicate","escape","malformed"])
def test_invalid_pack_rejected_before_commit(project,tmp_path,error):
    root, rows = pack(tmp_path)
    if error=="duplicate": rows[1]["locator"]=rows[0]["locator"]
    if error=="escape": rows[-1]["pdf_path"]="../outside.pdf"
    if error=="malformed": del rows[0]["schema_version"]
    (root/intake.MANIFEST).write_text("\n".join(json.dumps(r) for r in rows),encoding="utf-8")
    with pytest.raises(ValueError): intake.import_pack(project,root)
    assert not project.records() and not list((project.project/"library/objects").iterdir())


def test_hash_mismatch_absent_file_and_later_repair(project,tmp_path):
    root,rows=pack(tmp_path)
    src=root/rows[0]["pdf_path"]
    good=src.read_bytes()
    src.write_bytes(good+b"changed")
    result=intake.import_pack(project,root)
    assert result["anomaly"]==3 and project.records()[0]["anomaly_reason"]=="pdf_sha256_mismatch"
    src.unlink()
    intake.import_pack(project,root)
    assert project.records()[0]["anomaly_reason"]=="pdf_not_found"
    src.write_bytes(good)
    intake.import_pack(project,root)
    assert project.records()[0]["body_status"]=="ready"
    previous=file_digest(project.index_path)
    src.write_bytes(good+b"change after acceptance")
    with pytest.raises(ValueError): intake.import_pack(project,root)
    assert file_digest(project.index_path)==previous


def test_excel_doi_previews_matching_and_missing_export(api,project,tmp_path):
    path=sample.workbook(tmp_path/"清单.xlsx")
    before=file_digest(path)
    prefix="projects/"+project.project_id+"/"
    def call(action,body): return api.dispatch("POST",prefix+action,body)
    pre=call("import/list",{"path":str(path)})
    assert not project.records() and pre["sheet"]=="清单"
    assert call("import/list",{"preview_id":pre["preview_id"]})["added"]==1
    assert call("import/list",{"preview_id":pre["preview_id"]})["reused"]==1
    text=tmp_path/"DOI.txt"
    text.write_text("https://doi.org/10.1000/absent\n10.1000/second\n",encoding="utf-8")
    pre=call("import/list",{"path":str(text)})
    call("import/list",{"preview_id":pre["preview_id"]})
    assert call("import/pdfs",{"paths":[str(sample.pdf(tmp_path/"misleadingfilename.pdf"))]})["ready"]==1
    xlsx=api.dispatch("GET",prefix+"intake/missing-pdfs.xlsx",{})
    wb=load_workbook(io.BytesIO(xlsx))
    assert wb.active.max_row==3 and wb.active["H2"].hyperlink.target=="https://doi.org/10.1000/absent"
    wb.close()
    assert call("intake/manual-complete",{"confirmed":True})["changed"]==2
    result=api.dispatch("GET",prefix+"intake/records?filter=unobtainable&limit=1&offset=1",{})
    assert result["count"]==2 and len(result["rows"])==1 and file_digest(path)==before


def test_folder_pdf_import_progress_reuse_and_partial_results(api, project, tmp_path, monkeypatch):
    prefix = "projects/" + project.project_id + "/"
    def post(action, **body):
        return api.dispatch("POST", prefix + action, body)

    def wait_for_job():
        limit = time.monotonic() + 8
        while project.busy and time.monotonic() < limit:
            time.sleep(.02)
        job = api.dispatch("GET", "app/events", {})["job"]
        assert job["state"] in {"done", "error"}
        return job

    new_title, new_doi = "Radiographic outcomes for hepatic lesions", "10.1234/desktop.102"
    xlsx = sample.workbook(tmp_path / "清单.xlsx", [(1, "old", sample.TITLE, sample.DOI, ""),
                                                    (2, "new", new_title, new_doi, ""),
                                                    (3, "candidate", "Radiotherapy for hepatic metastases", "10.1234/desktop.103", "")])
    post("import/list", preview_id=post("import/list", path=str(xlsx))["preview_id"])
    original = sample.pdf(tmp_path / "original.pdf")
    post("import/pdfs", paths=[str(original)])
    old_hash = file_digest(original)
    before = file_digest(project.index_path)
    folder = tmp_path / "正文 PDF"
    subfolder = folder / "子目录"
    subfolder.mkdir(parents=True)
    (folder / "01-同一原件.PDF").write_bytes(original.read_bytes())
    sample.pdf(folder / "02-另一版本.pdf")
    (folder / "03-损坏.pdf").write_bytes(b"not PDF")
    sample.pdf(folder / "04-10.1234_desktop.103.pdf", "Magma composition in a volcanic ridge", "10.1234/not-in-list")
    new_file = sample.pdf(subfolder / "05-新正文.pdf", new_title, new_doi)
    (subfolder / "忽略.txt").write_text("not a PDF")
    entered, release = threading.Event(), threading.Event()
    inspect = intake.pdf_identity.inspect_pdf

    def hold(path, cfg):
        assert path.name != "01-同一原件.PDF", "existing original should skip inspection"
        if path.name == "02-另一版本.pdf":
            entered.set()
            assert release.wait(8)
        facts = inspect(path, cfg)
        if path == new_file:
            # Simulate a publisher PDF whose primary extractor scrambles its first page.
            facts.update(frontmatter_text="", own_dois=[], own_doi_evidence=[])
        return facts

    monkeypatch.setattr(intake.pdf_identity, "inspect_pdf", hold)
    accepted = post("import/pdfs/batch", folder_path=str(folder))
    try:
        assert accepted["kind"] == "pdfs" and accepted["state"] == "running" and entered.wait(5)
        status = api.dispatch("GET", "app/events", {})["job"]
        assert status["id"] == accepted["id"] and (status["done"], status["total"]) == (1, 5)
        assert file_digest(project.index_path) == before
        with pytest.raises(ValueError, match="运行"):
            post("import/pdfs/batch", folder_path=str(folder))
    finally:
        release.set()
    job = wait_for_job()
    assert job["state"] == "done" and (job["done"], job["total"]) == (5, 5)
    assert [r["status"] for r in job["result"]["files"]] == ["reused", "conflict", "error", "unmatched", "ready"]
    assert job["result"]["files"][3]["candidate_source_id"] == "candidate"
    saved = {r["source_id"]: r["pdf_sha256"] for r in project.index()["records"]}
    assert saved == {"old": old_hash, "new": file_digest(new_file), "candidate": ""}
    received = project.review.base("new")
    assert read(project.project / "screening/checks" / (received["check_id"] + ".json"))["found_dois"] == [new_doi]
    assert file_digest(original) == old_hash
    before = file_digest(project.index_path)

    post("import/pdfs/batch", paths=[str(new_file)])
    assert wait_for_job()["result"]["files"][0]["status"] == "reused"
    assert file_digest(project.index_path) == before

    empty = tmp_path / "空目录"
    empty.mkdir()
    post("import/pdfs/batch", folder_path=str(empty))
    assert "没有 PDF" in wait_for_job()["error"]
    assert file_digest(project.index_path) == before


@pytest.mark.parametrize("ext",[".docx",".md"])
def test_model_once_diff_confirmation_yaml_and_stale_rules(api,project,tmp_path,ext):
    calls=[]
    def reply(req):
        body=json.loads(req.content)
        calls.append(body)
        assert body["model"]=="fixture" and body["reasoning_effort"]=="high"
        return httpx.Response(200,json=sample.model_response(body))
    api.project_api.transport=httpx.MockTransport(reply)
    prefix="projects/"+project.project_id+"/"
    file=tmp_path/("规则"+ext)
    if ext==".docx": sample.word(file)
    else: file.write_text("# 修订\n"+sample.CLAUSE,encoding="utf-8")
    initial=rules.active(project)
    root,_=pack(tmp_path)
    intake.import_pack(project,root)
    index=project.index()
    r=index["records"][0]
    r.update(ai_status="include",decision_status="include",ai_rules_sha256=initial["sha256"],ai_pdf_sha256=r["pdf_sha256"])
    write(project.index_path,index,immutable=False)
    preview=api.dispatch("POST",prefix+"rules/parse-word",{"path":str(file)})
    assert len(calls)==1 and [r["id"] for r in preview["diff"]]==["I01"]
    assert rules.active(project)==initial and (project.project/"rules/source_word"/file_digest(file)/file.name).is_file()
    with pytest.raises(ValueError): rules.apply_preview(project,preview["preview_id"],False)
    changed=api.dispatch("PUT",prefix+"rules",{"confirmed":True,"preview_id":preview["preview_id"]})
    assert len(changed["pack"]["rules"])==16 and changed["pack"]["rules"][0]["target_clause"]==sample.CLAUSE
    assert project.records()[0]["ai_needs_review"] and project.records()[0]["decision_status"]=="include"
    with pytest.raises(ValueError,match="变化"): rules.apply_preview(project,preview["preview_id"],True)
    exported=api.dispatch("GET",prefix+"rules/export.yaml",{})
    assert rules.load_yaml(exported)==changed["pack"]
    path=tmp_path/"分享.yaml"
    path.write_bytes(exported)
    assert api.dispatch("POST",prefix+"rules/preview",{"path":str(path)})["diff"]==[]
    assert len(calls)==1


@pytest.mark.parametrize("error",["missing","duplicate","wrong_type","bad_json"])
def test_invalid_ai_response_preserves_active_rules(api,project,tmp_path,error):
    candidate=rules.active(project)["pack"]
    if error=="missing": candidate["rules"].pop()
    if error=="duplicate": candidate["rules"][1]=candidate["rules"][0].copy()
    if error=="wrong_type": candidate["rules"][0]["type"]="exclusion"
    content="incomplete" if error=="bad_json" else json.dumps(candidate)
    transport=httpx.MockTransport(lambda req:httpx.Response(200,json={"choices":[{"message":{"content":content}}]}))
    path=tmp_path/"r.md"
    path.write_text(sample.CLAUSE,encoding="utf-8")
    before=rules.active(project)["sha256"]
    with pytest.raises(ValueError): rules.parse_word(project,path,api.workspace.connection({}),transport)
    assert rules.active(project)["sha256"]==before


def test_watcher_stability_temporary_extensions_and_project_scope(project,tmp_path):
    t=[0.]
    watcher=DownloadsWatcher(lambda:t[0])
    (tmp_path/"old.pdf").write_bytes(b"existing")
    watcher.configure(project,tmp_path,False)
    assert not watcher.poll()
    watcher.arm("r1")
    partial=tmp_path/"paper.pdf.crdownload"
    partial.write_bytes(b"first")
    assert not watcher.poll()
    final=tmp_path/"paper.pdf"
    partial.rename(final)
    watcher.poll()
    t[0]=.4
    final.write_bytes(b"more bytes")
    assert not watcher.poll()
    t[0]=.8
    assert not watcher.poll()
    t[0]=1.0
    event,=watcher.poll()
    assert event["filename"]=="paper.pdf" and event["source_id"]=="r1"
    assert not list((project.project/"library/objects").iterdir())
    assert watcher.poll()==[event]
    watcher.take(event["id"],dismiss=True)
    assert not watcher.poll()
    watcher.configure(None,tmp_path,True)
    assert not watcher.poll()


def test_running_import_reserves_project_and_exposes_progress(api,project,tmp_path,monkeypatch):
    entered,release=threading.Event(),threading.Event()
    real=intake.import_pack
    root,_=pack(tmp_path)
    def pause(ws,folder,manifest,progress):
        progress(1,4)
        entered.set()
        assert release.wait(5)
        return real(ws,folder,manifest,progress)
    monkeypatch.setattr(intake,"import_pack",pause)
    prefix="projects/"+project.project_id
    api.dispatch("POST",prefix+"/import/litdesk",{"folder_path":str(root)})
    assert entered.wait(2) and api.dispatch("GET","app/events",{})["job"]["state"]=="running"
    try:
        with pytest.raises(ValueError,match="运行"):
            api.dispatch("DELETE",prefix,{"confirmed":True,"name":project.info()["name"]})
    finally: release.set()
    limit=time.monotonic()+5
    while project.busy and time.monotonic()<limit: time.sleep(.02)
    assert api.dispatch("GET","app/events",{})["job"]["result"]["added"]==4


def test_new_manifest_can_flag_but_cannot_detach_received_bytes(project, tmp_path):
    root, rows = pack(tmp_path)
    intake.import_pack(project, root)
    sha = project.records()[0]["pdf_sha256"]
    rows[0].update(status="missing", pdf_path=None, pdf_sha256=None, reason_code="no_doi")
    target = root / intake.MANIFEST
    target.write_text("\n".join(json.dumps(r) for r in rows), encoding="utf-8")
    intake.import_pack(project, root)
    assert project.records()[0]["body_status"] == "ready"
    rows[0].update(status="review", reason_code="wrong_attachment")
    target.write_text("\n".join(json.dumps(r) for r in rows), encoding="utf-8")
    intake.import_pack(project, root)
    received = project.records()[0]
    assert received["pdf_sha256"] == sha and received["anomaly_reason"] == "wrong_attachment"


def test_capture_supplement_only_after_confirmation(api, project, tmp_path):
    root, _ = pack(tmp_path)
    intake.import_pack(project, root)
    folder = tmp_path / "custom-downloads"
    folder.mkdir()
    api.workspace.save({"downloads_dir": str(folder)})
    timer = [0.0]
    api.project_api.watcher = DownloadsWatcher(lambda: timer[0])
    api.dispatch("GET", "app/events", {})
    path = folder / "results.csv"
    path.write_text("group,value\nA,2\n", encoding="utf-8")
    assert not api.dispatch("GET", "app/events", {})["captures"]
    timer[0] = 0.6
    event, = api.dispatch("GET", "app/events", {})["captures"]
    record = project.project / "supplementary/records/r1.json"
    assert not record.exists()
    action = {"event_id": event["id"], "action": "supplement", "source_id": "r1"}
    api.dispatch("POST", f"projects/{project.project_id}/intake/capture", action)
    item, = read(record)["files"]
    assert item["sha256"] == file_digest(path) and item["status"] == "pending_review"
    assert file_digest(project.project / item["path"]) == item["sha256"]
    assert not api.dispatch("GET", "app/events", {})["captures"]
