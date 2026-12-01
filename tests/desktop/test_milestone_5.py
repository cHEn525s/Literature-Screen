import hashlib
import json
import zipfile
from pathlib import Path

import pytest
from openpyxl import load_workbook
from deepseek_screening.common import read
from literature_screen.desktop_server import DesktopAPI
from literature_screen.projects import file_digest
from literature_screen.workspace import DesktopWorkspace
import delivery_samples


@pytest.fixture
def project(tmp_path):
    desk=DesktopWorkspace(tmp_path/"profile/pointer.json")
    desk.onboard({"workspace_dir":str(tmp_path/"work")})
    api=DesktopAPI(desk)
    reg=api.project_api.registry()
    ws=reg.workspace(reg.create("合成交付全链路","multi-rct-v1")["project_id"])
    def call(path,method="GET",body=None):
        return api.dispatch(method,"projects/"+ws.project_id+"/"+path,body or {})
    source=delivery_samples.materials(tmp_path/"input")
    return ws,call,source


def test_complete_workbook_and_zip_freeze_then_submit(project):
    ws,call,source=project
    original = source/"合成分工表.xlsx"
    original_hash=file_digest(original)
    delivery_samples.setup_project(call,source)
    p=call("delivery/preview")
    assert p["ok"], p["errors"]
    assert p["targets"]==[{"book":"合成分工表_回填.xlsx","sheet":"分工表","column":"I"}]
    assert p["counts"]==dict(include=4,exclude=1,pending=1,unreviewed=0,bodies=3,attachments=3,disclosed=1)
    assert {"正文/12345678.pdf","正文/Lee_2023.pdf","正文/Lee_2023_2.pdf",
            "附件/12345678+附件/12345678 Supple 1.csv","附件/12345678+附件/12345678 Supple 2.txt","附件/Lee_2023+附件.csv"}<=set(p["tree"])
    assert not list((ws.project/"deliveries/releases").iterdir())
    release = call("delivery/export","POST",{"token":p["token"]})
    folder=Path(release["zip_path"]).parent
    snap=read(folder/"snapshot.json")
    assert not (folder/"submitted.json").exists() and snap["status"]=="prepared"
    assert call("delivery/export","POST",{"token":p["token"]})["release_id"]==release["release_id"]
    with zipfile.ZipFile(folder/"package.zip") as z:
        assert set(z.namelist())==set(p["tree"]) and z.testzip() is None
        for item in snap["files"]:
            assert hashlib.sha256(z.read(item["relative"])).hexdigest()==item["sha256"]
    filled=folder/"合成分工表_回填.xlsx"
    with zipfile.ZipFile(original) as a, zipfile.ZipFile(filled) as b:
        assert a.namelist()==b.namelist()
        assert all(a.read(k)==b.read(k) for k in a.namelist() if k!="xl/worksheets/sheet1.xml")
    book=load_workbook(filled)
    sheet=book["分工表"]
    assert [sheet[f"I{i}"].value for i in range(2,8)]==[
        "是；交付备注","是","是","否：方案、研究计划或进度介绍；撤稿文献","待核实：随机分配方式待确认","是，但是下载不了正文+附件"]
    assert sheet["I2"].font.bold and sheet["I2"].fill.fgColor.rgb.endswith("DEF0F7")
    assert sheet["J2"].value=="=H2+1" and sheet.freeze_panes=="C2" and sheet.column_dimensions["C"].width==48
    book.close()
    assert original_hash==file_digest(original)
    with pytest.raises(ValueError):
        call("delivery/submitted","POST",{**release,"confirmed":False})
    call("delivery/submitted","POST",{**release,"confirmed":True})
    old={p.name:file_digest(p) for p in folder.iterdir()}
    call("records/case-5/decision","POST",{"state":"exclude","exclude_tags":["X02"]})
    with pytest.raises(ValueError,match="已变化"):
        call("delivery/export","POST",{"token":p["token"]})
    updated=call("delivery/preview")
    new=call("delivery/export","POST",{"token":updated["token"]})
    assert new["release_id"]!=release["release_id"] and len(call("delivery/preview")["releases"])==2
    assert old=={p.name:file_digest(p) for p in folder.iterdir()}


def test_preflight_blocks_unreviewed_pending_content_bad_hash_and_bad_column(project):
    ws,call,source=project
    p=call("import/list","POST",{"path":str(source/"合成分工表.xlsx")})
    call("import/list","POST",{"preview_id":p["preview_id"]})
    assert call("delivery/preview")["counts"]["unreviewed"]==6
    assert not call("delivery/preview?result_col=B")["ok"]
    delivery_samples.setup_project(call,source)
    call("supplements/upload","POST",{"source_id":"case-2","path":str(source/"混合.txt")})
    p=call("delivery/preview")
    assert not p["ok"] and any("尚未完成判读" in e["problem"] for e in p["errors"])
    ws.reader.source(ws.review.base("case-1")["pdf_sha256"]).write_bytes(b"synthetic damaged body")
    flagged=call("delivery/preview")
    assert any("指纹" in e["problem"] or "SHA-256" in e["problem"] for e in flagged["errors"])
    with pytest.raises(ValueError):
        call("delivery/export","POST",{"token":flagged["token"]})
    assert not list((ws.project/"deliveries/releases").iterdir())


def test_custom_result_column_preserves_original_cell_and_txt_list(project):
    ws,call,source=project
    p=source/"doi.txt"
    p.write_text("10.1234/first\n\n10.1234/second",encoding="utf-8")
    preview=call("import/list","POST",{"path":str(p)})
    call("import/list","POST",{"preview_id":preview["preview_id"]})
    for r in ws.records():
        call("records/"+r["source_id"]+"/decision","POST",{"state":"exclude","exclude_tags":["X02"]})
    pr=call("delivery/preview?result_col=F")
    assert pr["ok"]
    r=call("delivery/export","POST",{"result_col":"F","token":pr["token"]})
    wb=load_workbook(Path(r["zip_path"]).parent/"doi_回填.xlsx")
    assert wb.active["B2"].value=="10.1234/first" and wb.active["F4"].value.startswith("否：")
    wb.close()

