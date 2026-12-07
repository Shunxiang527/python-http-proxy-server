"""使用 TCP Socket 实现的本机 HTTP 正向代理。"""
import argparse
from collections.abc import Iterable
from dataclasses import dataclass
import http.client
from http import HTTPStatus
import logging
import re
import select
import socket
import socketserver
from urllib.parse import urlsplit

DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 8888
BUFFER_SIZE = 16 * 1024
HEADER_LIMIT = 32 * 1024
BODY_LIMIT = 1024 * 1024
TOKEN = re.compile(rb"[!#$%&'*+\-.^_\x60|~0-9A-Za-z]+")
HOP_HEADERS = {
    "connection", "proxy-connection", "keep-alive", "te", "trailer",
    "transfer-encoding", "upgrade", "proxy-authenticate", "proxy-authorization",
}

Headers = list[tuple[str, str]]


class ProxyError(Exception):
    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status


class SocketInput:
    """在 TCP 字节流中识别报文边界，并保留一次 recv 多读到的字节。"""

    def __init__(self, connection: socket.socket):
        self.connection = connection
        self.pending = bytearray()

    def line(self, limit: int = 8192) -> bytes | None:
        while True:
            end = self.pending.find(b"\r\n")
            if end >= 0 and end + 2 <= limit:
                result = bytes(self.pending[:end])
                del self.pending[:end + 2]
                return result
            if len(self.pending) >= limit:
                raise ProxyError(431, "HTTP line is too long")
            block = self.connection.recv(min(limit, BUFFER_SIZE))
            if not block:
                if self.pending:
                    raise ProxyError(400, "Incomplete HTTP line")
                return None
            self.pending.extend(block)

    def exact(self, size: int) -> bytes:
        while len(self.pending) < size:
            block = self.connection.recv(min(size - len(self.pending), BUFFER_SIZE))
            if not block:
                raise ProxyError(400, "Incomplete request body")
            self.pending.extend(block)
        result = bytes(self.pending[:size])
        del self.pending[:size]
        return result


@dataclass
class Request:
    method: str
    target: str
    version: str
    headers: Headers


def read_headers(reader: SocketInput) -> Headers:
    headers = []
    size = 0
    while True:
        line = reader.line()
        if line is None:
            raise ProxyError(400, "Incomplete HTTP header section")
        size += len(line) + 2
        if size > HEADER_LIMIT:
            raise ProxyError(431, "HTTP header section is too large")
        if not line:
            return headers
        name, sep, value = line.partition(b":")
        if not sep or not TOKEN.fullmatch(name) or not field_value_ok(value):
            raise ProxyError(400, "Invalid HTTP header")
        headers.append((name.decode("ascii"), value.strip(b" \t").decode("latin-1")))


def field_value_ok(value: bytes) -> bool:
    return all(byte == 9 or (byte >= 32 and byte != 127) for byte in value)


def read_request(reader: SocketInput) -> Request | None:
    line = reader.line()
    if line is None:
        return None
    parts = line.split(b" ")
    if len(parts) != 3 or not TOKEN.fullmatch(parts[0]):
        raise ProxyError(400, "Invalid request line")
    method, target, version = parts
    if not target or not all(33 <= byte <= 126 for byte in target):
        raise ProxyError(400, "Invalid request target")
    if not re.fullmatch(rb"HTTP/[0-9]\.[0-9]", version):
        raise ProxyError(400, "Invalid HTTP version syntax")
    if version not in (b"HTTP/1.0", b"HTTP/1.1"):
        raise ProxyError(505, "Use HTTP/1.0 or HTTP/1.1")
    headers = read_headers(reader)
    hosts = values(headers, "host")
    if len(hosts) > 1 or (version == b"HTTP/1.1" and not hosts) or hosts == [""]:
        raise ProxyError(400, "Expected one valid Host header")
    return Request(method.decode(), target.decode(), version.decode(), headers)


def values(headers: Headers, key: str) -> list[str]:
    return [value for name, value in headers if name.lower() == key]


def tokens(headers: Headers, key: str) -> list[str]:
    return [item.strip().lower() for value in values(headers, key) for item in value.split(",")]


def content_length(headers: Headers) -> int | None:
    fields = values(headers, "content-length")
    if not fields:
        return None
    if len(fields) != 1 or not re.fullmatch(r"[0-9]{1,19}", fields[0]):
        raise ProxyError(400, "Invalid Content-Length")
    return int(fields[0])


def read_body(reader: SocketInput, request: Request) -> bytes | None:
    length = content_length(request.headers)
    codings = tokens(request.headers, "transfer-encoding")
    if codings and length is not None:
        raise ProxyError(400, "Conflicting request body framing")
    if values(request.headers, "expect"):
        raise ProxyError(417, "Expect is unavailable")
    if codings:
        if codings != ["chunked"] or request.version != "HTTP/1.1":
            raise ProxyError(501, "Unsupported request transfer coding")
        return read_chunks(reader)
    if length is None:
        return None
    if length > BODY_LIMIT:
        raise ProxyError(413, "Request body exceeds 1 MiB")
    return reader.exact(length)


def read_chunks(reader: SocketInput) -> bytes:
    body = bytearray()
    while True:
        line = reader.line()
        size_text = line.split(b";", 1)[0] if line is not None else b""
        if not re.fullmatch(b"[0-9a-fA-F]{1,16}", size_text):
            raise ProxyError(400, "Invalid chunk size")
        size = int(size_text, 16)
        if size == 0:
            read_headers(reader)  # 消费尾部字段，转发时使用 Content-Length。
            return bytes(body)
        if len(body) + size > BODY_LIMIT:
            raise ProxyError(413, "Request body exceeds 1 MiB")
        body.extend(reader.exact(size))
        if reader.exact(2) != b"\r\n":
            raise ProxyError(400, "Invalid chunk boundary")


def endpoint(request: Request) -> tuple[str, int, str, str]:
    """返回上游主机、端口、请求路径与重新生成的 Host 值。"""
    raw = request.target
    if "#" in raw or "\\" in raw:
        raise ProxyError(400, "Invalid request target")
    try:
        if request.method == "CONNECT":
            parsed = urlsplit("//" + raw)
            if parsed.netloc != raw or parsed.port is None:
                raise ValueError
        else:
            if raw.startswith("/") or (raw == "*" and request.method == "OPTIONS"):
                hosts = values(request.headers, "host")
                authority = hosts[0] if hosts else ""
                if not re.fullmatch(r"[A-Za-z0-9.:\[\]-]+", authority):
                    raise ValueError
                parsed = urlsplit("http://" + authority + ("/" if raw == "*" else raw))
            else:
                parsed = urlsplit(raw)
            if parsed.scheme != "http":
                raise ProxyError(400, "Use an HTTP URL, or CONNECT for HTTPS")
        if not parsed.hostname or any(ch in parsed.netloc for ch in ("@", "%")):
            raise ValueError
        if not re.fullmatch(r"[A-Za-z0-9.:\[\]-]+", parsed.netloc):
            raise ValueError
        port = parsed.port if parsed.port is not None else 80
        if not 1 <= port <= 65535 or parsed.netloc.endswith(":"):
            raise ValueError
    except ValueError as exc:
        raise ProxyError(400, "Invalid target host or port") from exc
    path = parsed.path or "/"
    if raw == "*":
        path = "*"
    if "?" in raw:
        path += "?" + parsed.query
    return parsed.hostname, port, path, parsed.netloc


def forwardable(headers: Headers, rebuilt: set[str]) -> Iterable[tuple[str, str]]:
    excluded = HOP_HEADERS | rebuilt | set(tokens(headers, "connection"))
    return ((name, value) for name, value in headers if name.lower() not in excluded)


def send_head(
    client: socket.socket, version: str, status: int, headers: Headers,
    reason: str | None = None,
) -> None:
    if reason is None:
        try:
            reason = HTTPStatus(status).phrase
        except ValueError:
            reason = "Upstream response"
    fields = "".join(f"{name}: {value}\r\n" for name, value in headers)
    client.sendall(f"{version} {status} {reason}\r\n{fields}\r\n".encode("latin-1"))


def response_headers(
    response: http.client.HTTPResponse, request: Request, via: str,
) -> tuple[Headers, bool, bool]:
    if response.status < 200 or response.status > 599:
        raise ProxyError(502, "Unsupported upstream status")
    source = response.getheaders()
    if any(not TOKEN.fullmatch(k.encode("latin-1")) or not field_value_ok(v.encode("latin-1"))
           for k, v in source):
        raise ProxyError(502, "Invalid upstream header")
    codings = tokens(source, "transfer-encoding")
    length = content_length(source)
    if codings and (codings != ["chunked"] or length is not None or not response.chunked):
        raise ProxyError(502, "Unsupported upstream framing")

    headers = list(forwardable(source, {"content-length"}))
    headers += [("Via", via), ("Connection", "close")]
    has_body = request.method != "HEAD" and response.status not in (204, 205, 304)
    chunked = has_body and length is None and request.version == "HTTP/1.1"
    if response.status == 205:
        headers.append(("Content-Length", "0"))
    elif length is not None and response.status != 204:
        headers.append(("Content-Length", str(length)))
    if chunked:
        headers.append(("Transfer-Encoding", "chunked"))
    return headers, has_body, chunked


def forward_http(
    client: socket.socket, request: Request, origin: tuple[str, int, str, str],
    body: bytes | None, timeout: float, via: str,
) -> int:
    host, port, path, authority = origin
    upstream = http.client.HTTPConnection(host, port, timeout=timeout)
    try:
        # 发往源站的请求使用路径形式，并重新构造逐跳字段与报文长度。
        try:
            upstream.putrequest(request.method, path, skip_host=True, skip_accept_encoding=True)
            for name, value in forwardable(request.headers, {"host", "content-length"}):
                upstream.putheader(name, value)
            upstream.putheader("Host", authority)
            upstream.putheader("Via", via)
            upstream.putheader("Connection", "close")
            if body is not None:
                upstream.putheader("Content-Length", str(len(body)))
            upstream.endheaders(body)
            response = upstream.getresponse()
            headers, has_body, chunked = response_headers(response, request, via)
        except TimeoutError as exc:
            raise ProxyError(504, "Upstream response timed out") from exc
        except (OSError, http.client.HTTPException, ProxyError, ValueError) as exc:
            raise ProxyError(502, "Unable to read a valid upstream response") from exc

        try:
            send_head(client, request.version, response.status, headers)
            if has_body:
                send_response_body(client, response, chunked)
        except (OSError, http.client.HTTPException) as exc:
            logging.warning("Response interrupted: %s", type(exc).__name__)
        return response.status
    finally:
        upstream.close()


def send_response_body(client, response, chunked):
    while block := response.read(BUFFER_SIZE):
        if chunked:
            client.sendall(f"{len(block):X}\r\n".encode() + block + b"\r\n")
        else:
            client.sendall(block)
    if response.length:
        logging.warning("Upstream body ended with %d bytes missing", response.length)
    elif chunked:
        client.sendall(b"0\r\n\r\n")


def tunnel(
    client: socket.socket, upstream: socket.socket, pending: bytes, timeout: float,
) -> None:
    """在两条 TCP 连接间转发字节，并把单向 EOF 传递给对端。"""
    if pending:
        upstream.sendall(pending)
    peers = {client: upstream, upstream: client}
    while peers:
        readable, _, _ = select.select(list(peers), [], [], timeout)
        if not readable:
            return
        for sender in readable:
            receiver = peers[sender]
            data = sender.recv(BUFFER_SIZE)
            if data:
                receiver.sendall(data)
            else:
                receiver.shutdown(socket.SHUT_WR)
                del peers[sender]


class ProxyHandler(socketserver.BaseRequestHandler):
    def handle(self) -> None:
        client = self.request
        timeout = self.server.io_timeout
        client.settimeout(timeout)
        reader = SocketInput(client)
        version = "HTTP/1.1"
        try:
            request = read_request(reader)
            if request is None:
                return
            version = request.version
            host, port, path, authority = endpoint(request)
            via = "1.1 " + self.server.via_name
            if any(self.server.via_name in item.split() for item in tokens(request.headers, "via")):
                raise ProxyError(400, "Proxy forwarding loop")
            if port == self.server.server_address[1] and host in {"127.0.0.1", "localhost", "::1"}:
                raise ProxyError(400, "Proxy cannot be its own target")
            if "upgrade" in tokens(request.headers, "connection"):
                raise ProxyError(501, "Protocol upgrade is unavailable")

            if request.method == "CONNECT":
                length = content_length(request.headers)
                if length not in (None, 0) or values(request.headers, "transfer-encoding"):
                    raise ProxyError(400, "CONNECT does not accept a request body")
                self.connect_tunnel(client, reader, version, host, port, timeout)
                status = 200
            else:
                body = read_body(reader, request)
                status = forward_http(client, request, (host, port, path, authority), body, timeout, via)
            logging.info("%s %s:%d -> %d", request.method, host, port, status)
        except ProxyError as exc:
            self.reject(client, version, exc.status, str(exc))
        except TimeoutError:
            self.reject(client, version, 408, "Client request timed out")
        except OSError as exc:
            logging.info("Client connection ended: %s", type(exc).__name__)

    def connect_tunnel(self, client, reader, version, host, port, timeout):
        try:
            upstream = socket.create_connection((host, port), timeout=timeout)
        except TimeoutError as exc:
            raise ProxyError(504, "Upstream connection timed out") from exc
        except OSError as exc:
            raise ProxyError(502, "Cannot open upstream connection") from exc
        with upstream:
            try:
                send_head(client, version, 200, [], "Connection Established")
                tunnel(client, upstream, bytes(reader.pending), timeout)
            except OSError as exc:
                logging.info("Tunnel ended: %s", type(exc).__name__)

    @staticmethod
    def reject(client: socket.socket, version: str, status: int, message: str) -> None:
        logging.info("Rejected -> %d %s", status, message)
        body = (message + "\n").encode()
        try:
            send_head(client, version, status, [
                ("Content-Type", "text/plain; charset=utf-8"),
                ("Content-Length", str(len(body))),
                ("Connection", "close"),
            ])
            client.sendall(body)
        except OSError:
            pass


class ProxyServer(socketserver.ThreadingTCPServer):
    daemon_threads = True
    request_queue_size = 32

    def __init__(self, address: tuple[str, int], io_timeout: float = 10):
        self.io_timeout = io_timeout
        super().__init__(address, ProxyHandler)
        self.via_name = f"socket-proxy-{self.server_address[1]}"


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port", type=int, default=DEFAULT_PORT, help=f"监听端口，默认 {DEFAULT_PORT}")
    args = parser.parse_args()
    if not 0 <= args.port <= 65535:
        parser.error("--port 必须处于 0–65535")
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s")
    with ProxyServer((DEFAULT_HOST, args.port)) as server:
        logging.info("HTTP proxy listening on %s:%d", *server.server_address)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            logging.info("Proxy stopped")


if __name__ == "__main__":
    main()
