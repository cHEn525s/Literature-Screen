"""Reuse a bounded set of HTTP threads instead of a new native thread per poll."""
from concurrent.futures import ThreadPoolExecutor
from http.server import HTTPServer
import threading


class WorkbenchHTTPServer(HTTPServer):
    request_queue_size=32

    def __init__(self,*args,workers=8,**kwargs):
        super().__init__(*args,**kwargs)
        self.executor=ThreadPoolExecutor(max_workers=workers,thread_name_prefix='workbench-http')
        self.slots=threading.BoundedSemaphore(workers*2)

    def process_request(self,request,client_address):
        if not self.slots.acquire(blocking=False):
            self.shutdown_request(request)
            return
        try:self.executor.submit(self._handle,request,client_address)
        except BaseException:
            self.slots.release();self.shutdown_request(request);raise

    def _handle(self,request,client_address):
        try:
            request.settimeout(600)
            self.finish_request(request,client_address)
        except Exception:self.handle_error(request,client_address)
        finally:
            self.shutdown_request(request)
            self.slots.release()

    def server_close(self):
        super().server_close()
        self.executor.shutdown(wait=True)
