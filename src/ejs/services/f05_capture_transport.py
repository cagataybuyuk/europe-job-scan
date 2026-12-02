"""Strict, bounded HTTP framing for the authorized Function 05 detail GET."""
from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum
import http.client
import re
import urllib.error
import urllib.request

from ejs.services.discovery import DiscoveryError
from ejs.services.http_carrier import REQUEST_HEADERS
from ejs.services.suitability_evidence import MAX_DETAIL_BYTES

CAPTURE_SCHEMA = "EJS-F05-HTTP-CAPTURE-1"
HTTP_VERSIONS = ("HTTP/1.0", "HTTP/1.1")


class _RejectionReason(StrEnum):
    FOLDED_LINE = "folded_line"
    UNSUPPORTED_HTTP_VERSION = "unsupported_http_version"
    UNMEASURED_RESPONSE = "unmeasured_response"
    MALFORMED_HEADERS = "malformed_headers"
    MISSING_CONTENT_LENGTH = "missing_content_length"
    MULTIPLE_CONTENT_LENGTHS = "multiple_content_lengths"
    TRANSFER_ENCODING_PRESENT = "transfer_encoding_present"
    CONTENT_RANGE_PRESENT = "content_range_present"
    MULTIPLE_CONTENT_ENCODINGS = "multiple_content_encodings"
    NON_IDENTITY_CONTENT_ENCODING = "non_identity_content_encoding"
    MULTIPLE_CONTENT_TYPES = "multiple_content_types"
    MULTIPART_BYTE_RANGES = "multipart_byte_ranges"
    INVALID_CONTENT_LENGTH = "invalid_content_length"
    CONTENT_LENGTH_OUT_OF_BOUNDS = "content_length_out_of_bounds"
    BODY_LENGTH_MISMATCH = "body_length_mismatch"
    UNEXPECTED_SUCCESS_STATUS = "unexpected_success_status"


class CaptureFramingError(DiscoveryError):
    kind = "detail_http_incomplete"

    def __init__(self, reason: _RejectionReason, http_status: int | None = None):
        super().__init__()
        self._reason = reason
        self.http_status = http_status

    def diagnostic(self) -> dict[str, str | int]:
        record: dict[str, str | int] = {"reason": self._reason.value}
        if type(self.http_status) is int and 100 <= self.http_status <= 999:
            record["http_status"] = self.http_status
        return record


class _HeaderLineReader:
    def __init__(self, stream):
        self._stream = stream

    def readline(self, limit: int) -> bytes:
        line = self._stream.readline(limit)
        if line.startswith((b" ", b"\t")):
            raise CaptureFramingError(_RejectionReason.FOLDED_LINE)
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
        except CaptureFramingError as error:
            error.http_status = self._parsed_status
            raise
        finally:
            if self.fp is reader:
                self.fp = original

    def _read_status(self):
        # Clear any interim status before reading the next status line.
        self._parsed_status: int | None = None
        version, status, reason = super()._read_status()
        self._parsed_status = status
        # HTTPResponse.begin() normalizes even HTTP/1.9 to version 11.
        if version not in HTTP_VERSIONS:
            raise CaptureFramingError(_RejectionReason.UNSUPPORTED_HTTP_VERSION)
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
    status = response.status
    if not isinstance(response, DetailResponse) or response.protocol_token not in HTTP_VERSIONS:
        raise CaptureFramingError(_RejectionReason.UNMEASURED_RESPONSE, status)
    headers = response.headers
    lengths = headers.get_all("Content-Length", [])
    encodings = headers.get_all("Content-Encoding", [])
    types = headers.get_all("Content-Type", [])
    # The headers-only parser can flag multipart bodies as defective before any body read.
    if len(types) == 1 and types[0].split(";", 1)[0].strip().lower() == "multipart/byteranges":
        raise CaptureFramingError(_RejectionReason.MULTIPART_BYTE_RANGES, status)
    if headers.defects:
        raise CaptureFramingError(_RejectionReason.MALFORMED_HEADERS, status)
    if "Transfer-Encoding" in headers:
        raise CaptureFramingError(_RejectionReason.TRANSFER_ENCODING_PRESENT, status)
    if not lengths:
        raise CaptureFramingError(_RejectionReason.MISSING_CONTENT_LENGTH, status)
    if len(lengths) > 1:
        raise CaptureFramingError(_RejectionReason.MULTIPLE_CONTENT_LENGTHS, status)
    if "Content-Range" in headers:
        raise CaptureFramingError(_RejectionReason.CONTENT_RANGE_PRESENT, status)
    if len(encodings) > 1:
        raise CaptureFramingError(_RejectionReason.MULTIPLE_CONTENT_ENCODINGS, status)
    if encodings and encodings[0].strip(" \t").lower() != "identity":
        raise CaptureFramingError(_RejectionReason.NON_IDENTITY_CONTENT_ENCODING, status)
    if len(types) > 1:
        raise CaptureFramingError(_RejectionReason.MULTIPLE_CONTENT_TYPES, status)
    length = lengths[0].strip(" \t")
    significant = length.lstrip("0")
    if not re.fullmatch(r"[0-9]+", length):
        raise CaptureFramingError(_RejectionReason.INVALID_CONTENT_LENGTH, status)
    if not 0 < len(significant) <= 7:
        raise CaptureFramingError(_RejectionReason.CONTENT_LENGTH_OUT_OF_BOUNDS, status)
    expected = int(significant)
    if not 0 < expected <= MAX_DETAIL_BYTES:
        raise CaptureFramingError(_RejectionReason.CONTENT_LENGTH_OUT_OF_BOUNDS, status)
    body = response.read(expected + 1)
    if len(body) != expected:
        raise CaptureFramingError(_RejectionReason.BODY_LENGTH_MISMATCH, status)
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
                        raise CaptureFramingError(_RejectionReason.UNEXPECTED_SUCCESS_STATUS, response.status)
                    return response.status, b""
                body, frame = _read_full_response(response)
        except urllib.error.HTTPError as error:
            status = error.code
            error.close()
            if 200 <= status < 300:
                raise CaptureFramingError(_RejectionReason.UNEXPECTED_SUCCESS_STATUS, status) from None
            return status, b""
        self._frame = url, frame
        return 200, body
