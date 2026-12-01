"""Single-paper external verification ZIP builder for garbled, scanned, or review-needed PDFs."""
import io
import json
import re
import zipfile

from deepseek_screening import pdf_extractor
from deepseek_screening.common import now

MAX_PAGES = 20
FONT_RE = re.compile(r"/H\d{4,}")


def safe_stem(row):
    raw = str(row.get("pmid") or row.get("source_id") or row.get("number") or "paper").strip()
    stem = re.sub(r"[^A-Za-z0-9_.-]+", "_", raw).strip("._")
    return (stem or "paper")[:64]


def select_pages(page_count, diagnosis, extracted_pages):
    if page_count <= 0:
        return []
    flagged = {1}
    for item in diagnosis.get("quality_evidence") or []:
        p = item.get("pdf_page")
        if isinstance(p, int) and 1 <= p <= page_count:
            flagged.add(p)
    for page in extracted_pages:
        p = page.get("pdf_page")
        text = (page.get("text") or "").strip()
        if isinstance(p, int) and 1 <= p <= page_count:
            if len(text) < 80 or "\ufffd" in text or FONT_RE.search(text):
                flagged.add(p)
    if len(flagged) == 1 and page_count > 1:
        flagged.update(range(1, min(page_count, 10) + 1))
    return sorted(flagged)[:MAX_PAGES]


def build_prompt_markdown(detail, pages, include_pdf):
    r = detail["record"]
    health = detail.get("body_health") or {}
    ai = detail.get("ai") or {}
    lines = [
        "# 文献外部核验任务包（Literature-Screen）",
        "",
        "请作为临床研究文献筛选核验助手，结合本包提供的论文页面截图与已有提取文字，按下方纳入与排除标准逐项核对，并明确标注依据所在页码及尚无法确认之处。",
        "",
        "## 1. 文献身份信息",
        f"- 原表编号：#{r.get('number') or '—'}",
        f"- 来源记录号：{r.get('source_id') or '—'}",
        f"- PMID：{r.get('pmid') or '—'}",
        f"- DOI：{r.get('doi') or '—'}",
        f"- 题名：{r.get('title') or '—'}",
        f"- PDF 总页数：{detail.get('page_count') or 0} 页（本包渲染页码：{', '.join(map(str, pages)) or '无'}；含原 PDF：{'是' if include_pdf else '否'}）",
        "",
        "## 2. 当前正文体检状态与异常",
    ]
    summary = health.get("summary") or {}
    if summary:
        lines.append(f"- 文件类型：{summary.get('file_type', '—')}")
        lines.append(f"- 文字可读性：{summary.get('text_readability', '—')}")
        lines.append(f"- AI 资格：{summary.get('ai_eligibility', '—')}")
    issues = health.get("issues") or []
    if issues:
        for item in issues:
            lines.append(f"- [{item.get('code')}] {item.get('title')}：{item.get('impact')} {item.get('next_step')}")
    else:
        lines.append("- 当前无未处理异常。")
    if ai.get("reason") or ai.get("evidence"):
        lines.extend(["", "## 3. 系统已有初筛记录（仅供参考）"])
        if ai.get("reason"):
            lines.append(f"- 结论说明：{ai['reason']}")
        for ev in ai.get("evidence") or []:
            page = (ev.get("locations") or [{}])[0].get("pdf_page", "?")
            lines.append(f"- [{ev.get('rule_id')}] 第 {page} 页：{ev.get('explanation') or ''} —— “{ev.get('quote_original') or ''}”")
    lines.extend(["", "## 4. 本项目筛选标准（16 条）"])
    for rule in detail.get("rules") or []:
        kind = "纳入" if rule.get("type") == "inclusion" else "排除"
        lines.append(f"- **{rule['rule_id']}（{kind} · {rule['label']}）**：{rule.get('target_clause') or ''}")
    lines.extend([
        "",
        "## 5. 请按以下结构输出核验结果",
        "1. 总体建议：纳入 / 排除 / 待核实；",
        "2. 逐条关键依据：必须写明对应 **PDF 页码** 与原文关键句/数字；",
        "3. 尚无法核实的内容：如有模糊、缺页或需进一步核对之处请明确列出。",
    ])
    return "\n".join(lines) + "\n"


def build_zip(ws, sid, *, include_pdf=False):
    detail = ws.review.detail(sid)
    row = detail["record"]
    sha = row.get("pdf_sha256") or ""
    if not sha:
        raise ValueError("当前文献缺少正文 PDF，无法导出外部验证包。")
    source = ws.reader.source(sha)
    extracted_pages = []
    extract_error = ""
    try:
        cache = pdf_extractor.extract(source, sha, ws.project / "screening/cache/text")
        extracted_pages = cache.get("pages") or []
        page_count = int(cache.get("page_count") or detail.get("page_count") or 0)
    except Exception as exc:
        extract_error = type(exc).__name__
        page_count = int(detail.get("page_count") or 0)
    if page_count <= 0:
        import pypdfium2 as pdfium
        from deepseek_screening.pdf_runtime import PDFIUM_LOCK
        with PDFIUM_LOCK:
            doc = pdfium.PdfDocument(str(source))
            try:
                page_count = len(doc)
            finally:
                doc.close()
    detail = {**detail, "page_count": page_count}
    pages = select_pages(page_count, detail.get("diagnosis") or {}, extracted_pages)
    rendered = []
    render_errors = []
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED, allowZip64=True) as zf:
        for p in pages:
            try:
                png = ws.reader.page(sha, p, 1.5)
                zf.writestr(f"pages/page_{p:03d}.png", png)
                rendered.append(p)
            except Exception as exc:
                render_errors.append({"pdf_page": p, "error": type(exc).__name__})
        text_chunks = []
        if extract_error:
            text_chunks.append(f"文字层提取失败（{extract_error}），请直接查看 pages/ 下的页面截图。")
        else:
            for page in extracted_pages:
                p = page.get("pdf_page")
                body = (page.get("text") or "").strip() or "[该页未提取到可检索文字]"
                text_chunks.append(f"=== 第 {p} 页 ===\n{body}")
        zf.writestr("extracted_text.txt", ("\n\n".join(text_chunks) + "\n").encode("utf-8"))
        zf.writestr("TASK_PROMPT.md", build_prompt_markdown(detail, rendered, include_pdf).encode("utf-8"))
        stem = safe_stem(row)
        if include_pdf:
            zf.write(source, f"original/{stem}.pdf")
        meta = {
            "exported_at": now(),
            "source_id": row["source_id"],
            "number": row.get("number", ""),
            "pmid": row.get("pmid", ""),
            "doi": row.get("doi", ""),
            "title": row.get("title", ""),
            "pdf_sha256": sha,
            "page_count": page_count,
            "rendered_pages": rendered,
            "render_errors": render_errors,
            "extract_error": extract_error,
            "include_pdf": bool(include_pdf),
            "body_health": {
                "remaining": (detail.get("body_health") or {}).get("remaining", []),
                "confirmed": (detail.get("body_health") or {}).get("confirmed", []),
                "report_type": (detail.get("body_health") or {}).get("report_type", ""),
                "summary": (detail.get("body_health") or {}).get("summary", {}),
            },
            "ai_summary": {
                "status": row.get("ai_status", "unscreened"),
                "reason": (detail.get("ai") or {}).get("reason", ""),
                "evidence_count": len((detail.get("ai") or {}).get("evidence") or []),
            },
        }
        zf.writestr("metadata.json", json.dumps(meta, ensure_ascii=False, indent=2).encode("utf-8"))
    return f"外部验证包_{stem}.zip", buf.getvalue()
