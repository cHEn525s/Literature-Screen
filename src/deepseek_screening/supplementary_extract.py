"""Local-only attachment reading; derived files never replace source documents."""
import json
import os
import shutil
import subprocess
import zipfile
from pathlib import Path, PurePosixPath
from xml.etree import ElementTree as ET

from .common import recorded_path, digest, read, sha, write

VERSION = 'attachment-local-reader-3-coverage2'
IMAGES = {'.png', '.jpg', '.jpeg', '.tif', '.tiff', '.gif', '.bmp', '.webp'}
READABLE = IMAGES | {'.pdf', '.doc', '.docx', '.ppt', '.pptx', '.xls', '.xlsx', '.rtf', '.txt', '.csv'}


def office_pdf(path, folder):
    path, folder = Path(path).resolve(), Path(folder).resolve()
    result = folder/(path.stem+'.pdf')
    if result.is_file():
        return result
    program = shutil.which('soffice') or shutil.which('soffice.exe')
    program_files = os.environ.get('ProgramFiles')
    if not program and program_files:
        candidate = Path(program_files)/'LibreOffice/program/soffice.exe'
        program = str(candidate) if candidate.is_file() else None
    if not program:
        raise ValueError('本机未找到LibreOffice，旧版Office附件暂不能转换')
    folder.mkdir(parents=True, exist_ok=True)
    profile = folder/'office_profile'
    command = [program, '-env:UserInstallation='+profile.as_uri(), '--headless', '--norestore',
               '--convert-to', 'pdf', '--outdir', str(folder), str(path)]
    subprocess.run(command, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=150,
                   creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
    if not result.is_file():
        raise ValueError('本机Office转换未生成PDF，原件已保留')
    return result


def ocr_image(path, folder, frame=0):
    from PIL import Image, ImageOps
    folder = Path(folder).resolve(); folder.mkdir(parents=True, exist_ok=True)
    result = folder/('ocr-'+str(frame)+'.json')
    if result.is_file():
        return read(result)['text']
    source = Path(path).resolve()
    with Image.open(source) as image:
        image.seek(frame)
        image = ImageOps.exif_transpose(image).convert('RGB')
        if max(image.size) > 2600:
            image.thumbnail((2600, 2600))
        prepared = folder/('ocr-'+str(frame)+'.png')
        image.save(prepared)
    if os.name != 'nt':
        raise ValueError('本机Windows OCR不可用')
    from .common import TOOLS_DIR
    script = TOOLS_DIR/'local_attachment_ocr.ps1'
    process = subprocess.run(['powershell.exe', '-NoProfile', '-NonInteractive', '-ExecutionPolicy', 'Bypass',
                              '-File', str(script), '-InputImage', str(prepared), '-OutputJson', str(result)],
                             stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=90,
                             creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
    if process.returncode or not result.is_file():
        raise ValueError('本机OCR未能读取该图像')
    return read(result)['text']


def expand_archive(path, folder):
    """Return individual files with member locations, without extracting arbitrary paths."""
    folder = Path(folder).resolve(); folder.mkdir(parents=True, exist_ok=True)
    members, total = [], 0
    with zipfile.ZipFile(path) as archive:
        infos = [i for i in archive.infolist() if not i.is_dir() and not i.filename.startswith('__MACOSX/')]
        if len(infos) > 300:
            raise ValueError('压缩包超过300个文件，请拆分后补交')
        for index, info in enumerate(infos):
            name = PurePosixPath(info.filename.replace('\\', '/'))
            if name.is_absolute() or '..' in name.parts or info.flag_bits & 1:
                raise ValueError('压缩包含异常路径或加密文件，需人工检查')
            total += info.file_size
            if info.file_size > 500*1024*1024 or total > 1024*1024*1024:
                raise ValueError('压缩包展开后超过本机接收上限')
            suffix = name.suffix.lower()
            # Unsupported members remain in the plan rather than silently disappearing.
            destination = folder/(str(index)+'_'+name.name)
            if not destination.is_file():
                with archive.open(info) as source, destination.open('wb') as target:
                    shutil.copyfileobj(source, target, 1024*1024)
            members.append({'path': str(destination), 'member': str(name), 'supported': suffix in READABLE,
                            'sha256': sha(destination)})
    return members


def _pdf(path, folder):
    from .supplementary_content import pdf_pages
    pages = pdf_pages(path)
    sections, complete, notes = [], True, []
    for number, text in enumerate(pages, 1):
        if not text.strip():
            from .pdf_runtime import PDFIUM_LOCK
            import pypdfium2 as pdfium
            image_path = folder/('page-'+str(number)+'.png')
            image_path.parent.mkdir(parents=True, exist_ok=True)
            with PDFIUM_LOCK:
                doc = pdfium.PdfDocument(str(path))
                try:
                    page = doc[number-1]
                    try:
                        bitmap = page.render(scale=2)
                        try:
                            image = bitmap.to_pil(); image.save(image_path); image.close()
                        finally:
                            bitmap.close()
                    finally:
                        page.close()
                finally:
                    doc.close()
            try:
                text = ocr_image(image_path, folder/('page-'+str(number)))
            except (ValueError, OSError, subprocess.TimeoutExpired):
                text = ''
            complete = False
            notes.append(f'第{number}页使用OCR，图像内容未保证全部覆盖')
        sections.append({'location': 'page '+str(number), 'text': text})
    return sections, complete, notes


def extract_local(path, folder):
    path, folder = recorded_path(path).resolve(), Path(folder).resolve()
    folder.mkdir(parents=True, exist_ok=True)
    stamp = digest({'sha256': sha(path), 'suffix': path.suffix.lower(), 'reader': VERSION})
    cache = folder/(stamp+'.json')
    if cache.is_file():
        cached=read(cache)
        from .attachment_coverage import VERSION as COVERAGE_VERSION
        if cached.get('coverage',{}).get('version')==COVERAGE_VERSION:return cached
    previous=folder/(digest({'sha256':sha(path),'suffix':path.suffix.lower(),'reader':'attachment-local-reader-2'})+'.json')
    if previous.is_file():
        # Preserve previously obtained text/OCR; recheck only the local coverage
        # certificate, without repeating OCR or replacing original material.
        from .attachment_coverage import assess_coverage
        value=read(previous)
        converted=previous.with_suffix('')/(path.stem+'.pdf')
        coverage=assess_coverage(converted if path.suffix.lower() in ('.doc','.ppt','.xls','.rtf') and converted.is_file() else path,value)
        if converted.is_file():coverage['converted_pdf']=str(converted)
        value.update(coverage=coverage,complete_text=coverage['complete_for_exclusion'],reader_version=VERSION)
        value['notes']=[n for n in value.get('notes',[]) if n!='PDF含图像，文字提取不足以自动排除非结果材料']
        if not coverage['complete_for_exclusion']:value['notes'].append('仍有实质图像、图表或未读页面未完成覆盖核验，不能据此自动排除')
        write(cache,value);return value
    scratch = folder/stamp; scratch.mkdir(exist_ok=True)
    suffix = path.suffix.lower(); complete, notes = True, []
    if suffix == '.pdf':
        sections, complete, notes = _pdf(path, scratch)
    elif suffix in IMAGES:
        from PIL import Image
        with Image.open(path) as image:
            frames = getattr(image, 'n_frames', 1)
        sections = [{'location': 'image '+str(i+1)+' (OCR)', 'text': ocr_image(path, scratch, i)} for i in range(frames)]
        complete = False; notes.append('OCR已读取图中文字，图形本身仍可能含未解析信息')
    elif suffix in ('.doc', '.xls', '.ppt', '.rtf'):
        sections, complete, notes = _pdf(office_pdf(path, scratch), scratch/'rendered')
    elif suffix in ('.docx', '.pptx', '.xlsx'):
        sections = []
        with zipfile.ZipFile(path) as archive:
            if suffix == '.xlsx':
                from openpyxl import load_workbook
                book = load_workbook(path, read_only=True, data_only=True)
                try:
                    for sheet in book.worksheets:
                        text = '\n'.join('\t'.join('' if x is None else str(x) for x in row) for row in sheet.iter_rows(values_only=True))
                        sections.append({'location': 'sheet '+sheet.title, 'text': text})
                finally:
                    book.close()
            else:
                names = ['word/document.xml'] if suffix == '.docx' else sorted(n for n in archive.namelist() if re_slide(n))
                for name in names:
                    root = ET.fromstring(archive.read(name))
                    if any(n.tag.endswith(('}drawing','}pic','}object')) for n in root.iter()):complete=False
                    paragraphs = [''.join(n.text or '' for n in paragraph.iter() if n.tag.endswith('}t'))
                                  for paragraph in root.iter() if paragraph.tag.endswith('}p')]
                    sections.append({'location': name, 'text': '\n'.join(paragraphs)})
            media = [n for n in archive.namelist() if '/media/' in n and PurePosixPath(n).suffix.lower() in IMAGES]
            for index, name in enumerate(media):
                image = scratch/(str(index)+PurePosixPath(name).suffix.lower())
                if not image.exists():
                    image.write_bytes(archive.read(name))
                try:
                    text = ocr_image(image, scratch/('embedded-'+str(index)))
                    sections.append({'location': name+' (OCR)', 'text': text})
                except (ValueError, OSError, subprocess.TimeoutExpired):
                    notes.append(name+'：图像文字未能读取')
                complete = False
            if any('/charts/' in n or n.endswith('.bin') for n in archive.namelist()):
                complete = False; notes.append('含图表或嵌入对象，禁止仅凭文字作非结果排除')
    elif suffix in ('.txt', '.csv'):
        for encoding in ('utf-8-sig', 'utf-16', 'gb18030', 'cp1252'):
            try:
                text = path.read_text(encoding); break
            except UnicodeError:
                continue
        else:
            raise ValueError('文本编码无法识别')
        sections = [{'location': 'text', 'text': text}]
    else:
        raise ValueError('暂不支持该文件的内容读取，请人工确认')
    if not sections or not any(x['text'].strip() for x in sections):
        raise ValueError('未取得可判读文字，请人工确认')
    value = {'sections': sections, 'complete_text': complete, 'notes': notes, 'reader_version': VERSION}
    from .attachment_coverage import assess_coverage
    converted=scratch/(path.stem+'.pdf')
    coverage=assess_coverage(converted if suffix in ('.doc','.ppt','.xls','.rtf') and converted.is_file() else path,value)
    value.update(coverage=coverage,complete_text=coverage['complete_for_exclusion'])
    write(cache, value)
    return value


def re_slide(name):
    import re
    return bool(re.fullmatch(r'ppt/slides/slide\d+\.xml', name))


def validation_sections(path,folder):
    """A second local PDF text view for verifying glyphs/spacing in saved quotations."""
    path=Path(path)
    if path.suffix.lower()!='.pdf':return []
    cache=Path(folder)/(sha(path)+'-pdfium.json')
    if cache.is_file():return read(cache)['sections']
    import pypdfium2 as pdfium
    from .pdf_runtime import PDFIUM_LOCK
    sections=[]
    with PDFIUM_LOCK:
        doc=pdfium.PdfDocument(str(path))
        try:
            for number in range(len(doc)):
                page=doc[number];text=page.get_textpage()
                try:sections.append({'location':'page '+str(number+1),'text':text.get_text_range()})
                finally:text.close();page.close()
        finally:doc.close()
    write(cache,{'sections':sections,'file_sha256':sha(path),'reader':'pdfium'})
    return sections


def chunks(content, limit=48000):
    """Read every section; limits split requests rather than truncate long attachments."""
    output, current, length = [], [], 0
    for section in content['sections']:
        text = section['text']
        for start in range(0, len(text), limit):
            piece = text[start:start+limit]
            if current and length+len(piece) > limit:
                output.append(current); current, length = [], 0
            current.append({'location': section['location']+(f' chars {start}-{start+len(piece)}' if len(text)>limit else ''), 'text': piece})
            length += len(piece)
    if current:
        output.append(current)
    return [{'sections': group, 'complete_text': content['complete_text']} for group in output]
