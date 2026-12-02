"""Project-scoped supplement review, exports and background receipts."""
import json
import threading
import uuid
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path

from deepseek_screening.common import now, read, write
from deepseek_screening.download_adapters import ScanSciSupplementarySession
from deepseek_screening.state_store import StateStore
from . import supplement_acquisition as acquisition, supplement_ai as ai
from .supplement_preview import verified_attachment_path
from .supplement_store import (FILTERS, IGNORED_GAP, QUEUE_BUCKETS, REASONS, apply_file_review, classify_file,
                               dossier, eligible, high_confidence, mark_missing, missing, projection, receive,
                               save, selected_rows)


def file_details(ws, row):
    files = []
    for item in row["files"]:
        path = (ws.project / item["path"]).resolve()
        size = None
        if path.is_relative_to(ws.project.resolve()):
            try:
                size = path.stat().st_size
            except OSError:
                pass
        files.append({**item, "size": size, "high_confidence": high_confidence(item),
                      "reference_label": row["reference_labels"].get(item["sha256"], "")})
    return {**row, "files": files}


class SupplementCenter:
    def __init__(self, ws, transport, requests):
        self.ws, self.transport = ws, transport
        self.requests = requests
        self.path = ws.project / "supplementary/task.json"
        self.job = read(self.path) if self.path.is_file() else {}
        self.stop_detection = threading.Event()
        self.stop_classification = threading.Event()
        self.extraction_lock = threading.Lock()
        self.session = self.session_path = None
        if self.job.get("state") in ("running", "pausing"):
            if self.job["kind"] == "classify":
                with closing(StateStore(ws.project / "ledger.sqlite3")) as store:
                    store.recover(self.job["id"])
                    self.usage(store)
            self.update(state="stopped", reason="interrupted")

    def update(self, **changes):
        with self.ws.lock:
            self.job.update(changes)
            write(self.path, self.job, immutable=False)

    def status(self):
        with self.ws.lock:
            return dict(self.job)

    def pause_detection(self, expected_id):
        with self.ws.lock:
            if self.job.get("id") != expected_id or self.job.get("kind") != "detect":
                raise ValueError("附件核查任务已变化，请刷新后再试。")
            if self.ws.supp_running and self.job.get("state") == "running":
                self.stop_detection.set()
                self.update(state="pausing")
            return self.status()

    def usage(self, store):
        usage = store.usage(self.job["id"])
        self.update(requests=usage["requests"], spent=usage["confirmed_micro_cny"],
                    reserved_unknown=usage["reserved_or_unknown_micro_cny"])

    def pause_classification(self, expected_id):
        with self.ws.lock:
            if self.job.get("id") != expected_id or self.job.get("kind") != "classify":
                raise ValueError("附件判读任务已变化，请刷新后再试。")
            if self.ws.supp_running and self.job.get("state") == "running":
                self.stop_classification.set()
                self.update(state="pausing")
                self.requests.wake()
            return self.status()

    def halt_classification(self, reason):
        with self.ws.lock:
            if not self.classification_stop_reason or reason == "cost_overrun":
                self.classification_stop_reason = reason
            self.stop_classification.set()
        self.requests.wake()

    def missing_queue(self, query):
        fields = ("source_id", "doi", "pmid", "pmcid", "title")
        result = []
        with self.ws.lock:
            for record in selected_rows(self.ws, query):
                item = projection(self.ws, record, dossier(self.ws, record["source_id"]))
                if item["bucket"] in ("unchecked", "incomplete"):
                    result.append({key: item[key] or "" for key in fields})
        return (json.dumps(result, ensure_ascii=False, indent=2) + "\n").encode("utf-8")

    def list(self, query, scansci_path):
        with self.ws.lock:
            items = [projection(self.ws, r, dossier(self.ws, r["source_id"])) for r in selected_rows(self.ws, query)]
            counts = {s: sum(s in it["states"] for it in items) for s in FILTERS}
            counts.update(all=len(items), files=sum(it["pending_files"] for it in items))
            bucket = query.get("filter", "all")
            if bucket not in ("all", *FILTERS):
                raise ValueError("未知附件筛选条件。")
            rows = [it for it in items if bucket == "all" or bucket in it["states"]]
            bucket_counts = {key: sum(it["bucket"] == key for it in items) for key in QUEUE_BUCKETS}
            queue = query.get("bucket", "all")
            if queue not in ("all", *QUEUE_BUCKETS):
                raise ValueError("未知文献分类。")
            if "bucket" in query:
                rows = [it for it in items if queue == "all" or it["bucket"] == queue]
            if query.get("lane") == "manual" and queue == "incomplete":
                rows = [it for it in rows if "detected" not in it["states"]]
            auto_count = sum(it["bucket"] == "incomplete" and "detected" in it["states"] for it in items)
            files = [f for row in items for f in row["files"]]
            progress = {"received": sum(bool(it["files"]) for it in items), "total_files": len(files),
                        "pending_review": sum(it["review_count"] for it in items),
                        "kept": sum(f.get("classification_origin") == "manual"
                                    and f["classification"] in ("results", "mixed") for f in files),
                        "pending_ai": sum(f["classification"] == "pending" for f in files)}
            focus = None
            after = query.get("next_review_after")
            if after:
                start = next((i + 1 for i, it in enumerate(items) if it["source_id"] == after), 0)
                following = items[start:] + items[:start]
                focus = next((it for it in following if it["bucket"] == "review" and it["source_id"] != after), None)
                if focus and focus not in rows:
                    queue = "review"
                    rows = [it for it in items if it["bucket"] == queue]
            limit = max(1, min(100, int(query.get("limit", 40))))
            offset = min(max(0, int(query.get("offset", 0))), max(0, (len(rows)-1)//limit*limit))
            anchor = (focus or {}).get("source_id") or query.get("anchor")
            if anchor:
                offset = next((i // limit * limit for i, it in enumerate(rows)
                               if it["source_id"] == anchor), offset)
            return {"bucket_counts": bucket_counts, "auto_count": auto_count,
                    "progress": progress, "bucket": queue,
                    "review_files": sum(it["pending_files"] for it in items if it["bucket"] == "review"), "focus_id": focus["source_id"] if focus else None,
                    "rows": [file_details(self.ws, row) for row in rows[offset:offset+limit]],
                    "count": len(rows), "counts": counts, "offset": offset,
                    "job": self.status(), "reasons": REASONS, "scansci": bool(scansci_path and Path(scansci_path).is_file())}

    def configure_session(self, path):
        if path != self.session_path:
            if self.session:
                self.session.close()
            self.session = ScanSciSupplementarySession({"command": path}) if path and Path(path).is_file() else None
            self.session_path = path
        return self.session

    def start(self, kind, body, settings, connection=None):
        ws = self.ws
        with ws.lock:
            if (ws.busy or ws.supp_running or (ws.ai_running and kind != "classify")
                    or not (ws.project / "project.json").is_file()):
                raise ValueError("项目任务正在运行或项目已关闭。")
            rows = selected_rows(ws, body)
            if body.get("queue_scope") is True:
                targets = []
                for row in rows:
                    projected = projection(ws, row, dossier(ws, row["source_id"]))
                    if ((kind == "detect" and projected["bucket"] == "unchecked")
                            or (kind == "fetch" and "detected" in projected["states"])):
                        targets.append(row)
                rows = targets
            if kind == "fetch" and body.get("source_ids") is None:
                rows = [r for r in rows if any(not g.get("reason") for g in missing(dossier(ws, r["source_id"])))]
            scope_pending = body.get("include_pending", True) in (True, "true", "1")
            job = {"kind": kind, "state": "running", "done": 0, "failed": 0, "skipped": 0, "created_at": now()}
            if kind == "classify":
                rid, snapshot, targets = ai.plan(ws, rows, body, connection[0])
                job.update(id=rid, total=len(targets), limit=snapshot["max_files"], budget=snapshot["budget_micro_cny"])
                concurrency = connection[0]["request_concurrency"]
                job["concurrency"] = concurrency
                args = (targets, snapshot, connection, scope_pending, concurrency)
                worker = self.classify
            else:
                job.update(id=uuid.uuid4().hex, total=len(rows))
                args = (kind, rows, settings.get("scansci_path", ""), scope_pending)
                worker = self.acquire
            self.stop_detection.clear()
            self.stop_classification.clear()
            self.classification_stop_reason = ""
            self.job = job
            self.update()
            ws.supp_running = True
            ws.supp_classifying = kind == "classify"

            def work():
                try:
                    reason = worker(*args)
                except Exception:
                    reason = "error"
                finally:
                    with ws.lock:
                        try:
                            self.update(state="stopped", reason=reason, active_source="", verification=False)
                        finally:
                            ws.supp_running = False
                            ws.supp_classifying = False
            try:
                threading.Thread(target=work, daemon=True, name="desktop-supplements").start()
            except Exception:
                ws.supp_running = False
                ws.supp_classifying = False
                self.update(state="stopped", reason="error")
                raise
            return self.status()

    def acquire(self, kind, rows, scansci_path, pending):
        session = self.configure_session(scansci_path) if kind == "fetch" else None
        for row in rows:
            if kind == "detect" and self.stop_detection.is_set():
                return "paused"
            sid = row["source_id"]
            self.update(active_source=sid, verification=False)
            try:
                with self.ws.lock:
                    allowed = eligible(self.ws, sid, pending)
                if not allowed:
                    self.update(skipped=self.job["skipped"]+1)
                elif kind == "detect":
                    acquisition.detect(self.ws, row)
                else:
                    fetched = acquisition.fetch(self.ws, row, session,
                        lambda e: self.update(verification=e.get("phase") == "verification_wait"), pending)
                    if not fetched:
                        self.update(skipped=self.job["skipped"]+1)
            except Exception:
                self.update(failed=self.job["failed"]+1, last_failed=sid)
            self.update(done=self.job["done"]+1)
            # Keep the live browser tab and session for a single-article retry.
            if kind == "fetch":
                data = dossier(self.ws, sid)
                if data.get("verification") and any(not g.get("reason") for g in missing(data)):
                    return "waiting_user"
        return "completed"

    def classify(self, targets, snapshot, connection, pending, concurrency):
        ws = self.ws
        ledger = ws.project / "ledger.sqlite3"
        remaining = iter(targets)

        def worker():
            with closing(StateStore(ledger)) as store:
                while True:
                    with ws.lock:
                        if self.stop_classification.is_set():
                            return
                        target = next(remaining, None)
                        if target is None:
                            return
                        sid, item = target
                        self.update(active_source=sid)
                    counters = {}
                    try:
                        if not ai.review_file(self, store, sid, item, snapshot, connection, pending):
                            if self.stop_classification.is_set():
                                return
                            counters["skipped"] = 1
                    except ai.BudgetStop as exc:
                        self.halt_classification(str(exc))
                        return
                    except Exception:
                        counters["failed"] = 1
                    with ws.lock:
                        changes = {name: self.job[name] + n for name, n in counters.items()}
                        if "failed" in counters:
                            changes["last_failed"] = item["filename"]
                        self.update(done=self.job["done"]+1, **changes)
                        self.usage(store)

        reason = "error"
        try:
            with ThreadPoolExecutor(max_workers=min(concurrency, len(targets) or 1)) as pool:
                futures = [pool.submit(worker) for _ in range(min(concurrency, len(targets)))]
                for future in futures:
                    future.result()
            reason = self.classification_stop_reason
            if not reason:
                if self.stop_classification.is_set() and self.job["done"] < len(targets):
                    reason = "paused"
                else:
                    reason = "file_limit" if len(targets) == snapshot["max_files"] else "completed"
        finally:
            with closing(StateStore(ledger)) as store:
                store.recover(self.job["id"])
                store.db.execute("UPDATE runs SET status=? WHERE id=?", (reason, self.job["id"]))
                self.usage(store)
        return reason

    def manual(self, action, body):
        ws = self.ws
        if action == "manual-complete":
            if body.get("confirmed") is not True:
                raise ValueError("请确认将剩余缺件标记为无法取得。")
            count = 0
            for row in selected_rows(ws, body):
                sid = row["source_id"]
                data = dossier(ws, sid)
                for gap in missing(data):
                    if not gap.get("reason"):
                        mark_missing(ws, sid, gap["key"], REASONS[-1])
                        count += 1
            return {"marked": count}
        sid = body.get("source_id")
        if not eligible(ws, sid):
            raise ValueError("该篇未进入补充材料队列。")
        if action == "upload":
            return receive(ws, sid, Path(body["path"]), "人工补传", body.get("reference"))
        if action == "ignore-gaps":
            return self.ignore_gaps(sid, body.get("references"))
        if action == "classify/adopt":
            return self.adopt(sid)
        if action == "obtainability":
            mark_missing(ws, sid, body.get("reference", "article"), body.get("reason"))
        elif action == "classify/override":
            kind = body.get("classification")
            if kind not in ("results", "mixed", "non_result"):
                raise ValueError("请选择保留或跳过。")
            classify_file(ws, sid, body.get("sha256"), {"classification": kind, "classification_origin": "manual",
                          "classified_at": now(), "classification_evidence": "人工确认"})
        else:
            raise LookupError
        return {"saved": True}

    def ignore_gaps(self, sid, references):
        if not isinstance(references, list) or not references or not all(isinstance(key, str) for key in references):
            raise ValueError("请选择本篇仍待补齐的缺件。")
        ws = self.ws
        with ws.lock:
            data = dossier(ws, sid)
            open_keys = [gap["key"] for gap in missing(data) if not gap.get("reason")]
            if not open_keys:
                return {"ignored": 0}
            if set(open_keys) != set(references):
                raise ValueError("缺件已变化，请刷新后确认。")
            stamp = now()
            for key in open_keys:
                data["resolutions"][key] = {"reason": IGNORED_GAP, "at": stamp}
            data.setdefault("gap_reviews", []).append({"action": "ignore", "references": open_keys, "at": stamp})
            save(ws, data)
            return {"ignored": len(open_keys)}

    def adopt(self, sid):
        ws = self.ws
        with ws.lock:
            data = dossier(ws, sid)
            suggestions = [f for f in data["files"] if high_confidence(f)]
            for item in suggestions:
                verified_attachment_path(ws, item)
            stamp = now()
            for item in suggestions:
                evidence = {key: item[key] for key in ("run_id", "rules_sha256", "classified_at") if key in item}
                apply_file_review(item, {"classification": item["classification"], "classification_origin": "manual",
                                         "classified_at": stamp, "classification_evidence": "人工采纳 AI 建议",
                                         "adopted_ai": evidence})
            if suggestions:
                save(ws, data)
            return {"adopted": [item["sha256"] for item in suggestions]}

