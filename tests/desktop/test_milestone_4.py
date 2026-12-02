import json
import sqlite3
import threading
import time
from contextlib import closing

import httpx
import pytest
from deepseek_screening.supplementary import MAX_FILE
from literature_screen.desktop_server import DesktopAPI
from literature_screen.projects import ProjectRegistry, file_digest
from literature_screen.supplement_store import REASONS
from literature_screen.workspace import DesktopWorkspace
import review_samples
import supplement_samples as samples


@pytest.fixture
def project(tmp_path):
    desk = DesktopWorkspace(tmp_path/"profile/pointer.json")
    desk.onboard({"workspace_dir":str(tmp_path/"desk"), "provider":"custom", "base_url":"http://127.0.0.1:11111/v1",
                 "model":"fixture", "input_rate":2, "output_rate":8})
    calls = []
    def respond(req):
        request = json.loads(req.content)
        calls.append(request)
        return httpx.Response(200, json=samples.model_response(request))
    api = DesktopAPI(desk, httpx.MockTransport(respond))
    reg = api.project_api.registry()
    ws = reg.workspace(reg.create("附件四步闭环","multi-rct-v1")["project_id"])
    review_samples.populate(ws, tmp_path/"fixtures", 3)
    def call(path="supplements", method="GET", body=None):
        return api.dispatch(method, "projects/"+ws.project_id+"/"+path, body or {})
    for sid, state in (("demo-1","include"), ("demo-2","pending"), ("demo-3","exclude")):
        call("records/"+sid+"/decision", "POST", {"state":state, "exclude_tags":["X01"] if state=="exclude" else []})
    return ws, api, call, calls


def job(call, route, **params):
    started = call("supplements/"+route, "POST", params)
    end = time.monotonic()+15
    while time.monotonic()<end:
        current = call()["job"]
        if current["id"] == started["id"] and current["state"] == "stopped":
            return current
        time.sleep(.015)
    pytest.fail(str(current))


def test_live_scope_restore_and_legacy_archive(project, tmp_path):
    ws, api, call, _ = project
    assert call()["counts"]["all"] == 2
    assert call("supplements?include_pending=false")["counts"]["all"] == 1
    file = tmp_path/"manual.csv"
    file.write_text(samples.RESULT)
    result = call("supplements/upload", "POST", {"source_id":"demo-1", "path":str(file)})
    assert result["added"] == 1
    before = call()["rows"][0]
    assert len(before["channels"]) == 3 and before["verdict"] == "尚未核查"
    call("records/demo-1/decision","POST",{"state":"exclude","exclude_tags":["X02"]})
    assert call()["count"] == 1
    for action in ("detect","fetch","classify/start"):
        with pytest.raises(ValueError):
            call("supplements/"+action,"POST",{"source_ids":["demo-1"],"budget_cny":2})
    with pytest.raises(ValueError):
        call("supplements/upload","POST",{"source_id":"demo-1","path":str(file)})
    call("records/demo-1/decision","POST",{"state":"include"})
    assert call()["rows"][0]["files"] == before["files"]
    reloaded = DesktopAPI(api.workspace)
    assert reloaded.dispatch("GET",f"projects/{ws.project_id}/supplements",{})["rows"][0] == call()["rows"][0]


def test_three_probes_fetch_and_partial_closure(project, tmp_path):
    ws, _, call, _ = project
    with samples.archives_online():
        assert job(call,"detect")["failed"] == 0
        first, second = call()["rows"]
        assert [c["state"] for c in first["channels"]] == ["miss","found","found"]
        assert second["verdict"] == "已核查，正文未检出附件" and not second["files"] and not second["gaps"]
        assert len(first["gaps"]) == 2 and not first["files"] and not call()["scansci"]
        fetch = job(call, "fetch")
        assert fetch["done"] == 1 and fetch["failed"] == 0 and fetch["skipped"] == 0
        again = job(call,"fetch",source_ids=["demo-1"])
        assert again["failed"] == 0
    assert call()["rows"][0]["channels"] == first["channels"]
    assert {f["origin"] for f in call()["rows"][0]["files"]} == {"Europe PMC 附件包","出版社直链"}
    assert call()["rows"][0]["gaps"] == []
    assert call("supplements?filter=pending_ai")["count"] == 1
    assert call("supplements?filter=manual_needed")["count"] == 0
    assert call("supplements?filter=ready")["rows"][0]["source_id"] == "demo-2"
    assert call("supplements/manual-complete","POST",{"confirmed":True})["marked"] == 0
    assert call("supplements?filter=unobtainable")["count"] == 0
    assert not (ws.project/"supplementary/records/demo-3.json").exists()


def test_zip_atomic_validation_dedup_and_limit(project,tmp_path):
    ws, _, call, _ = project
    def upload(p):
        return call("supplements/upload","POST",{"source_id":"demo-1","path":str(p)})
    z = tmp_path/"material.zip"
    for name, value in (("bad.pdf"," <!doctype html>error"),("../bad.csv","bad")):
        z.write_bytes(samples.zipped([("valid.csv","valid"),(name,value)]))
        with pytest.raises(ValueError):
            upload(z)
        assert not call()["rows"][0]["files"]
    z.write_bytes(samples.zipped([("a/result.csv",samples.RESULT),("b/other.csv",samples.RESULT),("protocol.txt",samples.PROTOCOL)]))
    assert upload(z)["added"] == 2 and upload(z)["added"] == 0
    alias = tmp_path/"alias.txt"
    alias.write_text(samples.RESULT)
    assert upload(alias)["added"] == 0
    r = call()["rows"][0]
    assert len(r["archives"]) == 1 and len(list((ws.project/"supplementary/objects").iterdir())) == 3
    assert all(file_digest(ws.project/f["path"]) == f["sha256"] for f in r["files"])
    with (tmp_path/"oversize.csv").open("wb") as f:
        f.truncate(MAX_FILE+1)
    with pytest.raises(ValueError,match="500MB"):
        upload(tmp_path/"oversize.csv")


def test_file_and_currency_stops_evidence_and_manual_override(project,tmp_path):
    ws, _, call, calls = project
    with samples.archives_online():
        job(call,"fetch",source_ids=["demo-1"])
    assert job(call,"classify/start",max_files=2,budget_cny=".000001")["reason"] == "budget_limit"
    assert not calls
    result = job(call,"classify/start",max_files=1,budget_cny=2)
    assert result["reason"] == "file_limit" and len(calls) == 1 and result["spent"] == 800
    result = job(call,"classify/start",max_files=2,budget_cny=2)
    assert result["done"] == 1 and len(calls) == 2
    first, second = call()["rows"][0]["files"]
    assert first["classification"] == "results" and first["chunks"][0]["classification_quote_spans"]
    assert second["classification"] == "non_result"
    call("supplements/classify/override","POST",{"source_id":"demo-1","sha256":second["sha256"],"classification":"mixed"})
    assert call()["rows"][0]["files"][1]["classification_origin"] == "manual"
    assert job(call,"classify/start",max_files=5,budget_cny=1)["requests"] == 0


def test_unknown_charge_stays_reserved_and_next_file_runs(project, monkeypatch):
    ws, _, call, _ = project
    with samples.archives_online():
        job(call,"fetch",source_ids=["demo-1"])
    from literature_screen import supplement_ai
    real = supplement_ai.llm_provider.completion
    attempted = []
    def one_timeout(*args, **kw):
        attempted.append(1)
        if len(attempted)==1:
            raise httpx.ReadTimeout("fixture")
        return real(*args, **kw)
    monkeypatch.setattr(supplement_ai.llm_provider,"completion",one_timeout)
    result = job(call,"classify/start",max_files=2,budget_cny=2)
    assert result["failed"] == 1 and result["done"] == 2 and result["reserved_unknown"] > 0
    with closing(sqlite3.connect(ws.project/"ledger.sqlite3")) as db:
        assert db.execute("select cost from requests where status='usage_unknown'").fetchone() == (None,)


@pytest.mark.parametrize("concurrency", [1, 2, 500])
def test_body_and_attachment_share_slots_without_sharing_progress_or_budget(project, tmp_path, concurrency):
    ws, api, call, _ = project
    api.dispatch("PUT", "settings", {"request_concurrency": concurrency})
    path = tmp_path/"outcome.csv"
    path.write_text(samples.RESULT)
    call("supplements/upload", "POST", {"source_id":"demo-1", "path":str(path)})
    body_sending = threading.Event()
    attachment_sending = threading.Event()
    release_body = threading.Event()

    def respond(req):
        request = json.loads(req.content)
        if "body_snippets" in json.loads(request["messages"][1]["content"]):
            body_sending.set()
            assert release_body.wait(7)
            result = review_samples.completion(request)
        else:
            attachment_sending.set()
            result = samples.model_response(request)
        return httpx.Response(200, json=result)

    fake = httpx.MockTransport(respond)
    api.project_api.transport = fake
    api.project_api.supplements(ws).transport = fake
    body_job = call("ai/start", "POST", {"scope":"selected", "source_ids":["demo-1"], "budget_cny":1})
    try:
        assert body_sending.wait(7)
        supp_job = call("supplements/classify/start", "POST", {"max_files":1, "budget_cny":2})
        assert body_job["concurrency"] == supp_job["concurrency"] == concurrency
        assert not call("ai/status").get("blocking_supplement")
        if concurrency == 1:
            assert not attachment_sending.wait(.25)
        else:
            assert attachment_sending.wait(7)
            assert call("ai/status")["state"] == "running"
    finally:
        release_body.set()
    assert attachment_sending.wait(7)
    until = time.monotonic() + 8
    while time.monotonic() < until:
        body = call("ai/status")
        supp = call()["job"]
        if body["state"] == supp["state"] == "stopped":
            break
        time.sleep(.03)
    assert body["id"] == body_job["id"] and body["state"] == "stopped" and body["success"] == 1
    assert supp["id"] == supp_job["id"] and supp["state"] == "stopped" and supp["done"] == 1
    assert body["confirmed_micro_cny"] == 6400 and supp["spent"] == 800
    with closing(sqlite3.connect(ws.project/"ledger.sqlite3")) as db:
        assert dict(db.execute("SELECT id,budget FROM runs")) == {body["id"]:1_000_000, supp["id"]:2_000_000}


def test_attachment_pause_leaves_pending_files_and_does_not_pause_body(project, tmp_path, monkeypatch):
    from literature_screen.supplement_ai import extract

    real_chunks = extract.chunks
    monkeypatch.setattr(extract, "chunks", lambda *args, **kwargs: real_chunks(*args, **kwargs) * 2)
    ws, api, call, _ = project
    for i in range(2):
        path = tmp_path/f"outcome{i}.csv"
        path.write_text(samples.RESULT + f"\nDataset {i}\n")
        call("supplements/upload", "POST", {"source_id":"demo-1", "path":str(path)})
    attachment_sending = threading.Event()
    release_attachment = threading.Event()

    def respond(req):
        request = json.loads(req.content)
        if "body_snippets" in json.loads(request["messages"][1]["content"]):
            return httpx.Response(200, json=review_samples.completion(request))
        attachment_sending.set()
        assert release_attachment.wait(7)
        return httpx.Response(200, json=samples.model_response(request))

    fake = httpx.MockTransport(respond)
    api.project_api.transport = fake
    api.project_api.supplements(ws).transport = fake
    supp = call("supplements/classify/start", "POST", {"max_files":2, "budget_cny":2})
    try:
        assert attachment_sending.wait(7)
        call("ai/start", "POST", {"scope":"selected", "source_ids":["demo-1"], "budget_cny":1})
        pause = call("supplements/classify/pause", "POST", {"task_id":supp["id"]})
        assert pause["state"] == "pausing"
    finally:
        release_attachment.set()
    until = time.monotonic() + 8
    while time.monotonic() < until:
        body = call("ai/status")
        supp = call()["job"]
        if body["state"] == supp["state"] == "stopped":
            break
        time.sleep(.03)
    assert body["success"] == 1
    assert (supp["reason"], supp["done"], supp["requests"]) == ("paused", 0, 1)
    assert supp["spent"] == 800 and call()["counts"]["files"] == 2


def test_verification_resumes_same_session_and_single_article(project,tmp_path,monkeypatch):
    ws, api, call, _ = project
    from literature_screen import supplement_acquisition as acq
    monkeypatch.setattr(acq, "body_evidence", lambda ws, row: {"state":"found", "detail":"第 2 页引用附件",
                                                            "pdf_sha256":row["pdf_sha256"]})
    launch = tmp_path/"scansci-pdf.exe"
    launch.touch()
    api.workspace.save({"scansci_path":str(launch)})
    sessions = []
    def challenge(row, output, pause, session, progress):
        sessions.append((row["source_id"], session))
        if len(sessions)==1:
            progress({"phase":"verification_wait"})
            return {"status":"waiting_user","verification":{"kind":"verification_required"},"files":[]}
        file = output/"verified.csv"
        file.write_text(samples.RESULT)
        return {"status":"complete","files":[file]}
    monkeypatch.setattr(acq.sources,"fetch_scansci_attachments",challenge)
    with samples.archives_online():
        result = job(call,"fetch",source_ids=["demo-2"])
        assert result["reason"] == "waiting_user" and call()["rows"][1]["verification"]
        assert job(call,"fetch",source_ids=["demo-2"])["reason"] == "completed"
    assert len(sessions)==2 and sessions[0]==sessions[1]
    row = call()["rows"][1]
    assert not row["verification"] and row["files"][0]["origin"]=="ScanSci 附件通道"
    assert row["verdict"] == "检出附件线索"


def test_partial_acquisition_preserves_known_gap_and_delivery_reason(project, tmp_path):
    _, _, call, _ = project
    with samples.archives_online():
        job(call, "detect", source_ids=["demo-1"])
    path = tmp_path/"outcome.csv"
    path.write_text(samples.RESULT)
    call("supplements/upload","POST",{"source_id":"demo-1","path":str(path)})
    r = call()["rows"][0]
    assert len(r["gaps"]) == len(r["files"]) == 1 and r["gaps"][0]["name"] == "supplement-protocol.txt"
    call("supplements/obtainability","POST",{"source_id":"demo-1","reference":r["gaps"][0]["key"],"reason":REASONS[1]})
    assert call("supplements?filter=unobtainable")["count"] == 1
    assert call("supplements?filter=pending_ai")["count"] == 1
    assert call("records/demo-1")["record"]["supp_status"] == call()["rows"][0]["status"]
    assert call("records/demo-3")["record"]["supp_status"] == "skipped_excluded"


def test_preexisting_unopened_zip_and_chunk_budget(project,tmp_path):
    ws, _, call, calls = project
    from deepseek_screening.common import write
    from literature_screen.litdesk_importer import put_object
    z = tmp_path/"legacy.zip"
    z.write_bytes(samples.zipped([("large.txt", (samples.RESULT+" ")*1000)]))
    obj = put_object(z, ws.project/"supplementary/objects", suffix=".zip")
    write(ws.project/"supplementary/records/demo-1.json", {"source_id":"demo-1","files":[{
        "sha256":obj.stem,"filename":z.name,"path":obj.relative_to(ws.project).as_posix(),"status":"pending_review"}]})
    run = job(call,"classify/start",max_files=1,budget_cny=1)
    assert len(calls)==2 and run["done"]==1
    r = call()["rows"][0]
    assert len(r["archives"])==1 and len(r["files"])==1 and len(r["files"][0]["chunks"])==2
    assert r["archives"][0]["sha256"] == obj.stem and obj.exists()

