"""Read a verified supplementary original or render it for local inspection."""
import io
import re

from deepseek_screening import supplementary_extract as extract
from .projects import file_digest
from .supplement_store import dossier, eligible


def verified_attachment_path(ws, item):
    path = (ws.project / item["path"]).resolve()
    if (not path.is_relative_to(ws.project.resolve()) or path.suffix.lower() not in extract.READABLE
            or not path.is_file() or file_digest(path) != item["sha256"]):
        raise ValueError("附件路径或原件指纹异常。")
    return path


def attachment_view(center, query, action):
    ws = center.ws
    sid, sha = query.get("source_id", ""), query.get("sha256", "")
    if not re.fullmatch(r"[a-f0-9]{64}", sha):
        raise ValueError("附件标识无效。")
    with ws.lock:
        if not eligible(ws, sid):
            raise ValueError("该篇未进入补充材料队列。")
        item = next((f for f in dossier(ws, sid)["files"] if f["sha256"] == sha), None)
        if not item:
            raise ValueError("请选择本篇已取得的附件。")
    path = verified_attachment_path(ws, item)
    if action == "path":
        return {"path": str(path)}
    if action == "page":
        from PIL import Image, ImageOps
        if path.suffix.lower() == ".pdf":
            import pypdfium2 as pdfium
            from deepseek_screening.pdf_runtime import PDFIUM_LOCK
            with PDFIUM_LOCK, pdfium.PdfDocument(str(path)) as doc:
                page = doc[0]
                try:
                    bitmap = page.render(scale=min(2, 1400 / max(page.get_size())))
                    try:
                        image = bitmap.to_pil().convert("RGB")
                    finally:
                        bitmap.close()
                finally:
                    page.close()
        elif path.suffix.lower() in extract.IMAGES:
            with Image.open(path) as original:
                original.thumbnail((4096, 4096), Image.Resampling.LANCZOS)
                with ImageOps.exif_transpose(original) as oriented:
                    image = oriented.convert("RGBA" if "A" in oriented.getbands()
                                             or "transparency" in oriented.info else "RGB")
        else:
            raise ValueError("此附件使用文本预览。")
        with image, io.BytesIO() as buffer:
            image.save(buffer, format="PNG")
            return buffer.getvalue()
    with center.extraction_lock:
        material = extract.extract_local(path, ws.project / "supplementary/cache/text")
    text = "\n\n".join(section["text"][:4000] for section in material["sections"][:4]).strip()
    return {"text": text[:4000]}
