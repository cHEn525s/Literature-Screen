"""Three independent existence probes and the subsequent, explicitly requested retrieval."""
import tempfile
import threading
from pathlib import Path
from time import monotonic

from deepseek_screening import pdf_extractor, supplementary_sources as sources
from deepseek_screening.attachment_status import ATTACHMENT_CLUE
from deepseek_screening.common import digest, now
from deepseek_screening.supplementary import MAX_FILE, TYPES

from .supplement_store import dossier, eligible, expand_previous_uploads, missing, receive, save


def body_evidence(ws, row):
    sha = row.get("pdf_sha256", "")
    result = {"state": "unknown", "detail": "暂无可核查的匹配正文", "pdf_sha256": sha}
    if not sha or not row.get("ai_eligible", row["body_status"] == "ready"):
        return result
    cache = pdf_extractor.extract(ws.reader.source(sha), sha, ws.project / "screening/cache/text")
    for page in cache["pages"]:
        match = ATTACHMENT_CLUE.search(page["text"])
        if match:
            text = page["text"]
            quote = text[max(0, match.start()-50):match.end()+80].strip()
            return {**result, "state": "found", "page": page["pdf_page"], "start": match.start(),
                    "end": match.end(), "detail": f"第 {page['pdf_page']} 页 · {quote}"}
    if not cache["blocked"]:
        result.update(state="miss", detail=f"逐页核查 {cache['page_count']} 页，未检出附件引用")
    else:
        result["detail"] = "正文文字覆盖不完整，留待人工核查"
    return result


def epmc_evidence(log, items):
    metadata = next((v for v in log if v.get("name") == "Europe PMC元数据"), {})
    xml = next((v for v in log if v.get("name") == "Europe PMC全文XML"), {})
    flag = str(metadata.get("has_suppl_flag") or "").upper()
    result = {"state": "unknown", "metadata_status": metadata.get("status", ""),
              "xml_status": xml.get("status", ""), "has_suppl_flag": flag}
    if items:
        result.update(state="found", detail=f"已核查全文 XML，检出附件 {len(items)} 条")
    elif metadata.get("status") == "unavailable":
        result["detail"] = ("Europe PMC 元数据请求超时，可重新核查"
                            if "timeout" in metadata.get("exception_type", "").casefold()
                            else "Europe PMC 元数据请求失败，可重新核查")
    elif flag == "Y":
        result.update(state="found", detail="Europe PMC 元数据 hasSuppl=Y，待取得文件清单")
    elif xml.get("status") == "checked":
        result.update(state="miss", detail="已核查 Europe PMC 全文 XML，未检出附件")
    elif metadata.get("status") == "matched" and flag == "N":
        result.update(state="miss", detail="Europe PMC 未标记补充材料")
    elif metadata.get("status") == "matched":
        result["detail"] = ("Europe PMC 无全文 XML" if xml.get("status") in (None, "no_full_text_xml")
                            else "Europe PMC 全文 XML 请求未完成") + f" · hasSuppl={flag or '未提供'}"
    else:
        result["detail"] = ("Europe PMC 缺少 DOI 或 PMID，无法核对"
                            if metadata.get("status") == "identifier_missing" else "Europe PMC 未能唯一匹配文献")
    return result


def detect(ws, row):
    sid = row["source_id"]
    with ws.lock:
        previous_url = dossier(ws, sid).get("publisher_url", "")
    channels, refs, log = {}, [], []
    try:
        channels["body"] = body_evidence(ws, row)
    except Exception:
        channels["body"] = {"state": "unknown", "detail": "正文暂不可读", "pdf_sha256": row.get("pdf_sha256", "")}
    pmcid, items, package = "", [], ""
    started = monotonic()
    try:
        pmcid, items, package = sources.europe_pmc_references(row, log)
    except Exception as exc:
        if not any(p.get("stage") == "metadata" for p in log):
            log.append(sources.epmc_failure("metadata", exc, started))
    channels["epmc"] = epmc_evidence(log, items)
    for item in items:
        refs.append({"channel": "epmc", "name": item["name"], "url": item["file_url"],
                     "label": item["label"], "page": item["page"], "package": package if item["href"] else ""})
    try:
        landing = sources.publisher_landing(row, log, previous_url)
        if landing:
            url, raw = landing
            direct = sources.publisher_links(url, raw, log, lambda *args: None, formats=TYPES,
                                             max_file=MAX_FILE, verify_negative=True)
            for name, label, page, link in direct:
                refs.append({"channel": "publisher", "name": name, "label": label, "page": page, "url": link})
            probe = log[-1]
            restricted = probe["status"] == "attachment_area_unverified"
            channels["publisher"] = ({"state": "found", "detail": f"检出 {len(direct)} 个附件入口"} if direct else
                                     {"state": "unknown", "detail": probe["detail"]} if restricted else
                                     {"state": "miss", "detail": "已核查出版社文章页，未见附件"})
            previous_url = url
        else:
            probe = next((p for p in reversed(log) if p.get("stage") == "publisher"), {})
            channels["publisher"] = {"state": "unknown", "detail": probe.get("detail", "出版社页面自动核查未完成")}
            if probe.get("url") and probe.get("http_status") in (401, 403, 429):
                channels["publisher"]["url"] = probe["url"]
    except Exception as exc:
        log.append(sources.publisher_failure(exc, previous_url))
        channels["publisher"] = {"state": "unknown", "detail": "出版社页面探测未完成，可人工打开"}
    with ws.lock:
        if not eligible(ws, sid):
            return
        data = dossier(ws, sid)
        known = {r["key"]: r for r in data["references"]}
        for r in refs:
            key = digest([r["channel"], r["name"], r["url"]])[:24]
            known[key] = {**r, "key": key}
            for f in data["files"]:
                if f["filename"].casefold() == r["name"].casefold() and (not f.get("provenance") or
                        any(p.get("reference") in (None, key) for p in f["provenance"])):
                    data["resolutions"].setdefault(key, {"hashes": [f["sha256"]]})
        if data.get("probes"):
            data.setdefault("probe_history", []).append({"checked_at": data["checked_at"], "probes": data["probes"]})
        for key, old in data["channels"].items():
            if old.get("handoff_package") and (channels[key]["state"] == "unknown" or
                    (old["state"] == "found" and channels[key]["state"] == "miss") or
                    (old.get("verified_empty") and channels[key]["state"] == "miss")):
                channels[key] = old
        data.update(channels=channels, references=list(known.values()), publisher_url=previous_url,
                    pmcid=pmcid or data.get("pmcid", ""), checked_at=now(),
                    probes=[{k: v for k, v in entry.items() if k != "error"} for entry in log])
        save(ws, data)


def fetch(ws, row, session, progress, include_pending=True):
    sid = row["source_id"]
    expand_previous_uploads(ws, sid)
    if not dossier(ws, sid).get("checked_at"):
        detect(ws, row)
    data = dossier(ws, sid)
    open_refs = [g for g in missing(data) if not g.get("reason")]
    if not open_refs:
        return False
    errors, verification = [], None
    received = 0

    def active():
        with ws.lock:
            return eligible(ws, sid, include_pending)

    with tempfile.TemporaryDirectory(dir=ws.directory("supplementary/staging")) as temp:
        staging = Path(temp)
        def register(ref, blob, origin):
            nonlocal received
            if blob is None or not active():
                return
            path = staging / "transfer"
            path.write_bytes(blob)
            try:
                received += receive(ws, sid, path, origin, ref["key"], ref["name"])["added"]
            except (ValueError, OSError):
                errors.append(ref["name"] + " · 文件校验未通过")

        packages = {}
        for ref in open_refs:
            if ref.get("package"):
                packages.setdefault(ref["package"], {})[ref["name"]] = ref
        for url, names in packages.items():
            if not active():
                return
            try:
                for name, blob, error in sources.europe_pmc_package(url, names, MAX_FILE):
                    if error:
                        errors.append(name + " · " + error)
                    else:
                        register(names[name], blob, "Europe PMC 附件包")
            except Exception:
                errors.append("Europe PMC 附件包暂不可用")
        for ref in missing(dossier(ws, sid)):
            if ref.get("channel") != "publisher" or ref.get("reason"):
                continue
            if not active():
                return
            try:
                _, blob = sources.fetch_publisher_attachment(ref["url"], MAX_FILE)
                register(ref, blob, "出版社直链")
            except Exception:
                errors.append(ref["name"] + " · 出版社直链暂不可用")
        remaining = [g for g in missing(dossier(ws, sid)) if not g.get("reason")]
        if session and row.get("doi") and active() and remaining:
            output = staging / "scansci"
            output.mkdir()
            result = sources.fetch_scansci_attachments(row, output, threading.Event(), session, progress)
            verification = result.get("verification") or ({"kind":"verification_required"} if result.get("status") == "waiting_user" else None)
            for item in result.get("files", []):
                local = Path(item).resolve()
                if not local.is_relative_to(output.resolve()) or not active():
                    continue
                try:
                    received += receive(ws, sid, local, "ScanSci 附件通道")["added"]
                except (ValueError, OSError):
                    errors.append(local.name + " · 文件校验未通过")
            if result.get("status") in ("failed", "timeout"):
                errors.append("ScanSci 暂不可用，可从出版社手动补齐")
    with ws.lock:
        if not active():
            return
        data = dossier(ws, sid)
        data.update(fetch={"at": now(), "added": received, "errors": errors},
                    verification=verification)
        save(ws, data)
    return True

