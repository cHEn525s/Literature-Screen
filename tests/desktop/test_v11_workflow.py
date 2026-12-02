import json
from urllib.error import HTTPError, URLError

import httpx
import pytest
from pypdf import PdfReader, PdfWriter

from deepseek_screening import pdf_identity, supplementary_sources
from deepseek_screening.common import read, write
from literature_screen import body_health, supplement_acquisition, supplement_store
from literature_screen.projects import ProjectRegistry

import review_samples
from test_milestone_3 import done, review, start
from test_milestone_4 import job, project


@pytest.mark.parametrize(("mode", "kind", "message"), [
    ("length", "response_truncated", "截断"),
    ("json", "json_parse_failed", "JSON"),
    ("rules", "validation_failed", "规则或引文"),
    ("quote", "validation_failed", "规则或引文"),
    ("timeout", "request_failed", "请求失败"),
    ("http", "request_failed", "请求失败"),
    ("envelope", "json_parse_failed", "JSON"),
])
def test_failure_diagnostics_are_archived_per_source(review, mode, kind, message):
    ws, call, _, behavior = review
    private = "sk-response-must-not-leak"

    def respond(req):
        if mode == "timeout":
            raise httpx.ReadTimeout(private)
        if mode == "http":
            return httpx.Response(429, text=private)
        if mode == "envelope":
            return httpx.Response(200, text=private)
        payload = review_samples.completion(json.loads(req.content), bad=mode == "rules")
        choice = payload["choices"][0]
        if mode == "length":
            choice.update(finish_reason="length", message={"content": private})
        elif mode == "json":
            choice["message"]["content"] = '{"invalid":"' + private
        elif mode == "quote":
            content = json.loads(choice["message"]["content"])
            content["evidence"][0]["source_quote"] = "No such source sentence."
            choice["message"]["content"] = json.dumps(content)
        return httpx.Response(200, json=payload)

    behavior.append(respond)
    start(call, source_ids=["demo-1", "demo-2"])
    run = done(call)
    assert run["failed_ids"] == ["demo-1"] and run["success"] == 1
    detail = call("records/demo-1")
    assert message in detail["ai"]["reason"]
    diagnostic = detail["ai"]["diagnostics"]
    assert diagnostic["failure_kind"] == kind
    archive = ws.project / detail["ai_meta"]["result_path"]
    assert read(archive)["diagnostics"] == diagnostic and private not in archive.read_text("utf-8")
    if mode in ("length", "json", "rules", "quote"):
        assert diagnostic["finish_reason"] == ("length" if mode == "length" else "stop")
        assert (diagnostic["prompt_tokens"], diagnostic["completion_tokens"]) == (1200, 500)
        assert run["unknown_micro_cny"] == 0
    else:
        assert diagnostic["completion_tokens"] is None and run["unknown_micro_cny"] > 0
    if mode == "http":
        assert diagnostic["http_status"] == 429
    if mode == "timeout":
        assert diagnostic["exception_type"] == "ReadTimeout"
    if mode in ("rules", "quote"):
        errors = detail["ai"]["final_validation_errors"]
        assert errors and diagnostic["errors"] == errors
        assert any(("invented" if mode == "rules" else "原句未能") in error for error in errors)
    assert call("records/demo-2")["ai"]["diagnostics"]["completion_tokens"] == 500


@pytest.mark.parametrize("scenario", ["timeout", "http", "no_xml", "xml_404", "xml_checked"])
def test_epmc_probe_details_and_no_phantom_gap(project, monkeypatch, scenario):
    ws, _, call, _ = project
    sid = "demo-1"
    doi = ws.review.base(sid)["doi"]

    def epmc(url, *limits):
        if "fullTextXML" in url:
            if scenario == "xml_404":
                raise HTTPError(url, 404, "test", {}, None)
            return b'<article><article-id pub-id-type="pmc">PMC123</article-id></article>'
        if scenario == "timeout":
            raise URLError(TimeoutError("connection detail"))
        if scenario == "http":
            raise HTTPError(url, 503, "test", {}, None)
        pmcid = "" if scenario == "no_xml" else "PMC123"
        return json.dumps({"resultList":{"result":[{"doi":doi,"pmcid":pmcid,"hasSuppl":"N"}]}}).encode()

    monkeypatch.setattr(supplementary_sources, "_fetch", epmc)
    monkeypatch.setattr(supplementary_sources, "publisher_landing",
                        lambda *args: ("https://publisher.test/article", b'<html><article id="article-body">Article</article></html>'))
    assert job(call, "detect", source_ids=[sid])["failed"] == 0
    data = call("supplements?include_pending=false")
    row = data["rows"][0]
    assert data["counts"]["manual_needed"] == data["counts"]["detected"] == 0
    assert not row["gaps"] and not row["files"]
    assert call("supplements?filter=manual_needed")["count"] == 0
    assert call("supplements/manual-complete", "POST", {"confirmed":True})["marked"] == 0
    assert job(call, "fetch", source_ids=[sid])["skipped"] == 1
    metadata = next(p for p in row["probes"] if p["stage"] == "metadata")
    assert metadata["elapsed_ms"] >= 0
    epmc_detail = next(c["detail"] for c in row["channels"] if c["key"] == "epmc")
    if scenario in ("timeout", "http"):
        assert row["verdict"] == "已核查，正文未检出附件" and row["status"] == "ready"
        assert metadata["exception_type"] == ("TimeoutError" if scenario == "timeout" else "HTTPError")
        assert metadata["http_status"] == (503 if scenario == "http" else None)
        assert "超时" in epmc_detail if scenario == "timeout" else "请求失败" in epmc_detail
    else:
        assert row["verdict"] == "已核查，正文未检出附件" and row["status"] == "ready"
        assert call("supplements?filter=ready")["rows"][0]["source_id"] == sid
        if scenario == "xml_checked":
            assert "全文 XML，未检出" in epmc_detail
        else:
            assert epmc_detail == "Europe PMC 未标记补充材料"
        if scenario == "xml_404":
            assert row["probes"][1]["http_status"] == 404


def test_body_first_verdict_and_auxiliary_fallback(project, monkeypatch):
    ws, _, call, _ = project
    # Make demo-2 missing body to verify incomplete/missing body stays "附件待核实"
    index = ws.index()
    rec2 = next(r for r in index["records"] if r["source_id"] == "demo-2")
    rec2.update(body_status="missing", pdf_sha256="", check_id="")
    write(ws.index_path, index, immutable=False)
    # 1. Body completely checked with no clues + both auxiliary sources fail -> ready ("已核查，正文未检出附件")
    monkeypatch.setattr(supplementary_sources, "_fetch", lambda *a, **k: (_ for _ in ()).throw(URLError(TimeoutError("epmc"))))
    monkeypatch.setattr(supplementary_sources, "publisher_landing", lambda *a, **k: None)
    assert job(call, "detect", source_ids=["demo-1", "demo-2"])["failed"] == 0
    rows = {r["source_id"]: r for r in call("supplements?include_pending=true")["rows"]}
    first, second = rows["demo-1"], rows["demo-2"]
    assert first["verdict"] == "已核查，正文未检出附件" and first["status"] == "ready"
    assert not first["gaps"] and any(c["key"] == "epmc" and "超时" in c["detail"] for c in first["channels"])
    # 2. Body missing / incomplete + auxiliary failed -> needs_verification ("附件待核实"), excluded from manual_needed & closure
    assert second["verdict"] == "附件待核实" and second["status"] == "needs_verification" and not second["gaps"]
    counts = call("supplements?include_pending=true")["counts"]
    assert counts["ready"] == 1 and counts["needs_verification"] == 1
    assert counts["manual_needed"] == 0 and counts["detected"] == 0
    assert call("supplements/manual-complete", "POST", {"confirmed": True})["marked"] == 0
    # 3. Legacy saved dossier with body=miss and unknown aux projects directly under the new verdict
    data = supplement_store.dossier(ws, "demo-1")
    data["status"] = "needs_verification"
    data["channels"]["body"] = {"state": "miss", "detail": "逐页核查 8 页，未检出附件引用", "pdf_sha256": ws.review.base("demo-1")["pdf_sha256"]}
    data["channels"]["epmc"] = {"state": "unknown", "detail": "Europe PMC 元数据请求超时"}
    data["channels"]["publisher"] = {"state": "unknown", "detail": "出版社页面自动核查未完成"}
    write(ws.project / "supplementary/records/demo-1.json", data, immutable=False)
    migrated = call("supplements?filter=ready")["rows"][0]
    assert migrated["source_id"] == "demo-1" and migrated["verdict"] == "已核查，正文未检出附件"


@pytest.mark.parametrize(("page_path", "markup", "status"), [
    ("/article", '<section id="article-body">Full text</section>', "no_file_links_seen"),
    ("/doi/abs/10.1234/article", '<section id="article-body">Abstract</section>', "attachment_area_unverified"),
    ("/article", '<section id="article-body"><button>Supplementary materials</button></section>', "attachment_area_unverified"),
    ("/article", '<script type="application/ld+json">{"supplementaryMaterial":{"contentUrl":"/extra.pdf"}}</script>', "links_found"),
])
def test_publisher_result_requires_article_coverage(page_path, markup, status):
    url = "https://publisher.example" + page_path
    log = []
    supplementary_sources.publisher_links(url, markup.encode(), log, lambda *args: None,
                                          formats={".pdf"}, max_file=1024, verify_negative=True)
    assert log[-1]["status"] == status


def test_publisher_reuses_mapped_links_and_reports_http_failure(monkeypatch):
    row = {"doi":"10.1234/article", "title":"Trial title"}
    urls = []
    def fetch(url, limit):
        urls.append(url)
        if url == "https://archive.example/stale":
            return url, "text/html", b'<meta name="citation_doi" content="10.1234/wrong">'
        if url == "https://publisher.example/article":
            return url, "text/html", b'<meta name="citation_doi" content="10.1234/article">'
        raise HTTPError("https://publisher.example/denied", 403, "test", {}, None)
    monkeypatch.setattr(supplementary_sources, "_fetch_public", fetch)
    log = [{"stage":"metadata", "status":"matched", "publisher_urls":["https://publisher.example/article"]}]
    landing = supplementary_sources.publisher_landing(row, log, "http://archive.example/stale")
    assert landing[0] == "https://publisher.example/article"
    assert urls == ["https://archive.example/stale", "https://publisher.example/article"]
    assert log[-1]["status"] == "unavailable"
    log = []
    assert supplementary_sources.publisher_landing(row, log, "") is None
    assert log[-1]["http_status"] == 403 and "自动读取受限" in log[-1]["detail"]
    assert supplementary_sources._publisher_https("http://publisher.example:80/article") == "https://publisher.example/article"


def test_targeted_upload_resolves_only_the_selected_reference(project, tmp_path):
    ws, _, call, _ = project
    from supplement_samples import archives_online

    with archives_online():
        job(call, "detect", source_ids=["demo-1"])
    row = call()["rows"][0]
    assert row["status"] == "detected" and len(row["gaps"]) == 2
    first, other = row["gaps"]
    file = tmp_path / other["name"]
    file.write_text("Synthetic attachment for the chosen item.", encoding="utf-8")
    call("supplements/upload", "POST", {"source_id":row["source_id"], "path":str(file), "reference":first["key"]})
    remaining = call()["rows"][0]["gaps"]
    assert [r["key"] for r in remaining] == [other["key"]]
    committed = supplement_store.dossier(ws, row["source_id"])
    assert committed["resolutions"][first["key"]]["hashes"] == [committed["files"][0]["sha256"]]
    assert committed["files"][0]["provenance"][0]["reference"] == first["key"]


def test_legacy_unverified_article_closure_is_not_a_missing_item(project):
    ws, _, call, _ = project
    sid = "demo-1"
    data = supplement_store.dossier(ws, sid)
    for channel in data["channels"].values():
        channel["state"] = "unknown"
    data.update(status="unobtainable", resolutions={"article":{"reason": "人工补齐后仍无法取得"}},
                verification={"kind":"verification_required"}, checked_at="2026-11-30")
    write(ws.project / "supplementary/records" / f"{sid}.json", data, immutable=False)
    row = call()["rows"][0]
    assert row["status"] == "needs_verification" and not row["verification"] and not row["gaps"]
    restarted = ProjectRegistry(ws.project.parent.parent).workspace(ws.project_id)
    assert restarted.records()[0]["supp_status"] == "needs_verification"


@pytest.mark.parametrize("code", [
    "font_encoding_artifacts_review", "title_not_corroborated", "own_doi_conflict", "own_pmid_conflict",
    "proof_manuscript_or_preprint_review", "pagination_requires_review", "wrong_attachment", "not_main_article",
    "supplement_or_appendix", "protocol", "abstract_or_poster", "error_or_access_page", "low_text_or_scanned_page",
    "garbled_text", "ai_text_unusable", "identity_text_unreadable", "pdf_not_found", "invalid_pdf_sha256",
    "pdf_sha256_mismatch", "stored_pdf_sha256_mismatch", "pdf_parse_or_extract_failed", "encrypted_pdf",
    "not_pdf_bytes", "pdf_too_large", "pdf_page_limit", "unverified_pdf", "handoff_review", "body_missing",
    "body_unobtainable", "future_inspector_code",
])
def test_all_body_issue_displays_have_chinese_explanation_and_actions(code):
    desc = body_health.describe(code, {}, True)
    assert desc["code"] == code and all(desc[field] for field in ("title", "impact", "next_step"))
    assert all(code not in desc[field] for field in ("title", "impact", "next_step"))
    assert {"replace", "manual"} <= set(desc["actions"])
    assert ("confirm" in desc["actions"]) == (code in {
        body_health.FONT, "title_not_corroborated", "own_doi_conflict", "own_pmid_conflict",
        "proof_manuscript_or_preprint_review", "pagination_requires_review", "unverified_pdf", "handoff_review",
        "not_main_article", "supplement_or_appendix", "protocol", "abstract_or_poster"})
    assert ("confirm_protocol" in desc["actions"]) == (code == "protocol")
    if code == "future_inspector_code":
        assert "未识别" in desc["title"] and "recheck" in desc["actions"]
    if code in ("encrypted_pdf", "pdf_too_large", "not_pdf_bytes", "pdf_page_limit", "pdf_parse_or_extract_failed"):
        assert body_health.describe("identity_text_unreadable", {"technical_error":code}, True)["title"] == desc["title"]


def health_action(call, detail, action, issue="", **extra):
    row = detail["record"]
    return call(f"records/{row['source_id']}/body-health", "POST", {
        "action":action, "issue":issue, "confirmed":True,
        "expected_pdf_sha256":row["pdf_sha256"], "expected_check_id":row.get("check_id", ""), **extra})


def replace_body(call, sid, pdf):
    original = call(f"records/{sid}")["record"]
    return call(f"records/{sid}/replace-body", "POST", {
        "path":str(pdf), "expected_pdf_sha256":original["pdf_sha256"]})


def test_same_pdf_review_preserves_findings_and_enables_batch_and_single(review, tmp_path):
    ws, call, _, _ = review
    sid = "demo-1"
    original = call(f"records/{sid}")
    row = original["record"]
    pdf = review_samples.make_pdf(tmp_path/"encoding.pdf", row["title"], row["doi"], "Proportion was /H1234 12.")
    replace_body(call, sid, pdf)
    detail = call(f"records/{sid}")
    assert not detail["record"]["ai_eligible"]
    assert {v["pdf_page"] for v in detail["diagnosis"]["quality_evidence"]} == {1, 2, 3}
    start(call, source_ids=[sid])
    assert done(call)["sent"] == 0
    health_action(call, detail, "confirm", body_health.FONT)
    reviewed = call(f"records/{sid}")
    saved = reviewed["body_health"]["history"][0]
    assert saved["pdf_sha256"] == detail["record"]["pdf_sha256"] and saved["confirmed_at"]
    assert saved["issues"] == [body_health.FONT] and reviewed["diagnosis"] == detail["diagnosis"]
    assert reviewed["record"]["body_status"] == "anomaly" and reviewed["record"]["ai_eligible"]
    restarted = ProjectRegistry(ws.project.parent.parent).workspace(ws.project_id)
    assert restarted.review.detail(sid)["record"]["ai_eligible"]
    start(call, scope="range", range_expr="1", max_records=1)
    assert done(call)["success"] == 1
    start(call, source_ids=[sid])
    assert done(call)["success"] == 1
    replace_body(call, sid, tmp_path/"fixtures"/f"{sid}.pdf")
    replace_body(call, sid, pdf)
    current = call(f"records/{sid}")
    assert not current["record"]["ai_eligible"] and not current["body_health"]["confirmed"]


def test_review_specific_issue_leaves_other_blockers_and_detects_scans(review, tmp_path):
    _, call, _, _ = review
    sid = "demo-1"
    row = call(f"records/{sid}")["record"]
    source = review_samples.make_pdf(tmp_path/"doi-and-font.pdf", row["title"], "10.4321/different", "/H4567 numbers")
    replace_body(call, sid, source)
    both = call(f"records/{sid}")
    assert set(both["body_health"]["remaining"]) == {body_health.FONT, "own_doi_conflict"}
    health_action(call, both, "confirm", body_health.FONT)
    partial = call(f"records/{sid}")
    assert partial["body_health"]["remaining"] == ["own_doi_conflict"] and not partial["record"]["ai_eligible"]
    health_action(call, partial, "confirm", "own_doi_conflict")
    confirmed = call(f"records/{sid}")
    assert confirmed["record"]["ai_eligible"]
    saved = confirmed["body_health"]["history"][0]
    assert saved["issues"] == ["own_doi_conflict"] and saved["note"] == ""

    writer = PdfWriter()
    reader = PdfReader(source)
    for page in reader.pages[:2]:
        writer.add_page(page)
    writer.add_blank_page(width=612, height=792)
    scanned = tmp_path/"scanned.pdf"
    writer.write(scanned)
    replace_body(call, sid, scanned)
    detail = call(f"records/{sid}")
    assert "low_text_or_scanned_page" in detail["body_health"]["remaining"] and detail["page_count"] == 3
    with pytest.raises(ValueError, match="文字层"):
        health_action(call, detail, "confirm", body_health.FONT)
    with pytest.raises(ValueError, match="不适用"):
        health_action(call, detail, "confirm", "low_text_or_scanned_page")
    health_action(call, detail, "manual", "low_text_or_scanned_page")
    assert call(f"records/{sid}")["body_health"]["manual"]
    start(call, source_ids=[sid])
    assert done(call)["sent"] == 0


def test_recheck_correct_association_and_convert_attachment(review, tmp_path):
    ws, call, _, _ = review
    sid = "demo-1"
    original = call(f"records/{sid}")
    appendix = review_samples.make_pdf(tmp_path/"appendix.pdf", "Supplementary Appendix", original["record"]["doi"])
    replace_body(call, sid, appendix)
    misplaced = call(f"records/{sid}")
    assert "attachment" in next(x["actions"] for x in misplaced["body_health"]["issues"] if x["code"] == "not_main_article")
    sha = misplaced["record"]["pdf_sha256"]
    health_action(call, misplaced, "attachment", "not_main_article")
    converted = call(f"records/{sid}")
    assert not converted["record"]["pdf_sha256"] and converted["attachments"][0]["sha256"] == sha
    assert (ws.project/"library/objects"/(sha+".pdf")).is_file()
    source_id = "demo-2"
    replace_body(call, source_id, tmp_path/"fixtures"/f"{sid}.pdf")
    wrong = call(f"records/{source_id}")
    health_action(call, wrong, "reassign", "own_doi_conflict", target_source_id=sid)
    assert call(f"records/{sid}")["record"]["ai_eligible"]
    assert call(f"records/{source_id}")["record"]["body_status"] == "missing"

    # A legacy unknown issue is visible and can be superseded by a fresh check.
    index = ws.index()
    row = next(i for i in index["records"] if i["source_id"] == sid)
    row.update(body_status="anomaly", anomaly_reason="future_inspector_code")
    write(ws.index_path, index, immutable=False)
    unknown = call(f"records/{sid}")
    assert "未识别" in unknown["body_health"]["issues"][0]["title"]
    health_action(call, unknown, "recheck", "future_inspector_code")
    rechecked = call(f"records/{sid}")
    assert rechecked["record"]["ai_eligible"]
    assert rechecked["record"]["check_id"] != unknown["record"]["check_id"]
    assert (ws.project/"screening/checks"/(unknown["record"]["check_id"]+".json")).is_file()
    with pytest.raises(ValueError, match="已变化"):
        health_action(call, unknown, "recheck", "future_inspector_code")


def test_pdf_probe_finds_multiple_quality_issues_and_short_samples():
    flags, samples = pdf_identity.text_quality(["Full text /H4321 cue", "", "text \ufffd corrupt"], 12)
    assert set(flags) == {"low_text_or_scanned_page", "garbled_text", body_health.FONT}
    assert (body_health.FONT, 1, "/H4321") in [(s["issue"], s["pdf_page"], s["text"][10:16]) for s in samples]
    assert any(s["pdf_page"] == 2 and s["text"] == "" for s in samples)


def test_type_misclassification_confirm_and_protocol_single_ai(review, tmp_path):
    ws, call, _, _ = review
    # 1. Appendix misclassification on a main article -> confirm as main article (no note), restores single & batch AI
    sid = "demo-1"
    row = call(f"records/{sid}")["record"]
    quoted_appendix = review_samples.make_pdf(tmp_path / "quoted-appendix.pdf", "Supplementary Appendix", row["doi"])
    replace_body(call, sid, quoted_appendix)
    misjudged = call(f"records/{sid}")
    issue = next(x for x in misjudged["body_health"]["issues"] if x["code"] == "not_main_article")
    assert {"confirm", "attachment"} <= set(issue["actions"])
    health_action(call, misjudged, "confirm", "not_main_article")
    after_type = call(f"records/{sid}")
    assert "not_main_article" not in after_type["body_health"]["remaining"]
    if "title_not_corroborated" in after_type["body_health"]["remaining"]:
        assert not after_type["record"]["ai_eligible"]
        health_action(call, after_type, "confirm", "title_not_corroborated")
    ready = call(f"records/{sid}")
    assert ready["record"]["ai_eligible"] and ready["body_health"]["report_type"] == "main_article"
    start(call, scope="range", range_expr="1", max_records=1)
    assert done(call)["success"] == 1

    # 2. Study protocol -> confirm_protocol retains protocol tag, skips batch AI, allows explicit single-paper AI
    pid = "demo-2"
    prow = call(f"records/{pid}")["record"]
    proto_pdf = review_samples.make_pdf(tmp_path / "ramiris-protocol.pdf", prow["title"] + " Study Protocol", prow["doi"],
                                        "Study protocol for a randomized multicenter phase II trial. Primary endpoint.")
    replace_body(call, pid, proto_pdf)
    index = ws.index()
    rec = next(r for r in index["records"] if r["source_id"] == pid)
    check = read(ws.project / "screening/checks" / (rec["check_id"] + ".json"))
    check["document_type"] = "protocol"
    check["issues"] = ["not_main_article"]
    write(ws.project / "screening/checks" / (rec["check_id"] + ".json"), check, immutable=False)
    rec.update(body_status="anomaly", anomaly_reason="not_main_article")
    write(ws.index_path, index, immutable=False)

    proto_detail = call(f"records/{pid}")
    proto_issue = proto_detail["body_health"]["issues"][0]
    assert proto_issue["kind"] == "protocol" and {"confirm", "confirm_protocol"} <= set(proto_issue["actions"])
    health_action(call, proto_detail, "confirm_protocol", "not_main_article")
    confirmed_proto = call(f"records/{pid}")
    assert confirmed_proto["record"]["report_type"] == "protocol"
    assert not confirmed_proto["record"]["ai_eligible"]
    assert confirmed_proto["record"]["single_ai_eligible"]
    assert "研究方案" in confirmed_proto["body_health"]["summary"]["file_type"]
    # Batch AI skips confirmed protocol
    start(call, scope="range", range_expr="2", max_records=1)
    assert done(call)["sent"] == 0
    # Explicit single-paper AI assisted verification runs cleanly
    start(call, source_ids=[pid])
    assert done(call)["success"] == 1
    # Replacing PDF resets protocol confirmation
    replace_body(call, pid, tmp_path / "fixtures" / f"{pid}.pdf")
    reset_proto = call(f"records/{pid}")
    assert reset_proto["record"]["report_type"] == "" and reset_proto["record"]["ai_eligible"]


def test_verification_pack_zip_for_garbled_and_scanned_pdfs(review, tmp_path):
    import io, zipfile
    _, call, _, _ = review
    sid = "demo-1"
    row = call(f"records/{sid}")["record"]
    # 1. Garbled / font-artifact PDF without original PDF
    garbled = review_samples.make_pdf(tmp_path / "garbled.pdf", row["title"], row["doi"], "Data /H9876 value \ufffd test")
    replace_body(call, sid, garbled)
    raw = call(f"records/{sid}/verification-pack.zip?include_pdf=0")
    assert isinstance(raw, bytes)
    with zipfile.ZipFile(io.BytesIO(raw)) as zf:
        names = set(zf.namelist())
        assert {"TASK_PROMPT.md", "extracted_text.txt", "metadata.json", "pages/page_001.png"} <= names
        assert not any(n.startswith("original/") for n in names)
        meta = json.loads(zf.read("metadata.json").decode("utf-8"))
        assert meta["source_id"] == sid and not meta["include_pdf"] and 1 in meta["rendered_pages"]
        prompt = zf.read("TASK_PROMPT.md").decode("utf-8")
        assert row["title"] in prompt and "I01" in prompt and "PDF 页码" in prompt
        assert "garbled_text" in meta["body_health"]["remaining"] or body_health.FONT in meta["body_health"]["remaining"]

    # 2. Scanned/blank page PDF with original PDF attached
    writer = PdfWriter()
    reader = PdfReader(garbled)
    writer.add_page(reader.pages[0])
    writer.add_blank_page(width=612, height=792)
    scanned = tmp_path / "scanned-pack.pdf"
    writer.write(scanned)
    replace_body(call, sid, scanned)
    raw_full = call(f"records/{sid}/verification-pack.zip?include_pdf=1")
    with zipfile.ZipFile(io.BytesIO(raw_full)) as zf:
        names = set(zf.namelist())
        assert {"pages/page_001.png", "pages/page_002.png"} <= names
        assert any(n.startswith("original/") and n.endswith(".pdf") for n in names)
        meta = json.loads(zf.read("metadata.json").decode("utf-8"))
        assert meta["include_pdf"] and meta["rendered_pages"] == [1, 2]
        assert "[该页未提取到可检索文字]" in zf.read("extracted_text.txt").decode("utf-8")


def test_external_review_batch_round_trip(review, tmp_path):
    from copy import deepcopy
    import io
    import zipfile
    from PIL import Image

    ws, call, model_calls, _ = review
    source = tmp_path / "fixtures/demo-1.pdf"
    reader = PdfReader(source)
    writer = PdfWriter()
    writer.add_page(reader.pages[0])
    writer.add_page(reader.pages[1])
    writer.add_blank_page(width=612, height=792)
    scanned = tmp_path / "scanned.pdf"
    writer.write(scanned)
    replace_body(call, "demo-1", scanned)
    index = ws.index()
    second = next(r for r in index["records"] if r["source_id"] == "demo-2")
    second.update(body_status="anomaly", anomaly_reason="garbled_text,supplement_or_appendix")
    cases = {"demo-3": "supplement_or_appendix,own_doi_conflict", "demo-4": body_health.FONT}
    for row in index["records"]:
        if row["source_id"] in cases:
            row.update(body_status="anomaly", anomaly_reason=cases[row["source_id"]])
    write(ws.index_path, index, immutable=False)

    assert {r["source_id"] for r in call("records?filter=external")["rows"]} == {"demo-1", "demo-2", "demo-3", "demo-4"}
    package = tmp_path / "batch.zip"
    exported = call("external-review/export", "POST", {"path":str(package)})
    assert exported["total"] == exported["with_pdf"] == 4
    with pytest.raises(ValueError, match="已存在"):
        call("external-review/export", "POST", {"path":str(package)})
    with zipfile.ZipFile(package) as archive:
        manifest = json.loads(archive.read("manifest.json"))
        response = json.loads(archive.read("response_template.json"))
        assert len(manifest["rules"]) == 16
        assert "逐字" in archive.read("TASK_PROMPT.md").decode("utf-8")
        assert "来源记录号" in archive.read("清单.csv").decode("utf-8-sig")
        entries = {e["source_id"]:e for e in manifest["records"]}
        assert archive.read(entries["demo-1"]["pdf_file"]) == scanned.read_bytes()
        assert entries["demo-1"]["pdf_page_count"] == 3
        assert entries["demo-4"]["issue_codes"] == [body_health.FONT]
        assert "own_doi_conflict" in entries["demo-3"]["issue_codes"]
        assert len(response["results"]) == 1
    subset = call("external-review/export", "POST", {"path":str(tmp_path/"subset.zip"), "range_expr":"2"})
    assert subset["total"] == subset["with_pdf"] == 1
    response["results"].append({**deepcopy(response["results"][0]), "source_id":"demo-2"})

    by_id = {r["source_id"]:r for r in response["results"]}
    for result in by_id.values():
        title = entries[result["source_id"]]["title"]
        result["document_judgment"] = {"explanation": "实际文件题名为 " + title,
                                       "evidence": [{"pdf_page": 1, "quote": title}]}
        result.update(document_match="matched", recommendation="exclude", summary="模拟外部 AI 根据页面给出的审阅建议。")
        for check in result["rules"]:
            check["explanation"] = "需要更多材料复核。"
    evidence = {check["rule_id"]:check for check in by_id["demo-1"]["rules"]}
    by_id["demo-1"]["recommendation"] = "exclude"
    evidence["X02"].update(status="met", evidence=[{"pdf_page":2, "quote":review_samples.QUOTE}])
    evidence["I01"].update(status="met", evidence=[{"pdf_page":3, "quote":"Example read from the image layer."}])
    evidence["X04"].update(status="met", evidence=[{"pdf_page":2, "quote":review_samples.QUOTE}])
    evidence["I02"].update(status="met")  # A claim without evidence stays pending.
    second_check = by_id["demo-2"]["rules"][0]
    second_check.update(status="met", evidence=[{"pdf_page":4, "quote":"Invalid physical page"}])
    path = tmp_path / "answer.json"
    path.write_text(json.dumps(response, ensure_ascii=False), encoding="utf-8")
    report = call("external-review/import", "POST", {"path":str(path)})
    assert report["imported"] == 1 and report["first_source_id"] == "demo-1"
    assert report["errors"][0]["source_id"] == "demo-2" and "页码" in report["errors"][0]["reason"]
    assert [row["source_id"] for row in call("records?filter=external")["rows"]] == ["demo-2", "demo-3", "demo-4"]
    detail = call("records/demo-1")
    assert detail["ai_meta"]["origin"] == "external_multimodal"
    assert detail["record"]["ai_status"] == "exclude" and detail["current"]["state"] == "unreviewed"
    assert detail["ai"]["formal_eligibility"] == "pending" and len(detail["ai"]["rule_evaluations"]) == 16
    evaluations = {check["rule_id"]:check for check in detail["ai"]["rule_evaluations"]}
    assert evaluations["X04"]["status"] == evaluations["I02"]["status"] == "unclear"
    quotes = {q["rule_id"]:q for q in detail["ai"]["evidence"]}
    exact, visual = quotes["X02"], quotes["I01"]
    assert exact["source_verified"] and not exact["page_only"] and "start" in exact["locations"][0]
    assert visual["page_only"] and not visual["source_verified"] and visual["locations"] == [{"pdf_page":3}]
    sha = detail["record"]["pdf_sha256"]
    page = call(f"files/{sha}/page?p=2&source_id=demo-1&rule_id=X02&snippet_id={exact['snippet_id']}")
    with Image.open(io.BytesIO(page)) as image:
        assert "quote_y" in image.info

    second_check["evidence"][0]["pdf_page"] = 2
    by_id["demo-2"].update(document_match="mismatch", recommendation="pending")
    path.write_text(json.dumps(response, ensure_ascii=False), encoding="utf-8")
    report = call("external-review/import", "POST", {"path":str(path)})
    assert (report["imported"], report["unchanged"], report["errors"]) == (1, 1, [])
    other = call("records/demo-2")
    assert other["record"]["ai_status"] == "pending" and other["ai"]["document_match"] == "mismatch"
    assert [q["rule_id"] for q in other["ai"]["evidence"]] == ["正文核对"]
    assert other["ai"]["evidence"][0]["source_verified"]
    assert {r["source_id"] for r in call("records?filter=ready_to_decide")["rows"]} >= {"demo-1", "demo-2"}
    for sid in ("demo-3", "demo-4"):
        item = deepcopy(by_id["demo-1"])
        item.update(source_id=sid)
        item["document_judgment"]["evidence"] = []
        path.write_text(json.dumps({**response, "results": [item]}), "utf-8")
        assert "原文引文" in call("external-review/import", "POST", {"path":str(path)})["errors"][0]["reason"]
        item["document_judgment"]["evidence"] = [{"pdf_page": 1, "quote": entries[sid]["title"]}]
        path.write_text(json.dumps({**response, "results": [item]}), "utf-8")
        assert call("external-review/import", "POST", {"path":str(path)})["imported"] == 1
    assert not call("records?filter=external")["rows"]
    assert len(call("records?filter=ready_to_decide")["rows"]) == 4
    path.write_text(json.dumps(response), "utf-8")
    replace_body(call, "demo-1", source)
    report = call("external-review/import", "POST", {"path":str(path)})
    assert "正文已更换" in report["errors"][0]["reason"]
    assert not model_calls
