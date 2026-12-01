"""Local file viewing, scoped to a record's materials or receipted PDF uploads."""
import io
import math
import os
import secrets
import threading
import time
from pathlib import Path

from .common import recorded_path, read, sha


from .pdf_runtime import PDFIUM_LOCK as PDF_LOCK
IMAGE_TYPES = {'.png', '.jpg', '.jpeg', '.tif', '.tiff', '.gif', '.bmp', '.webp'}
OPEN_TYPES = IMAGE_TYPES | {'.pdf', '.doc', '.docx', '.xls', '.xlsx', '.ppt', '.pptx', '.txt', '.csv', '.rtf', '.zip'}


def store_preparation_upload(workspace, name, content, source_id=''):
    """Copy a manually selected body/attachment; keep its article-bound receipt."""
    import hashlib
    import uuid
    from .common import now, write
    from .supplementary import file_kind
    if source_id and source_id not in workspace.records:
        raise ValueError('文献记录不存在')
    original_name = Path(str(name).replace('\\', '/')).name
    suffix = file_kind(original_name, content)
    filehash = hashlib.sha256(content).hexdigest()
    dest = workspace.root/'manual_files'/(filehash+suffix)
    dest.parent.mkdir(parents=True, exist_ok=True)
    if not dest.exists():
        with dest.open('xb') as out:
            out.write(content)
    result = {'path': str(dest), 'sha256': filehash, 'original_name': original_name}
    write(workspace.root/'manual_file_receipts'/(uuid.uuid4().hex+'.json'),
          {**result, 'source_id': source_id, 'obtained_at': now(),
           'source': 'local_browser_file_picker', 'identity_verified': False,
           'complete_verified': False})
    return result


def open_native(path):
    if os.name != 'nt':
        raise ValueError('本机打开入口仅支持 Windows')
    try:
        os.startfile(str(path))
    except OSError as exc:
        raise ValueError('Windows 无法打开该路径，请确认访问权限及对应阅读程序；可复制文件路径手工打开') from exc


class FileAccess:
    def __init__(self, workspace):
        self.workspace = workspace
        self.tickets = {}
        self.lock = threading.RLock()

    def resolve(self, sid, path):
        reg = self.workspace.register(sid)
        candidate = recorded_path(str(path)).resolve()
        items = reg['files'] + reg.get('imported_attachments', [])
        found = next((f for f in items if recorded_path(f['path']).resolve() == candidate), None)
        if found is None and candidate.parent == (self.workspace.root/'manual_files').resolve():
            # Newly uploaded copies can be checked before saving the register.
            for receipt in (self.workspace.root/'manual_file_receipts').glob('*.json'):
                f = read(receipt)
                if recorded_path(f['path']).resolve() == candidate and (not f.get('source_id') or f['source_id'] == sid):
                    found = f
                    break
        if found is None:
            # Supplementary objects are bound to one article by its inventory.
            inventory = self.workspace.project/'supplementary/records'/(sid+'.json')
            if inventory.is_file():
                found = next((item for item in read(inventory).get('items', [])
                              if item.get('path') and recorded_path(item['path']).resolve() == candidate
                              and item.get('download_status') == 'obtained'), None)
        if found is None:
            raise ValueError('文件尚未关联到本篇；手工填写的新路径请先保存资料登记，再预览')
        if not candidate.is_file():
            raise ValueError('文件不存在，请核对原位置或重新补件')
        if candidate.suffix.lower() not in OPEN_TYPES:
            raise ValueError('暂不支持打开此文件格式')
        if sha(candidate) != found['sha256']:
            raise ValueError('文件内容已变化，请重新登记后再打开')
        return candidate, found

    def prepare(self, sid, path):
        path, source = self.resolve(sid, path)
        suffix = path.suffix.lower()
        kind = 'pdf' if suffix == '.pdf' else 'image' if suffix in IMAGE_TYPES else 'external'
        pages = 0
        error = ''
        try:
            if kind == 'pdf':
                import pypdfium2 as pdfium
                with PDF_LOCK:
                    doc = pdfium.PdfDocument(str(path))
                    try:
                        pages = len(doc)
                    finally:
                        doc.close()
            elif kind == 'image':
                from PIL import Image
                with Image.open(path) as img:
                    pages = getattr(img, 'n_frames', 1)
        except Exception:
            kind = 'external'
            error = '无法生成预览，可尝试使用本机阅读器打开文件'
        ticket = secrets.token_urlsafe(24)
        with self.lock:
            self.tickets = {k: v for k, v in self.tickets.items() if time.monotonic()-v['created'] < 3600}
            self.tickets[ticket] = {'source_id': sid, 'path': path, 'sha256': source['sha256'],
                'created': time.monotonic(), 'kind': kind, 'pages': pages}
        return {'file_id': ticket, 'name': str(source.get('original_name') or path.name),
                'path': str(path), 'kind': kind, 'pages': pages, 'preview_error': error}

    def checked(self, ticket):
        with self.lock:
            info = self.tickets.get(ticket)
        if info is None or time.monotonic()-info['created'] >= 3600:
            raise ValueError('文件入口已失效，请重新点击文件旁的预览或打开按钮')
        path, current = self.resolve(info['source_id'], str(info['path']))
        if current['sha256'] != info['sha256'] or path != info['path']:
            raise ValueError('文件登记已变化，请重新打开')
        return info

    def page(self, ticket, page, zoom):
        info = self.checked(ticket)
        try:
            page = int(page)
            zoom = float(zoom)
        except (ValueError, TypeError):
            raise ValueError('页码或缩放比例无效')
        if not 1 <= page <= info['pages'] or not math.isfinite(zoom) or not .5 <= zoom <= 2:
            raise ValueError('页码或缩放比例超出范围')
        output = io.BytesIO()
        if info['kind'] == 'pdf':
            import pypdfium2 as pdfium
            with PDF_LOCK:
                doc = pdfium.PdfDocument(str(info['path']))
                try:
                    pg = doc[page-1]
                    try:
                        width, height = pg.get_size()
                        if width <= 0 or height <= 0:
                            raise ValueError('PDF页面尺寸无效')
                        scale = min(1.4*zoom, math.sqrt(16000000/(width*height)), 8000/max(width, height))
                        bitmap = pg.render(scale=scale)
                        try:
                            img = bitmap.to_pil()
                            try:
                                img.save(output, format='PNG')
                            finally:
                                img.close()
                        finally:
                            bitmap.close()
                    finally:
                        pg.close()
                finally:
                    doc.close()
        elif info['kind'] == 'image':
            from PIL import Image
            with Image.open(info['path']) as img:
                img.seek(page-1)
                frame = img.convert('RGB')
                try:
                    frame.thumbnail((4000, 4000))
                    frame.save(output, format='PNG')
                finally:
                    frame.close()
        else:
            raise ValueError('此格式请使用本机程序打开')
        return output.getvalue()

    def open(self, ticket, target):
        info = self.checked(ticket)
        if target not in ('file', 'folder'):
            raise ValueError('打开目标无效')
        open_native(info['path'].parent if target == 'folder' else info['path'])
        return {'opened': target}
