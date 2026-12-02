"""Source-bound attachment dossiers shared by capture, review and delivery."""
import tempfile
import zipfile
from pathlib import Path

from deepseek_screening import supplementary_extract
from deepseek_screening.attachment_status import ATTACHMENT_LABELS
from deepseek_screening.common import now, read, write
from deepseek_screening.supplementary import MAX_FILE, TYPES, file_kind
from .litdesk_importer import put_object
from .projects import file_digest

CHANNELS = {"body": "正文全文线索", "epmc": "Europe PMC · XML", "publisher": "出版社页面探测"}
REASONS = ("无机构访问权限", "出版社链接失效/404", "仅网页展示，未能取得文件", "人工补齐后仍无法取得")
IGNORED_GAP = "人工确认忽略剩余缺件"
FINAL_CLASSES = ("results", "mixed", "non_result")
FILTERS = ("unchecked", "needs_verification", "detected", "manual_needed", "pending_ai", "ready", "unobtainable")


def eligible(ws, sid, include_pending=True):
    row = ws.review.base(sid)
    events = ws.review.history.get(sid)
    state = events[-1]["after"]["state"] if events else row.get("decision_status")
    return state == "include" or (include_pending and state == "pending")


def selected_rows(ws, params):
    pending = params.get("include_pending", True) in (True, "1", "true")
    rows = [r for r in ws.records() if r["decision_status"] == "include" or
            (pending and r["decision_status"] == "pending")]
    ids = params.get("source_ids")
    if ids is not None:
        if not isinstance(ids, list) or not all(isinstance(s, str) for s in ids) or not set(ids) <= {r["source_id"] for r in rows}:
            raise ValueError("请选择当前队列中的文献。")
        wanted = set(ids)
        rows = [r for r in rows if r["source_id"] in wanted]
    return rows


def default_fields(data):
    for field in ("channels", "resolutions"):
        data.setdefault(field, {})
    for field in ("references", "archives"):
        data.setdefault(field, [])
    for key in CHANNELS:
        data["channels"].setdefault(key, {"state": "unchecked", "detail": "尚未核查"})
    epmc = data["channels"]["epmc"]
    if "metadata_status" not in epmc:
        metadata = next((p for p in data.get("probes", []) if p.get("name") == "Europe PMC元数据"), {})
        if metadata.get("status") == "matched":
            epmc.update(metadata_status="matched", has_suppl_flag=str(metadata.get("has_suppl_flag") or "").upper())
            if epmc["state"] == "unknown" and not data.get("pmcid"):
                epmc["detail"] = f"Europe PMC 无全文 XML · hasSuppl={epmc['has_suppl_flag'] or '未提供'}"
    if epmc["state"] == "unknown" and epmc.get("metadata_status") == "matched" and epmc.get("has_suppl_flag") == "N":
        epmc.update(state="miss", detail="Europe PMC 未标记补充材料")
    publisher_probe = next((p for p in reversed(data.get("probes", []))
                            if p.get("name") == "出版社页面" and p.get("status") in ("links_found", "no_file_links_seen")), {})
    data.setdefault("publisher_url", publisher_probe.get("url", ""))
    publisher = data["channels"]["publisher"]
    if publisher["detail"] == "缺少可访问的出版社页面" and any(
            p.get("name") == "出版社页面" and p.get("url") for p in data.get("probes", [])):
        publisher["detail"] = "已有出版社入口，自动核查未完成；可重新核查"
    for file in data["files"]:
        file.setdefault("classification", "pending")
        file.setdefault("origin", "人工补传")
    return data


def dossier(ws, sid):
    row = ws.review.base(sid)
    path = ws.project / "supplementary/records" / (sid + ".json")
    data = default_fields(read(path) if path.is_file() else {"source_id": sid, "files": []})
    body = data["channels"]["body"]
    if "pdf_sha256" in body and body["pdf_sha256"] != row.get("pdf_sha256", ""):
        data["channels"]["body"] = {"state": "unchecked", "detail": "正文已变更，请重新核查"}
    publisher = data["channels"]["publisher"]
    if publisher.get("verified_empty"):
        from .handoff_evidence import identity
        try:
            identity(row,publisher["article_identity"])
        except (KeyError,ValueError):
            data["channels"]["publisher"] = {"state":"unchecked","detail":"文章身份已变化，请重新核验出版社证据"}
    for f in data["files"]:
        if f.get("classification_origin") in ("automatic", "external_multimodal") and f.get("rules_sha256") != ws.info()["rules_sha256"]:
            f.update(classification="pending", status="pending_review", status_label="规则已变更，待重新判读")
    return data


def save(ws, data):
    data["status"] = workflow_state(data)[0]
    write(ws.project / "supplementary/records" / (data["source_id"] + ".json"), data, immutable=False)
    ws.review.supplement_states[data["source_id"]] = projection_key(data)
    ws.supp_version += 1


def verdict(channels):
    states = {v["state"] for v in channels.values()}
    if "found" in states:
        return "检出附件线索"
    if channels["body"]["state"] == "miss":
        return "已核查，正文未检出附件"
    if states == {"unchecked"}:
        return "尚未核查"
    return "附件待核实"


def missing(data):
    """Keep every known reference independent, including partially fulfilled articles."""
    resolved = data["resolutions"]
    refs = data["references"]
    if not refs and not data["files"]:
        clues = [name for key, name in CHANNELS.items() if data["channels"][key]["state"] == "found"]
        if clues:
            refs = [{"key": "article", "name": "、".join(clues) + "指向的补充材料", "specific": False}]
    return [{**r, **resolved.get(r["key"], {})} for r in refs if not resolved.get(r["key"], {}).get("hashes")]


def projection_key(data):
    publisher = data["channels"]["publisher"]
    return workflow_state(data)[0], data["channels"]["body"].get("pdf_sha256"), publisher.get("article_identity")


def verified_empty(data):
    publisher = data["channels"]["publisher"]
    return (publisher.get("verified_empty") and publisher["state"] == "miss" and not data["references"]
            and not data["files"] and not data.get("handoff_conflicts")
            and all(c["state"] != "found" for c in data["channels"].values()))


def workflow_state(data):
    gaps = missing(data)
    states = set()
    unchecked = any(c["state"] == "unchecked" for c in data["channels"].values())
    publisher_empty = verified_empty(data)
    if unchecked and not publisher_empty:
        states.add("unchecked")
    pending = sum(f["classification"] not in ("results", "mixed", "non_result") for f in data["files"])
    if pending:
        states.add("pending_ai")
    if any(g.get("reason") for g in gaps):
        states.add("unobtainable")
    open_gaps = [g for g in gaps if not g.get("reason")]
    if open_gaps:
        auto = any(g.get("url") or g.get("package") for g in open_gaps) and not data.get("fetch") and not data.get("verification")
        states.add("detected" if auto else "manual_needed")
    if not publisher_empty and not unchecked and not gaps and not data["files"] and verdict(data["channels"]) == "附件待核实":
        states.add("needs_verification")
    if not states:
        states.add("ready")
    primary = next(s for s in ("manual_needed", "pending_ai", "detected", "unobtainable",
                               "needs_verification", "unchecked", "ready") if s in states)
    return primary, sorted(states), pending, gaps


QUEUE_BUCKETS = ("incomplete", "review", "unchecked", "complete")


def needs_review(item):
    return item.get("classification_origin") != "manual" or item["classification"] not in FINAL_CLASSES


def high_confidence(item):
    # A suggestion is eligible only when every chunk has a locally verified citation.
    chunks = item.get("chunks") or []
    return (item.get("classification_origin") == "automatic" and item["classification"] in FINAL_CLASSES
            and bool(chunks) and all(
                c.get("classification") in FINAL_CLASSES and c.get("classification_quote_spans")
                and not c.get("classification_validation_error") for c in chunks))


def queue_bucket(data, states, review_count, gaps):
    if any(not gap.get("reason") for gap in gaps):
        return "incomplete"
    if review_count:
        return "review"
    if gaps or data["files"] or verified_empty(data) or "ready" in states:
        return "complete"
    if (not data.get("checked_at") and not data["references"]
            and all(c["state"] == "unchecked" for c in data["channels"].values())):
        return "unchecked"
    return "incomplete"


def projection(ws, row, data):
    primary, states, pending, gaps = workflow_state(data)
    review_count = sum(needs_review(item) for item in data["files"])
    from deepseek_screening.supplementary_sources import _public_https, article_links
    pmcid = data.get("pmcid") or row.get("pmcid") or ""
    links = article_links(row, pmcid)
    publisher_url = data.get("publisher_url") or data["channels"]["publisher"].get("url")
    if publisher_url and _public_https(publisher_url):
        links["publisher"] = publisher_url
    labels = {}
    for ref in data["references"]:
        if ref.get("label"):
            for sha in data["resolutions"].get(ref["key"], {}).get("hashes", ()):
                labels.setdefault(sha, ref["label"])
    return {**{k: row.get(k, "") for k in ("source_id", "number", "pmid", "doi", "title", "decision_status")},
            "pmcid": pmcid, "bucket": queue_bucket(data, states, review_count, gaps), "review_count": review_count,
            "status": primary, "states": states, "pending_files": pending,
            "channels": [{"key": k, "name": name, **data["channels"][k]} for k, name in CHANNELS.items()],
            "verdict": "出版社已核验，未列补充材料" if verified_empty(data) else verdict(data["channels"]),
            "files": data["files"], "archives": data["archives"], "gaps": gaps, "reference_labels": labels,
            "links": links,
            "verification": data.get("verification") if any(not g.get("reason") for g in gaps) else None,
            "fetch": data.get("fetch"), "checked_at": data.get("checked_at"), "probes": data.get("probes", []),
            "probe_history": data.get("probe_history", []), "gap_reviews": data.get("gap_reviews", [])}


def receive(ws, sid, path, origin, ref_key=None, name=None, *, allow_current_body=False, auto_match=True):
    """Validate a whole upload before exposing any of its members in the dossier."""
    path = Path(path)
    name = name or path.name
    if ref_key == "article":  # Earlier clients used this for a general upload.
        ref_key = None
    with path.open("rb") as handle:
        suffix = file_kind(name, handle.read(1024), path.stat().st_size)
    with ws.lock:
        data = dossier(ws, sid)
        if ref_key and not any(r["key"] == ref_key for r in data["references"]):
            raise ValueError("附件条目已变化，请刷新。")
    with tempfile.TemporaryDirectory(dir=ws.directory("supplementary/staging")) as temp:
        # Downloads and picker paths can change. Bind validation and expansion to the same bytes.
        staged = Path(temp) / "input"
        with path.open("rb") as source, staged.open("xb") as dest:
            size = 0
            for block in iter(lambda: source.read(1024 * 1024), b""):
                size += len(block)
                if size > MAX_FILE:
                    raise ValueError("附件超过500MB")
                dest.write(block)
        path = staged
        with path.open("rb") as stream:
            file_kind(name, stream.read(1024), size)
        unsupported = []
        if suffix == ".zip":
            try:
                members = supplementary_extract.expand_archive(path, Path(temp) / "members")
            except (zipfile.BadZipFile, RuntimeError) as error:
                raise ValueError("ZIP 文件无法展开。") from error
            sources = []
            for m in members:
                local, member = Path(m["path"]), m["member"]
                if local.suffix.lower() not in TYPES or local.suffix.lower() == ".zip":
                    unsupported.append(member)
                    continue
                with local.open("rb") as handle:
                    file_kind(member, handle.read(1024), local.stat().st_size)
                sources.append((local, Path(member).name, member))
            if not sources:
                raise ValueError("ZIP 中没有可接收的附件。")
        else:
            sources = [(path, name, "")]
        folder = ws.directory("supplementary/objects")

        def store(local, filename):
            sha = file_digest(local)
            existing = next(folder.glob(sha + ".*"), None)
            ext = existing.suffix if existing else Path(filename).suffix.lower()
            obj = put_object(local, folder, expected=sha, suffix=ext)
            return {"filename": filename, "sha256": sha, "path": obj.relative_to(ws.project).as_posix()}

        archive = store(path, name) if suffix == ".zip" else None
        prepared = [(store(local, filename), member) for local, filename, member in sources]
        with ws.lock:
            data = dossier(ws, sid)
            body_sha = ws.review.base(sid).get("pdf_sha256")
            by_sha = {f["sha256"]: f for f in data["files"]}
            added = 0
            hashes = []
            for obj, member in prepared:
                sha = obj["sha256"]
                if sha == body_sha and not allow_current_body:
                    continue
                hashes.append(sha)
                if sha not in by_sha:
                    item = {**obj, "origin": origin, "received_at": now(), "status": "pending_review",
                            "classification": "pending", "provenance": []}
                    data["files"].append(item)
                    by_sha[sha] = item
                    added += 1
                item = by_sha[sha]
                provenance = {"origin": origin, "name": obj["filename"], "member": member,
                              "archive": archive["sha256"] if archive else "", "reference": ref_key}
                if provenance not in item.setdefault("provenance", []):
                    item["provenance"].append(provenance)
                if not ref_key and auto_match:
                    for ref in data["references"]:
                        if ref["name"].casefold() == obj["filename"].casefold():
                            data["resolutions"][ref["key"]] = {"hashes": [sha]}
            if not hashes:
                raise ValueError("选中的文件与正文相同。")
            if archive and not any(a["sha256"] == archive["sha256"] for a in data["archives"]):
                data["archives"].append({**archive, "members": hashes, "unsupported": unsupported})
            if archive:
                data["files"] = [f for f in data["files"] if f["sha256"] != archive["sha256"]]
            if ref_key:
                previous = data["resolutions"].get(ref_key, {}).get("hashes", [])
                data["resolutions"][ref_key] = {"hashes": list(dict.fromkeys([*previous, *hashes]))}
            save(ws, data)
    return {"received": name, "added": added, "total": len(data["files"]), "unsupported": unsupported}


def expand_previous_uploads(ws, sid):
    # The previous desktop stored unopened ZIPs as pending files. Keep the original as an archive.
    for f in dossier(ws, sid)["files"]:
        if Path(f["filename"]).suffix.lower() == ".zip":
            path = ws.project / f["path"]
            if file_digest(path) != f["sha256"]:
                raise ValueError("已登记附件包的指纹不符。")
            receive(ws, sid, path, f["origin"], name=f["filename"])


def mark_missing(ws, sid, key, reason):
    if reason not in REASONS:
        raise ValueError("请选择未取得原因。")
    data = dossier(ws, sid)
    gaps = missing(data)
    if key not in {g["key"] for g in gaps}:
        raise ValueError("该附件已经取得或不属于本篇。")
    data["resolutions"][key] = {"reason": reason, "at": now()}
    save(ws, data)


def classify_file(ws, sid, sha, result):
    data = dossier(ws, sid)
    item = next((f for f in data["files"] if f["sha256"] == sha), None)
    if not item:
        raise ValueError("请选择本篇已取得的附件。")
    apply_file_review(item, result)
    save(ws, data)


def apply_file_review(item, result):
    item.setdefault("reviews", []).append(result)
    item.pop("adopted_ai", None)
    item.update(result)
    kind = item["classification"]
    item["status"] = {"results": "result", "mixed": "result", "non_result": "non_result"}.get(kind, "pending_review")
    item["status_label"] = ATTACHMENT_LABELS.get(item["status"], ATTACHMENT_LABELS["content_pending"])

