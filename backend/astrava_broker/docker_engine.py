"""Minimal Docker Engine API client for the broker (M1.5-2b). Broker-only; never imported by app/.

Design rules:
  * Closed allowlist: every operation is one (method, path template) pair below. Nothing else can
    be requested, and there is no generic passthrough.
  * Path parameters are validated against a strict pattern before they are formatted into a path.
  * Only the broker owns this client. Its transport is a Unix socket (httpx), no SDK, no CLI.
"""

from __future__ import annotations

import re
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import httpx

from astrava_broker.backend import BackendConflict, BackendUnavailable

API_VERSION = "v1.47"

# (method, template). Path placeholders are filled only through _path(), after validation.
OPS: dict[str, tuple[str, str]] = {
    "ping": ("GET", "/_ping"),
    "image_inspect": ("GET", "/images/{ref}/json"),
    "container_create": ("POST", "/containers/create"),
    "container_inspect": ("GET", "/containers/{name}/json"),
    "container_start": ("POST", "/containers/{name}/start"),
    "container_kill": ("POST", "/containers/{name}/kill"),
    "container_logs": ("GET", "/containers/{name}/logs"),
    "container_archive": ("GET", "/containers/{name}/archive"),
    "container_delete": ("DELETE", "/containers/{name}"),
    "containers_list": ("GET", "/containers/json"),
    "volume_create": ("POST", "/volumes/create"),
    "volume_inspect": ("GET", "/volumes/{name}"),
    "volume_delete": ("DELETE", "/volumes/{name}"),
    "volumes_list": ("GET", "/volumes"),
}

_NAME = re.compile(r"^astrava-[wv]-[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")
_REF = re.compile(r"^sha256:[0-9a-f]{64}$")
_TIMEOUT = httpx.Timeout(20.0, connect=5.0)


class EngineError(Exception):
    def __init__(self, status: int, message: str) -> None:
        super().__init__(f"docker engine HTTP {status}")
        self.status = status
        self.message = message


def _validate(op: str, values: dict[str, str]) -> None:
    for key, value in values.items():
        if key == "name" and not _NAME.match(value):
            raise ValueError("refusing unexpected container/volume name")
        if key == "ref" and not _REF.match(value):
            raise ValueError("refusing unexpected image reference")


class Engine:
    def __init__(self, socket_path: Path, transport: httpx.BaseTransport | None = None) -> None:
        self._client = httpx.Client(
            transport=transport or httpx.HTTPTransport(uds=str(socket_path)),
            base_url="http://docker",
            timeout=_TIMEOUT,
            follow_redirects=False,
            # Docker gzips archive responses for clients that accept it; the broker reads the raw
            # tar stream, so it asks for identity encoding and never decompresses implicitly.
            headers={"Accept-Encoding": "identity"},
        )

    def close(self) -> None:
        self._client.close()

    def _path(self, op: str, params: dict[str, str]) -> tuple[str, str]:
        method, template = OPS[op]  # KeyError = programming error, never caller input
        _validate(op, params)
        return method, f"/{API_VERSION}" + template.format(**params)

    def call(
        self,
        op: str,
        *,
        path: dict[str, str] | None = None,
        query: dict[str, Any] | None = None,
        body: Any = None,
        raw: bool = False,
    ) -> Any:
        method, url = self._path(op, path or {})
        try:
            resp = self._client.request(method, url, params=query, json=body)
        except httpx.HTTPError as exc:
            raise BackendUnavailable("docker engine unreachable") from exc
        if raw:
            _check(resp)
            return resp.content
        return _decode(resp)

    @contextmanager
    def stream(
        self, op: str, *, path: dict[str, str], query: dict[str, Any]
    ) -> Iterator[httpx.Response]:
        method, url = self._path(op, path)
        try:
            with self._client.stream(method, url, params=query) as resp:
                if resp.status_code >= 400:
                    resp.read()
                    _check(resp)
                yield resp
        except httpx.HTTPError as exc:
            raise BackendUnavailable("docker engine unreachable") from exc


def _error(resp: httpx.Response) -> EngineError:
    msg = ""
    try:
        msg = str(resp.json().get("message", ""))
    except ValueError:
        pass
    if resp.status_code == 409:
        return EngineError(409, msg)
    return EngineError(resp.status_code, msg)


def _check(resp: httpx.Response) -> None:
    if resp.status_code >= 500:
        raise BackendUnavailable(f"docker engine error {resp.status_code}")
    if resp.status_code >= 400:
        raise _error(resp)


def _decode(resp: httpx.Response) -> Any:
    _check(resp)
    if not resp.content:
        return None
    try:
        return resp.json()
    except ValueError:
        return resp.content


def is_not_found(exc: EngineError) -> bool:
    return exc.status == 404


def is_conflict(exc: EngineError) -> bool:
    return exc.status == 409


__all__ = ["Engine", "EngineError", "BackendConflict", "is_not_found", "is_conflict", "OPS"]
