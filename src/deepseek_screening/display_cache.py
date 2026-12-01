"""Small, change-aware JSON cache for list projections only, never inference admission."""
import copy
import threading
from collections import OrderedDict
from pathlib import Path
from .common import read


class DisplayJsonCache:
    def __init__(self, limit=2048):
        self.limit = limit
        self.entries = OrderedDict()
        self.lock = threading.RLock()

    @staticmethod
    def stamp(path):
        s = path.stat()
        return s.st_mtime_ns, s.st_ctime_ns, s.st_size, s.st_ino

    def load(self, path):
        path = Path(path)
        with self.lock:
            try:
                stamp = self.stamp(path)
            except FileNotFoundError:
                self.entries.pop(path, None)
                raise
            cached = self.entries.get(path)
            if cached is not None and cached[0] == stamp:
                self.entries.move_to_end(path)
                return copy.deepcopy(cached[1])
            value = read(path)
            # Atomic replacements during a read must not give an old value a new stamp.
            if self.stamp(path) == stamp:
                self.entries[path] = (stamp, value)
                self.entries.move_to_end(path)
                while len(self.entries) > self.limit:
                    self.entries.popitem(last=False)
            else:
                self.entries.pop(path, None)
            return copy.deepcopy(value)
