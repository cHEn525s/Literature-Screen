"""Loopback-only HTTP API and packaged UI for a single desktop session."""
import hmac
import io
import json
import re
import secrets
import tempfile
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from . import llm_provider, updater
from .diagnostics import environment, project_overview
from .project_api import ProjectAPI, exclusive
from .litdesk_importer import import_pdfs
from .version import APP_VERSION, DEFAULT_FEED_URL, DEFAULT_PUBLISHER

UI = Path(__file__).with_name("ui")
MIME = {".html": "text/html", ".js": "text/javascript", ".css": "text/css", ".png": "image/png"}


class DesktopAPI:
    def __init__(self, workspace, transport=None, *, update_verifier=None, update_launcher=None, shutdown_callback=None):
        self.workspace = workspace
        self.transport = transport
        self.project_api = ProjectAPI(workspace, transport)
        self.update_verifier = update_verifier
        self.update_launcher = update_launcher
        self.shutdown_callback = shutdown_callback

    def bootstrap(self, state=None):
        if state is None:
            state = self.workspace.snapshot()
        root = Path(state["workspace_dir"]) if state["initialized"] else None
        projects, ledger = project_overview(root)
        current = self.project_api.project_list() if root else {"projects": projects, "active_project": ""}
        return {**state, "app_version": APP_VERSION, "providers": llm_provider.PROVIDERS, **current,
                "update_channel": {"feed_url": DEFAULT_FEED_URL, "publisher": DEFAULT_PUBLISHER},
                "diagnostics": environment(state["settings"]), "ledger": ledger}

    def check_update(self, body):
        settings = self.workspace.snapshot()["settings"]
        feed = body.get("feed_url") or settings.get("update_feed_url", "")
        return updater.check_update(feed, current_version=APP_VERSION, transport=self.transport)

    def install_update(self, body):
        if body.get("confirmed") is not True:
            raise ValueError("请确认下载并安装新版本。")
        if self.project_api.has_active_tasks():
            raise ValueError("当前有初筛、补充材料或入库任务正在运行，请等待结束后再安装更新。")
        settings = self.workspace.snapshot()["settings"]
        feed = body.get("feed_url") or settings.get("update_feed_url", "")
        publisher = body.get("publisher") or settings.get("update_publisher", "")
        info = updater.check_update(feed, current_version=APP_VERSION, transport=self.transport)
        if info["status"] != "available":
            raise ValueError("当前已是最新版本，无需升级。")
        if info["install_mode"] == "manual":
            raise ValueError("此版本请从 GitHub 下载页手动安装。")
        expected_ver = body.get("version")
        if expected_ver and expected_ver != info["latest_version"]:
            raise ValueError("更新版本已变化，请重新检查更新。")
        base = self.workspace.root or Path(tempfile.gettempdir()) / "Literature-Screen"
        stage_dir = base / ".updates" / info["latest_version"]
        downloaded = updater.download_installer(
            info["installer"], stage_dir, expected_publisher=publisher,
            transport=self.transport, verifier=self.update_verifier,
        )
        if self.project_api.has_active_tasks():
            raise ValueError("下载期间有新任务启动，请等待任务结束后重试安装。")
        cmd = updater.launch_installer(downloaded["path"], runner=self.update_launcher)
        if self.shutdown_callback is not None:
            threading.Timer(0.35, self.shutdown_callback).start()
        return {
            "launched": True,
            "version": info["latest_version"],
            "installer_path": str(downloaded["path"]),
            "sha256": downloaded["sha256"],
            "signature": downloaded["signature"],
            "command": cmd,
        }

    def dispatch(self, method, path, body):
        if (method, path) == ("GET", "app/bootstrap"):
            return self.bootstrap()
        if (method, path) == ("POST", "app/onboarding"):
            return self.bootstrap(self.workspace.onboard(body))
        if (method, path) == ("POST", "app/update/check"):
            return self.check_update(body)
        if (method, path) == ("POST", "app/update/install"):
            return self.install_update(body)
        if (method, path) == ("GET", "settings"):
            return self.workspace.snapshot()["settings"]
        if (method, path) == ("PUT", "settings"):
            settings = self.workspace.save(body)
            self.project_api.model_requests.configure(settings["request_concurrency"])
            return {"settings": settings, "diagnostics": environment(settings)}
        if method == "POST" and path in ("settings/models", "settings/test-api"):
            cfg, key = self.workspace.connection(body)
            if path.endswith("models"):
                return {"models": llm_provider.list_models(cfg["base_url"], key, transport=self.transport)}
            return llm_provider.test_connection(cfg["provider"], cfg["base_url"], key, cfg["model"],
                                                cfg["effort"], transport=self.transport)
        if path.startswith("projects") or path == "app/events":
            return self.project_api.dispatch(method, path, body)
        raise LookupError


class DesktopServer(ThreadingHTTPServer):
    allow_reuse_address = False
    daemon_threads = True

    def __init__(self, workspace, transport=None):
        super().__init__(("127.0.0.1", 0), DesktopHandler)
        self.api = DesktopAPI(workspace, transport)
        self.token = secrets.token_urlsafe(32)
        self.host = f"127.0.0.1:{self.server_port}"
        self.origin = "http://" + self.host
        self.assets = {"/" + p.name: p for p in UI.iterdir() if p.suffix in MIME}
        self.assets["/"] = UI / "index.html"

    def __enter__(self):
        self.thread = threading.Thread(target=self.serve_forever, daemon=True, name="desktop-http")
        self.thread.start()
        return self

    def __exit__(self, *args):
        self.shutdown()
        self.server_close()
        self.thread.join()


class DesktopHandler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass  # No request URLs, credentials or response bodies in application logs.

    def send_data(self, status, raw, mime, quote_y=None):
        self.send_response(status)
        content_type = mime + "; charset=utf-8" if mime.startswith("text/") or mime == "application/json" else mime
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(raw)))
        if quote_y is not None:
            self.send_header("X-Quote-Y", str(float(quote_y)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        # pywebview 6 builds its native method proxies with the JS Function constructor.
        self.send_header("Content-Security-Policy",
                         "default-src 'self'; script-src 'self' 'unsafe-eval'; style-src 'self' 'unsafe-inline'; "
                         "img-src 'self' blob:; connect-src 'self'; object-src 'none'; base-uri 'none'; frame-ancestors 'none'; form-action 'none'")
        self.end_headers()
        self.wfile.write(raw)

    def send_json(self, status, data):
        raw = json.dumps(data, ensure_ascii=False, allow_nan=False).encode("utf-8")
        self.send_data(status, raw, "application/json")

    def dropped_file(self, route, size):
        parts = urlsplit(route)
        match = re.fullmatch(r"projects/(prj_[A-Za-z0-9_-]+)/(rules/parse-word|import/pdfs|supplements/upload|records/([A-Za-z0-9_-]+)/replace-body)/drop", parts.path)
        if self.command != "POST" or not match:
            raise ValueError("文件接收地址无效。")
        pid, action, sid = match.groups()
        params = parse_qs(parts.query, keep_blank_values=True)
        name = params.get("name", [""])[0]
        from deepseek_screening.supplementary import MAX_FILE, TYPES
        supplement = action == "supplements/upload"
        is_pdf = action != "rules/parse-word" and not supplement
        types = TYPES if supplement else {".pdf"} if is_pdf else {".docx", ".md"}
        limit = MAX_FILE if supplement else (100 if is_pdf else 16) * 1024 * 1024
        if (not name or Path(name).name != name or Path(name).is_reserved() or any(c in name for c in ':<>|?*"')
                or Path(name).suffix.lower() not in types or not 0 < size <= limit):
            raise ValueError("文件名、类型或大小不适用。")
        api = self.server.api.project_api
        ws = api.registry().workspace(pid)
        with exclusive(ws), tempfile.TemporaryDirectory(dir=ws.directory("inputs/drop")) as temp:
            if sid:
                bound = ws.review.base(sid).get("pdf_sha256", "")
                if params.get("expected_pdf_sha256", [bound])[0] != bound:
                    raise ValueError("正文已变化，请刷新后再替换。")
            path = Path(temp) / name
            with path.open("xb") as dest:
                while size:
                    blob = self.rfile.read(min(size, 1024 * 1024))
                    if not blob:
                        raise ValueError("文件上传中断。")
                    dest.write(blob)
                    size -= len(blob)
            if supplement:
                return api.supplements(ws).manual("upload", {"source_id": params.get("source_id", [""])[0],
                    "path": path, "reference": params.get("reference", [None])[0]})
            return import_pdfs(ws, [path], sid) if is_pdf else api.parse_document(ws, path)

    def handle_route(self):
        server = self.server
        if self.headers.get("Host") != server.host:
            return self.send_json(403, {"error": "本机请求来源无效。"})
        if self.command == "GET" and self.path in server.assets:
            asset = server.assets[self.path]
            return self.send_data(200, asset.read_bytes(), MIME[asset.suffix])
        if not self.path.startswith("/api/v1/"):
            return self.send_json(404, {"error": "页面不存在。"})
        token = self.headers.get("X-App-Token", "")
        origin = self.headers.get("Origin")
        if (not token.isascii() or not hmac.compare_digest(token, server.token)
                or (origin != server.origin and (self.command != "GET" or origin is not None))):
            return self.send_json(403, {"error": "本次桌面会话无效，请重新打开窗口。"})
        try:
            body = {}
            route = self.path[len("/api/v1/"):]
            if self.command != "GET":
                length = self.headers.get("Content-Length", "")
                size = int(length) if length.isascii() and length.isdigit() and len(length) <= 10 else 0
                if self.headers.get_content_type() == "application/octet-stream":
                    return self.send_json(200, self.dropped_file(route, size))
                if not 0 < size <= 524288 or self.headers.get_content_type() != "application/json":
                    return self.send_json(400, {"error": "请求须为有效的 JSON 对象。"})
                body = json.loads(self.rfile.read(size))
                if not isinstance(body, dict):
                    return self.send_json(400, {"error": "请求格式无效。"})
            data = server.api.dispatch(self.command, route, body)
            if isinstance(data, bytes):
                if urlsplit(route).path.endswith("/page"):
                    if "snippet_id=" in urlsplit(route).query:
                        from PIL import Image
                        with Image.open(io.BytesIO(data)) as frame:
                            return self.send_data(200, data, "image/png", frame.info.get("quote_y"))
                    return self.send_data(200, data, "image/png")
                route_path = urlsplit(route).path
                mime = ("application/vnd.openxmlformats-officedocument.spreadsheetml.sheet" if route_path.endswith(".xlsx")
                        else "application/zip" if route_path.endswith(".zip")
                        else "application/json" if route_path.endswith(".json") else "application/yaml")
                return self.send_data(200, data, mime)
        except llm_provider.ProviderError as exc:
            return self.send_json(422, {"error": str(exc)})
        except (json.JSONDecodeError, UnicodeError, OverflowError):
            return self.send_json(400, {"error": "数据格式无效。"})
        except ValueError as exc:
            return self.send_json(400, {"error": str(exc)})
        except LookupError:
            return self.send_json(404, {"error": "接口不存在。"})
        except OSError:
            return self.send_json(409, {"error": "无法访问工作区，请检查目录和文件权限。"})
        except Exception:
            return self.send_json(500, {"error": "本机操作未能完成，请重新打开设置。"})
        self.send_json(200, data)

    do_GET = do_POST = do_PUT = do_DELETE = do_PATCH = handle_route
