import io
import json
import zipfile

import pytest
from PIL import Image
from openpyxl import Workbook
from reportlab.pdfgen import canvas

from literature_screen import supplement_store as store
from test_milestone_4 import job, project
import supplement_samples as samples
from test_supplement_handoff import action, prepare


def test_queue_partition_and_next_page(project, tmp_path):
    ws, _, call, _ = project
    def check(first, second):
        data = call("supplements?bucket=all")
        assert [r["bucket"] for r in data["rows"]] == [first, second]
        assert set(data["bucket_counts"]) == {"review", "incomplete", "unchecked", "complete"}
        assert sum(data["bucket_counts"].values()) == data["counts"]["all"] == 2
        for bucket, count in data["bucket_counts"].items():
            assert call("supplements?bucket="+bucket)["count"] == count
    check("unchecked", "unchecked")
    path = tmp_path/"outcome.csv"
    path.write_text("group,outcome\nA,10", "utf8")
    for sid in ("demo-1", "demo-2"):
        store.receive(ws, sid, path, "交接包")
    check("review", "review")
    nxt = call("supplements?bucket=review&next_review_after=demo-1&limit=1")
    assert nxt["focus_id"] == "demo-2" and nxt["offset"] == 1
    d = store.dossier(ws, "demo-1")
    sha = d["files"][0]["sha256"]
    d["references"].append({"key":"r1","name":"Extra","url":"https://example.org/s1"})
    store.save(ws, d)
    check("incomplete", "review")
    assert call()["auto_count"] == 1 and call()["review_files"] == 1
    assert call("supplements?bucket=incomplete&lane=manual")["count"] == 0
    store.mark_missing(ws, "demo-1", "r1", store.REASONS[0])
    check("review", "review")
    call("supplements/classify/override","POST",{"source_id":"demo-1","sha256":sha,"classification":"results"})
    check("complete", "review")
    call("supplements/classify/override","POST",{"source_id":"demo-2","sha256":sha,"classification":"non_result"})
    check("complete", "complete")


def test_export_includes_open_work_across_pages_in_the_active_scope(project):
    ws, _, call, _ = project
    data = store.dossier(ws, "demo-1")
    data["pmcid"] = "PMC1001"
    data["references"].append({"key":"open","name":"Data supplement"})
    store.save(ws, data)
    exported = json.loads(call("supplements/missing.json?include_pending=false&limit=1"))
    assert exported == [{key: (data["pmcid"] if key=="pmcid" else ws.review.base("demo-1").get(key) or "")
                         for key in ("source_id", "doi", "pmid", "pmcid", "title")}]
    exported = json.loads(call("supplements/missing.json?include_pending=true&limit=1"))
    assert [r["source_id"] for r in exported] == ["demo-1", "demo-2"]
    store.mark_missing(ws, "demo-1", "open", store.REASONS[0])
    assert json.loads(call("supplements/missing.json?include_pending=false")) == []


def test_ignore_remaining_gaps_is_article_bound_and_closes_only_missing_gate(project):
    ws, _, call, _ = project
    data = store.dossier(ws, "demo-1")
    data["references"] = [{"key":k,"name":"Supplement "+k} for k in ("A", "B", "C")]
    data["resolutions"]["A"] = {"reason":store.REASONS[0],"at":"previous"}
    store.save(ws, data)
    before = call("delivery/preview")
    assert any(e["check"]=="missing" and e["source_id"]=="demo-1" for e in before["errors"])
    with pytest.raises(ValueError, match="已变化"):
        call("supplements/ignore-gaps","POST",{"source_id":"demo-1","references":["B"]})
    payload = {"source_id":"demo-1","references":["B","C"]}
    assert call("supplements/ignore-gaps","POST",payload) == {"ignored":2}
    assert call("supplements/ignore-gaps","POST",payload) == {"ignored":0}
    changed = store.dossier(ws,"demo-1")
    assert changed["resolutions"]["A"] == data["resolutions"]["A"]
    assert all(changed["resolutions"][k]["reason"]==store.IGNORED_GAP for k in ("B","C"))
    assert changed["gap_reviews"] == [{"action":"ignore","references":["B","C"],"at":changed["resolutions"]["B"]["at"]}]
    assert call("supplements?bucket=complete")["rows"][0]["source_id"]=="demo-1"
    after = call("delivery/preview")
    assert after["errors"] == [e for e in before["errors"] if e["check"]!="missing" or e["source_id"]!="demo-1"]
    assert store.IGNORED_GAP in after["rows"][0]["missing_reasons"]


def test_adopt_only_current_located_suggestions_and_keep_manual_history(project, tmp_path):
    ws, _, call, _ = project
    sid = "demo-1"
    specs = [("results",True), ("non_result",True), ("results",False), ("unclear",False), ("mixed",True)]
    high, hashes = [], []
    for index, (kind, located) in enumerate(specs):
        path = tmp_path/f"supplement-{index}.txt"
        path.write_text(samples.RESULT+str(index),"utf8")
        store.receive(ws,sid,path,"fixture")
        item = store.dossier(ws,sid)["files"][-1]
        hashes.append(item["sha256"])
        if located and index<2:
            high.append(item["sha256"])
        if index==4:
            store.classify_file(ws,sid,item["sha256"],{"classification":kind,"classification_origin":"manual"})
            continue
        store.classify_file(ws,sid,item["sha256"],{"classification":kind,"classification_origin":"automatic",
            "classified_at":"fixture","run_id":"old-run","rules_sha256":ws.info()["rules_sha256"],
            "chunks":[{"classification":kind,"classification_quote_spans":[{"quote":samples.RESULT}] if located else [],
                       "classification_validation_error":"" if located else "引文未定位"}]})
    view = call("supplements?bucket=review")["rows"][0]
    assert view["review_count"]==4
    assert [f["sha256"] for f in view["files"] if f["high_confidence"]] == high
    route = "supplements/classify/adopt"
    item = view["files"][1]
    object_path = ws.project/item["path"]
    raw = object_path.read_bytes()
    object_path.write_bytes(b"changed")
    with pytest.raises(ValueError,match="指纹"):
        call(route,"POST",{"source_id":sid})
    assert store.dossier(ws,sid)["files"][0]["classification_origin"]=="automatic"
    object_path.write_bytes(raw)
    assert call(route,"POST",{"source_id":sid})=={"adopted":high}
    assert call(route,"POST",{"source_id":sid})=={"adopted":[]}
    view = call("supplements?bucket=review")["rows"][0]
    assert view["review_count"]==2
    first, second, weak, unclear, manual = view["files"]
    assert first["reviews"][-1]["adopted_ai"]["run_id"]=="old-run" and len(first["reviews"])==2
    assert first["classification"]=="results" and second["classification"]=="non_result"
    assert weak["classification_origin"]==unclear["classification_origin"]=="automatic"
    assert manual["classification"]=="mixed" and len(manual["reviews"])==1
    call("supplements/classify/override","POST",{"source_id":sid,"sha256":hashes[0],"classification":"non_result"})
    revised = call("supplements?bucket=review")["rows"][0]["files"][0]
    assert revised["classification"]=="non_result" and "adopted_ai" not in revised
    assert revised["reviews"][-2]["adopted_ai"]["run_id"]=="old-run"


def test_ai_precheck_is_limited_to_new_or_invalidated_files(project, tmp_path):
    ws, _, call, requests = project
    for i in (1,2):
        path = tmp_path/f"outcome-{i}.txt"
        path.write_text(samples.RESULT+str(i),"utf8")
        store.receive(ws,"demo-1",path,"fixture")
    item = store.dossier(ws,"demo-1")["files"][0]
    store.classify_file(ws,"demo-1",item["sha256"],{"classification":"unclear","classification_origin":"automatic",
        "rules_sha256":ws.info()["rules_sha256"],"classification_evidence":"需要人工核对"})
    result = job(call,"classify/start",max_files=2,budget_cny=2,pending_only=True)
    assert result["total"]==result["done"]==len(requests)==1
    assert call()["progress"]["pending_ai"]==0 and call()["progress"]["pending_review"]==2


@pytest.mark.parametrize("suffix", ["txt", "csv", "xlsx", "docx", "png", "tif", "pdf"])
def test_bound_file_preview(project, tmp_path, suffix):
    import zipfile
    ws, _, call, _ = project
    path = tmp_path/("attachment."+suffix)
    if suffix in ("png","tif"):
        Image.new("RGB",(60,40),"green").save(path)
    elif suffix=="pdf":
        doc = canvas.Canvas(str(path)); doc.drawString(20,700,"Outcome"); doc.save()
    elif suffix=="xlsx":
        book=Workbook(); book.active.append(["Outcome",23]); book.save(path)
    elif suffix=="docx":
        with zipfile.ZipFile(path,"w") as doc:
            doc.writestr("word/document.xml", '<w:document xmlns:w="urn:w"><w:p><w:t>Outcome</w:t></w:p></w:document>')
    else:
        path.write_text("Outcome,23","utf8")
    store.receive(ws,"demo-1",path,"fixture")
    sha = store.dossier(ws,"demo-1")["files"][0]["sha256"]
    query = "?source_id=demo-1&sha256="+sha
    registered = call("supplements/file/path"+query)["path"]
    assert registered.endswith("."+suffix)
    if suffix in ("png","tif","pdf"):
        with Image.open(io.BytesIO(call("supplements/file/page"+query))) as img:
            assert img.format=="PNG" and img.width > 0
    else:
        assert "Outcome" in call("supplements/file/preview"+query)["text"]
    with pytest.raises(ValueError):
        call("supplements/file/path"+query.replace("demo-1","demo-2"))
    from pathlib import Path
    Path(registered).write_bytes(b"changed fixture")
    with pytest.raises(ValueError, match="指纹"):
        call("supplements/file/path"+query)


def test_external_attachment_evidence_round_trip(project, tmp_path):
    ws, _, call, _ = project
    sid = "demo-1"
    pdf = tmp_path / "table.pdf"
    sheet = tmp_path / "plan.csv"
    sheet.write_text("Week,Procedure\n4,Visit", encoding="utf-8")
    c = canvas.Canvas(str(pdf))
    c.drawString(40, 700, "Table 1. Response rate 34%")
    c.save()
    for p in (pdf, sheet):
        store.receive(ws, sid, p, "交接包")
    store.receive(ws, "demo-2", pdf, "交接包")
    package = tmp_path / "attachments.zip"
    route = "supplements/external-review/"
    assert call(route+"export", "POST", {"path": str(package), "include_pending": False})["total"] == 2
    with zipfile.ZipFile(package) as archive:
        manifest = json.loads(archive.read("manifest.json"))
        reply = json.loads(archive.read("response_template.json"))
        for item, entry in zip(reply["results"], manifest["records"]):
            is_pdf = entry["filename"] == pdf.name
            assert archive.read(entry["file"]) == (pdf if is_pdf else sheet).read_bytes()
            item.update(classification="mixed" if is_pdf else "non_result", reason="含疗效结果" if is_pdf else "仅列访视安排",
                        evidence=[{"location":"Table 1" if is_pdf else "A2:B2", "pdf_page":2 if is_pdf else None,
                                   "quote":"Response rate 34%" if is_pdf else "4,Visit"}])
    answer = tmp_path / "answer.json"
    def submit():
        answer.write_text(json.dumps(reply), "utf-8")
        return call(route+"import", "POST", {"path": str(answer)})
    report = submit()
    assert report["imported"] == 1 and "物理页码" in report["errors"][0]
    scanned = next(r for r in reply["results"] if r["classification"] == "mixed")
    scanned["evidence"][0]["pdf_page"] = 1
    evidence = scanned.pop("evidence")
    assert "原件证据" in submit()["errors"][0]
    scanned["evidence"] = evidence
    assert submit() == {"imported": 1, "unchanged": 1, "errors": [], "first_source_id": sid}
    assert submit()["unchanged"] == 2
    row = call("supplements?bucket=review&include_pending=false")["rows"][0]
    assert row["review_count"] == 2 and {f["classification"] for f in row["files"]} == {"mixed", "non_result"}
    assert all(f["classification_origin"] == "external_multimodal" and f["external_evidence"] for f in row["files"])
    assert len([e for e in call("delivery/preview")["errors"] if "外部 AI" in e["problem"]]) == 2
    call("supplements/classify/override", "POST", {"source_id": sid, "sha256": scanned["sha256"], "classification": "mixed"})
    scanned["reason"] = "新的理由"
    assert "人工决定" in submit()["errors"][0]
    reviewed = store.dossier(ws, sid)["files"]
    assert sum(store.needs_review(f) for f in reviewed) == 1
    assert any(h.get("external_evidence") == evidence for f in reviewed for h in f["reviews"])


def test_handoff_preview_file_and_title_are_display_only(project, tmp_path):
    ws, call, folder, _, row = prepare(project, tmp_path)
    preview = action(call, folder)
    displayed, = preview["rows"]
    assert displayed["title"] == ws.review.base("demo-1")["title"]
    assert displayed["added_filenames"] == displayed["filenames"]
    assert displayed["filenames"] == [f["name"] for f in row["files"]]
    result = action(call, folder, confirmed=True, token=preview["token"])
    assert "filenames" not in result["rows"][0]
    assert result["receipt_id"] == action(call, folder, confirmed=True, token=preview["token"])["receipt_id"]
