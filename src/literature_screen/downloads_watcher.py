"""Poll the selected project's Downloads folder. A stable file is only a capture proposal."""
import threading
import time
import uuid
from pathlib import Path

from deepseek_screening.common import now
from deepseek_screening.supplementary import TYPES as ALLOWED


class DownloadsWatcher:
    def __init__(self, clock=time.monotonic):
        self.clock = clock
        self.lock = threading.RLock()
        self.scope = None
        self.known = {}
        self.pending = {}
        self.events = {}
        self.source_id = None
        self.armed_until = 0
        self.available = False

    def snapshot(self, folder):
        snapshot = {}
        try:
            for path in folder.iterdir():
                if path.suffix.lower() not in ALLOWED or not path.is_file() or path.is_symlink():
                    continue
                try:
                    stat = path.stat()
                    snapshot[path] = (stat.st_size, stat.st_mtime_ns)
                except OSError:
                    continue
            self.available = True
        except OSError:
            self.available = False
        return snapshot

    def configure(self, ws, folder, enabled):
        with self.lock:
            folder = Path(folder or Path.home() / "Downloads").resolve()
            scope = (ws.project if ws else None, folder, enabled)
            if scope != self.scope:
                self.scope = scope
                self.known = self.snapshot(folder) if ws and enabled else {}
                self.pending.clear()
                self.events.clear()
                self.source_id = None
                self.armed_until = 0

    def arm(self, sid):
        with self.lock:
            self.poll()
            self.known = self.snapshot(self.scope[1])
            self.source_id = sid
            self.armed_until = self.clock() + 900

    def poll(self):
        with self.lock:
            if not self.scope:
                return []
            project, folder, enabled = self.scope
            current = self.clock()
            if current >= self.armed_until:
                self.source_id = None
            if project and (enabled or self.source_id):
                snapshot = self.snapshot(folder)
                if self.available:
                    self.events = {key: event for key, event in self.events.items()
                                   if snapshot.get(Path(event["path"])) == (event["size"], event["mtime_ns"])}
                for path, stamp in snapshot.items():
                    if self.known.get(path) != stamp:
                        self.pending[path] = (stamp, current, self.source_id)
                self.known = snapshot
                for path, (stamp, since, sid) in list(self.pending.items()):
                    if path not in snapshot:
                        self.pending.pop(path)
                    elif current - since >= 0.5 and stamp[0]:
                        self.pending.pop(path)
                        event_id = uuid.uuid4().hex
                        self.events[event_id] = {"id": event_id, "filename": path.name, "path": str(path),
                                                 "size": stamp[0], "mtime_ns": stamp[1],
                                                 "detected_at": now(), "source_id": sid}
            return list(self.events.values())

    def take(self, event_id, *, dismiss=False):
        with self.lock:
            event = self.events.get(event_id)
            if not event:
                raise ValueError("下载捕获已失效。")
            if dismiss:
                self.events.pop(event_id)
            else:
                path = Path(event["path"])
                stat = path.stat()
                if path.resolve().parent != self.scope[1] or (stat.st_size, stat.st_mtime_ns) != (event["size"], event["mtime_ns"]):
                    raise ValueError("下载文件已变化，请重新捕获。")
            return event
