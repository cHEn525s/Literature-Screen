"""Small local documents for the desktop intake and WebView2 acceptance paths."""
import json
import zipfile
from xml.sax.saxutils import escape

from openpyxl import Workbook
from reportlab.pdfgen.canvas import Canvas

TITLE = "A prospective randomized study of maintenance therapy"
DOI = "10.1234/desktop.101"
CLAUSE = "已确诊消化道恶性肿瘤，逐篇核对胃癌、食管癌或结直肠癌。"


def pdf(path, title=TITLE, doi=DOI):
    page = Canvas(str(path))
    for lines in ((title, "doi: " + doi, "Abstract", "Methods", "Results"), ("Discussion", "References")):
        text = page.beginText(45, 780)
        for line in lines:
            text.textLine(line)
        for _ in range(3):
            text.textLine("Synthetic desktop software fixture with sufficient selectable text for the local document checks.")
        page.drawText(text)
        page.showPage()
    page.save()
    return path


def workbook(path, rows=None):
    wb = Workbook()
    sheet = wb.active
    sheet.title = "清单"
    sheet.append(["编号", "来源记录号", "题名", "DOI", "PMID"])
    for row in rows or [(1, "sample-1", TITLE, DOI, "12345678")]:
        sheet.append(row)
    wb.save(path)
    wb.close()
    return path


def word(path):
    ns = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
    def para(value):
        return "<w:p><w:r><w:t>" + escape(value) + "</w:t></w:r></w:p>"
    xml = '<w:document xmlns:w="' + ns + '"><w:body>' + para("消化道肿瘤规则修订") + (
        "<w:tbl><w:tr><w:tc>" + para("I01") + "</w:tc><w:tc>" + para(CLAUSE) + "</w:tc></w:tr></w:tbl></w:body></w:document>")
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as doc:
        doc.writestr("word/document.xml", xml)
        doc.writestr("[Content_Types].xml", '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
                     '<Override PartName="/word/document.xml" ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml"/></Types>')
        doc.writestr("_rels/.rels", '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
                     '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="word/document.xml"/></Relationships>')
    return path


def model_response(request):
    assert request["response_format"] == {"type": "json_object"}
    message = json.loads(request["messages"][-1]["content"])
    assert CLAUSE in message["document"]
    result = message["baseline"]
    result["rules"][0]["target_clause"] = CLAUSE
    return {"choices": [{"message": {"content": json.dumps(result, ensure_ascii=False)}}]}
