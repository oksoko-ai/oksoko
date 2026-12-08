"""Direct, deadline-bound HTTPS for first-party provider endpoints."""

from __future__ import annotations

import http.client
import queue
import socket
import ssl
import threading
import time
from contextlib import closing, contextmanager
from decimal import Decimal, InvalidOperation
from urllib.request import Request


def _resolve(host: str, slot: threading.Lock, deadline: float) -> tuple:
    # getaddrinfo has no socket timeout. Keep at most one outstanding lookup
    # even if the system resolver stalls after the request deadline.
    if not slot.acquire(timeout=max(0, deadline - time.monotonic())):
        raise TimeoutError
    resolved = queue.Queue(maxsize=1)

    def lookup() -> None:
        try:
            resolved.put(socket.getaddrinfo(host, 443, type=socket.SOCK_STREAM))
        except OSError:
            resolved.put([])
        finally:
            slot.release()

    try:
        threading.Thread(target=lookup, daemon=True).start()
    except RuntimeError:
        slot.release()
        raise OSError("Provider DNS lookup could not start") from None
    try:
        addresses = resolved.get(timeout=max(0, deadline - time.monotonic()))
    except queue.Empty:
        raise TimeoutError from None
    if not addresses:
        raise OSError("Could not resolve provider")
    # Prefer IPv4 where available, including on dual-stack DNS with no IPv6 route.
    family, _, _, _, address = min(addresses, key=lambda row: row[0] != socket.AF_INET)
    return family, address


@contextmanager
def open_pinned_response(host: str, slot: threading.Lock, request: Request, *,
                         timeout: float, authorize_launch=None):
    if request.type != "https" or request.host != host:
        raise ValueError("Provider HTTPS origin is pinned")
    deadline = time.monotonic() + timeout
    family, address = _resolve(host, slot, deadline)
    # Connect directly with system TLS trust and no proxy, redirects, or TLS key logging.
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    context.load_default_certs()
    with (socket.socket(family, socket.SOCK_STREAM) as peer, peer.dup() as watchdog,
          closing(http.client.HTTPConnection(host, 443)) as connection):
        connection.auto_open = False

        def interrupt() -> None:
            try:
                watchdog.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass

        def send() -> None:
            if time.monotonic() >= deadline:
                raise TimeoutError
            connection.request(request.get_method(), request.selector, request.data, dict(request.header_items()))

        # Bound the entire exchange, including TLS, slow headers and chunked bodies.
        timer = threading.Timer(max(0, deadline - time.monotonic()), interrupt)
        timer.daemon = True
        timer.start()
        try:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError
            peer.settimeout(remaining)
            peer.connect(address)
            connection.sock = context.wrap_socket(peer, server_hostname=host)
            if authorize_launch is None:
                send()
            else:
                authorize_launch(send)
            with connection.getresponse() as response:
                yield response
        finally:
            timer.cancel()


def finite_decimal(value: object) -> Decimal | None:
    if type(value) not in (int, float, str):
        return None
    try:
        amount = Decimal(str(value))
    except InvalidOperation:
        return None
    return amount if amount.is_finite() else None
