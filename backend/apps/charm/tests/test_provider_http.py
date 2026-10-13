"""Real loopback HTTP verifies pooling, incremental reads and no POST replay."""
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import socket
from threading import Event, Thread
from unittest.mock import patch
from urllib.error import HTTPError, URLError
from urllib.request import Request

from django.test import SimpleTestCase
import urllib3

from .. import provider_http


class ProviderPoolingTests(SimpleTestCase):
    def setUp(self):
        self.requests = []
        self.tail = Event()
        seen, tail = self.requests, self.tail

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *_args):
                pass

            def do_POST(self):
                body = self.rfile.read(int(self.headers.get("Content-Length", "0")))
                seen.append((self.client_address, self.path, self.headers.get("Authorization"), body))
                if self.path == "/drop":
                    self.connection.shutdown(socket.SHUT_RDWR)
                    self.connection.close()
                    return
                status = 302 if self.path == "/redirect" else 401 if self.path == "/unauthorized" else 200
                self.send_response(status)
                if status == 302:
                    self.send_header("Location", "/credential-sink")
                self.send_header("Content-Length", "12")
                self.end_headers()
                self.wfile.write(b"first\n")
                self.wfile.flush()
                if self.path == "/slow":
                    tail.wait(3)
                try:
                    self.wfile.write(b"last!\n")
                    self.wfile.flush()
                except OSError:
                    pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.thread = Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.manager = urllib3.PoolManager(num_pools=1, maxsize=1, block=True, retries=False)
        self.pool_patch = patch.object(provider_http, "_manager", return_value=self.manager)
        self.pool_patch.start()
        self.addCleanup(self.stop)

    def stop(self):
        self.tail.set()
        self.manager.clear()
        self.pool_patch.stop()
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(3)

    def request(self, path="/ok", key="first-account"):
        return Request(f"http://127.0.0.1:{self.server.server_port}{path}",
            data=b"request", headers={"Authorization": "Bearer " + key})

    def test_complete_responses_reuse_socket_but_never_previous_credentials(self):
        for key in ("first-account", "second-account"):
            with provider_http.build_opener().open(self.request(key=key)) as response:
                self.assertEqual(list(response), [b"first\n", b"last!\n"])
        self.assertEqual(self.requests[0][0], self.requests[1][0])
        self.assertEqual([item[2] for item in self.requests],
                         ["Bearer first-account", "Bearer second-account"])

    def test_first_line_is_available_before_response_finishes(self):
        with provider_http.build_opener().open(self.request("/slow")) as response:
            lines = iter(response)
            self.assertEqual(next(lines), b"first\n")
            self.assertFalse(self.tail.is_set())
            self.tail.set()
            self.assertEqual(list(lines), [b"last!\n"])

    def test_cancelled_stream_discards_socket_and_returns_pool_slot(self):
        with provider_http.build_opener().open(self.request("/slow")) as response:
            self.assertEqual(next(iter(response)), b"first\n")
        self.tail.set()
        with provider_http.build_opener().open(self.request()) as response:
            self.assertEqual(list(response), [b"first\n", b"last!\n"])
        self.assertNotEqual(self.requests[0][0], self.requests[1][0])

    def test_redirect_cannot_forward_authorization_and_errors_are_not_retried(self):
        for path, code in (("/redirect", 302), ("/unauthorized", 401)):
            with self.assertRaises(HTTPError) as caught:
                provider_http.build_opener().open(self.request(path))
            self.assertEqual(caught.exception.code, code)
        self.assertEqual([item[1] for item in self.requests], ["/redirect", "/unauthorized"])

    def test_dropped_paid_post_is_not_retried(self):
        with self.assertRaises(URLError):
            provider_http.build_opener().open(self.request("/drop"))
        self.assertEqual([item[1] for item in self.requests], ["/drop"])

    def test_pool_is_recreated_after_fork_without_default_authorization(self):
        with patch.object(provider_http, "_pool", None), patch.object(provider_http, "_pid", None), \
                patch.object(provider_http.os, "getpid", side_effect=[100, 100, 101]):
            # Unpatch only the getter; all work here constructs inert pools.
            manager = self.pool_patch.temp_original
            first, reused, child = manager(), manager(), manager()
            self.assertIs(first, reused)
            self.assertIsNot(first, child)
            self.assertFalse(first.headers)
            first.clear()
            child.clear()
