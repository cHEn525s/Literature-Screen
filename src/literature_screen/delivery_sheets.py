"""Bind imported rows to archived originals and edit just the selected worksheet cells."""
import hashlib
import io
import json
import posixpath
import re
import zipfile
from pathlib import Path
from xml.dom import minidom
from xml.etree import ElementTree as ET

from openpyxl import Workbook
from openpyxl.utils.cell import column_index_from_string, get_column_letter, range_boundaries
from deepseek_screening import intake_manifest
from deepseek_screening.common import read, write
from .litdesk_importer import MANIFEST, inside, source_key
from .projects import store_input

MAIN = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
REL = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"


def result_column(headers, override, identity):
    default = [i for i, h in enumerate(headers, 1) if str(h).strip() == "是否纳入"]
    if not override and len(default) > 1:
        raise ValueError("有多个「是否纳入」列，请指定目标列。")
    if override:
        col = str(override).strip().upper()
        if not re.fullmatch("[A-Z]{1,3}|[1-9][0-9]{0,4}", col):
            raise ValueError("回填列须为 Excel 列字母或列号。")
        n = int(col) if col.isdigit() else column_index_from_string(col)
    else:
        n = default[0] if default else len(headers)+1
    if not 1 <= n <= 16384 or n-1 in identity.values():
        raise ValueError("回填列越界或与文献身份字段重叠。")
    return get_column_letter(n)


class SheetIndex:
    def __init__(self, name, blob, sheet):
        self.preview = intake_manifest.preview(name, blob, sheet)
        self.by_row = {}
        self.by_id = {}
        self.by_record_no = {}
        for record in self.preview["records"]:
            self.by_row[record["workbook_row"]] = record
            self.by_id[record["source_id"]] = record
            record_no = record["original_fields"].get("source_id")
            if record_no:
                if record_no in self.by_record_no:
                    raise ValueError("工作表中来源记录号重复：" + record_no)
                self.by_record_no[record_no] = record
        if self.preview["summary"]["identity_conflicts"]:
            raise ValueError("工作表中来源记录号重复。")

    def handoff_row(self, row, exact):
        record_no = row.get("source_record_no") or row["source_id"]
        original = self.by_record_no.get(record_no)
        if original is None and exact:
            original = self.by_row.get(row["workbook_row"])
        if original is None:
            return None
        explicit = original["original_fields"].get("source_id")
        if explicit and explicit != record_no:
            return None
        matches = [str(row[k]).strip().casefold() == str(original[k]).strip().casefold()
                   for k in ("doi", "pmid", "title") if row.get(k) and original.get(k)]
        return original if (explicit or matches) and all(matches) else None


def bind_original(ws, path, selected_sheet=""):
    path = Path(path)
    if path.suffix.lower() != ".xlsx" or not path.is_file() or path.stat().st_size > intake_manifest.MAX_INPUT:
        raise ValueError("请选择不超过 15 MB 的全量 XLSX 工作簿。")
    blob = path.read_bytes()
    sha = hashlib.sha256(blob).hexdigest()
    index = ws.index()
    groups = {}
    for row in index["records"]:
        if index["imports"][row["import_id"]]["kind"] == "litdesk":
            group = row.get("source_workbook_sha256") or (row["import_id"], row.get("source_workbook"))
            groups.setdefault(group, []).append(row)

    sheets, matches = {}, {}
    for group, rows in groups.items():
        exact = group == sha
        found = {}
        for row in rows:
            sheet = selected_sheet or row["sheet"]
            if sheet not in sheets:
                try:
                    sheets[sheet] = SheetIndex(path.name, blob, sheet)
                except ValueError as exc:
                    sheets[sheet] = exc
            parsed = sheets[sheet]
            if isinstance(parsed, ValueError):
                if exact or selected_sheet:
                    raise ValueError(str(parsed)) from parsed
                continue
            original = parsed.handoff_row(row, exact and sheet == row["sheet"])
            if original:
                found[row["source_id"]] = {"sheet":sheet, "method":"sha256" if exact else "source_record_no"}
        if (found or exact) and len(found) != len(rows):
            raise ValueError(f"全量原表仅覆盖 {len(found)}/{len(rows)} 条，或存在书目身份冲突。")
        matches.update(found)
    if not matches:
        raise ValueError("未匹配交接原表指纹或完整的来源记录号。请核对工作表、重复记录和书目身份。")

    folder = ws.directory("inputs/delivery-originals")
    stored = store_input(folder, path.name, blob)
    relative = stored.relative_to(ws.project).as_posix()
    registered = folder / "bindings.json"
    bindings = read(registered) if registered.is_file() else {}
    for sid, detail in matches.items():
        bindings[sid] = {**detail, "sha256":sha, "path":relative}
    write(registered, bindings, immutable=False)
    return {"name":path.name, "sha256":sha, "matched":len(matches),
            "method":"sha256" if all(m["method"] == "sha256" for m in matches.values()) else "source_record_no"}


def source_books(ws, rows, options):
    index = ws.index()
    imports = index["imports"]
    originals = {f["sha256"]: f["path"] for receipt in imports.values() for f in receipt.get("files", [])
                 if f.get("original_workbook")}
    originals.update({r["sha256"]:r["path"] for r in imports.values()
                      if r.get("kind")=="list" and r["path"].lower().endswith(".xlsx")})
    bound_path = ws.project/"inputs/delivery-originals/bindings.json"
    bound = read(bound_path) if bound_path.is_file() else {}
    books, metadata, errors, blobs, parsed = {}, {}, [], {}, {}
    known = {r["source_id"] for r in rows}

    def content(sha, relative):
        if sha not in blobs:
            blob = inside(ws.project, relative).read_bytes()
            if hashlib.sha256(blob).hexdigest() != sha:
                raise ValueError("归档来源文件的 SHA-256 已改变。")
            blobs[sha] = blob
        return blobs[sha]

    def sheet_index(sha, relative, sheet):
        key = (sha, sheet)
        if key not in parsed:
            try:
                parsed[key] = SheetIndex(Path(relative).name, content(sha, relative), sheet)
            except ValueError as exc:
                parsed[key] = exc
        if isinstance(parsed[key], ValueError):
            raise ValueError(str(parsed[key]))
        return parsed[key]

    # Reconcile against every archived import, including rows missing from the current index.
    if len(index["records"]) != len(known):
        errors.append({"problem":"项目索引含重复来源记录号。"})
    expected = set()
    for token, receipt in imports.items():
        try:
            if receipt["kind"] == "list":
                ids = sheet_index(receipt["sha256"], receipt["path"], receipt["sheet"]).by_id
            else:
                manifest = next((f for f in receipt["files"] if Path(f["path"]).name == MANIFEST), None)
                if not manifest or manifest["sha256"] != token:
                    raise ValueError("交接清单回执缺失或指纹不符。")
                lines = content(token, manifest["path"]).decode("utf-8-sig").splitlines()
                ids = [source_key(str(json.loads(line)["locator"]["source_record_no"]).strip())
                       for line in lines if line.strip()]
            expected.update(ids)
        except (KeyError, OSError, ValueError, zipfile.BadZipFile) as exc:
            errors.append({"problem":"无法核对原始入库清单：" + str(exc)})
    for sid in sorted(expected ^ known):
        errors.append({"source_id":sid, "problem":"项目记录与原始入库清单的来源记录号不一致。"})

    for row in rows:
        sid = row["source_id"]
        try:
            receipt = imports[row["import_id"]]
            handoff = receipt["kind"] == "litdesk"
            if handoff:
                original_sha = row.get("source_workbook_sha256")
                binding = bound.get(sid, {})
                sha = binding.get("sha256") or original_sha
                relative = binding.get("path") or originals.get(sha)
                if not relative:
                    raise ValueError("请绑定全量原始 Excel 工作簿。")
                sheet = options.get("sheet") or binding.get("sheet") or row["sheet"]
            else:
                sha, relative = receipt["sha256"], receipt["path"]
                sheet = options.get("sheet") or row["sheet"]
            parsed_sheet = sheet_index(sha, relative, sheet)
            p = parsed_sheet.preview
            if p["sheet"] != sheet:
                raise ValueError("工作表不存在。")
            book = books.setdefault(sha, {"source":relative, "sha256":sha, "name":Path(relative).stem+"_回填.xlsx",
                                          "text":Path(relative).suffix.lower() != ".xlsx", "sheets":{}})
            if sheet not in book["sheets"]:
                headers = ["来源记录号","DOI","是否纳入"] if book["text"] else p["headers"]
                identity = {"source_id":0,"doi":1} if book["text"] else p["columns"]
                col = result_column(headers, options.get("result_col"), identity)
                n = column_index_from_string(col)
                book["sheets"][sheet] = {"header":p["header_row"] or 1, "column":col, "rows":{},
                                         "add_header":n > len(headers) or not headers[n-1]}
            target = book["sheets"][sheet]
            if handoff:
                original = parsed_sheet.handoff_row(row, sha == original_sha and sheet == row["sheet"])
            else:
                original = parsed_sheet.by_id.get(sid)
            if not original:
                raise ValueError("原表中未找到唯一匹配的来源记录。")
            n = original["workbook_row"] + int(book["text"])
            if n in target["rows"]:
                raise ValueError("多篇文献对应同一回填单元格。")
            target["rows"][n] = sid
            metadata[sid] = original
        except (ValueError, KeyError, OSError, zipfile.BadZipFile) as exc:
            errors.append({"source_id":sid, "problem":str(exc) if isinstance(exc,ValueError) else "无法读取原表或入库回执。"})
    return books, metadata, errors


def write_book(ws, plan, rows, output):
    original = inside(ws.project, plan["source"]).read_bytes()
    if hashlib.sha256(original).hexdigest() != plan["sha256"]:
        raise ValueError("原始清单自体检后已变化。")
    if plan["text"]:
        wb = Workbook()
        sheet = wb.active
        sheet.title = "DOI清单"
        spec = plan["sheets"][sheet.title]
        sheet.append(["来源记录号","DOI"])
        sheet[spec["column"]+"1"] = "是否纳入"
        for n,sid in spec["rows"].items():
            sheet.cell(n,1,sid)
            sheet.cell(n,2,rows[sid]["doi"])
            sheet[spec["column"]+str(n)] = rows[sid]["text"]
        wb.save(output)
        wb.close()
        return
    with zipfile.ZipFile(io.BytesIO(original)) as source, zipfile.ZipFile(output,"x") as dest:
        workbook = ET.fromstring(source.read("xl/workbook.xml"))
        links = {n.get("Id"):n.get("Target") for n in ET.fromstring(source.read("xl/_rels/workbook.xml.rels"))}
        changes = {}
        for sheet in workbook.findall(f".//{{{MAIN}}}sheet"):
            spec = plan["sheets"].get(sheet.get("name"))
            if not spec:
                continue
            target = links[sheet.get(f"{{{REL}}}id")]
            member = target.lstrip("/") if target.startswith("/") else posixpath.normpath(posixpath.join("xl",target))
            values = {n:rows[sid]["text"] for n,sid in spec["rows"].items()}
            if spec["add_header"]:
                values[spec["header"]] = "是否纳入"
            changes[member] = (spec["column"], values)
        for member in source.infolist():
            raw = source.read(member)
            if member.filename in changes:
                raw = patch_cells(raw, *changes[member.filename])
            dest.writestr(member, raw)


def patch_cells(raw, col, values):
    """Retain styles, worksheet relationships, namespace prefixes and cached formulas."""
    doc = minidom.parseString(raw)
    column = column_index_from_string(col)
    updated = set()
    for row in doc.getElementsByTagNameNS(MAIN, "row"):
        number = int(row.getAttribute("r"))
        if number not in values:
            continue
        ref = col + str(number)
        def make(name):
            return doc.createElementNS(MAIN, (row.prefix+":" if row.prefix else "")+name)
        cells = [c for c in row.childNodes if c.nodeType==c.ELEMENT_NODE and c.localName=="c"]
        cell = next((c for c in cells if c.getAttribute("r")==ref),None)
        if cell is None:
            cell = make("c")
            cell.setAttribute("r",ref)
            following = next((c for c in cells if column_index_from_string(re.match("[A-Z]+",c.getAttribute("r"))[0])>column),None)
            row.insertBefore(cell,following)
        for child in list(cell.childNodes):
            if child.nodeType==child.ELEMENT_NODE and child.localName in ("f","v","is"):
                cell.removeChild(child)
        cell.setAttribute("t","inlineStr")
        inline, text = make("is"), make("t")
        text.appendChild(doc.createTextNode(values[number]))
        inline.appendChild(text)
        cell.insertBefore(inline,cell.firstChild)
        updated.add(number)
    if updated != set(values):
        raise ValueError("回填单元格对应的原始行已改变。")
    for dim in doc.getElementsByTagNameNS(MAIN,"dimension"):
        x1,y1,x2,y2 = range_boundaries(dim.getAttribute("ref"))
        dim.setAttribute("ref", f"{get_column_letter(min(x1,column))}{y1}:{get_column_letter(max(x2,column))}{y2}")
    return doc.toxml(encoding="utf-8")

