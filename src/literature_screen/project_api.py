"""Desktop project endpoints. Project mutations share a reservation with background imports."""
import io
import re
import threading
import uuid
from contextlib import contextmanager
from pathlib import Path
from urllib.parse import parse_qsl, quote, urlsplit

from deepseek_screening.common import now, read, write
from . import body_health
from . import litdesk_importer as intake
from . import rule_word_parser as rules
from .downloads_watcher import DownloadsWatcher
from .model_requests import ModelRequests
from .projects import ProjectRegistry, store_input


@contextmanager
def exclusive(ws):
    with ws.lock:
        if ws.busy or ws.ai_running or ws.supp_running:
            raise ValueError("项目任务正在运行，请稍后再试。")
        if not (ws.project / "project.json").is_file():
            raise ValueError("项目已关闭。")
        ws.busy = True
    try:
        yield
    finally:
        with ws.lock:
            ws.busy = False


def export_missing(rows):
    from openpyxl import Workbook
    from openpyxl.utils import get_column_letter
    book = Workbook()
    sheet = book.active
    sheet.title = "缺失PDF清单"
    sheet.append(["原表编号", "来源记录号", "题名", "DOI", "PMID", "正文状态", "异常原因", "出版社入口"])
    for r in rows:
        if r["body_status"] == "ready":
            continue
        status = {"missing": "待补正文", "anomaly": "正文异常", "unobtainable": "无法取得"}[r["body_status"]]
        doi = intake.intake_manifest.doi_key(r.get("doi"))
        url = "https://doi.org/" + quote(doi, safe="/") if doi else ""
        values = [r["number"], r["source_id"], r["title"], r.get("doi"), r.get("pmid"), status, r["anomaly_reason"], url]
        sheet.append(values)
        for cell in sheet[sheet.max_row]:
            if cell.data_type == "f":
                cell.data_type = "s"
        if url:
            cell = sheet.cell(sheet.max_row, 8)
            cell.hyperlink = url
            cell.style = "Hyperlink"
    sheet.freeze_panes = "C2"
    sheet.auto_filter.ref = sheet.dimensions
    for i, width in enumerate((14, 24, 72, 40, 16, 14, 45, 44), 1):
        sheet.column_dimensions[get_column_letter(i)].width = width
    dest = io.BytesIO()
    book.save(dest)
    book.close()
    return dest.getvalue()


class ProjectAPI:
    def __init__(self, workspace, transport):
        self.desktop = workspace
        self.transport = transport
        self.registries = {}
        self.watcher = DownloadsWatcher()
        self.model_requests = ModelRequests()
        self.jobs = {}
        self.runners = {}
        self.centers = {}
        self.lock = threading.RLock()

    def registry(self):
        with self.lock:
            root = self.desktop.root
            if not root:
                raise ValueError("请先完成工作区引导。")
            if root not in self.registries:
                self.registries[root] = ProjectRegistry(root)
            return self.registries[root]

    def watch_scope(self, registry):
        cfg = self.desktop.snapshot()["settings"]
        pid = registry.selected()
        ws = registry.workspace(pid) if pid else None
        self.watcher.configure(ws, cfg["downloads_dir"], cfg["downloads_watch"])
        return ws

    def has_active_tasks(self):
        with self.lock:
            for reg in self.registries.values():
                for ws in list(reg.open.values()):
                    with ws.lock:
                        if ws.busy or ws.ai_running or ws.supp_running:
                            return True
        return False

    def project_list(self):
        reg = self.registry()
        return {"projects": reg.list(), "active_project": reg.selected()}

    def runner(self, ws):
        from .screening_ai import ScreeningRunner
        with self.lock:
            if ws.project not in self.runners:
                self.runners[ws.project] = ScreeningRunner(ws, self.transport, self.model_requests)
            return self.runners[ws.project]

    def start_ai(self, ws, body, retry=False):
        with self.desktop.lock:
            if self.desktop.root != ws.project.parent.parent:
                raise ValueError("请在当前工作区重新启动初筛。")
            connection = self.desktop.connection({})
            self.model_requests.configure(connection[0]["request_concurrency"])
        return self.runner(ws).start(body, connection, retry)

    def ai_status(self, ws):
        runner = self.runner(ws)
        with self.lock:
            center = self.centers.get(ws.project)
        with ws.lock:
            status = runner.status()
            if ws.supp_running and not ws.supp_classifying and center:
                status["blocking_supplement"] = center.status()
            return status

    def replace_body(self, ws, sid, path, expected=None):
        with exclusive(ws):
            if expected is not None and ws.review.base(sid).get("pdf_sha256", "") != expected:
                raise ValueError("正文已变化，请刷新后再替换。")
            return intake.import_pdfs(ws, [path], sid)

    def run_import(self, ws, kind, receive, total=0):
        with ws.lock:
            if ws.busy or ws.ai_running or ws.supp_running or not ws.project.is_dir():
                raise ValueError("项目任务正在运行或项目已关闭。")
            ws.busy = True
            job = {"id": uuid.uuid4().hex, "kind": kind, "state": "running", "done": 0, "total": total}
            previous = self.jobs.get(ws.project)
            self.jobs[ws.project] = job
            accepted = dict(job)

        def progress(done, total):
            with ws.lock:
                job.update(done=done, total=total)

        def work():
            finished = {"state": "error", "error": "正文导入中断，请重新选择文件后重试。"}
            try:
                result = receive(progress)
                finished = {"state": "done", "result": result, "done": job["total"]}
            except ValueError as exc:
                finished["error"] = str(exc)
            except OSError:
                finished["error"] = "无法读取选中的材料或写入项目。"
            except Exception:
                pass  # Publish the terminal state even if a worker could not finish.
            finally:
                with ws.lock:
                    job.update(finished)
                    ws.busy = False

        try:
            threading.Thread(target=work, daemon=True, name="desktop-intake").start()
        except RuntimeError:
            with ws.lock:
                if previous is None:
                    self.jobs.pop(ws.project, None)
                else:
                    self.jobs[ws.project] = previous
                ws.busy = False
            raise ValueError("无法启动后台导入，请重试。") from None
        return accepted

    def run_pdf_import(self, ws, body):
        folder = body.get("folder_path")
        paths = body.get("paths")
        valid_paths = isinstance(paths, list) and paths and all(isinstance(p, str) and p.strip() for p in paths)
        if folder is not None:
            if paths is not None or not isinstance(folder, str) or not folder.strip():
                raise ValueError("请只选择一个 PDF 文件夹。")
        elif not valid_paths:
            raise ValueError("请选择 PDF 文件或文件夹。")

        def receive(progress):
            return intake.import_pdfs(ws, intake.pdf_folder_paths(folder) if folder else paths, progress=progress)

        return self.run_import(ws, "pdfs", receive, len(paths) if valid_paths else 0)

    def events(self):
        reg = self.registry()
        with self.lock:
            ws = self.watch_scope(reg)
            captures = self.watcher.poll()
            if ws:
                with ws.lock:
                    job = self.jobs.get(ws.project, {}).copy()
            else:
                job = {}
            center = self.centers.get(ws.project) if ws else None
            return {"project_id": ws.project_id if ws else "", "captures": captures, "job": job,
                    "supplement_job": center.status() if center else {},
                    "supplement_revision": [ws.supp_version, ws.review.version] if ws and center else [],
                    "watch_available": self.watcher.available}

    def parse_document(self, ws, path):
        with self.desktop.lock:
            if self.desktop.root != ws.project.parent.parent:
                raise ValueError("工作区已切换，请重新选择规则文档。")
            connection = self.desktop.connection({})
        return rules.parse_word(ws, path, connection, self.transport)

    def capture(self, ws, body):
        with self.lock:
            active = self.watch_scope(self.registry())
            if not active or active.project != ws.project:
                raise ValueError("捕获所属项目已切换。")
            action = body.get("action")
            event = self.watcher.take(body["event_id"], dismiss=action == "ignore")
            if action == "ignore":
                return {"ignored": True}
            sid = body.get("source_id") or event["source_id"]
            path = Path(event["path"])
            if action == "body":
                result = intake.import_pdfs(ws, [path], sid)
            elif action == "supplement" and sid:
                row = next((r for r in ws.index()["records"] if r["source_id"] == sid), None)
                if not row:
                    raise ValueError("请选择附件归属文献。")
                result = self.add_attachment(ws, sid, path, "Downloads 捕获")
            else:
                raise ValueError("请选择捕获用途和归属文献。")
            self.watcher.take(event["id"], dismiss=True)
            return result

    def add_attachment(self, ws, sid, path, origin="人工补传"):
        from .supplement_store import receive
        return receive(ws, sid, path, origin)

    def supplements(self, ws):
        from .supplement_center import SupplementCenter
        with self.lock:
            if ws.project not in self.centers:
                self.centers[ws.project] = SupplementCenter(ws, self.transport, self.model_requests)
            return self.centers[ws.project]

    def dispatch(self, method, path, body):
        parts = urlsplit(path)
        query = dict(parse_qsl(parts.query))
        if method == "GET" and parts.path == "app/events":
            return self.events()
        reg = self.registry()
        if parts.path == "projects":
            if method == "POST":
                reg.create(body.get("name"), body.get("template", "multi-rct-v1"))
            elif method != "GET":
                raise LookupError
            return self.project_list()
        match = re.fullmatch(r"projects/(prj_[a-zA-Z0-9_-]+)(?:/(.*))?", parts.path)
        if not match:
            raise LookupError
        pid, sub = match.groups()
        ws = reg.workspace(pid)
        if (sub or "").startswith("delivery/"):
            from . import delivery_builder as delivery
            if method == "GET" and sub == "delivery/preview":
                return delivery.preview(ws, query)
            if method == "POST":
                with exclusive(ws):
                    if sub == "delivery/export":
                        return delivery.export(ws, body)
                    if sub == "delivery/submitted":
                        return delivery.submit(ws, body)
                    if sub == "delivery/source":
                        return delivery.delivery_sheets.bind_original(ws, body["path"], body.get("sheet", ""))
            raise LookupError
        if sub == "supplements" or (sub or "").startswith("supplements/"):
            center = self.supplements(ws)
            settings = self.desktop.snapshot()["settings"]
            if sub == "supplements" and method == "GET":
                return center.list(query, settings["scansci_path"])
            if sub == "supplements/missing.json" and method == "GET":
                return center.missing_queue(query)
            if method == "GET" and sub in ("supplements/file/preview", "supplements/file/page", "supplements/file/path"):
                from .supplement_preview import attachment_view
                return attachment_view(center, query, sub.rsplit("/", 1)[1])
            if method != "POST":
                raise LookupError
            action = sub.removeprefix("supplements/")
            if action in ("external-review/export", "external-review/import"):
                from . import supplement_external
                path = body.get("path")
                if not isinstance(path, str) or not Path(path).is_absolute():
                    raise ValueError("请选择本机文件。")
                with exclusive(ws), ws.lock:
                    if action.endswith("/export"):
                        return supplement_external.export(ws, Path(path), body)
                    return supplement_external.import_results(ws, Path(path))
            if action in ("handoff/preview", "handoff/import"):
                from .supplement_handoff import transact
                with exclusive(ws):
                    return transact(ws, body, confirm=action == "handoff/import")
            if action in ("detect", "fetch"):
                return center.start(action, body, settings)
            if action == "detect/pause":
                return center.pause_detection(body.get("task_id"))
            if action == "classify/pause":
                return center.pause_classification(body.get("task_id"))
            if action == "classify/start":
                with self.desktop.lock:
                    if self.desktop.root != ws.project.parent.parent:
                        raise ValueError("工作区已切换，请重新选择项目。")
                    connection = self.desktop.connection({})
                    self.model_requests.configure(connection[0]["request_concurrency"])
                return center.start("classify", body, settings, connection)
            with exclusive(ws):
                return center.manual(action, body)
        if not sub and method == "PATCH":
            reg.rename(pid, body.get("name"))
            return self.project_list()
        if not sub and method == "DELETE":
            reg.delete(pid, body.get("confirmed"), body.get("name"))
            return self.project_list()
        if sub == "select" and method == "POST":
            with self.lock:
                reg.select(pid)
                self.watch_scope(reg)
            return self.project_list()
        if sub == "intake/records" and method == "GET":
            rows = ws.records()
            bucket = query.get("filter", "all")
            if bucket not in (*intake.STATES, "all"):
                raise ValueError("文献状态无效。")
            offset = max(0, int(query.get("offset", 0)))
            limit = max(1, min(int(query.get("limit", 50)), 200))
            selected = [r for r in rows if bucket == "all" or r["body_status"] == bucket]
            term = query.get("q", "").strip().casefold()
            if term:
                selected = [r for r in selected if any(term in str(r.get(k, "")).casefold()
                            for k in ("number", "source_id", "title", "doi", "pmid"))]
            fields = ("number", "source_id", "title", "pmid", "doi", "body_status", "anomaly_reason",
                      "pdf_sha256", "reason_code", "ai_needs_review", "check_id", "ai_eligible", "single_ai_eligible", "report_type")
            page_rows = []
            with ws.lock:
                for row in selected[offset:offset+limit]:
                    base = ws.review.base(row["source_id"])
                    finding = body_health.diagnosis(ws, base) if row["body_status"] == "anomaly" else {}
                    health = body_health.presentation(base, finding)
                    page_rows.append({**{k: row.get(k) for k in fields}, "body_health": {k: health[k] for k in
                                       ("issues", "ai_eligible", "single_ai_eligible", "report_type", "summary", "manual", "can_resume_ai", "confirmed")}})
            return {"stats": intake.summary(rows), "count": len(selected), "offset": offset, "rows": page_rows}
        if sub == "records" and method == "GET":
            return ws.screening_queue.page(query)
        if sub in ("external-review/export", "external-review/import") and method == "POST":
            from . import external_review
            path = body.get("path")
            if not isinstance(path, str) or not Path(path).is_absolute():
                raise ValueError("请选择本机文件。")
            with exclusive(ws):
                if sub.endswith("/export"):
                    return external_review.export(ws, Path(path), body.get("range_expr", ""))
                return external_review.import_results(ws, Path(path))
        if sub == "decisions/undo-target" and method == "GET":
            return ws.review.undo_target()
        record = re.fullmatch(r"records/([A-Za-z0-9_-]+)(?:/(decision/undo|decision|replace-body|attachments|body-health|verification-pack\.zip))?", sub or "")
        if record:
            sid, action = record.groups()
            if method == "GET" and not action:
                return ws.review.detail(sid)
            if method == "GET" and action == "verification-pack.zip":
                from . import verification_pack
                include_pdf = query.get("include_pdf", "").lower() in ("1", "true", "yes")
                return verification_pack.build_zip(ws, sid, include_pdf=include_pdf)[1]
            if method == "POST" and action in ("decision", "decision/undo"):
                return ws.review.decision(sid, body, undo=action.endswith("/undo"))
            if method == "POST" and action == "body-health":
                with exclusive(ws):
                    return body_health.apply(ws, sid, body)
            if method == "POST" and action == "replace-body":
                result = self.replace_body(ws, sid, body["path"], body.get("expected_pdf_sha256"))
                if body.get("rerun_ai") is True and result["files"][0]["status"] == "ready":
                    try:
                        result["ai"] = self.start_ai(ws, {"scope":"1", "budget_cny":body.get("budget_cny"), "source_ids":[sid]})
                    except ValueError as exc:
                        result["ai_error"] = str(exc)
                return result
            if method == "POST" and action == "attachments":
                with exclusive(ws):
                    ws.review.base(sid)
                    return self.add_attachment(ws, sid, Path(body["path"]))
        page = re.fullmatch(r"files/([0-9a-f]{64})/page", sub or "")
        if method == "GET" and page:
            image = ws.reader.page(page[1], int(query.get("p", 1)), float(query.get("zoom", 1.25)),
                                   query.get("source_id"), query.get("snippet_id"), query.get("rule_id"))
            ws.reader.prefetch(query.get("next"))
            return image
        if sub == "ai/status" and method == "GET":
            return self.ai_status(ws)
        if sub == "ai/pause" and method == "POST":
            return self.runner(ws).pause()
        if sub == "ai/dismiss-retry" and method == "POST":
            return self.runner(ws).dismiss_retries(body.get("task_id"))
        if sub in ("ai/start", "ai/retry-failed") and method == "POST":
            return self.start_ai(ws, body, retry=sub.endswith("/retry-failed"))
        if method == "GET" and sub == "rules":
            return rules.active(ws)
        if method == "GET" and sub == "rules/export.yaml":
            return (ws.project / "rules/active_rules.yaml").read_bytes()
        if method == "GET" and sub == "intake/missing-pdfs.xlsx":
            return export_missing(ws.records())
        if method == "POST" and sub == "import/litdesk":
            folder = Path(body["folder_path"])
            if body.get("preview"):
                return intake.preview_pack(folder)
            return self.run_import(ws, "litdesk", lambda progress: intake.import_pack(
                ws, folder, body.get("manifest_sha256"), progress))
        if method == "POST" and sub == "import/pdfs/batch":
            return self.run_pdf_import(ws, body)
        if sub == "rules" and method == "PUT":
            return rules.apply_preview(ws, body.get("preview_id"), body.get("confirmed"))
        if method != "POST":
            raise LookupError
        if sub == "intake/watch":
            if not any(r["source_id"] == body.get("source_id") for r in ws.index()["records"]):
                raise ValueError("文献不存在。")
            with self.lock:
                active = self.watch_scope(reg)
                if not active or active.project != ws.project:
                    raise ValueError("项目已切换。")
                self.watcher.arm(body["source_id"])
            return {"armed": True}
        with exclusive(ws):
            if sub == "import/list":
                if body.get("preview_id"):
                    return intake.import_list(ws, body["preview_id"])
                return intake.preview_list(ws, body["path"], body.get("sheet"))
            if sub == "import/pdfs":
                return intake.import_pdfs(ws, body["paths"], body.get("source_id"))
            if sub == "intake/capture":
                return self.capture(ws, body)
            if sub == "intake/manual-complete":
                if body.get("confirmed") is not True:
                    raise ValueError("请确认标记剩余缺件。")
                return intake.manual_complete(ws)
            if sub == "rules/parse-word":
                return self.parse_document(ws, Path(body["path"]))
            if sub == "rules/preview":
                current = rules.active(ws)
                if body.get("base_sha256", current["sha256"]) != current["sha256"]:
                    raise ValueError("规则已变化，请重新载入。")
                if "template" in body:
                    candidate = rules.template(body["template"])
                    source = {"type": "template", "template": body["template"]}
                elif "path" in body:
                    file = Path(body["path"])
                    if file.suffix.lower() not in {".yaml", ".yml"}:
                        raise ValueError("请选择 YAML 规则包。")
                    if file.stat().st_size > 512 * 1024:
                        raise ValueError("规则包过大。")
                    blob = file.read_bytes()
                    candidate = rules.load_yaml(blob)
                    archived = store_input(ws.directory("rules/imports"), file.name, blob)
                    source = {"type": "yaml", "file": archived.relative_to(ws.project).as_posix()}
                else:
                    candidate, source = body["pack"], {"type": "manual"}
                return rules.preview(ws, current, candidate, source)
        raise LookupError
