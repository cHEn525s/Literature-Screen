"""Physical PDF pages and source-bound snippet highlights for the desktop reader."""
import io
import re
import threading
from contextlib import closing

from deepseek_screening.common import digest
from deepseek_screening.pdf_runtime import PDFIUM_LOCK
from deepseek_screening.project_rules import atomic_bytes
from .projects import file_digest


def highlighted_rects(textpage, quote):
    # A unique full match handles line wraps. Individual unique printed lines cover
    # PDFs where the extraction and rendering engines represent the breaks differently.
    def rectangles(text):
        search = textpage.search(text, match_case=True)
        try:
            first = search.get_next()
            if not first or search.get_next():
                return []
            return [textpage.get_rect(i) for i in range(textpage.count_rects(*first))]
        finally:
            search.close()
    full = rectangles(" ".join(quote.split()))
    if full:
        return full
    return [rect for line in quote.splitlines() if len(line.strip()) >= 12 for rect in rectangles(line.strip())]


class PDFReader:
    def __init__(self, ws):
        self.ws = ws
        self.verified = {}
        self.lock = threading.Lock()
        self.next_page = None
        self.warming = False

    def source(self, sha):
        with self.ws.lock:
            self.ws.review.bases()
            if not re.fullmatch(r"[0-9a-f]{64}", sha) or sha not in self.ws.review.hashes:
                raise ValueError("该正文不属于当前项目。")
            path = self.ws.project / "library/objects" / (sha + ".pdf")
            stat = path.stat()
            stamp = (stat.st_ino, stat.st_mtime_ns, stat.st_size)
            if self.verified.get(sha) != stamp:
                if file_digest(path) != sha:
                    raise ValueError("正文指纹已变化，请重新导入。")
                self.verified[sha] = stamp
        return path

    def page(self, sha, page, zoom, sid=None, snippet=None, rule_id=None):
        import pypdfium2 as pdfium
        from PIL import ImageDraw
        from PIL.PngImagePlugin import PngInfo
        if zoom not in (.75, 1, 1.25, 1.5, 2) or page < 1:
            raise ValueError("PDF 页码或缩放比例无效。")
        source = self.source(sha)
        quote = ""
        if snippet:
            detail = self.ws.review.detail(sid)
            if detail["record"]["pdf_sha256"] != sha or detail["record"].get("ai_needs_review"):
                raise ValueError("正文或规则已更新，请重算引文。")
            quote = next((e["quote_original"] for e in detail["ai"].get("evidence", []) if
                          e["snippet_id"] == snippet and e["source_verified"] and (not rule_id or e["rule_id"] == rule_id) and
                          any(loc["pdf_page"] == page for loc in e["locations"])), "")
            if not quote:
                raise ValueError("引文与当前正文页不匹配。")
        marker = "_" + digest(quote)[:20] if quote else ""
        dest = self.ws.project / "screening/cache/render" / sha / f"p{page}_{zoom:g}{marker}.png"
        with PDFIUM_LOCK:
            if dest.is_file():
                return dest.read_bytes()
            try:
                with pdfium.PdfDocument(str(source)) as doc:
                    if page > len(doc):
                        raise ValueError("页码超出正文范围。")
                    with closing(doc[page-1]) as pg:
                        # Large-format posters retain their aspect ratio within a bounded bitmap.
                        scale = min(zoom, 3000 / max(pg.get_size()))
                        with closing(pg.render(scale=scale)) as bitmap:
                            im = bitmap.to_pil().convert("RGB")
                            info = PngInfo()
                            if quote:
                                top_fraction = None
                                pos = bitmap.get_posconv(pg)
                                draw = ImageDraw.Draw(im, "RGBA")
                                with closing(pg.get_textpage()) as tp:
                                    for left, bottom, right, top in highlighted_rects(tp, quote):
                                        x1,y1 = pos.to_bitmap(left, top)
                                        x2,y2 = pos.to_bitmap(right, bottom)
                                        top_y = max(0, min(1, min(y1,y2)/im.height))
                                        top_fraction = top_y if top_fraction is None else min(top_fraction, top_y)
                                        draw.rectangle((min(x1,x2),min(y1,y2),max(x1,x2),max(y1,y2)),
                                                       fill=(255,198,35,95))
                                if top_fraction is not None:
                                    info.add_text("quote_y", str(round(top_fraction,6)))
                            buf = io.BytesIO()
                            im.save(buf, format="PNG", pnginfo=info)
            except pdfium.PdfiumError:
                raise ValueError("无法渲染这份 PDF，请查看体检诊断或替换正文。") from None
            data = buf.getvalue()
            with self.ws.lock:
                if not (self.ws.project / "project.json").is_file():
                    raise ValueError("项目已关闭。")
                dest.parent.mkdir(parents=True, exist_ok=True)
                atomic_bytes(dest, data)
            return data

    def prefetch(self, sha):
        if not sha:
            return
        with self.lock:
            self.next_page = sha
            if self.warming:
                return
            self.warming = True
        def warm():
            while True:
                with self.lock:
                    target, self.next_page = self.next_page, None
                    if target is None:
                        self.warming = False
                        return
                try:
                    self.page(target, 1, 1.25)
                except (OSError, ValueError):
                    pass
        threading.Thread(target=warm, daemon=True, name="desktop-next-pdf").start()
