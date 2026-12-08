"""Read public HTTP(S) pages with DNS validation and pinned connections."""

from __future__ import annotations

import http.client
import ipaddress
import math
import re
import socket
import ssl
import threading
import time
from collections.abc import Callable
from concurrent.futures import Future
from contextlib import ExitStack, contextmanager
from html.parser import HTMLParser
from typing import Any
from urllib.parse import unquote, urljoin, urlsplit, urlunsplit
from urllib.request import Request

from oksoko.connectors import ConnectorError, ToolConnector
from oksoko.security import redact_secrets

_Address = ipaddress.IPv4Address | ipaddress.IPv6Address
_DNS_LABEL = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?")
_REDIRECT_STATUSES = frozenset({301, 302, 303, 307, 308})
_GLOBAL_IPV6 = ipaddress.IPv6Network("2000::/3")
# Cover special-use ranges that older Python versions may report as global.
_SPECIAL_NETWORKS = tuple(map(ipaddress.ip_network, (
    "168.63.129.16/32",  # Azure platform virtual IP
    "192.0.0.0/24", "192.88.99.0/24",
    "2001::/23", "2002::/16", "3fff::/20",
)))
_BLOCK_TAGS = frozenset({
    "article", "blockquote", "br", "div", "footer", "h1", "h2", "h3", "h4", "h5", "h6",
    "header", "hr", "li", "main", "p", "pre", "section", "table", "td", "th", "tr",
})
_HIDDEN_TAGS = frozenset({"head", "script", "style", "template", "noscript", "svg"})
# OS DNS calls cannot be cancelled portably. Bound caller latency and outstanding lookups.
_DNS_SLOTS = threading.BoundedSemaphore(8)


class _PageText(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.title: list[str] = []
        self.text: list[str] = []
        self._hidden: list[str] = []
        self._in_title = False

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag == "body" and self._hidden == ["head"]:
            self._hidden.pop()
        if tag == "title" and self._hidden in ([], ["head"]):
            self._in_title = True
        elif tag in _HIDDEN_TAGS:
            self._hidden.append(tag)
        elif tag in _BLOCK_TAGS and not self._hidden and not self._in_title:
            self.text.append(" ")

    def handle_endtag(self, tag: str) -> None:
        if tag == "title":
            self._in_title = False
        elif self._hidden:
            if tag == self._hidden[-1]:
                self._hidden.pop()
        elif tag in _BLOCK_TAGS:
            self.text.append(" ")

    def handle_data(self, data: str) -> None:
        if self._in_title and self._hidden in ([], ["head"]):
            self.title.append(data)
        elif not self._hidden:
            self.text.append(data)


def _validate_url_characters(value: str) -> None:
    if (type(value) is not str or not 1 <= len(value) <= 8192 or not value.isascii()
            or "\\" in value or any(ord(char) <= 32 or ord(char) == 127 for char in value)):
        raise ConnectorError("Invalid Web Research URL")


def _validate_url(value: str) -> tuple[str, str, int]:
    _validate_url_characters(value)
    try:
        parts = urlsplit(value)
        host = parts.hostname
        port = parts.port
    except ValueError:
        raise ConnectorError("Invalid Web Research URL") from None
    if parts.scheme not in {"http", "https"} or not host or "@" in parts.netloc:
        raise ConnectorError("Web Research requires an HTTP(S) URL without credentials")
    if port == 0 or parts.netloc.endswith(":") or "%" in host:
        raise ConnectorError("Invalid Web Research host or port")
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        address = None
    if address is None:
        host = host.removesuffix(".")
        if (len(host) > 253 or parts.netloc.startswith("[")
                or not all(_DNS_LABEL.fullmatch(label) for label in host.split("."))):
            raise ConnectorError("Invalid Web Research host")
    authority = f"[{host}]" if isinstance(address, ipaddress.IPv6Address) else host
    if port is not None:
        authority += f":{port}"
    target = urlunsplit((parts.scheme, authority, parts.path or "/", parts.query, ""))
    return target, host, port if port is not None else (443 if parts.scheme == "https" else 80)


def _public_address(host: str) -> _Address:
    address = ipaddress.ip_address(host)
    if isinstance(address, ipaddress.IPv6Address) and address.ipv4_mapped is not None:
        address = address.ipv4_mapped
    if (getattr(address, "scope_id", None) is not None
            or not address.is_global or address.is_private or address.is_loopback or address.is_link_local
            or address.is_multicast or address.is_unspecified or address.is_reserved
            or (address.version == 6 and address not in _GLOBAL_IPV6)
            or any(address in network for network in _SPECIAL_NETWORKS)):
        raise ConnectorError("Web Research destination is not a public IP address")
    return address


def _resolve(host: str, port: int, resolver: Callable[..., Any]) -> tuple[_Address, ...]:
    try:
        ipaddress.ip_address(host)
    except ValueError:
        try:
            results = resolver(host, port, type=socket.SOCK_STREAM)
            addresses = tuple(dict.fromkeys(_public_address(result[4][0]) for result in results))
        except ConnectorError:
            raise
        except Exception:
            raise ConnectorError("Web Research DNS resolution failed") from None
        if not addresses:
            raise ConnectorError("Web Research DNS resolution returned no addresses")
        return addresses
    return (_public_address(host),)


def _remaining(deadline: float) -> float:
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise TimeoutError
    return remaining


def _addresses(
    host: str, port: int, resolver: Callable[..., Any], deadline: float,
) -> tuple[_Address, ...]:
    _remaining(deadline)
    if not _DNS_SLOTS.acquire(blocking=False):
        raise ConnectorError("DNS resolver is busy")
    result: Future[tuple[_Address, ...]] = Future()

    def lookup() -> None:
        try:
            result.set_result(_resolve(host, port, resolver))
        except Exception as exc:
            result.set_exception(exc)
        finally:
            _DNS_SLOTS.release()

    try:
        threading.Thread(target=lookup, daemon=True).start()
    except RuntimeError:
        _DNS_SLOTS.release()
        raise
    return result.result(timeout=_remaining(deadline))


def _connect(addresses: tuple[_Address, ...], port: int, deadline: float) -> socket.socket:
    for address in addresses:
        family = socket.AF_INET6 if address.version == 6 else socket.AF_INET
        sock = socket.socket(family, socket.SOCK_STREAM)
        try:
            sock.settimeout(_remaining(deadline))
            # The validated numeric address is used directly, without a second DNS lookup.
            target = (str(address), port, 0, 0) if family == socket.AF_INET6 else (str(address), port)
            sock.connect(target)
            return sock
        except OSError:
            sock.close()
    raise OSError("Unable to connect to the validated Web Research addresses")


def _interrupt(sock: socket.socket) -> None:
    try:
        sock.shutdown(socket.SHUT_RDWR)
    except OSError:
        pass


@contextmanager
def _open_pinned(request: Request, addresses: tuple[_Address, ...], *, timeout: float):
    """Open exactly one request, with direct transport and the original HTTP/TLS hostname."""
    deadline = time.monotonic() + timeout
    target = urlsplit(request.full_url)
    port = target.port or (443 if target.scheme == "https" else 80)
    connection = http.client.HTTPConnection(target.hostname, port)
    connection.auto_open = False
    with ExitStack() as stack:
        stack.callback(connection.close)
        sock = stack.enter_context(_connect(addresses, connection.port, deadline))
        if request.type == "https":
            sock.settimeout(_remaining(deadline))
            context = ssl.create_default_context()
            sock = stack.enter_context(context.wrap_socket(sock, server_hostname=connection.host))
        connection.sock = sock
        remaining = _remaining(deadline)
        sock.settimeout(remaining)
        # Socket timeouts limit inactivity. The deadline also stops slow-drip headers and bodies.
        timer = threading.Timer(remaining, _interrupt, args=(sock,))
        timer.daemon = True
        timer.start()
        stack.callback(timer.cancel)
        connection.request(request.get_method(), request.selector, body=request.data, headers={"Host": request.host, **dict(request.header_items())})
        with connection.getresponse() as response:
            yield response
        _remaining(deadline)


def _citation(url: str) -> str:
    # Preserve ordinary query strings. Sensitive decoded URL components need redaction too.
    decoded = unquote(url)
    clean_decoded = redact_secrets(decoded)
    return redact_secrets(url) if clean_decoded == decoded else clean_decoded


class WebResearchConnector(ToolConnector):
    """Fetch a public page. The only parameter for fetch_page is url.

    An injected resolver uses the socket.getaddrinfo signature. An injected
    opener receives a GET Request, validated addresses, and a timeout keyword.
    It returns a context manager yielding a response with status, headers and
    read(size). The opener must connect only to those addresses and must leave
    redirects to the connector.
    """

    connector_id = "web_research"
    allowed_actions = frozenset({"fetch_page"})

    def __init__(
        self, *, resolver: Callable[..., Any] = socket.getaddrinfo, opener: Callable[..., Any] = _open_pinned,
        timeout: float = 10, max_response_bytes: int = 1024 * 1024, max_redirects: int = 3,
    ) -> None:
        if not math.isfinite(timeout) or timeout <= 0:
            raise ValueError("Web Research timeout must be positive and finite")
        if type(max_response_bytes) is not int or max_response_bytes <= 0:
            raise ValueError("Web Research response limit must be a positive integer")
        if type(max_redirects) is not int or max_redirects < 0:
            raise ValueError("Web Research redirect limit must be a nonnegative integer")
        self._resolver = resolver
        self._opener = opener
        self._timeout = timeout
        self._max_response_bytes = max_response_bytes
        self._max_redirects = max_redirects

    def requires_approval(self, action: str) -> bool:
        return action != "fetch_page"

    def _target(self, action: str, parameters: dict[str, Any]) -> tuple[str, str, int]:
        if action not in self.allowed_actions or parameters.keys() != {"url"}:
            raise ConnectorError("Web Research fetch_page requires a URL parameter")
        return _validate_url(parameters["url"])

    def dry_run(self, action: str, parameters: dict[str, Any]) -> dict[str, str]:
        url, host, _ = self._target(action, parameters)
        # Literal IPs can be checked without doing any I/O during the preview.
        try:
            ipaddress.ip_address(host)
        except ValueError:
            pass
        else:
            _public_address(host)
        return {"action": action, "url": _citation(url)}

    def _read_page(self, response: Any) -> tuple[str, str]:
        headers = response.headers
        length = headers.get("Content-Length")
        if length is not None and (not length.isascii() or not length.isdecimal()):
            raise ConnectorError("Invalid Web Research content length")
        if length is not None and int(length) > self._max_response_bytes:
            raise ConnectorError("Web Research response exceeded its byte limit")
        if headers.get("Content-Encoding", "identity").strip().lower() != "identity":
            raise ConnectorError("Unsupported Web Research content encoding")
        media_type = headers.get_content_type()
        if media_type not in {"text/html", "application/xhtml+xml", "text/plain"}:
            raise ConnectorError("Unsupported Web Research content type")
        data = bytearray()
        while chunk := response.read(min(16384, self._max_response_bytes + 1 - len(data))):
            data.extend(chunk)
            if len(data) > self._max_response_bytes:
                raise ConnectorError("Web Research response exceeded its byte limit")
        if length is not None and len(data) != int(length):
            raise ConnectorError("Incomplete Web Research response")
        charset = headers.get_content_charset() or "utf-8"
        try:
            page = data.decode(charset, errors="replace")
        except LookupError:
            page = data.decode("utf-8", errors="replace")
        if media_type == "text/plain":
            return "", redact_secrets(page.strip())
        parser = _PageText()
        parser.feed(page)
        parser.close()
        title = " ".join("".join(parser.title).split())
        body = " ".join("".join(parser.text).split())
        return redact_secrets(title), redact_secrets(body)

    def execute(self, action: str, parameters: dict[str, Any]) -> dict[str, Any]:
        url, host, port = self._target(action, parameters)
        for hop in range(self._max_redirects + 1):
            request = Request(url, headers={
                "Accept": "text/html, application/xhtml+xml, text/plain",
                "Accept-Encoding": "identity",
                "User-Agent": "Oksoko-Web-Research/1.0",
            })
            try:
                addresses = _addresses(host, port, self._resolver, time.monotonic() + self._timeout)
                with self._opener(request, addresses, timeout=self._timeout) as response:
                    if response.status in _REDIRECT_STATUSES:
                        if hop == self._max_redirects:
                            raise ConnectorError("Web Research redirect limit exceeded")
                        location = response.headers.get("Location")
                        _validate_url_characters(location)
                        url, host, port = _validate_url(urljoin(url, location))
                    elif 200 <= response.status < 300:
                        title, body = self._read_page(response)
                        citation = _citation(url)
                        return {"title": title, "text": body, "url": citation, "citations": [citation]}
                    else:
                        raise ConnectorError("Web Research received an unsuccessful HTTP status")
            except ConnectorError:
                raise
            except TimeoutError:
                raise ConnectorError("Web Research request timed out") from None
            except Exception:
                raise ConnectorError("Web Research request failed") from None
        raise ConnectorError("Web Research redirect limit exceeded")
