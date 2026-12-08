"""Scoped HTTPS JSON connectors using the public-address-pinned web transport."""

from __future__ import annotations

import ipaddress
import json
import math
import re
import socket
import time
from urllib.parse import parse_qsl, quote, unquote, urlsplit
from urllib.request import Request

from oksoko.connector_web_research import _addresses, _open_pinned, _public_address, _remaining, _validate_url
from oksoko.connectors import ConnectorError, ToolConnector, _consume_verified_approval
from oksoko.security import _is_secret_field, redact_data, redact_secrets


class _ScopedAPI(ToolConnector):
    def __init__(self, *, resolver=socket.getaddrinfo, opener=_open_pinned,
                 timeout=10, max_response_bytes=1024 * 1024):
        if type(timeout) not in (float, int) or not math.isfinite(timeout) or not 0 < timeout <= 60:
            raise ValueError("Invalid API timeout")
        if type(max_response_bytes) is not int or not 0 < max_response_bytes <= 16 * 1024 * 1024:
            raise ValueError("Invalid API response limit")
        self._resolver = resolver
        self._opener = opener
        self._timeout = timeout
        self._limit = max_response_bytes

    def _fetch(self, url, method, body=None, token=None, secrets=()):
        deadline = time.monotonic() + self._timeout
        try:
            target, host, port = _validate_url(url)
            addresses = _addresses(host, port, self._resolver, deadline)
            headers = {"Accept": "application/json", "Accept-Encoding": "identity"}
            if token:
                headers["Authorization"] = "Bearer " + token
            if body is not None:
                headers["Content-Type"] = "application/json"
            request = Request(target, data=body, headers=headers, method=method)
            with self._opener(request, addresses, timeout=_remaining(deadline)) as response:
                if not 200 <= response.status < 300:
                    raise ValueError
                length = response.headers.get("Content-Length")
                if length is not None and (not length.isdecimal() or int(length) > self._limit):
                    raise ValueError
                if response.headers.get("Content-Encoding", "identity").lower() != "identity":
                    raise ValueError
                data = response.read(self._limit + 1)
                if len(data) > self._limit or (length is not None and len(data) != int(length)):
                    raise ValueError
                value = json.loads(data) if data else None
                clean = redact_data(value)
                for secret in ((token,) if token else secrets):
                    clean = _mask_token(clean, secret)
                _remaining(deadline)
                return clean
        except Exception:
            raise ConnectorError("Scoped HTTPS request was refused or failed") from None


def _mask_token(value, token):
    if isinstance(value, str):
        return "[REDACTED]" if token in value else value
    if isinstance(value, list):
        return [_mask_token(item, token) for item in value]
    if isinstance(value, dict):
        return {_mask_token(k, token): _mask_token(v, token) for k, v in value.items()}
    return value


def _request_secrets(value, secrets, sensitive=False):
    """Remember opaque credentials even if the endpoint echoes them under a different key."""
    if isinstance(value, dict):
        for key, item in value.items():
            _request_secrets(item, secrets, sensitive or _is_secret_field(key, item))
    elif isinstance(value, list):
        for item in value:
            _request_secrets(item, secrets, sensitive)
    elif sensitive and isinstance(value, str) and value:
        secrets.add(value)
        if len(value) > 7 and value.lower().startswith("bearer "):
            secrets.add(value[7:])
        if len(secrets) > 32:
            raise ConnectorError("Too many credential fields in one request")


class GitLabConnector(_ScopedAPI):
    connector_id = "gitlab"
    allowed_actions = frozenset({"read_issue", "read_merge_request"})

    def __init__(self, *, token=None, **options):
        super().__init__(**options)
        self._token = token

    def requires_approval(self, action):
        return action not in self.allowed_actions

    def dry_run(self, action, parameters):
        if action not in self.allowed_actions or parameters.keys() != {"project", "iid"}:
            raise ConnectorError("Expected a GitLab project and issue or merge request IID")
        project, iid = parameters["project"], parameters["iid"]
        if (type(project) is not str or len(project) > 255 or
                not all(re.fullmatch(r"[A-Za-z0-9_-][A-Za-z0-9._-]*", part) for part in project.split("/"))
                or type(iid) is not int or not 0 < iid <= 2**63 - 1):
            raise ConnectorError("Invalid GitLab project or IID")
        preview = {"action": action, "project": redact_secrets(project), "iid": iid}
        return _mask_token(preview, self._token) if self._token else preview

    def execute(self, action, parameters):
        self.dry_run(action, parameters)
        resource = "issues" if action == "read_issue" else "merge_requests"
        project = quote(parameters["project"], safe="")
        value = self._fetch(f"https://gitlab.com/api/v4/projects/{project}/{resource}/{parameters['iid']}",
                            "GET", token=self._token)
        if not isinstance(value, dict):
            raise ConnectorError("Invalid GitLab metadata")
        return {k: value[k] for k in ("iid", "title", "state", "web_url", "created_at", "updated_at")
                if k in value and type(value[k]) in (str, int)}


class CustomAPIConnector(_ScopedAPI):
    connector_id = "custom_api"
    allowed_actions = frozenset({"get", "post", "put", "patch", "delete"})

    def __init__(self, allowed_hosts, *, allow_empty=False, **options):
        super().__init__(**options)
        if isinstance(allowed_hosts, str):
            raise ValueError("Supply a collection of host names")
        self._hosts = frozenset(allowed_hosts)
        if not self._hosts and not allow_empty:
            raise ValueError("An explicit HTTPS host allowlist is required")
        for host in self._hosts:
            authority = f"[{host}]" if ":" in host else host
            _, normalized, _ = _validate_url(f"https://{authority}/")
            if normalized != host:
                raise ValueError("Expected a canonical lowercase host")
            try:
                ipaddress.ip_address(host)
            except ValueError:
                continue
            _public_address(host)

    @property
    def allowed_hosts(self) -> frozenset[str]:
        return self._hosts

    def validate_public_hosts(self) -> None:
        """Check the configured destinations now. Dispatch also checks and pins DNS."""
        deadline = time.monotonic() + self._timeout
        for host in sorted(self._hosts):
            try:
                ipaddress.ip_address(host)
            except ValueError:
                if "." not in host or host.endswith((".local", ".localhost")):
                    raise ConnectorError("Expected a public HTTPS host")
            try:
                _addresses(host, 443, self._resolver, deadline)
            except TimeoutError:
                raise ConnectorError("HTTPS host validation timed out") from None

    def requires_approval(self, action):
        return action != "get"

    def _prepare(self, action, parameters):
        if (action not in self.allowed_actions or "url" not in parameters or
                parameters.keys() - ({"url"} if action == "get" else {"url", "body"})):
            raise ConnectorError("Unexpected scoped API action or parameters")
        target, host, port = _validate_url(parameters["url"])
        parts = urlsplit(target)
        if parts.scheme != "https" or port != 443 or host not in self._hosts or "#" in parameters["url"]:
            raise ConnectorError("Destination is outside the HTTPS allowlist")
        query = [{k: v} for k, v in parse_qsl(parts.query, keep_blank_values=True)]
        preview = {"method": action.upper(), "host": host, "path": unquote(parts.path), "query": query}
        body = None
        if "body" in parameters:
            try:
                body = json.dumps(parameters["body"], allow_nan=False).encode()
            except (ValueError, TypeError, RecursionError):
                raise ConnectorError("Expected a JSON request body") from None
            if len(body) > 1024 * 1024:
                raise ConnectorError("API request body exceeds its byte limit")
            preview["body"] = parameters["body"]
        secrets = set()
        _request_secrets(preview, secrets)
        ordered = sorted(secrets, key=len, reverse=True)
        preview = redact_data(preview)
        for secret in ordered:
            preview = _mask_token(preview, secret)
        return preview, body, ordered

    def dry_run(self, action, parameters):
        preview, _, _ = self._prepare(action, parameters)
        return preview

    def execute(self, action, parameters):
        _, body, secrets = self._prepare(action, parameters)
        if self.requires_approval(action):
            _consume_verified_approval(self, action, parameters)
        return self._fetch(parameters["url"], action.upper(), body, secrets=secrets)
