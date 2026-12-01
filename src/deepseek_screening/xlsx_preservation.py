"""Restore native source formatting which Artifact import/export normalizes.

Artifact Tool authors values, system columns and new sheets. This narrow OOXML
pass restores only original cell styles, dimensions, sheet view and page settings;
openpyxl is never used to author or save. Generated sheet data stays intact.
"""
from copy import deepcopy
from pathlib import PurePosixPath, Path
import os
import re
import zipfile
import xml.etree.ElementTree as ET

NS='http://schemas.openxmlformats.org/spreadsheetml/2006/main'
REL='http://schemas.openxmlformats.org/officeDocument/2006/relationships'
Q=lambda name:'{'+NS+'}'+name


def sheet_path(z, name):
    w=ET.fromstring(z.read('xl/workbook.xml'))
    selected=[s for s in w.find(Q('sheets')) if s.get('name')==name]
    if len(selected)!=1:raise ValueError('sheet identity not unique')
    rid=selected[0].get('{'+REL+'}id')
    rels=ET.fromstring(z.read('xl/_rels/workbook.xml.rels'))
    target=next(r.get('Target') for r in rels if r.get('Id')==rid)
    return target.lstrip('/') if target.startswith('/') else str(PurePosixPath('xl')/target)


def preserve_original_native(source, result, sheet_name, original_columns):
    with zipfile.ZipFile(source) as src,zipfile.ZipFile(result) as dst:
        ss=ET.fromstring(src.read('xl/styles.xml'));ds=ET.fromstring(dst.read('xl/styles.xml'))
        def container(parent, tag):
            node=parent.find(Q(tag))
            if node is None:
                node=ET.Element(Q(tag));parent.append(node)
            return node
        remap={}
        for tag in ('fonts','fills','borders','cellStyleXfs'):
            old=ss.find(Q(tag));new=container(ds,tag);offset=len(new)
            remap[tag]={i:offset+i for i in range(len(old) if old is not None else 0)}
            if old is not None:new.extend(deepcopy(list(old)))
            new.set('count',str(len(new)))
        formats=container(ds,'numFmts');format_map={}
        nextid=max([163]+[int(n.get('numFmtId')) for n in formats])+1
        oldformats=ss.find(Q('numFmts'))
        if oldformats is not None:
            for old in oldformats:
                n=deepcopy(old);format_map[int(n.get('numFmtId'))]=nextid
                n.set('numFmtId',str(nextid));formats.append(n);nextid+=1
        formats.set('count',str(len(formats)))
        for xf in list(container(ds,'cellStyleXfs'))[-len(remap['cellStyleXfs']):] if remap['cellStyleXfs'] else []:
            for attr,tag in [('fontId','fonts'),('fillId','fills'),('borderId','borders')]:
                if xf.get(attr) is not None:xf.set(attr,str(remap[tag][int(xf.get(attr))]))
            if int(xf.get('numFmtId','0')) in format_map:xf.set('numFmtId',str(format_map[int(xf.get('numFmtId'))]))
        newxfs=container(ds,'cellXfs');stylemap={}
        for i,old in enumerate(ss.find(Q('cellXfs'))):
            n=deepcopy(old);stylemap[i]=len(newxfs)
            for attr,tag in [('fontId','fonts'),('fillId','fills'),('borderId','borders'),('xfId','cellStyleXfs')]:
                if n.get(attr) is not None:n.set(attr,str(remap[tag][int(n.get(attr))]))
            if int(n.get('numFmtId','0')) in format_map:n.set('numFmtId',str(format_map[int(n.get('numFmtId'))]))
            newxfs.append(n)
        newxfs.set('count',str(len(newxfs)))
        sp=sheet_path(src,sheet_name);dp=sheet_path(dst,sheet_name)
        oldsheet=ET.fromstring(src.read(sp));newsheet=ET.fromstring(dst.read(dp))
        oldrows={r.get('r'):r for r in oldsheet.find(Q('sheetData'))}
        for row in newsheet.find(Q('sheetData')):
            oldrow=oldrows.get(row.get('r'))
            if oldrow is None:continue
            row.attrib.clear();row.attrib.update(oldrow.attrib)
            if row.get('s') is not None:row.set('s',str(stylemap[int(row.get('s'))]))
            originals={c.get('r'):c for c in oldrow}
            for c in row:
                if c.get('r') in originals:c.set('s',str(stylemap[int(originals[c.get('r')].get('s','0'))]))
        # Sheet order is inherited from the generated file, replacing elements in place.
        for tag in ('sheetPr','sheetViews','sheetFormatPr','pageMargins','pageSetup','printOptions'):
            old=oldsheet.find(Q(tag));current=newsheet.find(Q(tag))
            if current is not None:
                at=list(newsheet).index(current);newsheet.remove(current)
                if old is not None:newsheet.insert(at,deepcopy(old))
            elif old is not None:
                order=['sheetPr','dimension','sheetViews','sheetFormatPr','cols','sheetData']
                if tag in order:
                    at=next((i for i,c in enumerate(newsheet) if c.tag in [Q(x) for x in order[order.index(tag)+1:]]),len(newsheet))
                    newsheet.insert(at,deepcopy(old))
                else:newsheet.append(deepcopy(old))
        cols=newsheet.find(Q('cols'));oldcols=oldsheet.find(Q('cols'))
        if cols is not None:
            for c in list(cols):
                if int(c.get('max'))<=original_columns:cols.remove(c)
                elif int(c.get('min'))<=original_columns:c.set('min',str(original_columns+1))
            if oldcols is not None:
                for c in reversed(list(oldcols)):
                    n=deepcopy(c)
                    if n.get('style') is not None:n.set('style',str(stylemap[int(n.get('style'))]))
                    cols.insert(0,n)
        replacements={'xl/styles.xml':ET.tostring(ds,encoding='utf-8',xml_declaration=True),
                      dp:ET.tostring(newsheet,encoding='utf-8',xml_declaration=True)}
        temp=Path(result).with_suffix('.native-preservation.tmp')
        with zipfile.ZipFile(temp,'x',compression=zipfile.ZIP_DEFLATED) as out:
            for info in dst.infolist():out.writestr(info,replacements.get(info.filename,dst.read(info.filename)))
    os.replace(temp,result)
