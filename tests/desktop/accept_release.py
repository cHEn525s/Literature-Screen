"""Create independent handoff inputs and verify the GUI-produced release byte for byte."""
import argparse
import hashlib
import json
import shutil
import zipfile
from pathlib import Path

from openpyxl import load_workbook

from literature_screen.projects import ProjectRegistry, file_digest
import delivery_samples


def fixtures(root):
    source = delivery_samples.materials(root/"原始资料")
    original = source/"合成分工表.xlsx"
    handoff = source/"交接"
    handoff.mkdir()
    sha = file_digest(original)
    manifest = []
    for i in range(1,7):
        sid = f"case-{i}"
        body = source/(sid+".pdf")
        if body.exists():
            shutil.copyfile(body, handoff/body.name)
        manifest.append({"schema_version":"1.0", "work_id":"W"+str(i), "source_id":"synthetic-assignment",
                         "source_name":original.name, "source_sha256":sha,
                         "title":f"Synthetic maintenance therapy trial cohort {i}", "doi":f"10.1234/release.{i}",
                         "pmid":"12345678" if i==1 else "", "reason_code":"" if body.exists() else "not_found",
                         "pdf_path":body.name if body.exists() else None, "pdf_sha256":file_digest(body) if body.exists() else None,
                         "status":"obtained" if body.exists() else "missing",
                         "locator":{"source_record_no":sid,"sheet":"分工表","row":i+1}})
    (handoff/"逐条结果.jsonl").write_text("\n".join(json.dumps(r,ensure_ascii=False) for r in manifest),encoding="utf-8")
    starting = {p.relative_to(source).as_posix():file_digest(p) for p in source.rglob("*") if p.is_file()}
    (root/"source-hashes.json").write_text(json.dumps(starting,ensure_ascii=False),encoding="utf-8")


def verify(root, workspace, evidence):
    reg = ProjectRegistry(workspace)
    ws = reg.workspace(reg.selected())
    source = root/"原始资料"
    original = source/"合成分工表.xlsx"
    starting = json.loads((root/"source-hashes.json").read_text("utf-8"))
    assert starting == {p.relative_to(source).as_posix():file_digest(p) for p in source.rglob("*") if p.is_file()}
    folders = list((ws.project/"deliveries/releases").iterdir())
    assert len(folders)==1
    folder = folders[0]
    snap = json.loads((folder/"snapshot.json").read_text("utf-8"))
    submitted = json.loads((folder/"submitted.json").read_text("utf-8"))
    assert snap["project_id"]==ws.project_id and snap["release_id"]==submitted["release_id"]==folder.name
    assert snap["status"]=="prepared" and submitted["status"]=="submitted" and submitted["confirmation_method"]=="local_interface"
    assert snap["zip_sha256"]==submitted["zip_sha256"]==file_digest(folder/"package.zip")
    expected = {"正文/12345678.pdf":"case-1.pdf", "正文/Lee_2023.pdf":"case-2.pdf", "正文/Lee_2023_2.pdf":"case-3.pdf",
                "附件/12345678+附件/12345678 Supple 1.csv":"疗效.csv", "附件/12345678+附件/12345678 Supple 2.txt":"混合.txt",
                "附件/Lee_2023+附件.csv":"疗效.csv"}
    filled = next(folder.glob("*.xlsx"))
    expected_hashes = {name:file_digest(source/path) for name,path in expected.items()}
    expected_hashes[filled.name] = file_digest(filled)
    assert {k["relative"]:k["sha256"] for k in snap["files"]}==expected_hashes
    with zipfile.ZipFile(folder/"package.zip") as archive:
        assert archive.testzip() is None and sorted(archive.namelist())==sorted(expected_hashes)
        for name, sha in expected_hashes.items():
            with archive.open(name) as extracted:
                assert hashlib.file_digest(extracted,"sha256").hexdigest()==sha
    cells = ["是；交付备注","是","是","否：方案、研究计划或进度介绍；撤稿文献","待核实：随机分配方式待确认","是，但是下载不了正文+附件"]
    wb, ref = load_workbook(filled), load_workbook(original)
    sheet, old = wb["分工表"], ref["分工表"]
    assert wb.sheetnames==ref.sheetnames and list(wb["原始说明"].values)==list(ref["原始说明"].values)
    assert [sheet[f"I{i}"].value for i in range(2,8)]==cells
    for row in old:
        for ref_cell in row:
            actual=sheet[ref_cell.coordinate]
            assert actual._style==ref_cell._style
            if ref_cell.column!=9 or ref_cell.row==1:
                assert actual.value==ref_cell.value
    assert sheet.freeze_panes==old.freeze_panes and sheet.column_dimensions["C"].width==old.column_dimensions["C"].width
    wb.close()
    ref.close()
    with zipfile.ZipFile(original) as a, zipfile.ZipFile(filled) as b:
        assert a.namelist()==b.namelist()
        changed = [n for n in a.namelist() if a.read(n)!=b.read(n)]
        assert changed==["xl/worksheets/sheet1.xml"]
    assert all((p.stat().st_file_attributes & 1) for p in folder.iterdir())
    assert len(ws.records()) == 6 and len(snap["records"])==6
    out = {"project_id":ws.project_id,"release_id":folder.name,"zip_sha256":snap["zip_sha256"],
           "source_files_verified":len(starting), "original_sha256":file_digest(original),"zip_crc":"通过",
           "extracted_sha256":expected_hashes,"changed_xlsx_parts":changed,"cells":{"I"+str(i):v for i,v in enumerate(cells,2)},
           "windows_readonly":[p.name for p in folder.iterdir()],"counts":snap["counts"],
           "confirmation_method":submitted["confirmation_method"]}
    (evidence/"交付逐项核验.json").write_text(json.dumps(out,ensure_ascii=False,indent=2),encoding="utf-8")
    print(json.dumps(out,ensure_ascii=False))


if __name__=="__main__":
    parser=argparse.ArgumentParser()
    parser.add_argument("action",choices=["fixtures","verify"])
    parser.add_argument("temporary",type=Path)
    parser.add_argument("--workspace",type=Path)
    parser.add_argument("--evidence",type=Path)
    args=parser.parse_args()
    if args.action=="fixtures":
        fixtures(args.temporary)
    else:
        verify(args.temporary,args.workspace,args.evidence)
