import copy
import hashlib
import json
import re
from pathlib import Path

import pytest

from deepseek_screening.attachment_status import ATTACHMENT_CLUE
from deepseek_screening.common import read, write
from deepseek_screening.supplementary_sources import _xml_items
from literature_screen import handoff_evidence as evidence, supplement_handoff as handoff, supplement_store as store
from literature_screen.projects import ProjectRegistry
from test_milestone_4 import project
import handoff_samples as samples


def test_efetch_route_and_single_article_envelope(tmp_path):
    manifest, row = samples.make(tmp_path, "partial-zip")
    probe = next(p for p in row["probes"] if p["method"] == "epmc_xml")
    blob = probe["evidence"][0]["sha256"]
    path = tmp_path / "evidence" / blob
    article = path.read_bytes()
    base = row["identity"]
    pmcid = probe["facts"]["matched"]["pmcid"]
    endpoint = "https://eutils.ncbi.nlm.nih.gov/entrez/eutils/efetch.fcgi"
    query = f"?retmode=xml&id={pmcid}&db=pmc"
    url = endpoint + query
    probe["route"].update(request_url=url, final_url=url)

    def verify():
        return evidence.verify(None, base, probe, {blob:path}, set(), {}, tmp_path)

    for children in (article, b"", article + article):
        wrapped = b"<pmc-articleset>" + children + b"</pmc-articleset>"
        path.write_bytes(wrapped)
        if children == article:
            assert verify()["pmcid"] == pmcid
            assert _xml_items(wrapped, base, pmcid) == _xml_items(article, base, pmcid)
        else:
            with pytest.raises(ValueError, match="唯一"):
                verify()
            with pytest.raises(ValueError, match="唯一"):
                _xml_items(wrapped, base, pmcid)
    path.write_bytes(article.replace(pmcid.encode(), b"PMC999"))
    with pytest.raises(ValueError, match="PMCID"):
        verify()
    path.write_bytes(article)
    for wrong in (url.replace("db=pmc", "db=pubmed"), url.replace("retmode=xml", "retmode=text"),
                  url.replace(pmcid, "PMC999"), url + "&id=" + pmcid, url + "&extra=1",
                  url.replace("db=pmc", ""), url.replace("efetch.fcgi", "esearch.fcgi"),
                  url.replace("eutils.ncbi", "other.eutils.ncbi")):
        for key in ("request_url","final_url"):
            probe["route"][key] = wrong
            with pytest.raises(ValueError):
                verify()
            probe["route"][key] = url


@pytest.mark.parametrize(("prefix","domain"), [
    ("10.1093","annalsofoncology.org"), ("10.1093","sciencedirect.com"), ("10.1634","oup.com"),
    ("10.1080","tandfonline.com"), ("10.3389","frontiersin.org"),
])
def test_stage_b_publisher_domains(prefix, domain):
    evidence.publisher_site({"doi":prefix+"/trial"}, "https://www."+domain+"/article")
    with pytest.raises(ValueError):
        evidence.publisher_site({"doi":prefix+"/trial"}, "https://"+domain+".example.org/article")


def prepare(project,tmp_path,case="cdn-found"):
    ws,_,call,_ = project
    idx = ws.index()
    for i,r in enumerate(idx["records"]):
        r["doi"] = samples.DOI if i == 0 else r["doi"]
    if case in ("body-page","body-uri","wrong-page","old-pdf","body-miss"):
        path = tmp_path/"body.pdf"
        samples.body_pdf(path,case != "body-miss")
        content = path.read_bytes()
        sha = hashlib.sha256(content).hexdigest()
        (ws.project/"library/objects"/(sha+".pdf")).write_bytes(content)
        idx["records"][0]["pdf_sha256"] = sha
    write(ws.index_path,idx,immutable=False)
    folder = tmp_path/"package"
    manifest,row = samples.make(folder,case,ws.project_id)
    return ws,call,folder,manifest,row


def action(call,folder,**options):
    return call("supplements/handoff/"+("import" if options.get("confirmed") else "preview"),"POST",
                {"folder_path":str(folder),**options})


@pytest.mark.parametrize("case,expected",samples.CASES.items())
def test_shared_cases(project,tmp_path,case,expected):
    ws,call,folder,_,_ = prepare(project,tmp_path,case)
    if expected in ("schema_error","package_error"):
        with pytest.raises(ValueError):
            action(call,folder)
        return
    preview = action(call,folder)
    assert preview["rows"][0]["state"] == expected, preview
    assert not (ws.project/"supplementary/records/demo-1.json").exists()
    if expected != "ready":
        with pytest.raises(ValueError):
            action(call,folder,confirmed=True,token=preview["token"])
        return
    result = action(call,folder,confirmed=True,token=preview["token"])
    assert result.get("receipt_id")
    data = store.dossier(ws,"demo-1")
    if case == "cdn-found":
        assert len(data["files"]) == 1 and data["files"][0]["classification"] == "pending"
        assert not store.missing(data) and data["status"] == "pending_ai"
    if case == "partial-zip":
        assert len(data["archives"]) == 1
        assert {f["filename"] for f in data["files"]} == {"protocol.txt","outcomes.csv"}
        assert [g["name"] for g in store.missing(data)] == ["appendix.pdf"]
        for item in data["files"]:
            ref = next(r for r in data["references"] if r["name"] == item["filename"])
            assert data["resolutions"][ref["key"]] == {"hashes":[item["sha256"]]}
            assert any(v.get("reference") == ref["key"] for v in item["provenance"])
    if case == "publisher-empty":
        assert data["status"] == "ready" and data["channels"]["body"]["state"] == "unchecked"
        assert "出版社已核验" in call()["rows"][0]["verdict"]
        fresh = ProjectRegistry(ws.project.parent.parent).workspace(ws.project_id)
        assert fresh.records()[0]["supp_status"] == "ready"
    if case == "cdn-404":
        assert data["channels"]["publisher"]["state"] == "unknown" and not data["references"]
    duplicate = action(call,folder,confirmed=True,token=preview["token"])
    assert duplicate["receipt_id"] == result["receipt_id"] and duplicate["counts"] == {"unchanged":1}
    again = action(call,folder)
    assert again["counts"] == {"unchanged":1}


def test_scope_and_atomic_failure(project,tmp_path,monkeypatch):
    ws,call,folder,manifest,first = prepare(project,tmp_path,"cdn-404")
    second = copy.deepcopy(first)
    second.update(source_id="demo-2",identity={"doi":ws.review.base("demo-2")["doi"]})
    manifest["scope"] = "ai_include"
    samples.write_rows(folder,manifest,[first,second])
    assert action(call,folder)["counts"] == {"ready":1,"deferred":1}
    manifest["scope"] = "include+pending"
    samples.write_rows(folder,manifest,[first,second])
    assert action(call,folder)["counts"] == {"ready":1,"deferred":1}
    preview = action(call,folder,include_pending=True)
    assert preview["counts"] == {"ready":2}
    save = store.save
    def interrupt(target,data):
        if target is ws and data["source_id"] == "demo-2":
            raise OSError("simulated publish failure")
        save(target,data)
    monkeypatch.setattr(store,"save",interrupt)
    with pytest.raises(OSError):
        action(call,folder,include_pending=True,confirmed=True,token=preview["token"])
    assert not list((ws.project/"supplementary/records").glob("*.json"))
    assert not list((ws.project/"supplementary/imports").glob("*/receipts/*.json"))
    monkeypatch.setattr(store,"save",save)
    receipt = action(call,folder,include_pending=True,confirmed=True,token=preview["token"])
    assert receipt["counts"] == {"ready":2}


def test_review_and_stale_token(project,tmp_path):
    ws,call,folder,manifest,row = prepare(project,tmp_path)
    old = action(call,folder)
    file = tmp_path/"original.csv"
    file.write_bytes((folder/"objects"/row["files"][0]["sha256"]).read_bytes())
    call("supplements/upload","POST",{"source_id":"demo-1","path":str(file)})
    call("supplements/classify/override","POST",{"source_id":"demo-1","sha256":row["files"][0]["sha256"],"classification":"mixed"})
    with pytest.raises(ValueError):
        action(call,folder,token=old["token"],confirmed=True)
    p = action(call,folder)
    action(call,folder,token=p["token"],confirmed=True)
    data = store.dossier(ws,"demo-1")
    assert len(data["files"]) == 1 and len(data["files"][0]["reviews"]) == 1
    assert data["files"][0]["classification_origin"] == "manual" and not store.missing(data)
    manifest["producer"]["version"] = "changed"
    samples.write_rows(folder,manifest,[row])
    with pytest.raises(ValueError):
        action(call,folder)


def test_rules_and_startup_recovery(project):
    ws,*_ = project
    rules = evidence.RULES
    assert list(rules["versions"].values())[0] == [ATTACHMENT_CLUE.pattern]
    patterns = list(rules["versions"].values())[1]
    for sample in rules["positive"]:
        assert any(re.search(p,sample) for p in patterns),sample
    for sample in rules["negative"]:
        assert not any(re.search(p,sample) for p in patterns),sample
    old = store.dossier(ws,"demo-1")
    path = ws.project/"supplementary/records/demo-1.json"
    write(path,{**old,"pmcid":"interrupted"})
    journal = ws.project/"supplementary/handoff-transaction.json"
    write(journal,{"package":"test","id":"interrupted","before":{"demo-1":old}})
    restart = ProjectRegistry(ws.project.parent.parent).workspace(ws.project_id)
    assert "pmcid" not in store.dossier(restart,"demo-1") and not journal.exists()


def test_imported_files_and_gaps_follow_four_delivery_checks(project,tmp_path):
    ws,call,folder,_,_ = prepare(project,tmp_path,"partial-zip")
    index = ws.index()
    index["records"][0]["pmid"] = "12345678"  # Synthetic release filename for this fixture.
    write(ws.index_path,index,immutable=False)
    def checks():
        return {c["key"]:c["issues"] for c in call("delivery/preview")["checks"]}
    before = checks()
    preview = action(call,folder)
    action(call,folder,token=preview["token"],confirmed=True)
    after = checks()
    assert before.keys() == {"records","bodies","attachments","missing"}
    assert after == {**before,"attachments":before["attachments"]+2,"missing":before["missing"]+1}
    data = store.dossier(ws,"demo-1")
    for f in data["files"]:
        kind = "non_result" if f["filename"] == "protocol.txt" else "mixed"
        call("supplements/classify/override","POST",{"source_id":"demo-1","sha256":f["sha256"],"classification":kind})
    gap, = store.missing(data)
    call("supplements/obtainability","POST",{"source_id":"demo-1","reference":gap["key"],"reason":store.REASONS[0]})
    assert checks() == before
    assert call("delivery/preview")["counts"]["attachments"] == 1
