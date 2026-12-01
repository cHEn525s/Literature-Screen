"""Reconcile full handoff workbooks and freeze only a fully verified project."""
import json
import stat
import zipfile
from pathlib import Path

import pytest
from openpyxl import Workbook, load_workbook

from deepseek_screening.common import read, write
from literature_screen import delivery_builder, delivery_sheets, litdesk_importer
from literature_screen.desktop_server import DesktopAPI
from literature_screen.projects import file_digest
from literature_screen.workspace import DesktopWorkspace

import delivery_samples


@pytest.fixture
def delivery_project(tmp_path):
    desk = DesktopWorkspace(tmp_path/"profile/pointer.json")
    desk.onboard({"workspace_dir":str(tmp_path/"work")})
    api = DesktopAPI(desk)
    registry = api.project_api.registry()
    ws = registry.workspace(registry.create("绑定原表验收", "multi-rct-v1")["project_id"])

    def call(route, method="GET", body=None):
        return api.dispatch(method, f"projects/{ws.project_id}/{route}", body or {})

    return ws, call


def book(path, ids, *, with_ids=True, alternate=False):
    wb = Workbook()
    sheet = wb.active
    sheet.title = "清单"
    sheet.append(["编号","来源记录号" if with_ids else "原表说明","题名","DOI","是否纳入","交付列"])
    for n, sid in enumerate(ids, 1):
        sheet.append([n, sid if with_ids else "", "Title "+sid, "10.1234/"+sid, "原值", ""])
    if alternate:
        copy = wb.copy_worksheet(sheet)
        copy.title = "交付目标"
        first, second = list(copy.values)[1:3]
        for i, row in enumerate((second, first),2):
            for j,value in enumerate(row,1):
                copy.cell(i,j).value=value
    wb.save(path)
    wb.close()
    return path


def import_handoff(ws, folder, sha):
    folder.mkdir()
    lines = []
    for n, sid in enumerate(("r1","r2"),2):
        lines.append({"schema_version":"1.0", "work_id":"W"+sid, "title":"Title "+sid,
                      "status":"missing", "doi":"10.1234/"+sid, "pmid":None, "reason_code":"not_found",
                      "pdf_path":None, "pdf_sha256":None, "source_name":"全量.xlsx", "source_sha256":sha,
                      "locator":{"row":n, "sheet":"清单", "source_record_no":sid}})
    (folder/litdesk_importer.MANIFEST).write_text("\n".join(map(json.dumps,lines)), encoding="utf-8")
    litdesk_importer.import_pack(ws, folder)


@pytest.mark.parametrize("exact", [True,False])
def test_binding_uses_whole_group_and_preserves_target_sheet(delivery_project,tmp_path,exact):
    ws,call = delivery_project
    path=book(tmp_path/"全量.xlsx", ["r1","r2"] if exact else ["r2","r1"], with_ids=not exact, alternate=not exact)
    sha=file_digest(path)
    import_handoff(ws,tmp_path/"交接",sha if exact else "a"*64)
    p=call("delivery/preview")
    assert p["handoff"] and not p["ok"] and len(p["checks"])==4
    for ids in (["r1"],["r1","r1"]):
        partial=book(tmp_path/"缺件清单.xlsx",ids)
        with pytest.raises(ValueError):
            call("delivery/source","POST",{"path":str(partial)})
        assert not (ws.project/"inputs/delivery-originals").exists()
    result=call("delivery/source","POST",{"path":str(path)})
    assert result["matched"]==2 and result["method"]==("sha256" if exact else "source_record_no")
    for sid,tag in (("r1","X02"),("r2","X08")):
        call(f"records/{sid}/decision","POST",{"state":"exclude","exclude_tags":[tag]})
    options={} if exact else {"sheet":"交付目标","result_col":"F"}
    query="" if exact else "?sheet=交付目标&result_col=F"
    before={p.relative_to(ws.project):(p.stat().st_mtime_ns, file_digest(p)) for p in ws.project.rglob("*") if p.is_file()}
    p=call("delivery/preview"+query)
    assert p["ok"],p["errors"]
    assert before=={f.relative_to(ws.project):(f.stat().st_mtime_ns, file_digest(f)) for f in ws.project.rglob("*") if f.is_file()}
    release=call("delivery/export","POST",{**options,"token":p["token"]})
    folder=Path(release["zip_path"]).parent
    output=next(folder.glob("*.xlsx"))
    wb=load_workbook(output)
    sheet=wb["清单" if exact else "交付目标"]
    col="E" if exact else "F"
    assert sheet[col+"2"].value.startswith("否：方案") and sheet[col+"3"].value=="否：撤稿文献"
    if not exact:
        assert wb["清单"]["E2"].value=="原值" and wb["清单"]["F2"].value is None
    wb.close()
    for _ in range(2):
        call("delivery/submitted","POST",{**release,"confirmed":True})
    if hasattr(folder.stat(),"st_file_attributes"):
        assert all(f.stat().st_file_attributes & stat.FILE_ATTRIBUTE_READONLY for f in folder.iterdir())
    assert file_digest(path)==sha


def test_missing_rows_duplicate_body_and_stale_decision_block_freeze(delivery_project,tmp_path):
    ws,call=delivery_project
    src=delivery_samples.materials(tmp_path/"原始资料")
    delivery_samples.setup_project(call,src)
    index=ws.index()
    index["records"].pop(-1)
    index["records"][1]["pdf_sha256"]=index["records"][0]["pdf_sha256"]
    write(ws.index_path,index,immutable=False)
    p=call("delivery/preview")
    assert any(e.get("source_id")=="case-6" and e["check"]=="records" for e in p["errors"])
    assert any(e["check"]=="bodies" and "另一纳入" in e["problem"] for e in p["errors"])
    assert any("重新确认" in e["problem"] for e in p["errors"])
    with pytest.raises(ValueError):
        call("delivery/export","POST",{"token":p["token"]})


def test_all_missing_variants_and_unreviewed_acquired_attachment(delivery_project,tmp_path):
    ws,call=delivery_project
    src=delivery_samples.materials(tmp_path/"原始资料")
    delivery_samples.setup_project(call,src)
    from review_samples import make_pdf
    row = ws.review.base("case-6")
    pdf = src/"case-6.pdf"
    make_pdf(pdf,row["title"],row["doi"])
    call("import/pdfs","POST",{"source_id":"case-6","paths":[str(pdf)]})
    call("records/case-6/decision","POST",{"state":"include"})
    call("records/case-5/decision","POST",{"state":"include"})
    call("supplements/upload","POST",{"source_id":"case-5","path":str(src/"疗效.csv"),"reference":"article"})
    sha=file_digest(src/"疗效.csv")
    call("supplements/classify/override","POST",{"source_id":"case-5","sha256":sha,"classification":"results"})
    p=call("delivery/preview")
    assert p["ok"], p["errors"]
    texts={r["source_id"]:r["text"] for r in p["rows"]}
    assert texts["case-5"]=="是，但是下载不了正文"
    assert texts["case-6"]=="是，但是下载不了附件（无机构访问权限）"
    # An acquired file on a pending record is still accounted for before publication.
    call("records/case-5/decision","POST",{"state":"pending","note":"缺乏正文证据"})
    call("supplements/upload","POST",{"source_id":"case-5","path":str(src/"混合.txt")})
    assert any(e["check"]=="attachments" and e["source_id"]=="case-5" for e in call("delivery/preview")["errors"])
