import io
import json
import sqlite3
import threading
import time
from contextlib import closing

import httpx
import pytest
from PIL import Image, ImageChops
from deepseek_screening.common import read
from literature_screen import screening_ai
from literature_screen.desktop_server import DesktopAPI
from literature_screen.projects import ProjectRegistry, file_digest
from literature_screen.workspace import DesktopWorkspace
import review_samples as sample


@pytest.fixture
def review(tmp_path):
    desk = DesktopWorkspace(tmp_path/"profile/pointer.json")
    desk.onboard({"workspace_dir":str(tmp_path/"desk"),"provider":"custom","base_url":"http://127.0.0.1:17771/v1",
                  "model":"local-test","input_rate":2,"output_rate":8})
    behavior = []
    calls = []
    def respond(req):
        body = json.loads(req.content)
        calls.append(body["model"])
        if behavior:
            value = behavior.pop(0)
            if callable(value):
                return value(req)
            if value == "timeout":
                raise httpx.ReadTimeout("fixture")
            if value == "invalid":
                return httpx.Response(200,json=sample.completion(body, bad=True))
            if value == "no_usage":
                result = sample.completion(body)
                del result["usage"]
                return httpx.Response(200,json=result)
        return httpx.Response(200,json=sample.completion(body))
    api = DesktopAPI(desk,httpx.MockTransport(respond))
    registry = api.project_api.registry()
    ws = registry.workspace(registry.create("裁决测试","multi-rct-v1")["project_id"])
    sample.populate(ws,tmp_path/"fixtures")
    def call(path, method="GET", body=None):
        if path == "settings":
            return api.dispatch(method, path, body or {})
        return api.dispatch(method, "projects/"+ws.project_id+"/"+path, body or {})
    return ws,call,calls,behavior


def done(call):
    end = time.monotonic()+12
    while time.monotonic()<end:
        job = call("ai/status")
        if job.get("state")=="stopped":
            return job
        time.sleep(.025)
    raise AssertionError(job)


def start(call, **changes):
    return call("ai/start", "POST", {"scope":"all","budget_cny":2,**changes})


def test_event_append_restart_undo_idempotence_and_cas(review):
    ws,call,_,_ = review
    before = file_digest(ws.index_path)
    r = call("records/demo-1")
    assert r["page_count"]==3 and len(r["rules"])==16 and not r["history"]
    body = {"state":"exclude","exclude_tags":["X02"],"note":"回填备注","sync_note":True,"revision":"","request_id":"click-1"}
    event = call("records/demo-1/decision","POST",body)
    assert call("records/demo-1/decision","POST",body)==event
    with pytest.raises(ValueError,match="新裁决"):
        call("records/demo-1/decision","POST",{**body,"request_id":"stale"})
    assert call("records?filter=exclude")["rows"][0]["source_id"]=="demo-1"
    restarted = ProjectRegistry(ws.project.parent.parent).workspace(ws.project_id)
    assert restarted.review.detail("demo-1")["current"]==event["after"]
    undone = restarted.review.decision("demo-1",{"event_id":event["event_id"]},undo=True)
    assert undone["after"]["state"]=="unreviewed" and undone["before"]["sync_note"]
    with pytest.raises(ValueError):
        restarted.review.decision("demo-1",{"event_id":event["event_id"]},undo=True)
    events = [read(p) for p in sorted((ws.project/"screening/decisions/demo-1").glob("*.json"))]
    assert [e["action"] for e in events]==["decide","undo"] and before==file_digest(ws.index_path)


def test_validation_and_project_isolation(review):
    ws, call, _,_ = review
    for payload in ({"state":"exclude"},{"state":"exclude","exclude_tags":["bad"]},{"state":"include","note":"a\nb"},
                    {"state":"include","pdf_sha256":"old"},{"state":"pending","rules_sha256":"old"}):
        with pytest.raises(ValueError):
            call("records/demo-1/decision","POST",payload)
    with pytest.raises(ValueError):
        call("records/unknown/decision","POST",{"state":"include"})
    assert not list((ws.project/"screening/decisions").rglob("*.json"))
    with pytest.raises(ValueError):
        call("files/"+("a"*64)+"/page")


def test_render_physical_page_source_highlight_and_prefetch(review):
    ws,call,_,_ = review
    start(call,scope="1")
    assert done(call)["success"]==1
    detail = call("records/demo-1")
    assert detail["current"]["state"]=="unreviewed" and detail["record"]["ai_status"]=="exclude"
    q = detail["ai"]["evidence"][0]
    loc = q["locations"][0]
    assert loc["pdf_page"]==2 and loc["start"]>0 and loc["end"]-loc["start"]==len(sample.QUOTE)
    assert q["quote_original"]==sample.QUOTE
    sha = detail["record"]["pdf_sha256"]
    other = call("records/demo-2")["record"]["pdf_sha256"]
    plain = call(f"files/{sha}/page?p=2&next={other}")
    marked = call(f"files/{sha}/page?p=2&source_id=demo-1&snippet_id="+q["snippet_id"])
    with Image.open(io.BytesIO(plain)) as a, Image.open(io.BytesIO(marked)) as b:
        assert a.size == b.size == (765,990) and ImageChops.difference(a,b).getbbox()
        assert 0 < float(b.info["quote_y"]) < 1
    timeout=time.monotonic()+3
    cached = ws.project/"screening/cache/render"/other/"p1_1.25.png"
    while not cached.exists() and time.monotonic() < timeout:
        time.sleep(.02)
    assert cached.is_file()
    for path in (f"files/{sha}/page?p=1&source_id=demo-1&snippet_id="+q["snippet_id"],f"files/{sha}/page?p=4",f"files/{sha}/page?p=1&zoom=99"):
        with pytest.raises(ValueError):
            call(path)


def test_limits_budget_counts_range_and_cached_results(review):
    ws,call,calls,_ = review
    start(call,scope="range",range_expr="2-4",max_records=2)
    job = done(call)
    assert (job["reason"],job["sent"],job["success"])==("record_limit",2,2)
    snapshot=read(ws.project/"screening/runs"/job["id"]/"snapshot.json")
    assert [r["source_id"] for r in snapshot["records"]]==["demo-2","demo-3"] and len(snapshot["rules"]["rules"])==16
    assert "api_key" not in snapshot and "base_url" not in snapshot
    assert job["confirmed_micro_cny"]==12800 and not job["unknown_micro_cny"]
    assert [r["source_id"] for r in call("records?filter=ai_exclude")["rows"]]==["demo-2","demo-3"]
    start(call,budget_cny="0.000001")
    job = done(call)
    assert job["reason"]=="budget_limit" and job["sent"]==0
    start(call)
    assert done(call)["sent"]==2 and len(calls)==4
    start(call)
    assert done(call)["sent"]==0
    with pytest.raises(ValueError):
        start(call,scope="range",range_expr="12-1")
    for value in (0,-1,"NaN","Infinity"):
        with pytest.raises(ValueError):
            start(call,budget_cny=value)


@pytest.mark.parametrize("exact_exclusion_quote", [True, False])
def test_compact_screening_keeps_locatable_red_and_uncertain_evidence(review, exact_exclusion_quote):
    _, call, _, behavior = review

    def compact_response(req):
        request = json.loads(req.content)
        sent = json.loads(request["messages"][1]["content"])
        assert "evidence" not in sent["schema"]
        response = sample.completion(request)
        message = response["choices"][0]["message"]
        answer = json.loads(message["content"])
        proof = answer.pop("evidence")[0]
        checks = {check["rule_id"]: check for check in answer["rule_checks"]}
        checks["X02"]["source_quote"] = sample.QUOTE if exact_exclusion_quote else "Invented exclusion phrase."
        checks["I01"].update(status="met", snippet_ids=[proof["snippet_id"]], explanation="人群已说明。")
        checks["I02"].update(snippet_ids=[proof["snippet_id"]], explanation="仅局部文字可核，需确认研究设计。",
                             source_quote="This line does not occur in the source.")
        message["content"] = json.dumps(answer, ensure_ascii=False)
        return httpx.Response(200, json=response)

    behavior.append(compact_response)
    start(call, max_records=1)
    assert done(call)["success"] == 1
    detail = call("records/demo-1")
    assert detail["record"]["ai_status"] == ("exclude" if exact_exclusion_quote else "pending")
    result = detail["ai"]
    assert len(result["rule_evaluations"]) == 16
    evidence = {item["rule_id"]: item for item in result["evidence"]}
    if exact_exclusion_quote:
        assert evidence["X02"]["effect"] == "excludes" and evidence["X02"]["quote_original"] == sample.QUOTE
    else:
        assert evidence["X02"]["effect"] == "context" and evidence["X02"]["quote_location_note"]
    assert evidence["I01"]["effect"] == "supports"
    assert evidence["I02"]["effect"] == "context" and evidence["I02"]["locations"][0]["pdf_page"] == 2
    assert "X04" not in evidence


def test_two_body_requests_and_pause_without_sending_a_third(review):
    ws, call, calls, behavior = review
    assert call("settings")["request_concurrency"] == 1
    for limit in (9, 500, 2):
        call("settings", "PUT", {"request_concurrency": limit})
        assert call("settings")["request_concurrency"] == limit
    for invalid in (0, 2.5, 501):
        with pytest.raises(ValueError):
            call("settings", "PUT", {"request_concurrency": invalid})

    sending = threading.Barrier(3, timeout=7)
    release = threading.Event()

    def hold_response(req):
        sending.wait()
        assert release.wait(7)
        return httpx.Response(200, json=sample.completion(json.loads(req.content)))

    behavior.extend([hold_response, hold_response])
    start(call)
    try:
        sending.wait()
        assert call("ai/pause", "POST")["state"] == "pausing"
    finally:
        release.set()
    result = done(call)
    assert result["reason"] == "paused" and result["success"] == result["sent"] == len(calls) == 2
    with closing(sqlite3.connect(ws.project/"ledger.sqlite3")) as db:
        assert db.execute("SELECT count(*) FROM requests WHERE status='running'").fetchone()[0] == 0


def test_paid_budget_stops_before_next_reservation(review):
    ws,call,calls,_ = review
    start(call,max_records=1)
    assert done(call)["success"]==1
    with closing(sqlite3.connect(ws.project/"ledger.sqlite3")) as db:
        reservation=db.execute("SELECT reserved FROM requests").fetchone()[0]
    start(call,budget_cny=(reservation+2000)/1000000)
    job = done(call)
    assert job["reason"]=="budget_limit" and job["sent"]==job["success"]==1 and len(calls)==2


def test_single_timeout_unknown_fee_continue_retry_and_invalid_evidence(review):
    ws,call,calls,behavior = review
    behavior.extend(["timeout","invalid","no_usage"])
    start(call,max_records=3)
    job = done(call)
    assert job["failed_ids"]==["demo-1","demo-2"] and job["success"]==1 and job["unknown_micro_cny"]>0
    assert call("records/demo-2")["record"]["ai_status"]=="failed" and not call("records/demo-2")["ai"]["evidence"]
    with closing(sqlite3.connect(ws.project/"ledger.sqlite3")) as db:
        assert [r[0] for r in db.execute("SELECT cost FROM requests ORDER BY rowid")]==[None,6400,None]
    call("ai/retry-failed","POST",{"scope":"all","budget_cny":2})
    assert done(call)["success"]==2 and len(calls)==5
    assert all(r["decision_status"]=="unreviewed" for r in ws.records())


def test_dismiss_failed_retry_keeps_history_and_allows_new_batch(review):
    _, call, calls, behavior = review
    behavior.append("invalid")
    start(call, max_records=1)
    failed = done(call)
    assert failed["retryable_failed_ids"] == ["demo-1"]
    dismissed = call("ai/dismiss-retry", "POST", {"task_id":failed["id"]})
    assert dismissed["failed_ids"] == ["demo-1"]
    assert dismissed["retryable_failed_ids"] == []
    assert call("records/demo-1")["record"]["ai_status"] == "failed"
    with pytest.raises(ValueError, match="没有需要重试"):
        call("ai/retry-failed", "POST", {"scope":"all", "budget_cny":2})
    assert len(calls) == 1
    start(call, max_records=1)
    assert done(call)["success"] == 1
    assert call("records/demo-2")["record"]["ai_status"] != "unscreened"
    start(call, source_ids=["demo-1"], max_records=1)
    assert done(call)["success"] == 1


def test_retry_ai_scope_uses_current_queue_across_runs(review, tmp_path):
    ws, call, calls, behavior = review
    behavior.append("timeout")
    start(call, max_records=1)
    failed = done(call)
    assert failed["retryable_failed_ids"] == ["demo-1"] and failed["unknown_micro_cny"] > 0
    start(call, scope="selected", source_ids=["demo-2", "demo-3"])
    latest = done(call)
    assert latest["success"] == 2 and latest["retryable_failed_ids"] == []
    event = call("records/demo-3/decision", "POST", {"state": "include", "note": "Keep the manual decision"})
    row = ws.review.base("demo-2")
    replacement = sample.make_pdf(tmp_path / "updated.pdf", row["title"], row["doi"], "Revised full text.")
    call("records/demo-2/replace-body", "POST", {"path": str(replacement)})
    assert [row["source_id"] for row in call("records?filter=retry_ai")["rows"]] == ["demo-1", "demo-2"]

    with pytest.raises(ValueError, match="当前队列"):
        start(call, scope="retry_ai", source_ids=["demo-4"])
    start(call, scope="retry_ai", budget_cny="0.000001")
    assert done(call)["reason"] == "budget_limit" and len(calls) == 3

    limited = start(call, scope="retry_ai", max_records=1)
    assert limited["target"] == 1 and done(call)["success"] == 1
    assert [row["source_id"] for row in call("records?filter=retry_ai")["rows"]] == ["demo-2"]
    rerun = start(call, scope="retry_ai")
    assert rerun["target"] == 1 and done(call)["success"] == 1 and len(calls) == 5
    snapshot = read(ws.project / "screening/runs" / rerun["id"] / "snapshot.json")
    assert snapshot["records"] == [{"source_id": "demo-2", "pdf_sha256": file_digest(replacement)}]
    assert call("records/demo-3")["history"][0] == event
    assert call("records/demo-4")["record"]["ai_status"] == "unscreened"
    with closing(sqlite3.connect(ws.project / "ledger.sqlite3")) as db:
        assert db.execute("SELECT status, cost FROM requests WHERE run_id=?", (failed["id"],)).fetchone() == (
            "usage_unknown", None)
    with pytest.raises(ValueError, match="没有可重跑"):
        start(call, scope="retry_ai")


def test_pausing_attachment_detection_releases_ai_batch(review, monkeypatch):
    _, call, calls, _ = review
    from literature_screen import supplement_acquisition

    entered = threading.Event()
    resume = threading.Event()
    checked = []
    def detect(ws, row):
        checked.append(row["source_id"])
        entered.set()
        assert resume.wait(5)
    monkeypatch.setattr(supplement_acquisition, "detect", detect)
    for sid in ("demo-1", "demo-2"):
        call(f"records/{sid}/decision", "POST", {"state":"include"})
    task = call("supplements/detect", "POST")
    try:
        assert entered.wait(5)
        assert call("ai/status")["blocking_supplement"]["id"] == task["id"]
        with pytest.raises(ValueError, match="补充材料任务"):
            start(call, max_records=1)
        assert call("supplements/detect/pause", "POST", {"task_id":task["id"]})["state"] == "pausing"
        assert call("ai/status")["blocking_supplement"]["state"] == "pausing"
        assert not calls
    finally:
        resume.set()
    deadline = time.monotonic() + 5
    while call("ai/status").get("blocking_supplement") and time.monotonic() < deadline:
        time.sleep(.025)
    assert "blocking_supplement" not in call("ai/status")
    assert checked == ["demo-1"]
    assert call("supplements")["job"]["reason"] == "paused"
    start(call, max_records=1)
    assert done(call)["success"] == 1


def test_replacement_invalidates_old_evidence_preserves_decision(review,tmp_path):
    ws,call,_,_ = review
    start(call,scope="1")
    assert done(call)["success"]==1
    old = call("records/demo-1")
    call("records/demo-1/decision","POST",{"state":"pending","note":"保留人工判断"})
    r = old["record"]
    path = sample.make_pdf(tmp_path/"replacement.pdf",r["title"],r["doi"],"Revised document for the same report.")
    call("records/demo-1/replace-body","POST",{"path":str(path),"expected_pdf_sha256":r["pdf_sha256"]})
    changed = call("records/demo-1")
    assert changed["record"]["ai_needs_review"] and changed["current"]["note"]=="保留人工判断"
    with pytest.raises(ValueError):
        call("records/demo-1/replace-body","POST",{"path":str(path),"expected_pdf_sha256":r["pdf_sha256"]})
    assert (ws.project/old["ai_meta"]["result_path"]).is_file()
    start(call,source_ids=["demo-1"],scope="1")
    assert done(call)["success"]==1 and not call("records/demo-1")["record"]["ai_needs_review"]


def test_pause_allows_human_decision_during_request(review):
    ws,call,calls,behavior = review
    entered,release = threading.Event(),threading.Event()
    def wait(req):
        entered.set()
        assert release.wait(6)
        return httpx.Response(200,json=sample.completion(json.loads(req.content)))
    behavior.append(wait)
    start(call)
    assert entered.wait(6)
    try:
        call("records/demo-1/decision","POST",{"state":"include"})
        with pytest.raises(ValueError):
            start(call)
        assert call("ai/pause","POST")["state"]=="pausing"
    finally:
        release.set()
    assert done(call)["reason"]=="paused" and len(calls)==1
    assert call("records/demo-1")["current"]["state"]=="include"


def test_multiple_undo_after_reopen_and_queue_anchor(review):
    ws,call,_,_ = review
    call("records/demo-2/decision","POST",{"state":"include"})
    call("records/demo-1/decision","POST",{"state":"include"})
    call("records/demo-1/decision","POST",{"state":"pending"})
    reopened = ProjectRegistry(ws.project.parent.parent).workspace(ws.project_id)
    for sid, state in (("demo-1","include"),("demo-1","unreviewed"),("demo-2","unreviewed")):
        target = reopened.review.undo_target()
        assert target["sid"]==sid
        event = reopened.review.decision(sid,{"event_id":target["id"],"revision":target["revision"]},undo=True)
        assert event["after"]["state"]==state
    assert not reopened.review.undo_target()
    assert reopened.screening_queue.page({"filter":"unreviewed","anchor":"demo-2"})["position"]==1


def test_unbound_sentence_is_not_an_exclusion_and_partial_retry_survives(review):
    ws,call,_,behavior=review
    def fake_quote(req):
        result=sample.completion(json.loads(req.content))
        message=result["choices"][0]["message"]
        payload=json.loads(message["content"])
        payload["evidence"][0]["source_quote"]="Invented conclusion absent from the source."
        message["content"]=json.dumps(payload)
        return httpx.Response(200,json=result)
    behavior.extend([fake_quote,"timeout"])
    start(call,scope="2")
    assert done(call)["failed_ids"]==["demo-1","demo-2"]
    assert call("records?filter=ai_exclude")["count"]==0
    call("ai/retry-failed","POST",{"scope":"all","max_records":1,"budget_cny":2})
    assert done(call)["failed_ids"]==["demo-2"]
    call("ai/retry-failed","POST",{"scope":"all","budget_cny":2})
    assert done(call)["failed_ids"]==[]


def test_restore_prior_body_ai_without_new_call_and_allow_free_tariff(review,tmp_path):
    ws,call,calls,_=review
    row=ws.review.base("demo-1")
    original=ws.project/"library/objects"/(row["pdf_sha256"]+".pdf")
    start(call,scope="1")
    assert done(call)["success"]==1
    original_result=call("records/demo-1")["ai_meta"]["result_sha256"]
    second=sample.make_pdf(tmp_path/"second.pdf",row["title"],row["doi"],"Second version for cache test.")
    call("records/demo-1/replace-body","POST",{"path":str(second)})
    start(call,scope="1")
    assert done(call)["success"]==1
    call("records/demo-1/replace-body","POST",{"path":str(original)})
    start(call,scope="range",range_expr="1")
    assert done(call)["sent"]==0 and len(calls)==2
    detail=call("records/demo-1")
    assert not detail["record"]["ai_needs_review"] and detail["ai_meta"]["result_sha256"]==original_result
    from decimal import Decimal
    assert screening_ai.response_charge({"usage":{"prompt_tokens":8,"completion_tokens":2}},[Decimal(0),Decimal(0)])[0]==0
    assert screening_ai.response_charge({},[Decimal(0),Decimal(0)])[0] is None
