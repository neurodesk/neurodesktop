"""Tests for the hosted-webapp redirect server fallback.

``external_webapp_redirect.py`` is installed at
``/opt/neurodesktop/external_webapp_redirect.py`` and is the command
``generate_jupyter_config.py`` registers for every ``direct_url`` webapp. It
binds a tiny redirect server that answers ``GET``/``HEAD`` on a proxied path.

The security-relevant behavior is ``validate_url``: it must reject any scheme
that is not ``http``/``https``, any URL with no host or an invalid port, raw
control characters that could split the ``Location`` header, and non-ASCII
characters that ``BaseHTTPRequestHandler.send_header`` cannot serialize safely.
A misconfigured or maliciously crafted ``direct_url`` therefore cannot turn the
fallback into an unsafe or broken redirect response. The handler must then emit
a ``302`` redirecting to the validated target, ignoring the request path.
"""

from http.client import HTTPConnection
from http.server import HTTPServer

import pytest

from testlib import load_source_module


def _load_redirect_module():
    return load_source_module(
        "external_webapp_redirect",
        "/opt/neurodesktop/external_webapp_redirect.py",
        "config/jupyter/external_webapp_redirect.py",
    )


@pytest.mark.parametrize("method,target", [
    ("GET", "https://calmar.neurodesk.org/?x=1&y=2"),
    ("HEAD", "http://localhost:8080/path?q=1"),
    ("GET", "HTTPS://example.org/path"),
])
def test_proxy_request_redirects_only_to_the_configured_target(monkeypatch, method, target):
    module = _load_redirect_module()
    monkeypatch.setattr("sys.argv", ["redirect", "--url", target, "--port", "8090"])

    responses = []

    class OneRequest(HTTPServer):
        def __init__(self, address, handler):
            assert address == ("127.0.0.1", 8090)
            # Let the OS reserve a free port instead of competing for 8090.
            super().__init__((address[0], 0), handler)

        def serve_forever(self):
            with self:
                self.timeout = 5
                client = HTTPConnection(*self.server_address, timeout=5)
                try:
                    client.request(method, "/../../other?next=https://other.invalid/")
                    self.handle_request()
                    with client.getresponse() as response:
                        responses.append(
                            (response.status, response.headers.get_all("Location"), response.read())
                        )
                finally:
                    client.close()

    monkeypatch.setattr(module, "ThreadingHTTPServer", OneRequest)
    module.main()
    assert responses == [(302, [target], b"")]


@pytest.mark.parametrize(
    "url",
    [
        "javascript:alert(document.cookie)",
        "file:///etc/passwd",
        "data:text/html,<script>1</script>",
        "ftp://example.com/",
        "/relative/path",
        "//example.com/no-scheme",
        "https://",
        "https://@",
        "http:///path",
        "https://example.com/\r\nX-Injected: yes",
        "https://example.com/\tbad-path",
        "https://example.com/\x7f",
        "HTTPS://example.org/\u2603",
        "https://example.org/\u2603",
        "https://example.org/item-\u00e9",
        "https://example.org:bad/",
        "https://example.org:99999/",
        "",
    ],
)
def test_invalid_target_is_rejected_before_binding(monkeypatch, url):
    module = _load_redirect_module()
    monkeypatch.setattr("sys.argv", ["redirect", "--url", url, "--port", "8090"])

    def unexpected_server_start(*args, **kwargs):
        pytest.fail("server must not be constructed for an unsafe redirect URL")

    monkeypatch.setattr(module, "ThreadingHTTPServer", unexpected_server_start)
    with pytest.raises(SystemExit, match="Invalid redirect URL"):
        module.main()
