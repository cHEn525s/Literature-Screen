"""Source-bound multi-page local documents and an OpenAI-compatible screening fixture."""
import json
from pathlib import Path
from reportlab.lib.pagesizes import letter
from reportlab.pdfgen.canvas import Canvas
from m2_samples import workbook

from literature_screen import litdesk_importer as intake

QUOTE = "This report is a trial protocol. No participants have been enrolled and no outcomes are reported."


def make_pdf(path, title, doi, extra=""):
    canvas = Canvas(str(path), pagesize=letter, invariant=1)
    for number, header, lines in (
        (1,"Abstract",["This synthetic document exercises the desktop reader and evidence navigation.",
                       "The three printed pages are provided for software acceptance testing.",
                       "Methods and Results follow on the next physical page."]),
        (2,"Methods and Results",[QUOTE, "Enrollment and outcome measurements are described as planned procedures.",
                                 "The protocol page is used to verify the location of a source-bound quotation."]),
        (3,"Discussion",["The example demonstrates a locally generated article with selectable text.",
                         "The final page retains an independent discussion section and document footer.",
                         "The report contains no real patient information."])):
        canvas.setFont("Helvetica",9)
        canvas.drawString(50,740,"LITERATURE-SCREEN  /  SYNTHETIC SOFTWARE FIXTURE")
        canvas.drawRightString(555,740,f"{number} / 3")
        canvas.line(50,727,555,727)
        canvas.setFont("Times-Bold",19)
        canvas.drawString(50,680,title)
        canvas.setFont("Helvetica",11)
        canvas.drawString(50,648,"doi: " + doi)
        canvas.setFont("Times-Bold",16)
        canvas.drawString(50,582,header)
        text = canvas.beginText(50,546)
        text.setFont("Times-Roman",11)
        text.setLeading(24)
        for line in [*lines, extra]:
            text.textLine(line)
        canvas.drawText(text)
        canvas.showPage()
    canvas.save()
    return path


def populate(ws, folder, n=4):
    folder = Path(folder)
    folder.mkdir(parents=True, exist_ok=True)
    rows = [(i, f"demo-{i}", f"Treatment protocol in oncology cohort {i}", f"10.1234/screen.{i}", "") for i in range(1,n+1)]
    path = workbook(folder / "演示清单.xlsx",rows)
    preview = intake.preview_list(ws,path)
    intake.import_list(ws,preview["preview_id"])
    for _,sid,title,doi,_ in rows:
        report = make_pdf(folder / (sid+".pdf"),title,doi)
        result = intake.import_pdfs(ws,[report],sid)
        assert result["files"][0]["status"] == "ready", result
    return rows


def completion(request, bad=False):
    payload = json.loads(request["messages"][1]["content"])
    assert len(payload["rules"]) == 16 and "response_format" in request
    snippet = next(s for s in payload["body_snippets"] if QUOTE in s["text"])
    sid = "invented" if bad else snippet["snippet_id"]
    evidence = {"snippet_id":sid,"rule_id":"X02","effect":"excludes","source_quote":QUOTE,
                "explanation":"当前报告明确是尚未入组、未报告结果的方案。"}
    checks = [{"rule_id":r["rule_id"],"status":"met" if r["rule_id"]=="X02" else "unclear",
               "snippet_ids":[sid] if r["rule_id"]=="X02" else [],
               "explanation":evidence["explanation"] if r["rule_id"]=="X02" else "此处未取得该项的独立证据。"} for r in payload["rules"]]
    body = {"decision":"exclusion_candidate","eligibility":"exclude","reason":evidence["explanation"],
            "pending":[], "evidence":[evidence], "rule_checks":checks}
    return {"choices":[{"finish_reason":"stop","message":{"content":json.dumps(body, ensure_ascii=False)}}],
            "usage":{"prompt_tokens":1200,"completion_tokens":500}}
