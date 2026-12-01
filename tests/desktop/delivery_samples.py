"""All records and documents here are synthetic. No external credentials or calls."""
import json
import sys
import time
from pathlib import Path
from unittest.mock import patch

from openpyxl import Workbook
from openpyxl.styles import Font, PatternFill
from review_samples import make_pdf
from supplement_samples import PROTOCOL, RESULT


def materials(folder):
    folder = Path(folder)
    folder.mkdir(parents=True, exist_ok=True)
    book = Workbook()
    sheet = book.active
    sheet.title = "分工表"
    sheet.column_dimensions["C"].width = 48
    sheet.freeze_panes = "C2"
    sheet.append(["编号","来源记录号","题名","DOI","PMID","作者","年份","原数据","是否纳入","原公式"])
    for i in range(1,7):
        sid, title, doi = f"case-{i}", f"Synthetic maintenance therapy trial cohort {i}", f"10.1234/release.{i}"
        sheet.append([i,sid,title,doi,"12345678" if i==1 else None,"Lee R, Smith T",2023,i*2,None,f"=H{i+1}+1"])
        sheet[f"I{i+1}"].fill = PatternFill("solid",fgColor="DEF0F7")
        sheet[f"I{i+1}"].font = Font(name="Arial",bold=True)
        if i<=3:
            make_pdf(folder/(sid+".pdf"),title,doi)
    other = book.create_sheet("原始说明")
    other["A1"] = "Synthetic fixture"
    path = folder/"合成分工表.xlsx"
    book.save(path)
    book.close()
    for name,value in (("疗效.csv",RESULT),("混合.txt","Methods and "+RESULT),("方案.txt",PROTOCOL)):
        (folder/name).write_text(value,encoding="utf-8")
    return folder


def setup_project(call, folder):
    def post(route, **body):
        return call(route,"POST",body)
    path = folder/"合成分工表.xlsx"
    preview = post("import/list",path=str(path))
    post("import/list",preview_id=preview["preview_id"])
    for i in range(1,4):
        post("import/pdfs",source_id=f"case-{i}",paths=[str(folder/f"case-{i}.pdf")])
    post("intake/manual-complete",confirmed=True)
    for i,state in enumerate(("include","include","include","exclude","pending","include"),1):
        post(f"records/case-{i}/decision",state=state,exclude_tags=["X02","X08"] if i==4 else [],
             note={1:"交付备注",4:"内部备注",5:"随机分配方式待确认"}.get(i,""),sync_note=i==1)
    for sid,files in (("case-1",[("疗效.csv","results"),("混合.txt","mixed"),("方案.txt","non_result")]),
                      ("case-2",[("疗效.csv","results")]),("case-3",[("方案.txt","non_result")])):
        for name,kind in files:
            post("supplements/upload",source_id=sid,path=str(folder/name))
            data = call("records/"+sid,"GET",{})
            sha = next(f["sha256"] for f in data["attachments"] if f["filename"]==name)
            post("supplements/classify/override",source_id=sid,sha256=sha,classification=kind)
    def metadata_with_supplement(row, log):
        log.append({"name":"Europe PMC元数据", "status":"matched", "has_suppl_flag":"Y"})
        return "", [], ""

    from literature_screen import supplement_acquisition as acq
    with patch.object(acq.sources, "europe_pmc_references", metadata_with_supplement), patch.object(
            acq.sources, "publisher_landing", return_value=None):
        run = post("supplements/detect", source_ids=["case-6"])
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            job = call("supplements", "GET", {})["job"]
            if job["id"] == run["id"] and job["state"] == "stopped":
                assert job["failed"] == 0
                break
            time.sleep(.02)
        else:
            raise AssertionError("Fixture attachment check did not finish")
    post("supplements/obtainability",source_id="case-6",reference="article",reason="无机构访问权限")


if __name__=="__main__":
    materials(Path(sys.argv[1]))

