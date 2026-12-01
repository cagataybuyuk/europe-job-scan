"""Strict, bounded HTTP framing for the authorized Function 05 detail GET."""
from __future__ import annotations

from dataclasses import dataclass
import http.client
import re
import urllib.error
import urllib.request

from ejs.services.discovery import DiscoveryError
from ejs.services.http_carrier import REQUEST_HEADERS
from ejs.services.suitability_evidence import MAX_DETAIL_BYTES

CAPTURE_SCHEMA = "EJS-F05-HTTP-CAPTURE-1"
HTTP_VERSIONS = ("HTTP/1.0", "HTTP/1.1")


class CaptureFramingError(DiscoveryError):
    kind = "detail_http_incomplete"


class _HeaderLineReader:
    def __init__(self, stream):
        self._stream = stream

    def readline(self, limit: int) -> bytes:
        line = self._stream.readline(limit)
        if line.startswith((b" ", b"\t")):
            raise CaptureFramingError()
        return line

    def close(self) -> None:
        self._stream.close()


class DetailResponse(http.client.HTTPResponse):
    def begin(self) -> None:
        if self.headers is not None:
            return
        # The header parser can erase a continuation after an empty value.
        # Inspect wire lines while stdlib reads headers, before normalization.
        original = self.fp
        reader = _HeaderLineReader(original)
        self.fp = reader
        try:
            super().begin()
        finally:
            if self.fp is reader:
                self.fp = original

    def _read_status(self):
        version, status, reason = super()._read_status()
        # HTTPResponse.begin() normalizes even HTTP/1.9 to version 11.
        if version not in HTTP_VERSIONS:
            raise CaptureFramingError()
        self.protocol_token = version
        return version, status, reason


class _DetailConnection(http.client.HTTPSConnection):
    response_class = DetailResponse


class _DetailHTTPSHandler(urllib.request.HTTPSHandler):
    def https_open(self, request):
        return self.do_open(_DetailConnection, request, context=self._context)


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


@dataclass(frozen=True)
class CaptureFrame:
    http_version: str
    declared_bytes: int

    def record(self) -> dict:
        return dict(schema_version=CAPTURE_SCHEMA, http_version=self.http_version,
                    framing="content-length", declared_bytes=self.declared_bytes)


def _read_full_response(response: DetailResponse) -> tuple[bytes, CaptureFrame]:
    if not isinstance(response, DetailResponse) or response.protocol_token not in HTTP_VERSIONS:
        raise CaptureFramingError()
    headers = response.headers
    lengths = headers.get_all("Content-Length", [])
    encodings = headers.get_all("Content-Encoding", [])
    types = headers.get_all("Content-Type", [])
    if (headers.defects or len(lengths) != 1
            or "Transfer-Encoding" in headers or "Content-Range" in headers
            or len(encodings) > 1 or (encodings and encodings[0].strip(" \t").lower() != "identity")
            or len(types) > 1
            or (types and types[0].split(";", 1)[0].strip().lower() == "multipart/byteranges")):
        raise CaptureFramingError()
    length = lengths[0].strip(" \t")
    significant = length.lstrip("0")
    if not re.fullmatch(r"[0-9]+", length) or not 0 < len(significant) <= 7:
        raise CaptureFramingError()
    expected = int(significant)
    if not 0 < expected <= MAX_DETAIL_BYTES:
        raise CaptureFramingError()
    body = response.read(expected + 1)
    if len(body) != expected:
        raise CaptureFramingError()
    return body, CaptureFrame(response.protocol_token, expected)


class F05CaptureTransport:
    """Synchronous transport; a measurement is consumed once for its exact URL."""

    def __init__(self):
        self._frame: tuple[str, CaptureFrame] | None = None

    def take_frame(self, url: str) -> CaptureFrame | None:
        measured, self._frame = self._frame, None
        return measured[1] if measured is not None and measured[0] == url else None

    def __call__(self, url: str, headers: dict, timeout: float) -> tuple[int, bytes]:
        # HttpCarrier has already enforced the HTTPS host allowlist and request budget.
        self._frame = None
        outgoing = {name: headers[name] for name in REQUEST_HEADERS if name in headers}
        outgoing["Accept-Encoding"] = "identity"
        request = urllib.request.Request(url, headers=outgoing, method="GET")
        opener = urllib.request.build_opener(
            urllib.request.ProxyHandler({}), _NoRedirect, _DetailHTTPSHandler(),
        )
        try:
            with opener.open(request, timeout=timeout) as response:
                if response.status != 200:
                    if 200 <= response.status < 300:
                        raise CaptureFramingError()
                    return response.status, b""
                body, frame = _read_full_response(response)
        except urllib.error.HTTPError as error:
            status = error.code
            error.close()
            if 200 <= status < 300:
                raise CaptureFramingError() from None
            return status, b""
        self._frame = url, frame
        return 200, body
