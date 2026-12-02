"""Project-bound review events and projections. The event file is the human decision commit."""
import re
import uuid

from deepseek_screening.common import now, read, write
from . import body_health, external_review, rule_word_parser
from .projects import file_digest

SAFE_ID = re.compile(r"[\w.-]{1,160}")
REQUEST = re.compile(r"[A-Za-z0-9_-]{1,80}")


def current_from_row(row):
    return {"state": row.get("decision_status") or "unreviewed", "exclude_tags": [],
            "note": "", "sync_note": False, "delivery_text": ""}


def undoable(events):
    stack = []
    for event in events:
        if event["action"] == "decide":
            stack.append(event)
        elif stack and event.get("reverted_event", event["previous_event"]) == stack[-1]["event_id"]:
            stack.pop()
    return stack[-1] if stack else None


class ReviewStore:
    def __init__(self, ws):
        from .supplement_store import default_fields, projection_key

        self.ws = ws
        self.version = 0
        self.base_version = None
        self.history = {}
        self.ai = {}
        self.supplement_states = {}
        for path in (ws.project / "supplementary/records").glob("*.json"):
            data = default_fields(read(path))
            self.supplement_states[path.stem] = projection_key(data)
        for path in sorted((ws.project / "screening/decisions").glob("*/[0-9]*_*.json")):
            event = read(path)
            self.history.setdefault(event["source_id"], []).append(event)
        for path in (ws.project / "screening/records").glob("*.json"):
            projection = read(path)
            if projection.get("ai_meta"):
                metadata = projection["ai_meta"]
                if metadata["ai_status"] == "failed" and not metadata.get("failure_kind") and metadata.get("result_path"):
                    archived = ws.project / metadata["result_path"]
                    try:
                        metadata["failure_kind"] = read(archived).get("diagnostics", {}).get("failure_kind", "")
                    except (OSError, ValueError):
                        pass
                self.ai[path.stem] = metadata

    def bases(self):
        stat = self.ws.index_path.stat()
        version = (stat.st_ino, stat.st_mtime_ns, stat.st_size)
        if version != self.base_version:
            rows = self.ws.index()["records"]
            self.by_id = {r["source_id"]: r for r in rows}
            self.hashes = {r["pdf_sha256"] for r in rows if r.get("pdf_sha256")}
            self.base_version = version
        return self.by_id

    def base(self, sid):
        if not isinstance(sid, str) or not SAFE_ID.fullmatch(sid) or sid in (".", ".."):
            raise ValueError("来源记录号无效。")
        row = self.bases().get(sid)
        if row is None:
            raise ValueError("当前项目没有这篇文献。")
        return row

    def project_row(self, row, rules_sha):
        sid = row["source_id"]
        value = dict(row)
        value.pop("body_review_history", None)
        health = body_health.state(row)
        value["ai_eligible"] = health["ai_eligible"]
        value["single_ai_eligible"] = health["single_ai_eligible"]
        value["body_remaining"] = health["remaining"]
        value["body_manual"] = health["manual"]
        value["report_type"] = health["report_type"]
        events = self.history.get(sid)
        if events:
            value["decision_status"] = events[-1]["after"]["state"]
        supp_status, checked_sha, publisher_identity = self.supplement_states.get(sid, ("unchecked", None, None))
        if publisher_identity:
            from .handoff_evidence import identity
            try:
                identity(row,publisher_identity)
            except ValueError:
                supp_status = "unchecked"
        if checked_sha is not None and checked_sha != value.get("pdf_sha256", ""):
            if publisher_identity:
                from .supplement_store import dossier, workflow_state
                supp_status = workflow_state(dossier(self.ws,sid))[0]
            else:
                supp_status = "unchecked"
        value["supp_status"] = "skipped_excluded" if value.get("decision_status") == "exclude" else supp_status
        ai = self.ai.get(sid)
        if ai:
            value.update(ai_status=ai["ai_status"], ai_rules_sha256=ai["rules_sha256"], ai_pdf_sha256=ai["pdf_sha256"],
                         ai_source=ai.get("origin", ""), ai_failure_kind=ai.get("failure_kind", ""))
        if ai and "reviewed_issues" in ai:
            value["external_reviewed_issues"] = ai["reviewed_issues"]
        if value.get("ai_status", "unscreened") != "unscreened":
            value["ai_needs_review"] = (value.get("ai_rules_sha256") != rules_sha or
                                        value.get("ai_pdf_sha256") != value.get("pdf_sha256"))
        value["external_review_eligible"] = external_review.eligible(value)
        return value

    def rows(self):
        with self.ws.lock:
            sha = self.ws.info()["rules_sha256"]
            return [self.project_row(r, sha) for r in self.bases().values()]

    def rules(self):
        sha = self.ws.info()["rules_sha256"]
        if getattr(self, "rules_cache", {}).get("sha256") != sha:
            self.rules_cache = rule_word_parser.active(self.ws)
        return self.rules_cache

    def detail(self, sid):
        with self.ws.lock:
            rules = self.rules()
            base = self.base(sid)
            row = self.project_row(base, rules["sha256"])
            history = self.history.get(sid, [])
            ai = self.ai.get(sid, {})
            result = read(self.ws.project / ai["result_path"]) if ai.get("result_path") else {}
            diagnosis = body_health.diagnosis(self.ws, base)
            attachments = self.ws.project / "supplementary/records" / (sid + ".json")
            return {"record": row, "rules_sha256": rules["sha256"], "rules": rules["pack"]["rules"],
                    "page_count": diagnosis.get("page_count") or 0, "diagnosis": diagnosis,
                    "body_health": body_health.presentation(base, diagnosis),
                    "attachments": read(attachments).get("files", []) if attachments.is_file() else [],
                    "ai": result, "ai_meta": ai, "history": list(reversed(history)),
                    "current": history[-1]["after"] if history else current_from_row(row),
                    "revision": history[-1]["event_id"] if history else "",
                    "undo_event_id":(undoable(history) or {}).get("event_id", "")}

    def undo_target(self):
        with self.ws.lock:
            candidates = (e for events in self.history.values() if (e := undoable(events)))
            event = max(candidates, key=lambda e:e["created_at"], default=None)
            if not event:
                return {}
            sid = event["source_id"]
            return {"sid":sid, "id":event["event_id"], "revision":self.history[sid][-1]["event_id"]}

    def decision(self, sid, data, *, undo=False):
        with self.ws.lock:
            row = self.base(sid)
            if self.ws.busy or not (self.ws.project / "project.json").is_file():
                raise ValueError("项目正在更新，请刷新后再保存。")
            events = self.history.get(sid, [])
            request = data.get("request_id", uuid.uuid4().hex)
            if not isinstance(request, str) or not REQUEST.fullmatch(request):
                raise ValueError("裁决请求编号无效。")
            duplicate = next((e for e in events if e["request_id"] == request), None)
            if duplicate:
                return duplicate
            previous = events[-1] if events else {}
            before = previous.get("after") or current_from_row(row)
            revision = previous.get("event_id", "")
            if data.get("revision", revision) != revision:
                raise ValueError("该篇已有新裁决，请刷新后再保存。")
            rules = self.rules()
            pdf_sha = row.get("pdf_sha256", "")
            if data.get("pdf_sha256", pdf_sha) != pdf_sha or data.get("rules_sha256", rules["sha256"]) != rules["sha256"]:
                raise ValueError("正文或规则已更改，请重新核对。")
            if undo:
                target = undoable(events)
                if not target or data.get("event_id", target["event_id"]) != target["event_id"]:
                    raise ValueError("仅可撤销这篇最近一条有效裁决。")
                after = target["before"]
            else:
                state, tags, note, sync = (data.get("state"), data.get("exclude_tags", []),
                                           data.get("note", ""), data.get("sync_note", False))
                labels = {r["rule_id"]: r["label"] for r in rules["pack"]["rules"]}
                if state not in ("include", "exclude", "pending") or not isinstance(tags, list):
                    raise ValueError("请选择有效的裁决。")
                if any(not isinstance(t, str) or t not in labels for t in tags) or len(tags) != len(set(tags)):
                    raise ValueError("排除标签无效。")
                if (state == "exclude") != bool(tags):
                    raise ValueError("排除裁决须选取原因标签。")
                if not isinstance(note, str) or len(note) > 500 or any(ord(c) < 32 for c in note) or type(sync) is not bool:
                    raise ValueError("请使用最多 500 字的单行备注。")
                delivery = {"include":"是", "pending":"待核实", "exclude":"否：" + "；".join(labels[t] for t in tags)}[state]
                after = {"state":state, "exclude_tags":tags, "note":note.strip(), "sync_note":sync, "delivery_text":delivery}
            event = {"event_id":uuid.uuid4().hex, "request_id":request, "source_id":sid, "project_id":self.ws.project_id,
                     "created_at":now(), "action":"undo" if undo else "decide", "previous_event":revision,
                     "before":before, "after":after, "pdf_sha256":pdf_sha, "rules_sha256":rules["sha256"],
                     "ai_result":self.ai.get(sid, {}).get("result_path", "")}
            if undo:
                event["reverted_event"] = target["event_id"]
            path = self.ws.project / "screening/decisions" / sid / f"{len(events)+1:08}_{event['event_id']}.json"
            write(path, event, immutable=False)  # Unique append-only filename, atomically visible on restart.
            self.history.setdefault(sid, []).append(event)
            self.version += 1
            return event

    def publish_ai(self, sid, metadata, result):
        with self.ws.lock:
            self.base(sid)
            folder = self.ws.project / "screening/records" / sid
            archive = folder / (uuid.uuid4().hex + ".json")
            write(archive, {**result, "source_id":sid, "pdf_sha256":metadata["pdf_sha256"],
                            "rules_sha256":metadata["rules_sha256"], "model":metadata["model"]}, immutable=False)
            current = {**metadata, "result_path":archive.relative_to(self.ws.project).as_posix(), "result_sha256":file_digest(archive)}
            if current["ai_status"] in ("include","exclude","pending"):
                write(folder/"versions"/(current["version"]+".json"),current,immutable=False)
            self.activate_ai(sid,current)

    def activate_ai(self, sid, metadata):
        row = self.base(sid)
        path = self.ws.project / "screening/records" / (sid+".json")
        write(path, {"source_id":sid, "pdf_sha256":row.get("pdf_sha256"), "check_id":row.get("check_id"),
                     "ai_meta":metadata}, immutable=False)
        self.ai[sid] = metadata
        self.version += 1

    def reuse_ai(self, row, fingerprint, rules_sha):
        sid = row["source_id"]
        current = self.ai.get(sid)
        if not current:
            return False
        if (current.get("origin") == "external_multimodal" and current["rules_sha256"] == rules_sha
                and current["pdf_sha256"] == row.get("pdf_sha256")):
            return True
        if current.get("version") == fingerprint:
            # Failed attempts are left for the explicit retry flow.
            return True
        folder = self.ws.project / "screening/records" / sid
        index = folder / "versions" / (fingerprint+".json")
        if not index.is_file():
            return False
        saved = read(index)
        archive = (self.ws.project / saved["result_path"]).resolve()
        if (archive.parent != folder or saved.get("version") != fingerprint or saved.get("rules_sha256") != rules_sha
                or saved.get("pdf_sha256") != row.get("pdf_sha256") or not archive.is_file()
                or file_digest(archive) != saved.get("result_sha256")):
            return False
        self.activate_ai(sid,saved)
        return True
