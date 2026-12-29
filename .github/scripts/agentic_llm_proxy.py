"""Host-side Unix-socket reverse proxy that injects LLM API keys outside the container."""

import http.client
from http.server import BaseHTTPRequestHandler
import json
import os
from pathlib import Path
import socketserver
import ssl
import threading
from urllib.parse import urlsplit


MAX_REQUEST_BYTES = 16 * 1024 * 1024
UPSTREAM_TIMEOUT = 600

PROVIDERS = {
    "openai": {
        "env_var": "OPENAI_API_KEY",
        "upstream_host": "api.openai.com",
        "upstream_port": 443,
        "use_tls": True,
        "allowed_paths": frozenset({"/v1/responses", "/v1/chat/completions"}),
        "auth_header": "Authorization",
        "auth_prefix": "Bearer ",
        "forward_request_headers": {
            "content-type": "Content-Type",
            "accept": "Accept",
            "user-agent": "User-Agent",
            "openai-beta": "OpenAI-Beta",
        },
        "forward_response_headers": {
            "content-type": "Content-Type",
            "cache-control": "Cache-Control",
            "openai-version": "OpenAI-Version",
            "openai-processing-ms": "OpenAI-Processing-Ms",
            "x-request-id": "X-Request-Id",
            "retry-after": "Retry-After",
        },
    },
    "anthropic": {
        "env_var": "ANTHROPIC_API_KEY",
        "upstream_host": "api.anthropic.com",
        "upstream_port": 443,
        "use_tls": True,
        "allowed_paths": frozenset({"/v1/messages", "/v1/messages/count_tokens"}),
        "auth_header": "x-api-key",
        "auth_prefix": "",
        "forward_request_headers": {
            "content-type": "Content-Type",
            "accept": "Accept",
            "user-agent": "User-Agent",
            "anthropic-version": "Anthropic-Version",
            "anthropic-beta": "Anthropic-Beta",
        },
        "forward_response_headers": {
            "content-type": "Content-Type",
            "cache-control": "Cache-Control",
            "request-id": "Request-Id",
            "retry-after": "Retry-After",
            "anthropic-ratelimit-requests-remaining": "Anthropic-Ratelimit-Requests-Remaining",
            "anthropic-ratelimit-tokens-remaining": "Anthropic-Ratelimit-Tokens-Remaining",
        },
    },
}


def parse_model_spec(spec):
    if not isinstance(spec, str) or "/" not in spec:
        raise ValueError(
            "AGENTIC_MODEL must use provider/model format (for example openai/gpt-5.6-sol or anthropic/claude-sonnet-4-6)"
        )
    provider, model = spec.split("/", 1)
    provider = provider.strip()
    model = model.strip()
    if provider not in PROVIDERS:
        supported = ", ".join(sorted(PROVIDERS))
        raise ValueError(f"Unsupported agentic provider {provider!r}; expected one of: {supported}")
    model_id = model.split("#", 1)[0]
    if not model_id or any(ch.isspace() for ch in model):
        raise ValueError(f"Invalid agentic model specification: {spec!r}")
    return provider, model


def validate_api_key(provider, api_key):
    env_var = PROVIDERS[provider]["env_var"]
    if (
        not isinstance(api_key, str)
        or len(api_key) < 20
        or any(ch.isspace() for ch in api_key)
    ):
        raise ValueError(f"Worker needs a usable {provider} API key in {env_var}")
    return api_key


def _sanitize_header_value(value):
    if not isinstance(value, str):
        return None
    if "\r" in value or "\n" in value:
        return None
    cleaned = value.replace("\r", "").replace("\n", "").strip()
    if not cleaned or any((ord(ch) < 0x20 and ch != "\t") or ord(ch) == 0x7F for ch in cleaned):
        return None
    return cleaned


def _is_allowed_target(path_and_query, allowed_paths):
    if not path_and_query or not path_and_query.startswith("/"):
        return False
    parts = urlsplit(path_and_query)
    if parts.scheme or parts.netloc:
        return False
    if ".." in parts.path.split("/") or "\\" in parts.path:
        return False
    return parts.path in allowed_paths


class _UnixHTTPServer(socketserver.ThreadingMixIn, socketserver.UnixStreamServer):
    daemon_threads = True
    allow_reuse_address = True


class HostLLMProxy:
    """Serve an allowlisted HTTPS LLM endpoint over a private host Unix socket."""

    def __init__(
        self,
        socket_path,
        provider,
        api_key,
        *,
        upstream_host=None,
        upstream_port=None,
        use_tls=None,
        timeout=UPSTREAM_TIMEOUT,
    ):
        if provider not in PROVIDERS:
            raise ValueError(f"Unsupported provider: {provider}")
        self.socket_path = Path(socket_path)
        self.provider = provider
        self.api_key = validate_api_key(provider, api_key)
        config = PROVIDERS[provider]
        self.upstream_host = upstream_host or config["upstream_host"]
        self.upstream_port = config["upstream_port"] if upstream_port is None else upstream_port
        self.use_tls = config["use_tls"] if use_tls is None else use_tls
        self.allowed_paths = config["allowed_paths"]
        self.auth_header = config["auth_header"]
        self.auth_prefix = config["auth_prefix"]
        self.forward_request_headers = config["forward_request_headers"]
        self.forward_response_headers = config["forward_response_headers"]
        self.timeout = timeout
        self._server = None
        self._thread = None

    def _make_handler(self):
        proxy = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def _reject(self, status, message):
                payload = json.dumps({"error": {"message": message}}).encode("utf-8")
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(payload)))
                self.send_header("Connection", "close")
                self.end_headers()
                self.wfile.write(payload)
                self.close_connection = True

            def _read_request_body(self):
                transfer = self.headers.get("Transfer-Encoding", "").lower()
                if "chunked" in transfer:
                    chunks = bytearray()
                    while True:
                        line = self.rfile.readline(1024)
                        if not line:
                            raise ValueError("Truncated chunked request")
                        size = int(line.split(b";", 1)[0].strip(), 16)
                        if size == 0:
                            # Consume trailing CRLF / trailers until empty line.
                            while True:
                                trailer = self.rfile.readline(4096)
                                if not trailer or trailer in (b"\r\n", b"\n"):
                                    break
                            return bytes(chunks)
                        if len(chunks) + size > MAX_REQUEST_BYTES:
                            raise OverflowError("Request body exceeds limit")
                        data = self.rfile.read(size)
                        if len(data) != size:
                            raise ValueError("Truncated chunk payload")
                        chunks.extend(data)
                        self.rfile.readline(4)
                raw_length = self.headers.get("Content-Length")
                if raw_length is None:
                    return b""
                length = int(raw_length)
                if length < 0 or length > MAX_REQUEST_BYTES:
                    raise OverflowError("Request body exceeds limit")
                return self.rfile.read(length) if length else b""

            def do_POST(self):
                if not _is_allowed_target(self.path, proxy.allowed_paths):
                    self._reject(403, "Endpoint path is not allowed by host LLM proxy")
                    return
                try:
                    body = self._read_request_body()
                except OverflowError:
                    self._reject(413, "Request body exceeds proxy limit")
                    return
                except ValueError:
                    self._reject(400, "Malformed request body")
                    return

                headers = {
                    proxy.auth_header: f"{proxy.auth_prefix}{proxy.api_key}",
                    "Content-Length": str(len(body)),
                    "Connection": "close",
                }
                for key, value in self.headers.items():
                    canonical = proxy.forward_request_headers.get(key.lower())
                    if canonical is not None:
                        safe_value = _sanitize_header_value(value)
                        if safe_value is not None:
                            headers[canonical] = safe_value
                headers.setdefault("Content-Type", "application/json")

                conn = None
                try:
                    if proxy.use_tls:
                        conn = http.client.HTTPSConnection(
                            proxy.upstream_host,
                            proxy.upstream_port,
                            timeout=proxy.timeout,
                            context=ssl.create_default_context(),
                        )
                    else:
                        conn = http.client.HTTPConnection(
                            proxy.upstream_host,
                            proxy.upstream_port,
                            timeout=proxy.timeout,
                        )
                    conn.request("POST", self.path, body=body, headers=headers)
                    resp = conn.getresponse()

                    is_chunked = "chunked" in resp.getheader("Transfer-Encoding", "").lower()
                    raw_content_length = resp.getheader("Content-Length")
                    parsed_length = None
                    if raw_content_length is not None:
                        stripped_length = raw_content_length.strip()
                        if stripped_length.isdigit():
                            parsed_length = int(stripped_length)
                    stream_chunked = is_chunked or parsed_length is None

                    self.send_response(resp.status)
                    for key, value in resp.getheaders():
                        canonical = proxy.forward_response_headers.get(key.lower())
                        if canonical is not None:
                            safe_value = _sanitize_header_value(value)
                            if safe_value is not None:
                                self.send_header(canonical, safe_value)
                    if stream_chunked:
                        self.send_header("Transfer-Encoding", "chunked")
                    else:
                        self.send_header("Content-Length", str(parsed_length))
                    self.send_header("Connection", "close")
                    self.end_headers()

                    while True:
                        chunk = resp.read1(16384)
                        if not chunk:
                            break
                        if stream_chunked:
                            self.wfile.write(f"{len(chunk):x}\r\n".encode("ascii"))
                            self.wfile.write(chunk)
                            self.wfile.write(b"\r\n")
                        else:
                            self.wfile.write(chunk)
                        self.wfile.flush()
                    if stream_chunked:
                        self.wfile.write(b"0\r\n\r\n")
                        self.wfile.flush()
                    self.close_connection = True
                except OSError:
                    try:
                        self._reject(502, "Upstream LLM request failed")
                    except OSError:
                        pass
                finally:
                    if conn is not None:
                        conn.close()

            def do_GET(self):
                self._reject(403, "Method not allowed by host LLM proxy")

            def do_PUT(self):
                self._reject(403, "Method not allowed by host LLM proxy")

            def do_DELETE(self):
                self._reject(403, "Method not allowed by host LLM proxy")

            def do_HEAD(self):
                self._reject(403, "Method not allowed by host LLM proxy")

            def do_OPTIONS(self):
                self._reject(403, "Method not allowed by host LLM proxy")

            def do_PATCH(self):
                self._reject(403, "Method not allowed by host LLM proxy")

            def do_CONNECT(self):
                self._reject(403, "Tunneling is not allowed by host LLM proxy")

            def log_message(self, format, *args):
                pass

        return Handler

    def __enter__(self):
        self.socket_path.parent.mkdir(parents=True, exist_ok=True)
        self.socket_path.parent.chmod(0o700)
        self.socket_path.unlink(missing_ok=True)
        bind_address = str(self.socket_path)
        dir_fd = None
        if len(bind_address.encode("utf-8")) >= 100 and Path("/proc/self/fd").is_dir():
            dir_fd = os.open(self.socket_path.parent, os.O_RDONLY | os.O_DIRECTORY)
            bind_address = f"/proc/self/fd/{dir_fd}/{self.socket_path.name}"
        try:
            self._server = _UnixHTTPServer(bind_address, self._make_handler())
        finally:
            if dir_fd is not None:
                os.close(dir_fd)
        os.chmod(self.socket_path, 0o600)
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        self._thread.start()
        return self

    def __exit__(self, exc_type, exc, tb):
        if self._server is not None:
            self._server.shutdown()
            self._server.server_close()
            self._server = None
        self.socket_path.unlink(missing_ok=True)
