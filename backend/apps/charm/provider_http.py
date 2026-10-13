"""Pooled provider POSTs without redirects, retries or stored credentials.

Keep the small urllib response interface used by the validated SSE parser.
Only completely consumed responses return an HTTP connection to the pool;
cancelled, malformed or oversized streams close their socket instead.
"""
from io import BytesIO
import os
from threading import Lock
from urllib.error import HTTPError, URLError

import urllib3

_lock = Lock()
_pool = None
_pid = None


def _manager():
    global _pool, _pid
    pid = os.getpid()
    with _lock:
        if _pool is None or _pid != pid:
            _pool = urllib3.PoolManager(num_pools=2, maxsize=24, block=True, retries=False)
            _pid = pid
        return _pool


class Response:
    def __init__(self, response):
        self.response = response
        self.exhausted = False

    def __enter__(self):
        return self

    def __exit__(self, *_exc):
        if not self.exhausted:
            self.response.close()
        self.response.release_conn()

    def read1(self, amount):
        try:
            data = self.response.read1(amount)
        except urllib3.exceptions.HTTPError:
            raise URLError("provider_transport") from None
        if not data:
            self.exhausted = True
        return data

    def __iter__(self):
        pending = b""
        while True:
            data = self.read1(16384)
            if not data:
                if pending:
                    yield pending
                return
            pending += data
            while b"\n" in pending:
                line, pending = pending.split(b"\n", 1)
                if len(line) > 65536:
                    raise ValueError("provider_line_limit")
                yield line + b"\n"
            if len(pending) > 65536:
                raise ValueError("provider_line_limit")


class Opener:
    def open(self, request, *, timeout=45):
        try:
            response = _manager().request(request.get_method(), request.full_url,
                body=request.data, headers=dict(request.header_items()),
                timeout=urllib3.Timeout(connect=min(timeout, 10), read=timeout),
                pool_timeout=min(timeout, 5), preload_content=False,
                redirect=False, retries=False)
        except urllib3.exceptions.HTTPError:
            raise URLError("provider_transport") from None
        if not 200 <= response.status < 300:
            # Bounded diagnostics remain available to the existing 400 parser.
            try:
                body = response.read(4096)
            except urllib3.exceptions.HTTPError:
                body = b""
            finally:
                response.close()
                response.release_conn()
            raise HTTPError(request.full_url, response.status, "provider_http",
                            response.headers, BytesIO(body))
        return Response(response)


def build_opener(*_handlers):
    # Redirects are disabled unconditionally, independent of urllib handlers.
    # The manager is process-scoped; authorization is always request-scoped.
    return Opener()
