"""Local coverage diagnostics; image presence alone is not missing content."""
import hashlib
import posixpath
import re
import zipfile
from collections import Counter
from pathlib import Path
from xml.etree import ElementTree as ET

VERSION='visual-coverage-2'


def pdf_coverage(path,sections):
    import pypdfium2 as pdfium
    from .pdf_runtime import PDFIUM_LOCK
    texts={int(m[1]):s['text'].strip() for s in sections if (m:=re.match(r'^page (\d+)$',s['location']))}
    images=[];blank=[];unread=[]
    with PDFIUM_LOCK:
        doc=pdfium.PdfDocument(str(path))
        try:
            pages=len(doc)
            for index in range(pages):
                page=doc[index];number=index+1
                try:
                    width,height=page.get_size();objects=list(page.get_objects())
                    if not texts.get(number):
                        if objects:unread.append(number)
                        else:blank.append(number)
                    for obj in objects:
                        if obj.type!=pdfium.raw.FPDF_PAGEOBJ_IMAGE:continue
                        left,bottom,right,top=obj.get_bounds()
                        ratio=max(0,right-left)*max(0,top-bottom)/max(1,width*height)
                        candidate=(obj.level==0 and ratio<=.01 and (bottom>=height*.86 or top<=height*.14))
                        stamp=hashlib.sha256(obj.get_data()).hexdigest() if candidate else None
                        images.append({'page':number,'area_ratio':round(ratio,6),'nested':obj.level>0,
                            'margin_candidate':candidate,'image_sha256':stamp})
                finally:page.close()
        finally:doc.close()
    repeats=Counter((i['image_sha256'],i['page']) for i in images if i['image_sha256'])
    pages_per_image=Counter(h for h,_ in repeats)
    decorative=[i for i in images if i['margin_candidate'] and pages_per_image[i['image_sha256']]>=2]
    unresolved=[i for i in images if i not in decorative]
    missing=sorted(set(range(1,pages+1))-set(texts)-set(blank))
    return {'version':VERSION,'format':'pdf','page_count':pages,'blank_pages':blank,
        'unread_pages':sorted(set(unread+missing)),'image_count':len(images),'decorative_image_count':len(decorative),
        'unresolved_image_count':len(unresolved),'unresolved_images':unresolved[:100],
        'complete_for_exclusion':not(unread or missing or unresolved)}


def office_coverage(path,sections):
    """Unused media and small header/footer assets do not hide body content."""
    from PIL import Image
    import io
    referenced={};unknown_objects=False
    with zipfile.ZipFile(path) as archive:
        media=[n for n in archive.namelist() if '/media/' in n]
        for name in archive.namelist():
            if not name.endswith('.xml') or '/_rels/' in name:continue
            if not name.startswith(('word/','ppt/','xl/')):continue
            root=ET.fromstring(archive.read(name));ids={v for n in root.iter() for k,v in n.attrib.items()
                if k.endswith(('}embed','}link'))}
            if any(n.tag.endswith('}drawing') and not any(k.endswith(('}embed','}link')) for child in n.iter() for k in child.attrib)
                   for n in root.iter()):unknown_objects=True
            if any(n.tag.endswith(('}chart','}oleObject','}object')) for n in root.iter()):unknown_objects=True
            rel=posixpath.join(posixpath.dirname(name),'_rels',posixpath.basename(name)+'.rels')
            if not ids or rel not in archive.namelist():continue
            for relation in ET.fromstring(archive.read(rel)):
                if relation.get('Id') not in ids or relation.get('TargetMode')=='External':continue
                target=relation.get('Target','')
                target=posixpath.normpath(target.lstrip('/') if target.startswith('/') else posixpath.join(posixpath.dirname(name),target))
                if target in media:referenced.setdefault(target,[]).append(name)
        decorative=[];unresolved=[]
        for name,sources in referenced.items():
            header_only=all(re.match(r'word/(?:header|footer)\d*\.xml$',s) for s in sources)
            try:
                with Image.open(io.BytesIO(archive.read(name))) as im:small=im.width<=240 and im.height<=100
            except Exception:small=False
            (decorative if header_only and small else unresolved).append(name)
        # Binary/chart objects remain unresolved even when no image was extracted.
        unknown_objects=unknown_objects or any('/charts/' in n or n.endswith('.bin') for n in archive.namelist())
    return {'version':VERSION,'format':'office','image_count':len(media),'unused_images':sorted(set(media)-set(referenced)),
        'decorative_images':decorative,'unresolved_images':unresolved,'unresolved_image_count':len(unresolved),
        'unresolved_objects':unknown_objects,'complete_for_exclusion':bool(sections) and not(unresolved or unknown_objects)}


def assess_coverage(path,content):
    suffix=Path(path).suffix.lower()
    try:
        if suffix=='.pdf':return pdf_coverage(path,content['sections'])
        if suffix in ('.docx','.pptx','.xlsx'):return office_coverage(path,content['sections'])
    except Exception:
        return {'version':VERSION,'complete_for_exclusion':False,'error':'本机未能完成图像覆盖检查'}
    return {'version':VERSION,'complete_for_exclusion':content.get('complete_text',False),
        'unresolved_image_count':1 if suffix in ('.png','.jpg','.jpeg','.tif','.tiff','.bmp','.webp','.gif') else 0}
