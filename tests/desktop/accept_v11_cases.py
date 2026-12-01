"""Run v1.1 acceptance against registered PDF bytes in an isolated test project."""
import argparse
import io
import json
import time
from pathlib import Path
from unittest.mock import patch
from urllib.error import URLError

import httpx
from PIL import Image
from pypdf import PdfReader, PdfWriter
from reportlab.pdfgen.canvas import Canvas

from deepseek_screening import supplementary_sources
from deepseek_screening.common import write
from literature_screen import body_health
from literature_screen.desktop_server import DesktopAPI
from literature_screen.projects import ProjectRegistry, file_digest
from literature_screen.workspace import DesktopWorkspace

from m2_samples import workbook

FIRST, FONT, SUPPLEMENT = "12377644", "11956258", "27401892"
PMCID = "PMC5016069"
SUPPLEMENT_NAME = "supp_21_9_1085__index.html"


def wait(poll, run):
    deadline = time.monotonic() + 30
    while time.monotonic() < deadline:
        report = poll()
        if report["id"] == run["id"] and report["state"] == "stopped":
            return report
        time.sleep(.03)
    raise AssertionError("Acceptance job did not stop")


def make_raster_copy(source, raster_png, output, raster_page):
    with Image.open(raster_png) as page:
        raster = io.BytesIO()
        page.convert("RGB").save(raster, "PDF")
    raster.seek(0)
    raster_reader = PdfReader(raster)
    writer = PdfWriter()
    for number, page in enumerate(PdfReader(source).pages, 1):
        writer.add_page(raster_reader.pages[0] if number == raster_page else page)
    writer.write(output)


def run(source_root, source_id, target_root):
    source = ProjectRegistry(source_root).workspace(source_id)
    source_hash = file_digest(source.index_path)
    actual = {r["pmid"]:r for r in source.index()["records"] if r.get("pmid") in (FIRST, FONT, SUPPLEMENT)}
    assert set(actual) == {FIRST, FONT, SUPPLEMENT}
    assert source.project not in target_root.resolve().parents
    requests = []

    def completion(req):
        body = json.loads(req.content)
        requests.append(body["max_tokens"])
        assert body["model"] == "deepseek-flash" and body["max_tokens"] == 65_536
        if len(requests) == 1:
            return httpx.Response(200, json={
                "choices":[{"finish_reason":"length","message":{"content":'{"incomplete":'}}],
                "usage":{"prompt_tokens":13222,"completion_tokens":4096}})
        pack = json.loads(body["messages"][1]["content"])
        result = {"decision":"retain", "eligibility":"pending", "reason":"验收回放",
                  "evidence":[], "pending":[], "rule_checks":[{"rule_id":r["rule_id"], "status":"unclear",
                       "snippet_ids":[], "explanation":"此回放用于核验资格入口。"} for r in pack["rules"]]}
        return httpx.Response(200, json={
            "choices":[{"finish_reason":"stop","message":{"content":json.dumps(result, ensure_ascii=False)}}],
            "usage":{"prompt_tokens":13222,"completion_tokens":500}})

    desktop = DesktopWorkspace(target_root/"profile"/"pointer.json")
    desktop.onboard({"workspace_dir":str(target_root/"work"), "provider":"deepseek",
                     "model":"deepseek-flash", "input_rate":2, "output_rate":8, "api_key":"acceptance-fixture"})
    api = DesktopAPI(desktop, httpx.MockTransport(completion))
    reg = api.project_api.registry()
    ws = reg.workspace(reg.create("Literature-Screen v1.1 验收","multi-rct-v1")["project_id"])
    output = ws.directory("outputs/v11-acceptance")
    sids = {p: actual[p]["source_id"] for p in actual}

    def call(route, body=None):
        return api.dispatch("GET" if body is None else "POST", f"projects/{ws.project_id}/{route}", body or {})

    def article(pmid):
        return call("records/"+sids[pmid])

    def health(detail, action, issue):
        record = detail["record"]
        return call(f"records/{record['source_id']}/body-health", {
            "action":action, "issue":issue, "confirmed":True,
            "expected_pdf_sha256":record["pdf_sha256"], "expected_check_id":record.get("check_id", "")})

    def ai(**params):
        run = call("ai/start", {"scope":"all","budget_cny":2,**params})
        return wait(lambda:call("ai/status"), run)

    def supplements(action, pmid=None):
        run = call("supplements/"+action, {"source_ids":[sids[pmid]]} if pmid else {})
        return wait(lambda:call("supplements")["job"], run)

    def supplement_row(pmid):
        return next(r for r in call("supplements")["rows"] if r["pmid"] == pmid)

    case_order = (FIRST, FONT, SUPPLEMENT)
    listing = workbook(output/"验收文献.xlsx", [(i, sids[pmid], actual[pmid]["title"], actual[pmid]["doi"], pmid)
                                              for i, pmid in enumerate(case_order, 1)])
    call("import/list", {"preview_id":call("import/list",{"path":str(listing)})["preview_id"]})
    for pmid in case_order:
        path = source.reader.source(actual[pmid]["pdf_sha256"])
        call("import/pdfs", {"paths":[str(path)], "source_id":sids[pmid]})
        assert article(pmid)["record"]["pdf_sha256"] == actual[pmid]["pdf_sha256"]
    first = article(FIRST)
    assert first["page_count"] == 8 and first["record"]["ai_eligible"]
    assert ai(source_ids=[sids[FIRST]],budget_cny=".000001")["reason"] == "budget_limit" and requests == []
    result = ai(source_ids=[sids[FIRST]])
    diagnostic = article(FIRST)["ai"]["diagnostics"]
    assert diagnostic["failure_kind"] == "response_truncated" and diagnostic["finish_reason"] == "length"
    assert (diagnostic["prompt_tokens"], diagnostic["completion_tokens"]) == (13222,4096)
    assert result["confirmed_micro_cny"] == 59212 and not result["unknown_micro_cny"]
    call("records/"+sids[FIRST]+"/decision", {"state":"include"})

    replay = "timeout"

    def epmc(url, *limits):
        if url.endswith("/fullTextXML"):
            return (f'<article><article-id pub-id-type="pmc">{PMCID}</article-id>'
                    f'<supplementary-material><media href="{SUPPLEMENT_NAME}"/></supplementary-material></article>').encode()
        if url.endswith("/supplementaryFiles"):
            raise URLError(TimeoutError("replayed package interruption"))
        if replay == "positive":
            metadata = {"pmcid":PMCID, "doi":actual[SUPPLEMENT]["doi"], "id":SUPPLEMENT, "hasSuppl":"Y"}
        elif replay == "negative":
            metadata = {"doi":actual[FIRST]["doi"], "id":FIRST, "hasSuppl":"N"}
        else:
            raise URLError(TimeoutError("replayed metadata interruption"))
        return json.dumps({"resultList":{"result":[metadata]}}).encode()

    with patch.object(supplementary_sources, "_fetch", epmc), patch.object(
            supplementary_sources, "publisher_landing",
            return_value=("https://publisher.example/article", b'<html><article id="article-body">Article</article></html>')):
        assert not supplements("detect", FIRST)["failed"]
        timed_out = supplement_row(FIRST)
        assert timed_out["status"] == "ready" and timed_out["verdict"] == "已核查，正文未检出附件" and not timed_out["gaps"]
        assert timed_out["probes"][0]["exception_type"] == "TimeoutError"
        assert call("supplements")["counts"]["manual_needed"] == 0
        assert call("supplements?filter=manual_needed")["count"] == 0
        assert call("supplements/manual-complete", {"confirmed":True})["marked"] == 0
        assert supplements("fetch")["total"] == 0
        replay = "negative"
        assert not supplements("detect", FIRST)["failed"]
        negative = supplement_row(FIRST)
        assert negative["status"] == "ready" and negative["verdict"] == "已核查，正文未检出附件" and not negative["gaps"]
        assert call("supplements?filter=ready")["count"] == 1
        assert negative["probe_history"][0]["probes"] == timed_out["probes"]

        replay = "positive"
        call("records/"+sids[SUPPLEMENT]+"/decision", {"state":"include"})
        assert not supplements("detect", SUPPLEMENT)["failed"]
        pending = supplement_row(SUPPLEMENT)
        assert pending["status"] == "detected"
        assert pending["channels"][0]["state"] == "found"
        gap = pending["gaps"][0]
        assert gap["name"] == SUPPLEMENT_NAME
        assert supplements("fetch")["total"] == 1
        assert supplement_row(SUPPLEMENT)["status"] == "manual_needed"
        upload = output/"补传验证样本.pdf"
        fixture = Canvas(str(upload))
        fixture.drawString(72,720,"Artwork generated for upload binding acceptance only.")
        fixture.save()
        call("supplements/upload", {"source_id":sids[SUPPLEMENT],"path":str(upload),"reference":gap["key"]})
        uploaded = supplement_row(SUPPLEMENT)
        assert not uploaded["gaps"] and uploaded["files"][0]["provenance"][0]["reference"] == gap["key"]

    font = article(FONT)
    assert font["page_count"] == 9 and font["body_health"]["remaining"] == [body_health.FONT]
    assert ai(source_ids=[sids[FONT]])["sent"] == 0
    original = ws.reader.source(font["record"]["pdf_sha256"])
    affected = [s["pdf_page"] for s in font["diagnosis"]["quality_evidence"] if s["issue"] == body_health.FONT]
    assert affected
    rendered = call(f"files/{font['record']['pdf_sha256']}/page?p={affected[0]}")
    (output/f"{FONT}-p{affected[0]}.png").write_bytes(rendered)
    health(font, "confirm", body_health.FONT)
    approved = article(FONT)
    assert approved["diagnosis"] == font["diagnosis"] and approved["record"]["ai_eligible"]
    assert approved["body_health"]["history"][0]["pdf_sha256"] == font["record"]["pdf_sha256"]
    assert ai(scope="range",range_expr="2",max_records=1)["success"] == 1
    assert ai(source_ids=[sids[FONT]])["success"] == 1

    rasterized = next((p for p in range(2,10) if p not in affected), 2)
    raster_png = output/f"{FONT}-scan-source.png"
    raster_png.write_bytes(call(f"files/{font['record']['pdf_sha256']}/page?p={rasterized}"))
    scan = output/f"{FONT}-scan-copy.pdf"
    make_raster_copy(original, raster_png, scan, rasterized)
    call(f"records/{sids[FONT]}/replace-body", {"path":str(scan), "expected_pdf_sha256":font["record"]["pdf_sha256"]})
    blocked = article(FONT)
    assert blocked["page_count"] == 9 and not blocked["record"]["ai_eligible"]
    assert not blocked["body_health"]["confirmed"] and "low_text_or_scanned_page" in blocked["body_health"]["remaining"]
    assert ai(source_ids=[sids[FONT]])["sent"] == 0
    health(blocked, "manual", "low_text_or_scanned_page")
    assert article(FONT)["body_health"]["manual"]
    assert file_digest(source.index_path) == source_hash

    evidence = {"source_project":source_id, "test_project":ws.project_id, "model_transport":"mock",
        "12377644":{"pages":8, "diagnostics":diagnostic, "settled_micro_cny":result["confirmed_micro_cny"],
                    "timeout":timed_out["verdict"],"hasSuppl_N":negative["verdict"],"manual_gaps":0},
        "27401892":{"body_clue_page":pending["channels"][0]["page"],"public_attachment":SUPPLEMENT_NAME,
                    "fetch_scope":1,"manual_upload_ref":gap["key"],"remaining":len(uploaded["gaps"])},
        "11956258":{"pages":9,"font_pages":affected,"single_and_batch":True,"raster_page":rasterized,
                    "replacement_blocks_ai":True,"manual_review":True}}
    write(output/"acceptance.json", evidence)
    print(json.dumps(evidence, ensure_ascii=False))
    print(output)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("source_root", type=Path)
    parser.add_argument("source_project")
    parser.add_argument("acceptance_root", type=Path)
    args = parser.parse_args()
    run(args.source_root, args.source_project, args.acceptance_root)
