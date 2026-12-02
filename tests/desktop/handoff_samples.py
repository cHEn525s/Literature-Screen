"""Deterministic synthetic interchange directories, shared with the producer."""
import hashlib
import io
import zipfile
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from reportlab.pdfgen.canvas import Canvas
from deepseek_screening import pdf_extractor

DOI = "10.1016/example.handoff"
PII = "S1234567890123456"
ARTICLE = "https://www.sciencedirect.com/science/article/pii/" + PII
CDN = "https://ars.els-cdn.com/content/image/1-s2.0-" + PII + "-mmc1.csv"
STAMP = "2026-12-01T12:00:00Z"
CASES = {
    "cdn-found": "ready", "publisher-empty": "ready", "cdn-404": "ready",
    "collapsed-control": "invalid", "wrong-pii": "invalid", "private-route": "package_error",
    "cdn-miss": "schema_error", "wrong-method": "schema_error",
}

CASES.update({"body-page":"ready", "body-uri":"ready", "wrong-page":"invalid","body-miss":"ready",
              "old-pdf":"invalid","partial-zip":"ready","bad-member":"invalid","epmc-N":"ready","epmc-Y-conflict":"invalid"})
URI = "https://links.lww.com/DEMO/fixture"


def body_pdf(path, with_clue):
    canvas = Canvas(str(path),invariant=1)
    canvas.setTitle("Synthetic supplement handoff fixture")
    for i in range(1,3):
        canvas.drawString(60,740,"Synthetic oncology trial for LS local interface tests")
        canvas.drawString(60,700,"The authors measured outcomes in two randomly assigned groups.")
        canvas.drawString(60,680,"The report contains selectable text for full-page verification.")
        if i == 2 and with_clue:
            canvas.drawString(60,650,"See the Data Supplement for trial results.")
            canvas.linkURL(URI,(60,645,300,665))
        canvas.showPage()
    canvas.save()


def encoded(value):
    return json.dumps(value, ensure_ascii=False, separators=(",",":")).encode()


def artifact(folder, kind, raw, media=None):
    fingerprint = hashlib.sha256(raw).hexdigest()
    target = folder / kind / fingerprint
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(raw)
    info = {"sha256":fingerprint,"bytes":len(raw)}
    if media:
        info["media_type"] = media
    return info


def write_rows(folder, manifest, rows):
    content = b"".join(encoded(row)+b"\n" for row in rows)
    manifest.update(record_count=len(rows), results_sha256=hashlib.sha256(content).hexdigest())
    (folder/"逐条结果.jsonl").write_bytes(content)
    (folder/"manifest.json").write_bytes(encoded(manifest)+b"\n")


def make(folder, case, project_id="prj_handoff_demo", sid="demo-1"):
    folder = Path(folder)
    folder.mkdir(parents=True,exist_ok=True)
    ident = {"doi":DOI}
    probe = {"id":"p1","channel":"publisher","method":"publisher_cdn","checked_at":STAMP,
             "parser_version":"fixture-v1","outcome":"found","facts":{"matched":ident,"locator":CDN,"label":"Data Supplement"},
             "route":{"request_url":CDN,"final_url":CDN,"http_status":200}}
    row = {"source_id":sid,"identity":ident,"references":[],"files":[],"probes":[probe],
           "channels":{"publisher":{"state":"found","probe_ids":["p1"]}}}
    if case in ("body-page","body-uri","wrong-page","old-pdf","body-miss"):
        with TemporaryDirectory() as tmp:
            path = Path(tmp)/"body.pdf"
            body_pdf(path,case != "body-miss")
            sha = hashlib.sha256(path.read_bytes()).hexdigest()
            facts = {"pdf_sha256":sha,"clue_rules_version":"ls-body-clue-v2-oncology"}
            if case == "body-miss":
                cache = pdf_extractor.extract(path,sha,Path(tmp)/"cache")
                assert not cache["blocked"]
                vector = "".join(f"{p['pdf_page']}\t{p['text_sha256']}\n" for p in cache["pages"])
                facts.update(page_count=2,scanned_pages=2,text_digest=hashlib.sha256(vector.encode()).hexdigest(),
                             blocked=False,match_count=0)
            else:
                facts.update(page=1 if case == "wrong-page" else 2,quote="See the Data Supplement for trial results.",locator="page_text")
                if case == "old-pdf":
                    facts["pdf_sha256"] = "0"*64
                if case == "body-uri":
                    facts.update(quote=URI,locator="pdf_uri:"+URI)
                    row["references"] = [{"id":"r1","channel":"body","name":"Supplement","url":URI,"probe_ids":["p1"]}]
        probe.update(channel="body",method="body_scan",facts=facts,outcome="miss" if case=="body-miss" else "found")
        del probe["route"]
        row["channels"] = {"body":{"state":probe["outcome"],"probe_ids":["p1"]}}
    elif case in ("partial-zip","bad-member"):
        pmc = "PMC1234567"
        end = "https://www.ebi.ac.uk/europepmc/webservices/rest/"+pmc
        names = ["protocol.txt","outcomes.csv","appendix.pdf"]
        xml = ('<article><front><article-meta><article-id pub-id-type="doi">'+DOI+'</article-id>'
               '<article-id pub-id-type="pmc">'+pmc+'</article-id></article-meta></front><body>'+
               ''.join('<supplementary-material id="s'+str(i)+'"><media href="'+n+'"/></supplementary-material>'
                       for i,n in enumerate(names))+'</body></article>').encode()
        archive = io.BytesIO()
        payloads = [b"Synthetic study protocol.",b"group,value\\nA,1\\n"]
        with zipfile.ZipFile(archive,"w") as z:
            for name,blob in zip(names,payloads):
                z.writestr(zipfile.ZipInfo("data/"+name,(2000,1,1,0,0,0)),blob)
        zip_ev = artifact(folder,"evidence",archive.getvalue(),"application/zip")
        xml_ev = artifact(folder,"evidence",xml,"application/xml")
        zipped = artifact(folder,"objects",archive.getvalue())
        row.update(probes=[],references=[],channels={"epmc":{"state":"found","probe_ids":["p0","p1","p2"]}})
        bindings = []
        for i,name in enumerate(names):
            in_zip = i < 2
            pid = "p"+str(i)
            endpoint = end+("/supplementaryFiles" if in_zip else "/fullTextXML")
            row["probes"].append({"id":pid,"channel":"epmc","method":"epmc_package" if in_zip else "epmc_xml",
                                  "checked_at":STAMP,"parser_version":"fixture","outcome":"found",
                                  "facts":{"matched":{**ident,"pmcid":pmc},"locator":name,"label":name},
                                  "route":{"request_url":endpoint,"final_url":endpoint,"http_status":200},
                                  "evidence":[zip_ev,xml_ev] if in_zip else [xml_ev]})
            row["references"].append({"id":"ref"+str(i),"channel":"epmc","name":name,"probe_ids":[pid]})
            if in_zip:
                bindings.append({"ref_id":"ref"+str(i),"member":"data/"+name,"member_sha256":hashlib.sha256(payloads[i]).hexdigest()})
        if case == "bad-member":
            bindings[0]["member_sha256"] = bindings[1]["member_sha256"]
        row["files"] = [{**zipped,"name":"supplements.zip","probe_ids":["p0","p1"],"bindings":bindings}]
        probe = row["probes"][0]
    elif case in ("epmc-N","epmc-Y-conflict"):
        flag = "N" if case == "epmc-N" else "Y"
        endpoint = "https://www.ebi.ac.uk/europepmc/webservices/rest/search"
        raw = {"hitCount":1,"resultList":{"result":[{"doi":DOI,"hasSuppl":flag,"pmcid":"PMC1234567"}]}}
        probe.update(channel="epmc",method="epmc_metadata",outcome="miss",
                     facts={"matched":ident,"unique_match":True,"has_suppl_flag":"N"},
                     route={"request_url":endpoint,"final_url":endpoint,"http_status":200},
                     evidence=[artifact(folder,"evidence",encoded(raw),"application/json")])
        row["channels"] = {"epmc":{"state":"miss","probe_ids":["p1"]}}
        row["pmcid"] = "PMC1234567"
    elif case in ("cdn-found","wrong-pii"):
        file = artifact(folder,"objects",b"group,value\nA,10\nB,11\n")
        meta = {"pii":PII,"identity_url":ARTICLE,**probe["route"],"content_type":"text/csv",
                "content_disposition":"attachment; filename=mmc1.csv","file_sha256":file["sha256"]}
        mapping = {"doi":DOI,"pii":PII if case == "cdn-found" else "S0000000000000000"}
        probe["evidence"] = [artifact(folder,"evidence",encoded(x),"application/json") for x in (meta,mapping)]
        row["references"] = [{"id":"s1","channel":"publisher","name":"mmc1.csv","url":CDN,"probe_ids":["p1"]}]
        row["files"] = [{**file,"name":"mmc1.csv","probe_ids":["p1"],"bindings":[{"ref_id":"s1"}]}]
    elif case in ("cdn-404","private-route","wrong-method"):
        probe.update(outcome="unknown",facts={},detail="HTTP 404")
        probe["route"]["http_status"] = 404
        if case == "private-route":
            probe["route"]["request_url"] = "https://webvpn.example.edu/session/article"
        if case == "wrong-method":
            probe["method"] = "repository_api"
    else:
        probe.update(method="publisher_html",outcome="miss",facts={"matched":ident,"identity_basis":"doi",
                     "surface":"publisher_article_fulltext","coverage":"explicit_none","unresolved_controls":0,"reference_count":0})
        probe["route"] = {"request_url":ARTICLE,"final_url":ARTICLE,"http_status":200}
        control = '<button aria-expanded="false">Open supplement</button>' if case == "collapsed-control" else ""
        markup = ('<html><head><meta name="citation_doi" content="'+DOI+'"></head><body>'
                  '<article id="article-body"><p>Synthetic article for software tests.</p>'
                  '<section id="supplementary-material"><h2>Supplementary materials</h2><p>None.</p>'
                  + control + '</section></article></body></html>')
        probe["evidence"] = [artifact(folder,"evidence",markup.encode(),"text/html")]
        if case == "cdn-miss":
            probe["method"] = "publisher_cdn"
    row["channels"][probe["channel"]]["state"] = probe["outcome"]
    manifest = {"schema":"literature-screen.supplement-handoff.v1","package_id":"sample-"+case,"project_id":project_id,
                "created_at":STAMP,"producer":{"name":"Literature-Supp-Rescue fixture","version":"1"},"scope":"include"}
    write_rows(folder,manifest,[row])
    return manifest,row
