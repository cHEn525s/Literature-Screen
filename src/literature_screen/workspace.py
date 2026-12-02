"""Desktop pointer, workspace settings and endpoint-scoped credentials."""
import json
import math
import os
import sys
import tempfile
import threading
from pathlib import Path

from .llm_provider import PROVIDERS, effort_options, normalize_url

APP_NAME = "Literature-Screen"
DEFAULTS = {
    "provider": "deepseek", "base_url": PROVIDERS["deepseek"]["base_url"],
    "model": "deepseek-flash", "effort": "high", "budget_cny": 20,
    "input_rate": 2, "output_rate": 8, "downloads_watch": True, "downloads_dir": "", "scansci_path": "",
    "theme": "light", "update_feed_url": "", "update_publisher": "", "request_concurrency": 1,
}


def _read(path):
    with path.open(encoding="utf-8") as source:
        value = json.load(source)
    if not isinstance(value, dict):
        raise ValueError("配置文件格式无效。")
    return value


def _write(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent,
                                     delete=False, prefix=".ls-", suffix=".tmp") as out:
        temp = Path(out.name)
        try:
            json.dump(value, out, ensure_ascii=False, indent=2, allow_nan=False)
            out.flush()
            os.fsync(out.fileno())
            out.close()
            os.replace(temp, path)
        finally:
            out.close()
            temp.unlink(missing_ok=True)


def _text(value, label, limit=2048):
    if not isinstance(value, str) or len(value) > limit or any(ord(c) < 32 for c in value):
        raise ValueError(f"{label}格式无效。")
    return value.strip()


def _settings(previous, changes):
    provider = _text(changes.get("provider", previous["provider"]), "服务商")
    if provider not in PROVIDERS:
        raise ValueError("请选择有效的服务商。")
    spec = PROVIDERS[provider]
    preset = spec["base_url"]
    if provider != previous["provider"]:
        previous = {**previous, "base_url": preset, "model": spec["model"], "effort": "default",
                    "input_rate": spec["rates"][0], "output_rate": spec["rates"][1]}
    value = {key: changes.get(key, previous[key]) for key in DEFAULTS}
    url = _text(value["base_url"], "接口地址")
    value["base_url"] = normalize_url(url) if url else preset
    if preset and value["base_url"] != preset:
        raise ValueError("官方服务商使用固定地址，其他地址请选择自定义接口。")
    value["model"] = _text(value["model"], "模型 ID", 256)
    effort = _text(value["effort"], "推理档位")
    allowed = {key for key, _ in effort_options(provider, value["model"])}
    if value["model"] != previous["model"] and "effort" not in changes and effort not in allowed:
        effort = value["effort"] = "default"
    if effort not in allowed and effort != "default":
        raise ValueError("请为当前模型选择有效的推理档位。")
    for key in ("budget_cny", "input_rate", "output_rate"):
        amount = value[key]
        if type(amount) not in (int, float) or amount < 0 or not math.isfinite(amount):
            raise ValueError("预算和参考价格须为非负的有限数值。")
    if type(value["request_concurrency"]) is not int or not 1 <= value["request_concurrency"] <= 500:
        raise ValueError("模型请求并发数须为 1 至 500 的整数。")
    if type(value["downloads_watch"]) is not bool:
        raise ValueError("Downloads 设置格式无效。")
    value["scansci_path"] = _text(value["scansci_path"], "ScanSci 路径")
    value["downloads_dir"] = _text(value["downloads_dir"], "下载目录")
    if value["downloads_dir"] and not Path(value["downloads_dir"]).is_absolute():
        raise ValueError("请选择下载目录的绝对路径。")
    theme = _text(value["theme"], "主题模式", 16)
    if theme not in ("light", "dark"):
        raise ValueError("主题模式仅支持 light 或 dark。")
    value["theme"] = theme
    feed = _text(value["update_feed_url"], "更新发布地址", 1024)
    if feed:
        from . import updater
        feed = updater.validate_url(feed)
    value["update_feed_url"] = feed
    value["update_publisher"] = _text(value["update_publisher"], "发布者签名标识", 256)
    return value


def _scope(settings):
    return settings["provider"] + "|" + settings["base_url"]


def _workspace_path(raw):
    path = Path(_text(raw, "工作区目录"))
    if not path.is_absolute():
        raise ValueError("请选择工作区的绝对路径。")
    path = path.resolve()
    package = Path(__file__).resolve().parent
    program = package.parents[1] if package.parent.name == "src" else package
    if getattr(sys, "frozen", False):
        program = Path(sys.executable).resolve().parent
    if path.is_relative_to(program) or path == Path(path.anchor):
        raise ValueError("请单独选择数据目录，程序目录和磁盘根目录不能用作工作区。")
    for parent in path.parents:
        if (parent / "00_工作区导航.md").is_file():
            category = path.relative_to(parent).parts[0]
            if category in {"01_文献批次", "文献审核系统"} or category.startswith("第三批_文献下载交接"):
                raise ValueError("请选择独立目录，既有批次和交接资料须保留原位。")
            break
    return path


def _known(path):
    document = _read(path / "settings.json")
    if document.get("application") != APP_NAME:
        raise ValueError("该文件夹属于其他应用，请选择独立工作区。")
    return document


class DesktopWorkspace:
    def __init__(self, pointer_path=None):
        self.pointer_path = pointer_path or Path(os.environ["LOCALAPPDATA"]) / APP_NAME / "pointer.json"
        self.lock = threading.RLock()
        self.root = None
        self.bounds = {}
        self.startup_issue = ""
        if self.pointer_path.is_file():
            try:
                pointer = _read(self.pointer_path)
                self.bounds = self._bounds(pointer.get("window_bounds"))
                root = _workspace_path(pointer["workspace_dir"])
                _settings(DEFAULTS, _known(root))
                self.root = root
            except (OSError, ValueError, KeyError, TypeError):
                self.startup_issue = "上次工作区无法打开，请重新选择目录。"

    @staticmethod
    def _bounds(value):
        if not isinstance(value, dict):
            return {}
        keys = ("x", "y", "width", "height")
        if not all(type(value.get(key)) is int for key in keys):
            return {}
        if not (800 <= value["width"] <= 20000 and 540 <= value["height"] <= 20000):
            return {}
        return {key: value[key] for key in keys}

    def save_bounds(self, bounds):
        with self.lock:
            bounds = self._bounds(bounds)
            if bounds and self.root:
                _write(self.pointer_path, {"workspace_dir": str(self.root), "window_bounds": bounds})
                self.bounds = bounds

    def snapshot(self):
        with self.lock:
            doc = _known(self.root) if self.root else {}
            settings = _settings(DEFAULTS, doc)
            return {
                "initialized": self.root is not None,
                "workspace_dir": str(self.root) if self.root else "",
                "suggested_dir": str(Path.home() / "Documents" / "Literature-Screen工作区"),
                "settings": {**settings, "has_api_key": _scope(settings) in doc.get("key_scopes", [])},
                "startup_issue": self.startup_issue,
            }

    def _save(self, root, previous, changes):
        settings = _settings(_settings(DEFAULTS, previous), changes)
        scopes = set(previous.get("key_scopes", []))
        if "api_key" in changes:
            key = _text(changes["api_key"], "API Key", 8192)
            if key and (not settings["base_url"] or not key.isascii() or " " in key):
                raise ValueError("请先填写有效的接口地址，并检查 API Key。")
            keys = _read(root / "secrets.json") if (root / "secrets.json").exists() else {}
            scope = _scope(settings)
            if key:
                keys[scope] = key
                scopes.add(scope)
            else:
                keys.pop(scope, None)
                scopes.discard(scope)
            _write(root / "secrets.json", keys)
        _write(root / "settings.json", {"application": APP_NAME, **settings, "key_scopes": sorted(scopes)})

    def onboard(self, changes):
        with self.lock:
            path = _workspace_path(changes.get("workspace_dir"))
            if path.is_relative_to(self.pointer_path.parent.resolve()):
                raise ValueError("请将工作区与本机启动指针分开存放。")
            apply_settings = True
            if (path / "settings.json").is_file():
                doc = _known(path)
                apply_settings = path == self.root or doc.get("initializing") is True
                if apply_settings:
                    self._save(path, doc, changes)
            else:
                if path.exists() and (not path.is_dir() or any(path.iterdir())):
                    raise ValueError("请选择空文件夹或已有的 Literature-Screen 工作区。")
                # Validate before creating a new directory. The marker makes interrupted setup retryable.
                _settings(DEFAULTS, changes)
                _write(path / "settings.json", {"application": APP_NAME, "initializing": True, **DEFAULTS})
                self._save(path, {}, changes)
            for folder in ("projects", "rules_library"):
                (path / folder).mkdir(exist_ok=True)
            if not (path / "secrets.json").exists():
                _write(path / "secrets.json", {})
            _write(self.pointer_path, {"workspace_dir": str(path), "window_bounds": self.bounds})
            self.root = path
            self.startup_issue = ""
            return {**self.snapshot(), "settings_applied": apply_settings}

    def save(self, changes):
        with self.lock:
            if not self.root:
                raise ValueError("请先完成工作区引导。")
            if "workspace_dir" in changes and changes["workspace_dir"] != str(self.root):
                raise ValueError("工作区已切换，请刷新设置。")
            self._save(self.root, _known(self.root), changes)
            return self.snapshot()["settings"]

    def connection(self, changes):
        """Read a saved key only for an explicit request to the same workspace and endpoint."""
        with self.lock:
            current = self.snapshot()
            settings = _settings(current["settings"], changes)
            if "api_key" in changes:
                key = _text(changes["api_key"], "API Key", 8192)
            elif self.root and changes.get("workspace_dir", str(self.root)) == str(self.root):
                key = _read(self.root / "secrets.json").get(_scope(settings), "")
            else:
                key = ""
            if not settings["base_url"]:
                raise ValueError("请填写 API Base URL。")
            if not key and settings["provider"] != "custom":
                raise ValueError("请填写该服务商的 API Key。")
            return settings, key
