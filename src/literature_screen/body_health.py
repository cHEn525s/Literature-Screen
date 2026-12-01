"""Desktop PDF health findings and human actions bound to the reviewed file."""
from deepseek_screening import pdf_extractor
from deepseek_screening.common import now, read, write

from .projects import file_digest

FONT = "font_encoding_artifacts_review"
TYPE_ISSUES = {"not_main_article", "supplement_or_appendix", "protocol", "abstract_or_poster"}
TEXT_BLOCKERS = {"low_text_or_scanned_page", "garbled_text", "ai_text_unusable",
                 "identity_text_unreadable", "encrypted_pdf", "pdf_parse_or_extract_failed", "not_pdf_bytes"}
IDENTITY = ("confirm", "replace", "reassign", "recheck", "manual")
REVIEW = ("confirm", "replace", "recheck", "manual")
FILE = ("replace", "recheck", "manual")
WRONG = ("replace", "reassign", "recheck", "manual")

# Each entry describes the finding, the affected step and the next available work.
CATALOG = {
    FONT: ("机器提取的正文文字含异常字体编码", "核对前暂停本篇 AI 初筛。",
           "对照受影响页，核对关键数字、符号和单位。文字足以审阅时可确认放行。", REVIEW),
    "title_not_corroborated": ("PDF 首页未能核对清单题名", "正文归属待确认，暂停 AI 初筛。",
                               "对照清单和 PDF 首页的题名、作者和年份。确认匹配，或纠正归属。", IDENTITY),
    "own_doi_conflict": ("PDF 首页的 DOI 与清单不同", "正文身份待确认，暂停 AI 初筛。",
                         "对照 PDF 首页与清单的 DOI 和题名，确认匹配或改关联。", IDENTITY),
    "own_pmid_conflict": ("PDF 首页的 PMID 与清单不同", "正文身份待确认，暂停 AI 初筛。",
                          "对照 PDF 首页和 PubMed 记录，确认匹配或改关联。", IDENTITY),
    "proof_manuscript_or_preprint_review": ("正文可能是校样、作者稿或预印本", "发表版本待确认，暂停 AI 初筛。",
                                          "对照正式发表版本，确认当前稿完整可用，或换成发表版。", REVIEW),
    "pagination_requires_review": ("PDF 实际页数与印刷页码范围不一致", "正文完整性待确认，暂停 AI 初筛。",
                                   "核对首页、末页及中间页。确认正文连续完整，或替换缺页版本。", REVIEW),
    "wrong_attachment": ("交接中标记此文件关联有误", "当前记录的正文待确认，暂停 AI 初筛。",
                         "核对文件归属，可改关联或替换。属于本篇的附件可移入附件区。", (*WRONG, "attachment")),
    "not_main_article": ("当前文件疑似并非论文完整正文", "正文类型待确认，暂停 AI 初筛。",
                          "对照首页与全文结构：若确为论文正文可直接确认；否则纠正归属或替换正文。", ("confirm", *WRONG)),
    "supplement_or_appendix": ("当前正文位置疑似为补充材料或附录", "正文类型待确认，暂停 AI 初筛。",
                                "若因正文引述附录误判，可确认当前文件为正文；确属本篇附录则移入附件区并补传正文。", ("confirm", "attachment", *FILE)),
    "protocol": ("当前文件疑似研究方案", "报告类型待确认，暂停批量 AI 初筛。",
                 "若是结果论文正文可确认当前文件为正文；若确为研究方案全文，可确认为研究方案并按需发起单篇 AI 辅助核实。", ("confirm", "confirm_protocol", *FILE)),
    "abstract_or_poster": ("当前文件疑似摘要、海报或短文档", "正文完整性待确认，暂停 AI 初筛。",
                           "若确为完整论文正文可确认当前文件为正文；否则查找并补传完整论文。", ("confirm", *FILE)),
    "error_or_access_page": ("当前文件疑似网站错误页或访问提示", "无法用作正文，暂停 AI 初筛。",
                             "重新获取可读的全文 PDF 并替换。", FILE),
    "low_text_or_scanned_page": ("正文有扫描页或页面没有足够的可检索文字", "AI 无法可靠覆盖所有正文页。",
                                 "补传可检索 PDF 或经核对的 OCR 版，也可转人工阅读原页。", FILE),
    "garbled_text": ("正文提取文字出现乱码", "AI 无法可靠使用当前文字层。",
                     "对照受影响页面，补传文字可检索的版本，或转人工阅读。", FILE),
    "ai_text_unusable": ("AI 未能取得覆盖完整正文的可用文字", "正文仍无法进入 AI 初筛。",
                          "替换为可检索正文，或转人工全文审核。", FILE),
    "identity_text_unreadable": ("自动体检无法读取正文", "无法确认正文身份和文字，暂停 AI 初筛。",
                                 "重新检测，或替换为可打开、可检索的 PDF。", FILE),
    "pdf_not_found": ("登记或交接的 PDF 文件缺失", "正文无法阅读和初筛。",
                      "补传来源正确的 PDF。如果文件已放回原位，可重新检测。", FILE),
    "invalid_pdf_sha256": ("交接清单中的文件指纹格式无效", "无法验证交接文件，暂停 AI 初筛。",
                           "从对应文献记录重新登记并核对源 PDF。", FILE),
    "pdf_sha256_mismatch": ("交接 PDF 与清单的文件指纹不一致", "无法确认文件版本，暂停 AI 初筛。",
                            "核对交接来源，补传正确版本。", FILE),
    "stored_pdf_sha256_mismatch": ("已登记 PDF 的文件指纹发生变化", "无法验证文件完整性，暂停 AI 初筛。",
                                   "使用来源可靠的 PDF 替换，再重新体检。", FILE),
    "pdf_parse_or_extract_failed": ("PDF 损坏或无法解析文字", "正文读取与 AI 初筛受阻。",
                                    "补传能正常打开并检索的全文 PDF。", FILE),
    "encrypted_pdf": ("此 PDF 需要密码才能读取", "工作台无法提取正文，暂停 AI 初筛。",
                      "补传可直接读取的版本，或在具备访问权限时转人工全文审核。", FILE),
    "not_pdf_bytes": ("文件内容不是有效的 PDF", "工作台无法读取正文，暂停 AI 初筛。",
                       "从来源重新获取 PDF 后替换。", FILE),
    "pdf_too_large": ("PDF 文件超过正文体检的大小上限", "暂无法检测和初筛当前文件。",
                      "获取完整且体积合适的 PDF，或转人工全文审核。", FILE),
    "pdf_page_limit": ("PDF 页数超过正文体检上限", "暂无法检测和初筛当前文件。",
                       "核对是否误传整期或合订文件，补传本篇完整正文。", FILE),
    "unverified_pdf": ("交接时未能验证 PDF", "当前正文本身仍待核实，暂停 AI 初筛。",
                       "对照首页与清单，逐页确认文件完整可读，或补传正确版本。", REVIEW),
    "handoff_review": ("交接记录标记为待复核", "未确认正文能用于 AI 初筛。",
                       "核对当前文件及清单，确认归属与完整性。", REVIEW),
    "body_missing": ("当前文献缺少 PDF 正文", "正文无法阅读和初筛。",
                     "从出版社等来源取得正文并上传，也可转人工核对获取情况。", FILE),
    "body_unobtainable": ("此前已登记正文无法取得", "本篇暂无法进入 AI 初筛。",
                          "有新来源时补传 PDF，也可为本篇安排人工核对。", FILE),
}
UNKNOWN = ("正文体检报告了未识别的异常", "暂停本篇 AI 初筛。",
           "查看体检详情后重新检测，或转人工全文审核。", FILE)


def diagnosis(ws, row):
    check = row.get("check_id")
    return read(ws.project / "screening/checks" / (check + ".json")) if check else {}


def issue_codes(row):
    codes = [code.strip() for code in (row.get("anomaly_reason") or "").split(",") if code.strip()]
    if row["body_status"] == "missing":
        codes.append("body_missing")
    elif row["body_status"] == "unobtainable":
        codes.append("body_unobtainable")
    elif row["body_status"] == "anomaly" and not codes:
        codes.append("unidentified_body_anomaly")
    return list(dict.fromkeys(codes))


def state(row):
    codes = issue_codes(row)
    confirmed = set()
    text_verified = manual = False
    report_type = ""
    sha = row.get("pdf_sha256", "")
    for event in row.get("body_review_history", []):
        action = event["action"]
        if action in ("replace", "reassign", "attachment"):
            confirmed.clear()
            text_verified = manual = False
            report_type = ""
        if event["pdf_sha256"] != sha:
            continue
        if action in ("confirm", "confirm_protocol"):
            confirmed.update(event["issues"])
            text_verified = event.get("ai_text_verified", text_verified)
            if action == "confirm_protocol":
                report_type = "protocol"
            elif event.get("report_type"):
                report_type = event["report_type"]
        elif action in ("manual", "resume_ai"):
            manual = action == "manual"
    remaining = [code for code in codes if code not in confirmed]
    if row["body_status"] == "anomaly" and not remaining and not text_verified:
        remaining.append("ai_text_unusable")
    usable = bool(sha and not remaining and (row["body_status"] == "ready" or text_verified))
    is_protocol = report_type == "protocol"
    ai_eligible = usable and not manual and not is_protocol
    single_ai_eligible = usable and not manual
    return {"remaining": remaining, "confirmed": [code for code in codes if code in confirmed],
            "manual": manual, "report_type": report_type, "text_verified": bool(row["body_status"] == "ready" or text_verified),
            "ai_eligible": ai_eligible, "single_ai_eligible": single_ai_eligible,
            "can_resume_ai": usable and manual}


def describe(code, facts, has_pdf):
    kind = code
    if code == "not_main_article":
        document = facts.get("document_type")
        kind = "abstract_or_poster" if document == "abstract_or_short_document" else document
    elif code == "identity_text_unreadable":
        kind = facts.get("technical_error") or code
    title, impact, next_step, actions = CATALOG.get(kind, CATALOG.get(code, UNKNOWN))
    actions = [action for action in actions if has_pdf or action in ("replace", "manual")]
    return {"code": code, "kind": kind or code, "title": title, "impact": impact, "next_step": next_step, "actions": actions}


def summary_labels(row, facts, health):
    sha = bool(row.get("pdf_sha256"))
    remaining = set(health["remaining"])
    doc_labels = {"supplement_or_appendix": "疑似补充材料或附录", "protocol": "疑似研究方案",
                  "abstract_or_short_document": "疑似摘要或短文档", "abstract_or_poster": "疑似摘要或短文档",
                  "error_or_access_page": "疑似错误页或访问提示", "main_article": "论文正文"}
    if health["report_type"] == "protocol":
        file_type = "研究方案（已人工确认）"
    elif health["report_type"] == "main_article":
        file_type = "论文正文（已人工确认）"
    elif not sha:
        file_type = "暂无正文 PDF"
    elif row["body_status"] == "ready":
        file_type = "论文正文（体检通过）"
    else:
        file_type = doc_labels.get(facts.get("document_type"), "论文正文（待核对异常）")
    if not sha:
        text_readability = "暂无文件"
    elif remaining & TEXT_BLOCKERS:
        text_readability = "文字层不完整或无法可靠提取"
    elif FONT in remaining:
        text_readability = "可预览，提取文字含局部编码异常（待核对）"
    elif health["text_verified"]:
        text_readability = "文字可完整提取"
    else:
        text_readability = "待核对后确认文字可用性"
    if health["ai_eligible"]:
        ai_eligibility = "可单篇与批量 AI 初筛"
    elif health["single_ai_eligible"]:
        ai_eligibility = "可显式发起单篇 AI 辅助核实（不进批量初筛）"
    elif health["manual"]:
        ai_eligibility = "已转人工全文审核"
    else:
        ai_eligibility = "暂不可进入 AI 初筛"
    return {"file_type": file_type, "text_readability": text_readability, "ai_eligibility": ai_eligibility}


def presentation(row, facts):
    health = state(row)
    health["issues"] = [describe(code, facts, bool(row.get("pdf_sha256"))) for code in health["remaining"]]
    health["summary"] = summary_labels(row, facts, health)
    health["history"] = list(reversed(row.get("body_review_history", [])))
    return health


def append_event(row, action, *, issues=(), note="", **details):
    event = {"action": action, "pdf_sha256": row.get("pdf_sha256", ""), "check_id": row.get("check_id", ""),
             "issues": list(issues), "note": note, "confirmed_at": now(), **details}
    row.setdefault("body_review_history", []).append(event)


def recheck(ws, row):
    from .litdesk_importer import checked_body
    sha = row.get("pdf_sha256", "")
    path = ws.project / "library/objects" / (sha + ".pdf")
    if not path.is_file():
        update = {"body_status": "anomaly", "anomaly_reason": "pdf_not_found", "check_id": ""}
    elif file_digest(path) != sha:
        update = {"body_status": "anomaly", "anomaly_reason": "stored_pdf_sha256_mismatch", "check_id": ""}
    else:
        update = checked_body(ws.project, row, path, refresh=True)
    if row.get("body_origin") != "manual" and row.get("handoff_status") == "review":
        issues = [row.get("reason_code") or "handoff_review", update["anomaly_reason"]]
        update.update(body_status="anomaly", anomaly_reason=", ".join(filter(None, issues)))
    append_event(row, "recheck", issues=issue_codes(row), new_check_id=update["check_id"])
    row.update(update)


def apply(ws, sid, request):
    """Apply one user action through the project reservation and index commit."""
    from .litdesk_importer import checked_body
    from .supplement_store import receive

    ws.review.base(sid)
    index = ws.index()
    records = {row["source_id"]: row for row in index["records"]}
    row = records[sid]
    sha = row.get("pdf_sha256", "")
    if request.get("expected_pdf_sha256") != sha or request.get("expected_check_id") != (row.get("check_id") or ""):
        raise ValueError("正文或体检结果已变化，请刷新后重新核对。")
    if request.get("confirmed") is not True:
        raise ValueError("请确认所选正文处理操作。")
    health = presentation(row, diagnosis(ws, row))
    action, issue = request.get("action"), request.get("issue")
    finding = next((item for item in health["issues"] if item["code"] == issue), {})
    normal_action = action in ("confirm", "confirm_protocol", "recheck", "manual", "attachment", "reassign") and action in finding.get("actions", [])
    if not normal_action and not (action == "resume_ai" and health["can_resume_ai"]):
        raise ValueError("当前异常已变化，或不适用所选处理方式。")
    note = request.get("note", "")
    if not isinstance(note, str) or len(note) > 500:
        raise ValueError("复核依据请控制在 500 字内。")
    note = note.strip()
    if action in ("confirm", "confirm_protocol"):
        source = ws.reader.source(sha)
        coverage = {}
        if issue == FONT or len(health["remaining"]) == 1:
            try:
                cache = pdf_extractor.extract(source, sha, ws.project / "screening/cache/text")
                usable = not cache["blocked"]
            except Exception:
                usable = False
            if issue == FONT and not usable:
                raise ValueError("当前 PDF 的文字层无法覆盖完整正文。请替换为可检索版本，或转人工全文审核。")
            coverage["ai_text_verified"] = usable
        if action == "confirm_protocol":
            coverage["report_type"] = "protocol"
        elif finding.get("kind") in TYPE_ISSUES or issue in TYPE_ISSUES:
            coverage["report_type"] = "main_article"
        append_event(row, action, issues=[issue], note=note, **coverage)
    elif action == "recheck":
        recheck(ws, row)
    elif action in ("manual", "resume_ai"):
        append_event(row, action, issues=health["remaining"], note=note)
    else:
        source = ws.reader.source(sha)
        target_id = request.get("target_source_id", "")
        if action == "attachment":
            receive(ws, sid, source, "正文体检转为本篇附件", name=f"{sid}-附录.pdf", allow_current_body=True)
        else:
            target = ws.review.base(target_id)
            if target_id == sid or target.get("pdf_sha256") not in (None, "", sha):
                raise ValueError("请选择本项目内可接收此 PDF 的另一篇文献。")
            target = records[target_id]
            update = checked_body(ws.project, target, source)
            if target.get("pdf_sha256") != sha:
                append_event(target, "replace", new_pdf_sha256=sha, new_check_id=update["check_id"])
            target.update(update, body_origin="manual")
        append_event(row, action, issues=health["remaining"], note=note, target_source_id=target_id)
        row.update(pdf_sha256="", check_id="", body_status="missing", anomaly_reason="", body_origin="manual")
    write(ws.index_path, index, immutable=False)
    return {"saved": True, "body_health": presentation(row, diagnosis(ws, row))}
