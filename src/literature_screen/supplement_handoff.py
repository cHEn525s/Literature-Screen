"""Preview, replay and atomically accept an offline supplement handoff."""
import hashlib
import json
import re
import stat
import tempfile
import uuid
import zipfile
from collections import Counter
from datetime import datetime
from pathlib import Path, PureWindowsPath
from types import SimpleNamespace
from xml.etree.ElementTree import ParseError as ETParseError

from jsonschema import Draft202012Validator, FormatChecker
from pypdf.errors import PdfReadError

from deepseek_screening.common import digest, now, read, write
from . import handoff_evidence as proof
from . import supplement_store as store
from .litdesk_importer import put_object
from .adjudication import SAFE_ID
from .projects import ProjectWorkspace, RESOURCES, file_digest

SCHEMA = json.loads((RESOURCES / "handoff-v1.schema.json").read_text("utf-8"))
VALIDATORS = {key: Draft202012Validator({"$ref":"#/$defs/"+key, "$defs":SCHEMA["$defs"]},
                                       format_checker=FormatChecker()) for key in ("row","manifest")}
POLICY = "supplement-handoff-v1.0"
RESULTS = "逐条结果.jsonl"


def checked_json(raw, kind):
    value = proof.unique_json(raw.decode("utf-8"))
    error = next(VALIDATORS[kind].iter_errors(value), None)
    if error:
        raise ValueError(f"{kind} 字段不符合 Schema（{error.json_path} · {error.validator}）。")
    return value


def safe_name(name):
    p = PureWindowsPath(name)
    proof.require(name and len(name) <= 200 and name not in (".","..") and p.name == name and
                  not p.is_reserved() and not re.search(r'[<>:"/\\|?*\x00-\x1f]|[ .]$',name), "文件名不安全。")


def pack_file(root, *parts):
    path = root
    for part in parts:
        path = path / part
        st = path.lstat()
        proof.require(not path.is_symlink() and not getattr(st, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT,
                      "交接目录不得使用链接。")
    proof.require(path.is_file() and path.resolve().is_relative_to(root), "交接文件越界或缺失。")
    return path


def assets(root, stage, row):
    evidence, objects = {}, {}
    for kind, items, mapping in (("objects", row["files"], objects),
                                 ("evidence", [a for p in row["probes"] for a in p.get("evidence", [])], evidence)):
        for item in items:
            sha = item["sha256"]
            path = pack_file(root, kind, sha)
            proof.require(path.stat().st_size == item["bytes"] <= store.MAX_FILE, "交接文件大小不符。")
            if sha not in mapping:
                mapping[sha] = put_object(path,stage / kind,expected=sha,suffix="")
    return evidence, objects


def unique(items, key):
    indexed = {item[key]: item for item in items}
    proof.require(len(indexed) == len(items), "行内标识重复。")
    return indexed


def validate_row(ws, row, base, root, stage, titles):
    proof.identity(base,row["identity"])
    if not any(base.get(k) and row["identity"].get(k) for k in ("doi","pmid","pmcid")):
        proof.require(titles[proof.norm("title",row["identity"].get("title"))] == 1, "题名对应多个来源。")
    probes = unique(row["probes"],"id")
    refs = unique(row["references"],"id")
    files = unique(row["files"],"sha256")
    evidence, objects = assets(root,stage,row)
    verified = {}
    for pid, p in probes.items():
        # Parse timestamps even on minimal deployments without optional format checkers.
        proof.require(datetime.fromisoformat(p["checked_at"]).utcoffset() is not None, "探针时间缺少时区。")
        linked = {k for k,v in files.items() if pid in v["probe_ids"]}
        verified[pid] = proof.verify(ws, base, p, evidence, linked, probes, stage/"cache")
        if p["outcome"] == "found" or verified[pid].get("flag") == "Y":
            if p["channel"] == "repository":
                proof.require(any(pid in r["probe_ids"] for r in refs.values()) or linked,
                              "仓储阳性须关联具体引用或文件。")
            else:
                proof.require(row["channels"].get(p["channel"],{}).get("state") == "found",
                              "行内已有阳性证据，请在对应渠道登记 found。")
        if "matched" in p["facts"] and (p["facts"].get("identity_basis") == "title" or
                not any(base.get(k) and p["facts"]["matched"].get(k) for k in ("pmid","doi","pmcid"))):
            proof.require(titles[proof.norm("title",p["facts"]["matched"].get("title"))] == 1, "探针题名不唯一。")
    for channel, claim in row["channels"].items():
        proof.require(set(claim["probe_ids"]) <= probes.keys() and any(
            probes[i]["channel"] == channel and probes[i]["outcome"] == claim["state"] for i in claim["probe_ids"]),
            "渠道状态缺少同渠道证据。")
        if claim["state"] == "miss":
            proof.require(not any(p["channel"] == channel and (p["outcome"] == "found" or p["facts"].get("has_suppl_flag") == "Y")
                                  for p in probes.values()), "阴性结论与同行阳性证据冲突。")
    for r in refs.values():
        for k in ("url","page","package"):
            if r.get(k):
                proof.public_url(r[k])
        proof.require(set(r["probe_ids"]) <= probes.keys() and any(
            probes[i]["channel"] == r["channel"] and probes[i]["outcome"] == "found" for i in r["probe_ids"]),
            "附件引用没有所属渠道的阳性证据。")
        remote = [probes[i] for i in r["probe_ids"] if probes[i]["outcome"] == "found" and probes[i]["channel"] == r["channel"]]
        if r["channel"] != "body":
            proof.require(any(p["facts"]["locator"] in {r.get("url"),r.get("name"),r.get("label")} or
                              r.get("url") in verified[p["id"]].get("links",[]) for p in remote),
                          "引用与证据中的附件定位不符。")
        if r["channel"] == "body" and r.get("url"):
            proof.require(any(r["url"] == probes[i]["facts"].get("quote") or
                              r["url"] in probes[i]["facts"].get("quote","") for i in r["probe_ids"]),
                          "正文引用 URL 无法在引文或注释中定位。")
    for f in files.values():
        safe_name(f["name"])
        proof.require(set(f["probe_ids"]) <= probes.keys() and any(probes[i]["outcome"] == "found" for i in f["probe_ids"]),
                      "文件缺少文章来源证据。")
        for binding in f["bindings"]:
            proof.require(binding["ref_id"] in refs, "文件绑定的引用不存在。")
        if not any(verified[i].get("file_sha256") == f["sha256"] for i in f["probe_ids"]):
            proof.require(any(set(f["probe_ids"]) & set(refs[b["ref_id"]]["probe_ids"]) for b in f["bindings"]),
                          "原件缺少与取得来源相连的引用绑定。")
        for pid in f["probe_ids"]:
            if verified[pid].get("file_sha256"):
                proof.require(verified[pid]["file_sha256"] == f["sha256"], "下载指纹与文件不符。")
    if row.get("pmcid"):
        proof.require(any(v.get("pmcid") == row["pmcid"] for v in verified.values()), "PMCID 缺少核验依据。")
    if row.get("publisher_url"):
        proof.publisher_site(base,row["publisher_url"])
        proof.require(any(v.get("publisher_url") == row["publisher_url"] for v in verified.values()), "出版社入口缺少核验依据。")
    return probes, objects


def build_row(shadow, ws, base, row, package, prior, probes, objects):
    sid = base["source_id"]
    data = store.dossier(ws,sid)
    keys = {}
    known = {r["key"]:r for r in data["references"]}
    for r in row["references"]:
        key = digest([r["channel"],r["name"],r.get("url","")])[:24]
        keys[r["id"]] = key
        entry = {k:r[k] for k in ("channel","name","page","label","url","package") if k in r}
        known[key] = {**known.get(key,{}),**entry,"key":key}
    data["references"] = list(known.values())
    for key, claim in row["channels"].items():
        state = claim["state"]
        p = next(probes[i] for i in claim["probe_ids"] if probes[i]["channel"] == key and probes[i]["outcome"] == state)
        observation = {"state":state,"detail":p.get("detail") or f"外部核验 · {p['method']} · {state}",
                       "handoff_package":package,"probe_ids":claim["probe_ids"]}
        if key == "body":
            observation.update(pdf_sha256=base.get("pdf_sha256",""))
            if p["facts"].get("page"):
                observation.update(page=p["facts"]["page"],detail=p["facts"]["quote"])
        if key == "epmc" and p["method"] == "epmc_metadata" and state != "unknown":
            observation.update(metadata_status="matched",has_suppl_flag=p["facts"].get("has_suppl_flag",""))
        if key == "publisher" and state == "miss":
            observation.update(verified_empty=True, article_identity=row["identity"])
        old = data["channels"][key]
        if old["state"] == "found" and state == "miss":
            data.setdefault("handoff_conflicts",[]).append({"channel":key,"package":package,"probe":p["id"]})
        if old["state"] in ("unchecked","unknown") or state == "found" or (old["state"] == state == "miss"):
            data["channels"][key] = observation
    for key in ("pmcid","publisher_url"):
        if row.get(key):
            proof.require(key != "pmcid" or not data.get(key) or data[key] == row[key], "既有 PMCID 冲突。")
            data[key] = row[key]
    if data.get("probes"):
        data.setdefault("probe_history",[]).append({"checked_at":data.get("checked_at"),"probes":data["probes"]})
    data["checked_at"] = now()
    data["probes"] = [{**p, "stage":{"epmc_metadata":"metadata","epmc_xml":"xml"}.get(p["method"],p["channel"]),
                       "name":p["method"],"status":p["outcome"],"url":p.get("route",{}).get("final_url",""),
                       "package_id":package, "http_status":p.get("route",{}).get("http_status"),
                       "has_suppl_flag":p["facts"].get("has_suppl_flag","")} for p in probes.values()]
    store.save(shadow,data)
    unsupported = []
    for f in row["files"]:
        origin = "外部交接 " + package
        result = store.receive(shadow,sid,objects[f["sha256"]],origin,name=f["name"],auto_match=False)
        unsupported.extend(result["unsupported"])
        data = store.dossier(shadow,sid)
        members = {}
        archive = next((a for a in data["archives"] if a["sha256"] == f["sha256"]),None)
        for item in data["files"]:
            for prov in item.get("provenance",[]):
                if prov["origin"] == origin and prov.get("archive") == f["sha256"]:
                    members[prov["member"]] = item["sha256"]
        for b in f["bindings"]:
            if "member" in b:
                proof.require(members.get(b["member"]) == b["member_sha256"], "ZIP 成员名称或指纹不符。")
                hashes = [b["member_sha256"]]
            else:
                hashes = archive["members"] if archive else [f["sha256"]]
            k = keys[b["ref_id"]]
            for item in data["files"]:
                if item["sha256"] in hashes:
                    for origin_info in list(item.get("provenance",[])):
                        if (origin_info["origin"] == origin and origin_info.get("reference") is None
                                and origin_info.get("archive","") == (f["sha256"] if archive else "")):
                            bound_origin = {**origin_info,"reference":k}
                            if bound_origin not in item["provenance"]:
                                item["provenance"].append(bound_origin)
            old = data["resolutions"].get(k,{}).get("hashes",[])
            data["resolutions"][k] = {"hashes":list(dict.fromkeys(old + hashes))}
        store.save(shadow,data)
    # Unique untargeted filenames may resolve a reference added after its file.
    counts = Counter(r["name"].casefold() for r in known.values())
    bound = {h for res in data["resolutions"].values() for h in res.get("hashes",[])}
    for k, r in known.items():
        name = r["name"].casefold()
        candidates = [f["sha256"] for f in data["files"] if f["filename"].casefold() == name and f["sha256"] not in bound]
        if counts[name] == 1 and len(candidates) == 1 and not data["resolutions"].get(k,{}).get("hashes"):
            data["resolutions"][k] = {"hashes":candidates}
    store.save(shadow,data)
    pending = sum(f["classification"] not in ("results","mixed","non_result") for f in data["files"])
    return {"pending_classifications":pending,
            "delivery_impact":{"records":"unchanged","bodies":"unchanged","attachments_pending":pending,
                               "include_open_gaps":sum(not g.get("reason") for g in store.missing(data)) if base["decision_status"]=="include" else 0},
            "before":prior["status"],"after":data["status"],"added_files":len(data["files"])-prior["files"],
            "gaps":len(store.missing(data)),"unsupported":unsupported,"reference_keys":keys,
            "prior_resolutions":prior["resolutions"],"resolutions":data["resolutions"]}


def restore(project):
    """Rollback an interrupted uncommitted group before opening any dossiers."""
    journal = project/"supplementary/handoff-transaction.json"
    if not journal.is_file():
        return
    txn = read(journal)
    safe_name(txn["id"])
    safe_name(txn["package"])
    receipt = project/"supplementary/imports"/txn["package"]/"receipts"/(txn["id"]+".json")
    if not receipt.is_file():
        for name in txn.get("new_manifests",[]):
            if name in ("manifest.json",RESULTS):
                (receipt.parent.parent/name).unlink(missing_ok=True)
        for sid, original in txn["before"].items():
            proof.require(SAFE_ID.fullmatch(sid) and sid not in (".",".."), "事务中的来源无效。")
            target = project/"supplementary/records"/(sid+".json")
            if original is None:
                target.unlink(missing_ok=True)
            else:
                write(target,original,immutable=False)
    journal.unlink()


def receipts(folder):
    done = {}
    for path in sorted((folder/"receipts").glob("*.json")):
        done.update(read(path)["rows"])
    return done


def transact(ws, request, confirm=False):
    raw_root = Path(request.get("folder_path",""))
    proof.require(raw_root.is_absolute() and raw_root.is_dir(), "请选择交接目录。")
    root = raw_root.resolve()
    proof.require(root == raw_root and not root.is_relative_to(ws.project) and not ws.project.is_relative_to(root),
                  "交接目录应独立于项目且不能使用链接。")
    with ws.lock, tempfile.TemporaryDirectory() as tmp:
        stage = Path(tmp)
        header = pack_file(root,"manifest.json").read_bytes()
        manifest = checked_json(header,"manifest")
        datetime_value = datetime.fromisoformat(manifest["created_at"])
        proof.require(datetime_value.utcoffset() is not None, "包头时间缺少时区。")
        package = manifest["package_id"]
        safe_name(package)
        proof.require(manifest["project_id"] == ws.project_id,"交接包属于不同项目。")
        content = pack_file(root,RESULTS).read_bytes()
        proof.require(hashlib.sha256(content).hexdigest() == manifest["results_sha256"] and content.endswith(b"\n")
                      and b"\r" not in content, "JSONL 指纹或 LF 格式不符。")
        lines = content[:-1].split(b"\n")
        rows = [checked_json(line,"row") for line in lines]
        # The archived manifest includes all rows even when a subset is confirmed.
        for row in rows:
            for fields in [row,*row["references"],*(p.get("route",{}) for p in row["probes"])]:
                for key in ("request_url","final_url","publisher_url","url","page","package"):
                    if fields.get(key):
                        proof.public_url(fields[key])
        proof.require(len(unique(rows,"source_id")) == manifest["record_count"], "清单行数不符。")
        folder = ws.project/"supplementary/imports"/package
        archive = folder/"manifest.json"
        if archive.exists():
            proof.require(archive.read_bytes() == header, "同一交接包编号已用于其他内容。")
        if confirm and request.get("confirmed") is True:
            for path in (folder/"receipts").glob("*.json"):
                old = read(path)
                if (old["token"] == request.get("token") and old.get("selection") == request.get("source_ids")
                        and old.get("include_pending") == (request.get("include_pending") is True)):
                    return {"package_id":package,"receipt_id":old["id"],"token":old["token"],
                            "rows":[{**v,"state":"unchanged"} for v in old["rows"].values()],
                            "counts":{"unchanged":len(old["rows"])}}
        done = receipts(folder)
        shadow = ProjectWorkspace(stage/"project",ws.project_id)
        shadow.__dict__["review"] = SimpleNamespace(base=ws.review.base,supplement_states={})
        shadow.info = ws.info
        all_rows = ws.records()
        titles = Counter(proof.norm("title",r.get("title")) for r in all_rows)
        by_sid = {r["source_id"]:r for r in all_rows}
        ids = request.get("source_ids")
        proof.require(ids is None or (isinstance(ids,list) and all(isinstance(s,str) for s in ids)
                      and len(ids) == len(set(ids)) and set(ids) <= {r["source_id"] for r in rows}), "所选来源无效。")
        report, baseline, accepted = [], [], {}
        added_names = {}
        for row, line in zip(rows, lines):
            sid = row["source_id"]
            if ids is not None and sid not in ids:
                continue
            sha = hashlib.sha256(line).hexdigest()
            item = {"source_id":sid,"row_digest":sha}
            report.append(item)
            try:
                base = by_sid.get(sid)
                proof.require(base is not None, "项目中不存在此来源。")
                if done.get(sid,{}).get("row_digest") == sha:
                    item["state"] = "unchanged"
                    continue
                eligible = base["decision_status"] == "include" or (
                    manifest["scope"] == "include+pending" and request.get("include_pending") is True
                    and base["decision_status"] == "pending")
                if not eligible:
                    item["state"] = "deferred"
                    continue
                path = ws.project/"supplementary/records"/(sid+".json")
                original = read(path) if path.is_file() else None
                events = ws.review.history.get(sid) or [{}]
                baseline.append([sid,base,events[-1].get("event_id"),original])
                probes, objects = validate_row(ws,row,base,root,stage,titles)
                current = store.dossier(ws,sid)
                prior = {"status":store.workflow_state(current)[0],"files":len(current["files"]),
                         "resolutions":current["resolutions"]}
                for old_file in current["files"]:
                    if old_file["sha256"] in objects:
                        local = ws.project/old_file["path"]
                        proof.require(local.is_file() and file_digest(local) == old_file["sha256"],"已登记对象指纹不符。")
                        put_object(local,shadow.directory("supplementary/objects"),expected=old_file["sha256"],suffix=local.suffix)
                changes = build_row(shadow,ws,base,row,package,prior,probes,objects)
                if not confirm:
                    existing_shas = {f["sha256"] for f in current["files"]}
                    added_names[sid] = [f["filename"] for f in store.dossier(shadow,sid)["files"]
                                        if f["sha256"] not in existing_shas]
                item.update(state="ready",**changes)
                accepted[sid] = original
            except (ValueError,KeyError,TypeError,IndexError,AttributeError,OSError,ETParseError,zipfile.BadZipFile,PdfReadError) as exc:
                item.update(state="invalid",detail=str(exc) if type(exc) is ValueError else "证据结构或文件无效。")
        token = digest([POLICY,hashlib.sha256(header).hexdigest(),manifest["results_sha256"],ws.info()["rules_sha256"],
                        ids,request.get("include_pending") is True,baseline,report])
        result = {"package_id":package,"scope":manifest["scope"],"rows":report,"token":token,
                  "counts":dict(Counter(it["state"] for it in report))}
        if not confirm:
            # Display data stays outside the transaction token and stored receipts.
            by_id = {row["source_id"]: row for row in rows}
            result["rows"] = [{**item, "title": by_sid.get(item["source_id"], {}).get("title", ""),
                               "added_filenames": added_names.get(item["source_id"], []),
                               "filenames": [f["name"] for f in by_id[item["source_id"]]["files"]]}
                              for item in report]
            return result
        proof.require(request.get("confirmed") is True and request.get("token") == token, "资料已变更或未经确认，请重新预览。")
        proof.require(not any(it["state"] == "invalid" for it in report),"所选范围有无效行，请修正或重新选择并预览。")
        if not accepted:
            return result
        # Only verified content-addressed assets become visible before the receipt.
        dst = ws.directory("supplementary/objects")
        object_paths = {}
        for path in (shadow.project/"supplementary/objects").glob("*"):
            existing = next(dst.glob(path.stem+".*"),None)
            obj = put_object(path,dst,expected=path.stem,suffix=existing.suffix if existing else path.suffix)
            object_paths[path.stem] = obj.relative_to(ws.project).as_posix()
        for path in (stage/"evidence").glob("*"):
            put_object(path,folder/"evidence",expected=path.name,suffix="")
        folder.mkdir(parents=True,exist_ok=True)
        tid = uuid.uuid4().hex
        journal = ws.project/"supplementary/handoff-transaction.json"
        write(journal,{"package":package,"id":tid,"before":accepted,
                       "new_manifests":[n for n in ("manifest.json",RESULTS) if not (folder/n).exists()]},immutable=False)
        try:
            for name, raw in (("manifest.json",header),(RESULTS,content)):
                persist_bytes(folder/name,raw)
            for sid in accepted:
                data = store.dossier(shadow,sid)
                for entry in data["files"] + data["archives"]:
                    if entry["sha256"] in object_paths:
                        entry["path"] = object_paths[entry["sha256"]]
                store.save(ws,data)
            receipt = {"project_id":ws.project_id,"package_id":package,"id":tid,"confirmed_at":now(),"token":token,
                       "selection":ids,"include_pending":request.get("include_pending") is True,
                       "rows":{it["source_id"]:it for it in report if it["state"] == "ready"}}
            write(folder/"receipts"/(tid+".json"),receipt,immutable=False)
        finally:
            restore(ws.project)
            for sid in accepted:
                data = store.dossier(ws,sid)
                ws.review.supplement_states[sid] = store.projection_key(data)
            ws.supp_version += 1
        result["receipt_id"] = tid
        return result


def persist_bytes(path, raw):
    from deepseek_screening.project_rules import atomic_bytes
    if path.is_file():
        proof.require(path.read_bytes() == raw,"已归档清单与本包不符。")
    else:
        atomic_bytes(path,raw)
