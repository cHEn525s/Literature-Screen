"""Share model request slots while keeping each run's budget in its own ledger."""
from collections import Counter
from contextlib import contextmanager
from threading import Condition


class ModelRequests:
    def __init__(self):
        self.changed = Condition()
        self.limit = 1
        self.in_flight = Counter()

    def configure(self, limit):
        with self.changed:
            self.limit = limit
            self.changed.notify_all()

    def wake(self):
        with self.changed:
            self.changed.notify_all()

    @contextmanager
    def reserve(self, store, run_id, sid, version, amount, stop):
        request = None
        with self.changed:
            while not stop.is_set():
                if self.in_flight.total() < self.limit:
                    try:
                        request = store.reserve(run_id, sid, version, amount, allow_previous_unknown=True,
                                                max_in_flight=self.limit)
                    except ValueError as exc:
                        # The current run may recover unused budget when its outstanding requests settle.
                        if str(exc) != "budget limit":
                            raise
                        if not self.in_flight[run_id]:
                            stop.set()
                            raise
                    else:
                        self.in_flight[run_id] += 1
                        break
                self.changed.wait()
        try:
            yield request
        finally:
            if request:
                with self.changed:
                    self.in_flight[run_id] -= 1
                    if not self.in_flight[run_id]:
                        del self.in_flight[run_id]
                    self.changed.notify_all()
