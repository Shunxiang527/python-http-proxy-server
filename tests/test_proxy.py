"""使用本机源站和真实 TCP 连接测试代理，无需访问互联网。"""
from concurrent.futures import ThreadPoolExecutor
import hashlib
import http.client
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import socket
from socketserver import BaseRequestHandler, ThreadingTCPServer
from threading import Barrier, Event, Thread
import unittest

from proxy import BODY_LIMIT, ProxyServer

CHUNKED_DATA = b"socket-response-" * 5000
SLOW_ORIGIN = Event()


class Origin(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *_args):
        pass

    def respond(self, data, status=200):
        self.send_response(status)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Connection", "close, X-Origin-Hop")
        self.send_header("X-Origin-Hop", "local-only")
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(data)

    def do_GET(self):
        if self.path == "/chunked":
            self.send_response(200)
            self.send_header("Transfer-Encoding", "chunked")
            self.end_headers()
            for start in range(0, len(CHUNKED_DATA), 15000):
                block = CHUNKED_DATA[start:start + 15000]
                self.wfile.write(f"{len(block):X}\r\n".encode() + block + b"\r\n")
            self.wfile.write(b"0\r\n\r\n")
        elif self.path == "/slow":
            SLOW_ORIGIN.wait(8)
        elif self.path.startswith("/parallel/"):
            # 8 个请求都到达后才放行，串行代理无法通过这项测试。
            self.server.concurrent_arrivals.wait(timeout=4)
            self.respond(self.path.encode())
        elif self.path == "/missing":
            self.respond(b"not found", status=404)
        else:
            self.respond(json.dumps({
                "path": self.path,
                "host": self.headers.get("Host"),
                "via": self.headers.get("Via"),
                "hop_header": self.headers.get("X-Client-Hop"),
                "proxy_header": self.headers.get("Proxy-Authorization"),
            }).encode())

    def do_POST(self):
        self.respond(self.rfile.read(int(self.headers["Content-Length"])))

    def do_HEAD(self):
        self.respond(b"length=9")


class Echo(BaseRequestHandler):
    def handle(self):
        while data := self.request.recv(16384):
            self.request.sendall(data)


class ProxyTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.origin = cls.start(ThreadingHTTPServer(("127.0.0.1", 0), Origin))
        cls.origin.concurrent_arrivals = Barrier(8)
        cls.listener = cls.start(ProxyServer(("127.0.0.1", 0), io_timeout=3))
        cls.echo = cls.start(ThreadingTCPServer(("127.0.0.1", 0), Echo))
        cls.origin_name = f"127.0.0.1:{cls.origin.server_port}"
        cls.base_url = "http://" + cls.origin_name
        print(f"Local endpoints | proxy={cls.listener.server_address[1]}  "
              f"HTTP origin={cls.origin.server_port}  echo={cls.echo.server_address[1]}")

    @classmethod
    def start(cls, server):
        server.daemon_threads = True
        worker = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
        worker.start()
        cls.addClassCleanup(server.server_close)
        cls.addClassCleanup(worker.join, 2)
        cls.addClassCleanup(server.shutdown)
        return server

    @classmethod
    def tearDownClass(cls):
        SLOW_ORIGIN.set()

    def exchange(self, method, path, body=None, headers=None, chunked=False):
        connection = http.client.HTTPConnection(*self.listener.server_address, timeout=7)
        try:
            target = self.base_url + path
            outgoing = {"Host": self.origin_name}
            outgoing.update(headers or {})
            connection.request(method, target, body, outgoing, encode_chunked=chunked)
            response = connection.getresponse()
            return response.status, dict(response.getheaders()), response.read()
        finally:
            connection.close()

    def raw_request(self, data):
        with socket.create_connection(self.listener.server_address, timeout=7) as connection:
            connection.sendall(data)
            return self.read_to_close(connection)

    @staticmethod
    def read_to_close(connection):
        chunks = []
        while data := connection.recv(16384):
            chunks.append(data)
        return b"".join(chunks)

    def test_01_get_and_header_rewrite(self):
        status, headers, data = self.exchange("GET", "/items?q=socket%20proxy", headers={
            "Host": "example.invalid",
            "Connection": "X-Client-Hop", "X-Client-Hop": "local-only",
            "Proxy-Authorization": "DemoValue",
        })
        self.assertEqual(status, 200)
        decoded = json.loads(data)
        self.assertEqual(decoded["path"], "/items?q=socket%20proxy")
        self.assertEqual(decoded["host"], self.origin_name)
        self.assertTrue(decoded["via"].startswith("1.1 socket-proxy-"))
        self.assertIsNone(decoded["hop_header"])
        self.assertIsNone(decoded["proxy_header"])
        self.assertNotIn("X-Origin-Hop", headers)
        print("    GET 200 | query preserved; Host rewritten; hop fields stripped")

    def test_02_post_binary(self):
        payload = b"\x00\x01\xff\r\nsocket" * 1900
        status, headers, received = self.exchange("POST", "/echo", payload)
        self.assertEqual((status, received), (200, payload))
        self.assertEqual(int(headers["Content-Length"]), len(payload))
        print(f"    POST 200 | {len(payload)} bytes | SHA256 {hashlib.sha256(received).hexdigest()}")

    def test_03_post_chunked(self):
        status, headers, body = self.exchange("POST", "/echo", iter([b"Socket ", b"Proxy"]), chunked=True)
        self.assertEqual((status, body), (200, b"Socket Proxy"))
        self.assertEqual(headers["Content-Length"], "12")
        print("    chunked POST 200 | output body = Socket Proxy")

    def test_04_chunked_origin_response(self):
        status, headers, data = self.exchange("GET", "/chunked")
        self.assertEqual((status, data), (200, CHUNKED_DATA))
        self.assertEqual(headers["Transfer-Encoding"], "chunked")
        print(f"    GET 200 | chunked response = {len(data)} bytes")

    def test_05_head_metadata(self):
        status, headers, body = self.exchange("HEAD", "/")
        self.assertEqual((status, headers["Content-Length"], body), (200, "8", b""))
        print("    HEAD 200 | Content-Length = 8; response body = 0 bytes")

    def test_06_upstream_not_found(self):
        status, _, body = self.exchange("GET", "/missing")
        self.assertEqual((status, body), (404, b"not found"))
        print("    GET /missing -> 404 from origin")

    def test_07_connect_and_half_close(self):
        address = "127.0.0.1:" + str(self.echo.server_address[1])
        header = f"CONNECT {address} HTTP/1.1\r\nHost: {address}\r\n\r\n".encode()
        payload = b"\x00Socket tunnel\xff" * 57
        with socket.create_connection(self.listener.server_address, timeout=7) as connection:
            connection.sendall(header + payload)
            connection.shutdown(socket.SHUT_WR)
            head, separator, body = self.read_to_close(connection).partition(b"\r\n\r\n")
        self.assertEqual(separator, b"\r\n\r\n")
        self.assertEqual(head, b"HTTP/1.1 200 Connection Established")
        self.assertEqual(body, payload)
        print(f"    CONNECT 200 | {len(body)} bytes round-trip after client half-close")

    def test_08_concurrent_clients(self):
        def get_one(index):
            status, _, body = self.exchange("GET", f"/parallel/{index}")
            return status, body

        with ThreadPoolExecutor(max_workers=8) as workers:
            actual = list(workers.map(get_one, range(8)))
        self.assertEqual(actual, [(200, f"/parallel/{i}".encode()) for i in range(8)])
        print("    8 concurrent clients -> 8 HTTP 200 responses")

    def test_09_bad_request(self):
        transmission = self.raw_request(b"BAD REQUEST LINE\r\n\r\n")
        self.assertTrue(transmission.startswith(b"HTTP/1.1 400 "))
        print("    malformed request line -> 400")

    def test_10_conflicting_body_lengths(self):
        head = (f"POST {self.base_url}/echo HTTP/1.1\r\nHost: {self.origin_name}\r\n"
                "Content-Length: 0\r\nTransfer-Encoding: chunked\r\n\r\n")
        self.assertTrue(self.raw_request(head.encode()).startswith(b"HTTP/1.1 400 "))
        print("    conflicting body framing -> 400")

    def test_11_unavailable_origin(self):
        with socket.socket() as unused:
            unused.bind(("127.0.0.1", 0))
            host = f"127.0.0.1:{unused.getsockname()[1]}"
            head = f"GET http://{host}/ HTTP/1.1\r\nHost: {host}\r\n\r\n"
            self.assertTrue(self.raw_request(head.encode()).startswith(b"HTTP/1.1 502 "))
        print("    unavailable upstream -> 502")

    def test_12_upstream_timeout(self):
        status, _, _ = self.exchange("GET", "/slow")
        self.assertEqual(status, 504)
        print("    silent upstream with 3 s timeout -> 504")

    def test_13_oversize_body(self):
        head = (f"POST {self.base_url}/echo HTTP/1.1\r\nHost: {self.origin_name}\r\n"
                f"Content-Length: {BODY_LIMIT + 1}\r\n\r\n")
        self.assertTrue(self.raw_request(head.encode()).startswith(b"HTTP/1.1 413 "))
        print("    Content-Length > 1 MiB -> 413")


    def test_14_unsupported_http_version(self):
        head = f"GET {self.base_url}/ HTTP/9.9\r\nHost: {self.origin_name}\r\n\r\n"
        self.assertTrue(self.raw_request(head.encode()).startswith(b"HTTP/1.1 505 "))
        print("    well-formed but unsupported HTTP version -> 505")


if __name__ == "__main__":
    unittest.main(verbosity=2)
