"""Registry for desktop projects. Each id resolves to one fixed workspace directory."""
import hashlib
import os
import re
import tempfile
import threading
import uuid
from dataclasses import dataclass, field
from functools import cached_property
from pathlib import Path

from deepseek_screening.common import now, read, write
from deepseek_screening.project_registry import project_path
from deepseek_screening.project_rules import atomic_bytes

RESOURCES = Path(__file__).with_name("resources")


def file_digest(path):
    with Path(path).open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def store_input(folder, name, content):
    fingerprint = hashlib.sha256(content).hexdigest()
    target = folder / fingerprint / Path(name).name
    target.parent.mkdir(parents=True, exist_ok=True)
    if not target.exists():
        atomic_bytes(target, content)
    elif file_digest(target) != fingerprint:
        raise ValueError("已存原件的指纹不符，请核对项目资料。")
    return target


def checked_name(value):
    if not isinstance(value, str) or not 1 <= len(value.strip()) <= 100 or any(ord(c) < 32 for c in value):
        raise ValueError("项目名称须为 1 至 100 个可见字符。")
    return value.strip()


@dataclass
class ProjectWorkspace:
    project: Path
    project_id: str
    lock: threading.RLock = field(default_factory=threading.RLock)
    busy: bool = False
    ai_running: bool = False
    supp_running: bool = False
    supp_classifying: bool = False
    supp_version: int = 0

    @property
    def index_path(self):
        return self.project / "screening/index.json"

    def index(self):
        return read(self.index_path)

    @cached_property
    def screening_queue(self):
        from .screening_queue import ScreeningQueue
        return ScreeningQueue(self)

    @cached_property
    def review(self):
        from .adjudication import ReviewStore
        with self.lock:
            if "review" not in self.__dict__:
                if (self.project / "supplementary/handoff-transaction.json").is_file():
                    from .supplement_handoff import restore
                    restore(self.project)
                self.__dict__["review"] = ReviewStore(self)
            return self.__dict__["review"]

    @cached_property
    def reader(self):
        from .pdf_reader import PDFReader
        return PDFReader(self)

    def info(self):
        meta = read(self.project / "project.json")
        if meta["project_id"] != self.project_id:
            raise ValueError("项目编号与目录不一致。")
        active = self.project / "rules/active_rules.yaml"
        if active.is_file() and file_digest(active) != meta.get("rules_sha256"):
            from .rule_word_parser import active as read_rules
            current = read_rules(self)
            meta.update(rules_sha256=current["sha256"], rules_name=current["pack"]["name"], rules_template=None)
        return meta

    def directory(self, dirname):
        folder = self.project / dirname
        folder.mkdir(parents=True, exist_ok=True)
        return folder

    def records(self):
        return self.review.rows()


class ProjectRegistry:
    def __init__(self, root):
        self.root = Path(root).resolve()
        self.projects = self.root / "projects"
        self.lock = threading.RLock()
        self.open = {}

    def workspace(self, pid):
        with self.lock:
            path = project_path(self.root, pid)
            if path.parent != self.projects or not (path / "project.json").is_file():
                raise ValueError("项目不存在。")
            ws = self.open.setdefault(pid, ProjectWorkspace(path, pid))
            ws.info()
            return ws

    def list(self):
        with self.lock:
            return [self.workspace(read(p)["project_id"]).info()
                    for p in sorted(self.projects.glob("*__prj_*/project.json"))]

    def selected(self):
        path = self.projects / ".active.json"
        if path.is_file():
            pid = read(path).get("project_id")
            if pid and project_path(self.root, pid).is_dir():
                return pid
        entries = self.list()
        return entries[0]["project_id"] if entries else ""

    def select(self, pid):
        self.workspace(pid)
        write(self.projects / ".active.json", {"project_id": pid}, immutable=False)
        return pid

    def create(self, name, template_id):
        from .rule_word_parser import template, yaml_bytes
        name = checked_name(name)
        rules = template(template_id)
        content = yaml_bytes(rules)
        with self.lock:
            pid = "prj_" + uuid.uuid4().hex[:16]
            label = re.sub(r"[^\w-]+", "_", name)[:36].strip("_") or "批次"
            path = self.projects / (label + "__" + pid)
            with tempfile.TemporaryDirectory(dir=self.projects) as temp:
                stage = Path(temp) / "new"
                for folder in ("rules/source_word", "inputs", "library/objects", "screening/records",
                               "screening/decisions", "supplementary/objects", "supplementary/records",
                               "deliveries/staging", "deliveries/releases"):
                    (stage / folder).mkdir(parents=True)
                atomic_bytes(stage / "rules/active_rules.yaml", content)
                write(stage / "screening/index.json", {"project_id": pid, "records": [], "imports": {}})
                write(stage / "project.json", {"project_id": pid, "name": name, "created_at": now(),
                      "rules_template": template_id, "rules_name": rules["name"],
                      "rules_sha256": hashlib.sha256(content).hexdigest()})
                os.rename(stage, path)
            self.select(pid)
            return self.workspace(pid).info()

    def rename(self, pid, name):
        ws = self.workspace(pid)
        with ws.lock:
            meta = {**ws.info(), "name": checked_name(name)}
            write(ws.project / "project.json", meta, immutable=False)
            return meta

    def delete(self, pid, confirmation, name):
        with self.lock:
            ws = self.workspace(pid)
            with ws.lock:
                if ws.busy or ws.ai_running or ws.supp_running:
                    raise ValueError("项目任务正在运行，请等待完成后再删除。")
                if confirmation is not True or name != ws.info()["name"]:
                    raise ValueError("请再次确认并输入当前项目全名。")
                p = ws.project.resolve()
                if p != ws.project or p.parent != self.projects or not p.name.endswith("__" + pid):
                    raise ValueError("项目目录无效。")
                # Retire the entire workspace atomically, including any immutable releases.
                trash = self.projects / ".trash"
                trash.mkdir(exist_ok=True)
                os.rename(p, trash / p.name)
                self.open.pop(pid, None)
                selected = self.selected()
                write(self.projects / ".active.json", {"project_id": selected}, immutable=False)
                return {"deleted": True, "active_project": selected}
