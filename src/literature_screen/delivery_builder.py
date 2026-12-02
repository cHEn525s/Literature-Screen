"""Project-bound preflight, lab workbook backfill and immutable release publication."""
import hashlib
import os
import re
import stat
import tempfile
import uuid
import zipfile
from pathlib import Path

from deepseek_screening.common import digest, now, read, write
from deepseek_screening.delivery import confirm_submitted
from . import delivery_sheets
from .adjudication import current_from_row
from .litdesk_importer import inside
from .projects import file_digest
from .supplement_store import dossier, missing


def available_name(stem, used):
    name, n = stem, 1
    while name.casefold() in used:
        n += 1
        name = f"{stem}_{n}"
    used.add(name.casefold())
    return name


def paper_stem(row, original):
    pmid = str(row.get("pmid") or original.get("pmid") or "")
    if re.fullmatch(r"[1-9]\d{0,10}", pmid):
        return pmid
    authors = str(row.get("authors") or original.get("authors") or "").strip()
    first = re.split(r"[,;；，]|\s+and\s+", authors, maxsplit=1)[0].strip()
    year = re.search(r"\b(?:18|19|20)\d{2}\b", str(row.get("year") or original.get("year") or ""))
    if not first or not year:
        raise ValueError("缺 PMID，且原表无可用的第一作者或年份。")
    parts = first.split()
    if len(parts) > 1 and re.fullmatch(r"(?:[A-Z][.-]?){1,5}", parts[-1]):
        surname = " ".join(parts[:-1])
    elif "," in authors and len(parts) == 1:
        surname = first
    else:
        surname = parts[-1]
    safe = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", surname).strip(" .")
    if not safe:
        raise ValueError("第一作者姓氏无法用于文件命名。")
    return safe[:75]+"_"+year[0]


def releases(ws):
    output = []
    for path in (ws.project/"deliveries/releases").glob("*/snapshot.json"):
        snap = read(path)
        submitted = path.with_name("submitted.json").is_file()
        output.append({k:snap[k] for k in ("release_id","created_at","zip_sha256","token")} |
                      {"status":"submitted" if submitted else "prepared", "zip_path":str(path.with_name("package.zip"))})
    return sorted(output, key=lambda r:r["created_at"], reverse=True)


CHECKS = {
    "records": "来源记录完整且无待核变更",
    "bodies": "纳入正文唯一且 SHA-256 完好",
    "attachments": "已取得附件全部完成判读",
    "missing": "无法取得的缺件已登记",
}


def prepare(ws, options):
    source_rows = ws.records()
    books, metadata, errors = delivery_sheets.source_books(ws, source_rows, options)
    for error in errors:
        error["check"] = "records"
    rows, files, names = {}, [], set()
    body_owners, pmid_owners = {}, {}
    counts = dict(include=0, exclude=0, pending=0, unreviewed=0, bodies=0, attachments=0, disclosed=0)
    if not source_rows:
        errors.append({"check":"records", "problem":"请先导入本项目的原始清单。"})
    rules_sha = ws.info()["rules_sha256"]
    for r in source_rows:
        sid = r["source_id"]
        events = ws.review.history.get(sid) or []
        event = events[-1] if events else {}
        decision = event.get("after") or current_from_row(r)
        state = decision["state"]
        counts[state] += 1

        def problem(check, message):
            errors.append({"check":check, "source_id":sid, "problem":message})

        if event and (event.get("pdf_sha256") != r.get("pdf_sha256","") or event.get("rules_sha256") != rules_sha):
            problem("records", "正文或规则已变更，请重新确认本篇裁决。")
        elif r.get("ai_needs_review") and not event:
            problem("records", "AI 依据已变更，请重新确认本篇裁决。")
        note = decision.get("note", "")
        result = decision.get("delivery_text") or ""
        entry = {"source_id":sid, "number":r["number"], "state":state, "doi":r.get("doi",""),
                 "event_id":event.get("event_id",""), "missing_reasons":[]}

        data = dossier(ws, sid)
        keep = []
        for item in data["files"]:
            kind = item["classification"]
            if item.get("classification_origin") == "external_multimodal":
                problem("attachments", "外部 AI 建议待人工裁决：" + item["filename"])
            elif kind not in ("results", "mixed", "non_result"):
                problem("attachments", "附件尚未完成判读：" + item["filename"])
            local = inside(ws.project, item["path"])
            if not local.is_file() or file_digest(local) != item["sha256"]:
                problem("attachments", "附件文件缺失或指纹不符：" + item["filename"])
            elif kind in ("results", "mixed"):
                keep.append(item)

        if state == "unreviewed":
            result = "待裁决"
            problem("records", "文献尚未裁决。")
        elif state == "exclude":
            if not result.startswith("否：") or not result[2:].strip():
                problem("records", "排除记录缺少短因。")
        elif state == "pending":
            reason = ""
            if ws.review.ai.get(sid) and not r.get("ai_needs_review"):
                reason = ws.review.detail(sid)["ai"].get("reason") or ""
            doubt = reason if decision.get("sync_note") and reason else note or reason
            result = "待核实：" + doubt if doubt else "待核实"
            if not doubt:
                problem("records", "待核实条目缺少可回填的疑点。")
        elif state == "include":
            gaps = missing(data)
            if any(not g.get("reason") for g in gaps):
                problem("missing", "附件仍待核查、补齐或登记未取得原因。")
            reasons = list(dict.fromkeys(g["reason"] for g in gaps if g.get("reason")))
            entry["missing_reasons"] = reasons
            entry["missing_attachments"] = [{"name":g["name"], "reason":g["reason"]} for g in gaps if g.get("reason")]
            body_missing = r["body_status"] == "unobtainable"
            sha = r.get("pdf_sha256") or ""
            body = None
            if body_missing:
                # Older intake versions persisted the manual close-out as the status alone.
                entry["body_missing_reason"] = r.get("body_missing_reason") or r.get("reason_code") or "人工补齐结束后仍无法取得正文"
                if sha:
                    problem("bodies", "正文已登记无法取得，但仍有关联文件，请重新核对。")
            elif r["body_status"] != "ready" or not re.fullmatch("[0-9a-f]{64}",sha):
                problem("bodies", "缺少经体检的唯一正文，请补齐正文或登记无法取得。")
            else:
                body = ws.project/"library/objects"/(sha+".pdf")
                check_id = r.get("check_id", "")
                check_path = ws.project/"screening/checks"/(check_id+".json")
                check = read(check_path) if re.fullmatch("[0-9a-f]{64}", check_id) and check_path.is_file() else {}
                if not body.is_file() or file_digest(body) != sha:
                    problem("bodies", "正文缺失或 SHA-256 不符。")
                    body = None
                elif check.get("file_sha256") != sha or check.get("issues"):
                    problem("bodies", "正文体检回执缺失或与当前正文不符。")
                if sha in body_owners:
                    problem("bodies", "同一正文已归入另一纳入记录：" + body_owners[sha])
                body_owners[sha] = sid
            result = "是"
            if body_missing or reasons:
                counts["disclosed"] += 1
                gap = "正文+附件" if body_missing and reasons else "正文" if body_missing else "附件"
                result += "，但是下载不了" + gap
                if reasons and not body_missing:
                    result += "（" + "；".join(reasons) + "）"
            if body or keep:
                try:
                    stem = paper_stem(r, metadata.get(sid, {}))
                    if stem.isdigit():
                        if stem in pmid_owners:
                            problem("bodies", "纳入记录 PMID 重复：" + pmid_owners[stem])
                        pmid_owners[stem] = sid
                    stem = available_name(stem, names)
                    if body:
                        files.append({"relative":"正文/"+stem+".pdf", "source_id":sid, "sha256":sha,
                                      "source":body.relative_to(ws.project).as_posix()})
                        counts["bodies"] += 1
                    for i, item in enumerate(keep, 1):
                        ext = Path(item["filename"]).suffix.lower()
                        relative = f"附件/{stem}+附件" + (f"/{stem} Supple {i}" if len(keep)>1 else "") + ext
                        files.append({"relative":relative, "source_id":sid, "sha256":item["sha256"], "source":item["path"]})
                        counts["attachments"] += 1
                except ValueError as exc:
                    problem("records", str(exc))
        if decision.get("sync_note") and note and result != "待核实：" + note:
            result += "；" + note
        entry["text"] = result
        rows[sid] = entry
    book_names = set()
    for book in books.values():
        book["name"] = available_name(Path(book["name"]).stem, book_names) + ".xlsx"
    plan = {"project_id":ws.project_id,"rules_sha256":rules_sha,"rows":rows,"books":books,"files":files,"counts":counts}
    return plan, errors


def preview(ws, options):
    with ws.lock:
        plan, errors = prepare(ws, options)
        rows = list(plan["rows"].values())
        samples = {r["source_id"]:{**r, "paths":[]} for r in rows[:50]}
        targets = []
        for book in plan["books"].values():
            for sheet, spec in book["sheets"].items():
                targets.append({"book":book["name"], "sheet":sheet, "column":spec["column"]})
                for n, sid in spec["rows"].items():
                    if sid in samples:
                        samples[sid]["cell"] = sheet + "!" + spec["column"] + str(n)
        for item in plan["files"]:
            if item["source_id"] in samples:
                samples[item["source_id"]]["paths"].append(item["relative"])
        return {"ok":not errors, "errors":errors, "counts":plan["counts"], "token":digest(plan),
                "checks":[{"name":name, "key":key, "issues":sum(e["check"]==key for e in errors)}
                          for key, name in CHECKS.items()],
                "tree":[b["name"] for b in plan["books"].values()]+[f["relative"] for f in plan["files"]],
                "rows":list(samples.values()), "releases":releases(ws), "targets":targets,
                "handoff":any(r["kind"] == "litdesk" for r in ws.index()["imports"].values())}


def export(ws, options):
    plan, errors = prepare(ws, options)
    if errors:
        raise ValueError("交付体检未通过："+errors[0]["problem"])
    token = digest(plan)
    if options.get("token") != token:
        raise ValueError("资料或裁决自预览后已变化，请重新对账。")
    for old in releases(ws):
        if old["token"] == token and Path(old["zip_path"]).is_file() and file_digest(old["zip_path"]) == old["zip_sha256"]:
            return old
    rid = uuid.uuid4().hex
    target = ws.project/"deliveries/releases"/rid
    with tempfile.TemporaryDirectory(dir=ws.directory("deliveries/staging")) as temp:
        stage = Path(temp)/"release"
        stage.mkdir()
        inventory = []
        with zipfile.ZipFile(stage/"package.zip","x",zipfile.ZIP_DEFLATED,allowZip64=True) as archive:
            for b in plan["books"].values():
                out = stage/b["name"]
                delivery_sheets.write_book(ws,b,plan["rows"],out)
                archive.write(out,out.name)
                inventory.append({"relative":out.name,"sha256":file_digest(out),"original_sha256":b["sha256"]})
            for f in plan["files"]:
                archive.write(inside(ws.project,f["source"]),f["relative"])
                inventory.append({k:f[k] for k in ("source_id","relative","sha256")})
        with zipfile.ZipFile(stage/"package.zip") as archive:
            if set(archive.namelist()) != {f["relative"] for f in inventory} or len(archive.infolist()) != len(inventory):
                raise ValueError("ZIP 条目与清单不符。")
            for f in inventory:
                # Reading each ZipExtFile to EOF also verifies its stored CRC.
                with archive.open(f["relative"]) as stream:
                    if hashlib.file_digest(stream,"sha256").hexdigest() != f["sha256"]:
                        raise ValueError("ZIP 解压指纹不符，请重新对账。")
        snapshot = {"release_id":rid, "project_id":ws.project_id,"created_at":now(),"status":"prepared",
                    "token":token,"zip_path":"package.zip","zip_sha256":file_digest(stage/"package.zip"),
                    "files":inventory, "records":list(plan["rows"].values()),"counts":plan["counts"],
                    "rules_sha256":plan["rules_sha256"], "workbooks":list(plan["books"].values())}
        write(stage/"snapshot.json",snapshot)
        for artifact in stage.iterdir():
            artifact.chmod(stat.S_IREAD)
        os.rename(stage,target)
    return {k:snapshot[k] for k in ("release_id","status","created_at","token","zip_sha256")} | {"zip_path":str(target/"package.zip")}


def submit(ws, options):
    if not re.fullmatch("[a-f0-9]{32}",str(options.get("release_id",""))):
        raise ValueError("交付版本无效。")
    result = confirm_submitted(ws, options)
    receipt = ws.project/"deliveries/releases"/options["release_id"]/"submitted.json"
    receipt.chmod(stat.S_IREAD)
    return result

