"""Read-only source intake. Publish a project index only after its objects and checks exist."""
import hashlib
import json
import os
import re
import tempfile
import uuid
from collections import Counter
from concurrent.futures import ProcessPoolExecutor, as_completed
from pathlib import Path

from deepseek_screening import intake_manifest, pdf_identity
from deepseek_screening.common import digest, now, read, write
from deepseek_screening.workbench_identity import diagnose_facts
from .body_health import append_event
from .projects import RESOURCES, file_digest, store_input

MANIFEST = "逐条结果.jsonl"
STATES = ("missing", "ready", "anomaly", "unobtainable")
CHECK_VERSION = "desktop-2.2"
HEX = re.compile(r"[0-9a-f]{64}")
BASE_STATE = {"body_status": "missing", "decision_status": "unreviewed", "ai_status": "unscreened",
              "supp_status": "unchecked", "pdf_sha256": "", "anomaly_reason": ""}


def inside(root, relative):
    path = (root / relative).resolve()
    if Path(relative).is_absolute() or not path.is_relative_to(root) or path == root:
        raise ValueError("交接包内的文件路径超出目录。")
    return path


def source_key(record_no):
    return record_no if re.fullmatch(r"[A-Za-z0-9_-]{1,100}", record_no) else "rec_" + digest(record_no)


def pack_rows(folder):
    root = Path(folder).resolve(strict=True)
    content = inside(root, MANIFEST).read_bytes()
    seen = set()
    rows = []
    for line_no, line in enumerate(content.decode("utf-8-sig").splitlines(), 1):
        if not line.strip():
            continue
        try:
            raw = json.loads(line)
            if not {"schema_version", "work_id", "title", "status", "doi", "pmid", "pdf_path", "pdf_sha256", "reason_code"} <= raw.keys():
                raise ValueError
            locator = raw["locator"]
            sid = str(locator["source_record_no"] or "").strip()
            number = locator["row"]
            if (not sid or sid in seen or type(number) is not int or number < 1 or not locator["sheet"]
                    or not isinstance(raw["title"], str) or not raw["status"]):
                raise ValueError
            if raw.get("pdf_path"):
                inside(root, raw["pdf_path"])
            seen.add(sid)
        except (TypeError, ValueError, KeyError):
            raise ValueError(f"逐条结果第 {line_no} 行无效、来源记录号重复或路径越界。") from None
        safe = source_key(sid)
        rows.append({"source_id": safe, "source_record_no": sid, "original_number": str(number - 1),
                     "sheet": locator["sheet"], "workbook_row": number, "work_id": raw.get("work_id"),
                     "source_workbook": raw.get("source_name"), "source_workbook_sha256": raw.get("source_sha256"),
                     "title": raw["title"], "doi": intake_manifest.doi_key(raw.get("doi")),
                     "pmid": str(raw.get("pmid") or ""), "handoff_status": raw["status"],
                     "reason_code": raw.get("reason_code") or "", "pdf_path": raw.get("pdf_path") or "",
                     "expected_sha256": str(raw.get("pdf_sha256") or "").lower()})
    if not rows or len({r["source_id"] for r in rows}) != len(rows):
        raise ValueError("清单为空或来源标识冲突。")
    return root, content, rows


def preview_pack(folder):
    root, content, rows = pack_rows(folder)
    return {"name": root.name, "records": len(rows), "manifest_sha256": hashlib.sha256(content).hexdigest(),
            "obtained": sum(r["handoff_status"] == "obtained" for r in rows),
            "review": sum(r["handoff_status"] == "review" for r in rows),
            "wrong_attachment": sum(r["reason_code"] == "wrong_attachment" for r in rows)}


def archive_pack(ws, root, content, sources):
    folder = ws.project / "inputs/litdesk"
    files = [store_input(folder, MANIFEST, content)]
    # The missing-only workbook is a reference. Only an exact original hash can be a return workbook.
    paths = list(root.glob("*.xlsx"))
    summary = inside(root, "分组汇总.csv")
    if summary.is_file():
        paths.append(summary)
    missing = inside(root, "未下载题录")
    if missing.is_dir():
        paths.extend(missing.rglob("*.xlsx"))
    for path in sorted(paths):
        checked = inside(root, path.relative_to(root))
        files.append(store_input(folder, checked.name, checked.read_bytes()))
    return [{"path": p.relative_to(ws.project).as_posix(), "sha256": p.parent.name,
             "original_workbook": p.suffix.lower() == ".xlsx" and p.parent.name in sources} for p in files]


def put_object(source, folder, expected="", suffix=".pdf"):
    """Hash the very bytes being copied; publish under their actual digest."""
    folder.mkdir(parents=True, exist_ok=True)
    if expected and not HEX.fullmatch(expected):
        raise ValueError("invalid_pdf_sha256")
    if expected and (folder / (expected + suffix)).exists():
        target = folder / (expected + suffix)
        if file_digest(source) != expected:
            raise ValueError("pdf_sha256_mismatch")
        if file_digest(target) != expected:
            raise ValueError("stored_pdf_sha256_mismatch")
        return target
    hasher = hashlib.sha256()
    with tempfile.NamedTemporaryFile(dir=folder, delete=False, suffix=".part") as out:
        temp = Path(out.name)
        try:
            with source.open("rb") as stream:
                for chunk in iter(lambda: stream.read(1024 * 1024), b""):
                    hasher.update(chunk)
                    out.write(chunk)
            out.close()
            actual = hasher.hexdigest()
            if expected and actual != expected:
                raise ValueError("pdf_sha256_mismatch")
            target = folder / (actual + suffix)
            if not target.exists():
                os.replace(temp, target)
            elif file_digest(target) != actual:
                raise ValueError("stored_pdf_sha256_mismatch")
            return target
        finally:
            out.close()
            temp.unlink(missing_ok=True)


def checked_body(project, row, path, facts=None, *, refresh=False):
    cfg = pdf_identity.config(RESOURCES)
    binding = digest([CHECK_VERSION, cfg, intake_manifest.record_binding(row), path.stem])
    if refresh:
        binding = digest([binding, uuid.uuid4().hex])
    check_path = project / "screening/checks" / (binding + ".json")
    if check_path.is_file():
        check = read(check_path)
    else:
        facts = facts or pdf_identity.inspect_pdf(path, cfg)
        if facts["file_sha256"] != path.stem:
            raise ValueError("stored_pdf_sha256_mismatch")
        check = diagnose_facts(row, facts, cfg)
        issues = list(check["issues"])
        issues.extend(check.get("quality_flags") or [])
        if check["document_type"] == "abstract_or_short_document":
            issues.append("not_main_article")
        if facts.get("version") == "proof_manuscript_or_preprint_review":
            issues.append(facts["version"])
        check.update(issues=list(dict.fromkeys(issues)), local_check_binding=binding,
                     quality_evidence=facts.get("quality_evidence", []), version=facts.get("version"),
                     type_evidence=facts.get("type_evidence", []))
        write(check_path, check, immutable=False)
    return {"pdf_sha256": path.stem, "body_status": "anomaly" if check["issues"] else "ready",
            "anomaly_reason": ", ".join(check["issues"]), "check_id": binding}


def receive_pack_body(project, root, row):
    reason = row["reason_code"]
    result = {"body_status": "missing", "pdf_sha256": "", "anomaly_reason": "", "check_id": ""}
    if row["handoff_status"] == "obtained" or row["pdf_path"]:
        if not row["pdf_path"] or not inside(root, row["pdf_path"]).is_file():
            result.update(body_status="anomaly", anomaly_reason="pdf_not_found")
        elif not HEX.fullmatch(row["expected_sha256"]):
            result.update(body_status="anomaly", anomaly_reason="invalid_pdf_sha256")
        else:
            try:
                path = put_object(inside(root, row["pdf_path"]), project / "library/objects", row["expected_sha256"])
                result = checked_body(project, row, path)
            except ValueError as exc:
                if str(exc) not in {"pdf_sha256_mismatch", "stored_pdf_sha256_mismatch"}:
                    raise
                result.update(body_status="anomaly", anomaly_reason=str(exc))
    if reason == "wrong_attachment" or row["handoff_status"] == "review":
        issues = [reason or "handoff_review", result["anomaly_reason"]]
        result.update(body_status="anomaly", anomaly_reason=", ".join(filter(None, issues)))
    return result


def summary(records):
    counts = Counter(r["body_status"] for r in records)
    return {"total": len(records), **{s: counts[s] for s in STATES}}


def merge_rows(ws, rows, token, receipt, *, handoff=False):
    index = ws.index()
    known = {r["source_id"]: r for r in index["records"]}
    used = {r["number"] for r in known.values()}
    next_number = max((int(n) for n in used if n.isdigit()), default=0) + 1
    added = updated = 0
    for row in rows:
        sid = row["source_id"]
        old = known.get(sid)
        if old:
            for field in ("title", "doi", "pmid"):
                if old.get(field) and row.get(field) and old[field].casefold() != row[field].casefold():
                    raise ValueError("来源记录号对应不同书目信息：" + sid)
            if handoff and old.get("body_origin") != "manual":
                if old.get("pdf_sha256") and not row["pdf_sha256"] and old.get("import_id") == token:
                    raise ValueError("已入库的正文与交接源不再一致，请核实后重试：" + sid)
                fields = {k: row[k] for k in ("pdf_sha256", "body_status", "anomaly_reason", "check_id",
                                              "reason_code", "handoff_status", "expected_sha256", "pdf_path")}
                if old.get("pdf_sha256") and not row["pdf_sha256"]:
                    fields.update(pdf_sha256=old["pdf_sha256"], check_id=old["check_id"])
                    if row["body_status"] == "missing":
                        fields.update(body_status=old["body_status"], anomaly_reason=old["anomaly_reason"])
                if old["body_status"] == "unobtainable" and fields["body_status"] == "missing":
                    fields["body_status"] = "unobtainable"
                if any(old.get(k) != v for k, v in fields.items()):
                    if old.get("pdf_sha256") != fields["pdf_sha256"]:
                        append_event(old, "replace", new_pdf_sha256=fields["pdf_sha256"], new_check_id=fields["check_id"])
                    old.update(fields)
                    updated += 1
            continue
        number = str(row.get("original_number") or "")
        if not number.isdigit() or int(number) < 1 or number in used:
            while str(next_number) in used:
                next_number += 1
            number = str(next_number)
            next_number += 1
        used.add(number)
        record = {**BASE_STATE, **row, "number": number, "import_id": token}
        known[sid] = record
        index["records"].append(record)
        added += 1
    if added or updated or token not in index["imports"]:
        index["imports"][token] = {**receipt, "imported_at": now()}
        write(ws.index_path, index, immutable=False)
    return {**summary(index["records"]), "added": added, "updated": updated, "reused": len(rows) - added - updated,
            "import_id": token}


def import_pack(ws, folder, expected_manifest=None, progress=None):
    root, content, rows = pack_rows(folder)
    token = hashlib.sha256(content).hexdigest()
    if expected_manifest and token != expected_manifest:
        raise ValueError("交接清单已变化，请重新预览。")
    if ws.project.is_relative_to(root) or root.is_relative_to(ws.project):
        raise ValueError("交接目录和入库项目须独立存放。")
    existing = {r["source_id"]: r for r in ws.index()["records"]}
    for row in rows:
        old = existing.get(row["source_id"])
        if old and any(row.get(k) and old.get(k) and row[k].casefold() != old[k].casefold()
                       for k in ("title", "doi", "pmid")):
            raise ValueError("来源记录号对应不同书目信息：" + row["source_id"])
    sources = {r["source_workbook_sha256"] for r in rows}
    files = archive_pack(ws, root, content, sources)
    pending = [r for r in rows if r["handoff_status"] == "obtained" or r["pdf_path"]]
    for row in rows:
        if row["handoff_status"] != "obtained" and not row["pdf_path"]:
            row.update(receive_pack_body(ws.project, root, row))
    done = len(rows) - len(pending)
    if progress:
        progress(done, len(rows))
    if len(pending) < 8:
        for row in pending:
            row.update(receive_pack_body(ws.project, root, row))
    else:
        with ProcessPoolExecutor(max_workers=min(os.cpu_count() or 1, 8)) as pool:
            futures = {pool.submit(receive_pack_body, ws.project, root, row): row for row in pending}
            for future in as_completed(futures):
                futures[future].update(future.result())
                done += 1
                if progress:
                    progress(done, len(rows))
    return merge_rows(ws, rows, token, {"kind": "litdesk", "files": files}, handoff=True)


def preview_list(ws, path, sheet=None):
    path = Path(path)
    if path.stat().st_size > intake_manifest.MAX_INPUT:
        raise ValueError("清单超过 15 MB。")
    blob = path.read_bytes()
    result = intake_manifest.preview(path.name, blob, sheet=sheet)
    if result["summary"]["identity_conflicts"]:
        raise ValueError("来源记录号重复，请核对清单。")
    saved = store_input(ws.directory("inputs/lists"), path.name, blob)
    receipt = {"path": saved.relative_to(ws.project).as_posix(), "sha256": saved.parent.name,
               "sheet": result["sheet"], "name": path.name}
    token = digest(receipt)
    write(ws.directory("inputs/previews") / (token + ".json"), receipt, immutable=False)
    return {"preview_id": token, **{k: result[k] for k in ("summary", "sheets", "sheet", "name")},
            "sample": [{k: r.get(k) for k in ("source_id", "title", "doi")} for r in result["records"][:4]]}


def import_list(ws, token):
    if not isinstance(token, str) or not HEX.fullmatch(token):
        raise ValueError("清单预览无效。")
    receipt = read(ws.project / "inputs/previews" / (token + ".json"))
    path = inside(ws.project, receipt["path"])
    blob = path.read_bytes()
    if hashlib.sha256(blob).hexdigest() != receipt["sha256"] or digest(receipt) != token:
        raise ValueError("清单已变化，请重新预览。")
    rows = intake_manifest.preview(receipt["name"], blob, sheet=receipt["sheet"])["records"]
    return merge_rows(ws, rows, token, {"kind": "list", **receipt})


def pdf_folder_paths(folder):
    root = Path(folder).resolve()
    if not root.is_dir():
        raise ValueError("请选择存在的 PDF 文件夹。")

    def unreadable(error):
        raise ValueError("无法读取文件夹或其子目录，请检查访问权限。") from error

    paths = []
    for directory, subdirs, names in os.walk(root, onerror=unreadable):
        parent = Path(directory)
        subdirs[:] = [name for name in subdirs if (parent / name).resolve() == parent / name]
        paths.extend(parent / name for name in names if Path(name).suffix.lower() == ".pdf"
                     and (parent / name).resolve().is_relative_to(root))
    if not paths:
        raise ValueError("所选文件夹及其子目录中没有 PDF。")
    return sorted(paths, key=lambda path: (str(path).casefold(), str(path)))


def reuse_pdf(project, row, path, sha):
    check_id = row.get("check_id") or ""
    if not HEX.fullmatch(check_id) or not (project / "screening/checks" / (check_id + ".json")).is_file():
        return None
    put_object(path, project / "library/objects", sha)
    return {"name": path.name, "source_id": row["source_id"], "status": "reused", "reason": "已入库同一 PDF 原件。"}


def pdf_identifier_matches(rows, facts):
    dois, pmids = set(facts.get("own_dois", [])), set(facts.get("own_pmids", []))
    if not dois and not pmids:
        return []
    return [row for row in rows if row.get("doi") in dois or row.get("pmid") in pmids]


def recover_pdf_match(path, facts, rows, cfg):
    recovered = pdf_identity.first_page_identity(path, cfg)
    if not recovered:
        return None, facts
    candidates = pdf_identifier_matches(rows, recovered)
    if len(candidates) != 1:
        return None, facts
    row = candidates[0]
    for field, key in (("doi", "own_dois"), ("pmid", "own_pmids")):
        expected = row.get(field)
        if expected and any(ids and expected not in ids for ids in (facts.get(key), recovered.get(key))):
            return None, facts
    if pdf_identity.title_score(row["title"], recovered["frontmatter_text"]) < cfg["strong_title_score"]:
        return None, facts
    if file_digest(path) != facts["file_sha256"]:
        raise ValueError("PDF changed during identity extraction")
    combined = {**facts, "frontmatter_text": recovered["frontmatter_text"], "frontmatter_origin": "pdfium_first_page"}
    for key in ("own_dois", "own_pmids"):
        combined[key] = sorted(set(facts.get(key, [])) | set(recovered[key]))
    combined["own_doi_evidence"] = facts.get("own_doi_evidence", []) + recovered["own_doi_evidence"]
    return row, combined


def pdf_filename_hint(path, rows):
    key = re.sub(r"^\d+[-_ ]+", "", path.stem).casefold()
    doi = key.replace("_", "/", 1) if re.match(r"10\.\d{4,9}_", key) else ""
    candidates = [row for row in rows if row["source_id"].casefold() == key or doi and doi == row.get("doi")]
    if len(candidates) == 1:
        row = candidates[0]
        return {"candidate_source_id": row["source_id"], "candidate_title": row["title"]}
    return {}


def import_pdfs(ws, paths, source_id=None, *, progress=None):
    if not paths or (source_id and len(paths) != 1):
        raise ValueError("为单篇补传时请选择一份 PDF。")
    index = ws.index()
    known = {r["source_id"]: r for r in index["records"]}
    if source_id and source_id not in known:
        raise ValueError("来源记录不存在。")
    if not known:
        raise ValueError("当前项目没有题录，请先导入文献清单。")
    cfg = pdf_identity.config(RESOURCES)
    titles = {sid: pdf_identity.title_text(row["title"]) for sid, row in known.items()} if not source_id else {}
    paths = [Path(file) for file in paths]
    completed = 0
    results = [None] * len(paths)
    pending = {}
    inspected = {}
    bound = {}
    for row in known.values():
        if row["pdf_sha256"]:
            bound.setdefault(row["pdf_sha256"], []).append(row)

    def advance():
        nonlocal completed
        completed += 1
        if progress:
            progress(completed, len(paths))

    def failed(path, error):
        if isinstance(error, OSError):
            reason = "无法读取 PDF 或写入项目，请检查文件和工作区权限。"
        else:
            reason = {"PDF changed during identity extraction": "文件在体检期间发生变化，请重新选择。",
                      "pdf_sha256_mismatch": "文件在入库前发生变化，请重新选择。",
                      "stored_pdf_sha256_mismatch": "已存正文指纹不一致，请核对项目文件。"}.get(str(error), str(error))
        return {"name": path.name, "status": "error", "reason": reason}

    if progress:
        progress(0, len(paths))
    for number, path in enumerate(paths):
        try:
            if path.suffix.lower() != ".pdf" or not path.is_file():
                raise ValueError("请选择存在的本地 PDF。")
            if not source_id and bound:
                sha = file_digest(path)
                if len(bound.get(sha, ())) == 1:
                    results[number] = reuse_pdf(ws.project, bound[sha][0], path, sha)
        except (OSError, ValueError) as error:
            if source_id:
                raise
            results[number] = failed(path, error)
        if results[number] is None:
            pending[number] = path
        else:
            advance()

    def inspect(number, get_facts):
        try:
            inspected[number] = get_facts()
        except (OSError, ValueError) as error:
            if source_id:
                raise
            results[number] = failed(paths[number], error)
        advance()

    if progress and len(pending) >= 8 and (os.cpu_count() or 1) > 1:
        with ProcessPoolExecutor(max_workers=min(os.cpu_count(), 8)) as pool:
            futures = {pool.submit(pdf_identity.inspect_pdf, path, cfg): number for number, path in pending.items()}
            for future in as_completed(futures):
                inspect(futures[future], future.result)
    else:
        for number, path in pending.items():
            inspect(number, lambda: pdf_identity.inspect_pdf(path, cfg))

    changed = False
    for number, path in pending.items():
        if results[number] is not None:
            continue
        facts = inspected[number]
        if not source_id and facts.get("technical_error"):
            reason = {"not_pdf_bytes": "文件内容不是 PDF。", "pdf_too_large": "PDF 超出体检大小限制。",
                      "pdf_page_limit": "PDF 超出体检页数限制。", "encrypted_pdf": "PDF 需要密码才能打开。"}.get(
                          facts["technical_error"], "无法读取 PDF 正文。")
            results[number] = {"name": path.name, "status": "error", "reason": reason}
            continue
        row = known.get(source_id)
        if row is None:
            candidates = pdf_identifier_matches(known.values(), facts)
            if not candidates:
                front = pdf_identity.title_text(facts.get("frontmatter_text"))
                if front:
                    candidates = [known[sid] for sid, title in titles.items()
                                  if pdf_identity.normalized_title_score(title, front) >= cfg["strong_title_score"]]
            if len(candidates) == 1:
                row = candidates[0]
            else:
                try:
                    row, facts = recover_pdf_match(path, facts, known.values(), cfg)
                except (OSError, ValueError) as error:
                    results[number] = failed(path, error)
                    continue
            if row is None:
                reason = "匹配到多条题录，请从对应文献行上传。" if candidates else "当前项目中未找到足够的 DOI、PMID 或题名证据。"
                results[number] = {"name": path.name, "status": "unmatched", "reason": reason,
                                   **pdf_filename_hint(path, known.values())}
                continue
            if row["pdf_sha256"] and row["pdf_sha256"] != facts["file_sha256"]:
                results[number] = {"name": path.name, "source_id": row["source_id"], "status": "conflict",
                                   "reason": "已有不同版本的正文，请从对应文献行核对后替换。"}
                continue
        try:
            if not source_id and row["pdf_sha256"] == facts["file_sha256"]:
                results[number] = reuse_pdf(ws.project, row, path, facts["file_sha256"])
                if results[number] is not None:
                    continue
            target = put_object(path, ws.project / "library/objects", facts["file_sha256"])
            check = checked_body(ws.project, row, target, facts)
        except (OSError, ValueError) as error:
            if source_id:
                raise
            results[number] = failed(path, error)
            continue
        if row.get("pdf_sha256") != check["pdf_sha256"] and (
                row.get("pdf_sha256") or row.get("body_review_history") or row["body_status"] == "anomaly"):
            append_event(row, "replace", new_pdf_sha256=check["pdf_sha256"], new_check_id=check["check_id"])
        row.update(check, body_origin="manual")
        results[number] = {"name": path.name, "source_id": row["source_id"], "status": row["body_status"],
                           "reason": row["anomaly_reason"]}
        changed = True
    if changed:
        write(ws.index_path, index, immutable=False)
    return {"files": results, **summary(index["records"])}


def manual_complete(ws):
    index = ws.index()
    count = 0
    for row in index["records"]:
        if row["body_status"] == "missing":
            row["body_status"] = "unobtainable"
            row["body_missing_reason"] = "人工补齐结束后仍无法取得正文"
            count += 1
    if count:
        write(ws.index_path, index, immutable=False)
    return {"changed": count, **summary(index["records"])}
