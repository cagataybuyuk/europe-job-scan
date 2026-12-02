"""Strict, bounded HTTP framing for the authorized Function 05 detail GET."""
from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum
import http.client
import io
import re
from time import monotonic
import urllib.error
import urllib.request

from ejs.services.discovery import DiscoveryError
from ejs.services.http_carrier import REQUEST_HEADERS
from ejs.services.suitability_evidence import MAX_DETAIL_BYTES

CAPTURE_SCHEMA = "EJS-F05-HTTP-CAPTURE-1"
CHUNKED_CAPTURE_SCHEMA = "EJS-F05-HTTP-CAPTURE-2"
HTTP_VERSIONS = ("HTTP/1.0", "HTTP/1.1")

_MAX_CHUNKS = 4_096
_MAX_CHUNK_LINE_BYTES = 8_192
_MAX_FRAMING_BYTES = 131_072
_MAX_TRAILER_FIELDS = 32
_READ_BLOCK_BYTES = 8_192

_TOKEN = rb"[!#$%&'*+\-.^_`|~0-9A-Za-z]+"
_FIELD_VALUE = rb"[\t\x20-\x7e\x80-\xff]*"
_FIELD_LINE = re.compile(_TOKEN + b":" + _FIELD_VALUE)
_STATUS_LINE = re.compile(rb"HTTP/1\.[01] [0-9]{3} " + _FIELD_VALUE + rb"\r\n")
_QUOTED_STRING = rb'"(?:[\t\x20\x21\x23-\x5b\x5d-\x7e\x80-\xff]|\\[\t\x20-\x7e\x80-\xff])*"'
_CHUNK_LINE = re.compile(
    rb"([0-9A-Fa-f]+)(?:[ \t]*;[ \t]*" + _TOKEN
    + rb"(?:[ \t]*=[ \t]*(?:" + _TOKEN + b"|" + _QUOTED_STRING + rb"))?)*"
)
_FORBIDDEN_TRAILERS = frozenset({
    b"connection", b"content-encoding", b"content-language", b"content-length", b"content-range",
    b"content-type", b"host", b"trailer", b"transfer-encoding",
})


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
    MALFORMED_CHUNKED = "malformed_chunked"
    INCOMPLETE_CHUNKED = "incomplete_chunked"
    CHUNKED_LIMIT_EXCEEDED = "chunked_limit_exceeded"
    CHUNKED_READ_TIMEOUT = "chunked_read_timeout"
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


class _DeadlineReader(io.RawIOBase):
    def __init__(self, stream, sock):
        self._stream = stream
        self._socket = sock
        self._deadline = monotonic() + sock.gettimeout()

    def readable(self) -> bool:
        return True

    def remaining_time(self) -> float:
        remaining = self._deadline - monotonic()
        if remaining <= 0:
            raise TimeoutError
        return remaining

    def readinto(self, buffer) -> int:
        # Apply the deadline at each underlying read, including partial header lines.
        self._socket.settimeout(self.remaining_time())
        data = self._stream.read1(min(len(buffer), _READ_BLOCK_BYTES))
        self.remaining_time()
        buffer[:len(data)] = data
        return len(data)

    def close(self) -> None:
        if not self.closed:
            try:
                self._stream.close()
            finally:
                super().close()


class _HeaderLineReader:
    def __init__(self, stream):
        self._stream = stream
        self._reading_status = True
        self.strict_headers = True

    def readline(self, limit: int) -> bytes:
        line = self._stream.readline(limit)
        if line.startswith((b" ", b"\t")):
            raise CaptureFramingError(_RejectionReason.FOLDED_LINE)
        if self._reading_status:
            self.strict_headers &= _STATUS_LINE.fullmatch(line) is not None
            self._reading_status = False
        elif line in (b"\r\n", b"\n", b""):
            self.strict_headers &= line == b"\r\n"
            self._reading_status = True
        else:
            self.strict_headers &= line.endswith(b"\r\n") and _FIELD_LINE.fullmatch(line[:-2]) is not None
        return line

    def close(self) -> None:
        self._stream.close()


class DetailResponse(http.client.HTTPResponse):
    def __init__(self, sock, *args, **kwargs):
        super().__init__(sock, *args, **kwargs)
        # The response's buffered file keeps the socket open after urllib releases it.
        self._deadline_reader = _DeadlineReader(self.fp, sock)
        self.fp = io.BufferedReader(self._deadline_reader)

    def check_read_deadline(self) -> None:
        self._deadline_reader.remaining_time()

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
            self.check_read_deadline()
            self.strict_headers = reader.strict_headers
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

    @property
    def body_bytes(self) -> int:
        return self.declared_bytes

    def record(self) -> dict:
        return dict(schema_version=CAPTURE_SCHEMA, http_version=self.http_version,
                    framing="content-length", declared_bytes=self.declared_bytes)


@dataclass(frozen=True)
class ChunkedCaptureFrame:
    body_bytes: int

    def record(self) -> dict:
        return dict(schema_version=CHUNKED_CAPTURE_SCHEMA, http_version="HTTP/1.1",
                    framing="chunked", decoded_bytes=self.body_bytes)


ResponseFrame = CaptureFrame | ChunkedCaptureFrame


class _ChunkedReader:
    def __init__(self, response: DetailResponse):
        self._stream = response.fp
        self._status = response.status
        self._buffer = b""
        self._offset = 0
        self._framing_left = _MAX_FRAMING_BYTES

    def _fill(self, limit: int) -> None:
        if self._offset < len(self._buffer):
            return
        self._buffer = self._stream.read1(limit)
        if not self._buffer:
            raise CaptureFramingError(_RejectionReason.INCOMPLETE_CHUNKED, self._status)
        self._offset = 0

    def framing_line(self) -> bytes:
        limit = min(self._framing_left, _MAX_CHUNK_LINE_BYTES)
        line = bytearray()
        while len(line) < limit:
            remaining = limit - len(line)
            self._fill(remaining)
            end = min(len(self._buffer), self._offset + remaining)
            newline = self._buffer.find(b"\n", self._offset, end)
            if newline >= 0:
                line.extend(self._buffer[self._offset:newline + 1])
                self._offset = newline + 1
                if not line.endswith(b"\r\n"):
                    raise CaptureFramingError(_RejectionReason.MALFORMED_CHUNKED, self._status)
                self._framing_left -= len(line)
                return bytes(line[:-2])
            line.extend(self._buffer[self._offset:end])
            self._offset = end
        raise CaptureFramingError(_RejectionReason.CHUNKED_LIMIT_EXCEEDED, self._status)

    def read_into(self, output: bytearray, count: int) -> None:
        while count:
            self._fill(count)
            size = min(count, len(self._buffer) - self._offset)
            end = self._offset + size
            output.extend(self._buffer[self._offset:end])
            self._offset = end
            count -= size

    def chunk_delimiter(self) -> None:
        if self._framing_left < 2:
            raise CaptureFramingError(_RejectionReason.CHUNKED_LIMIT_EXCEEDED, self._status)
        delimiter = bytearray()
        self.read_into(delimiter, 2)
        if delimiter != b"\r\n":
            raise CaptureFramingError(_RejectionReason.MALFORMED_CHUNKED, self._status)
        self._framing_left -= 2


def _read_chunked(response: DetailResponse) -> bytes:
    status = response.status
    reader = _ChunkedReader(response)
    body = bytearray()
    chunks = 0
    while True:
        match = _CHUNK_LINE.fullmatch(reader.framing_line())
        if match is None:
            raise CaptureFramingError(_RejectionReason.MALFORMED_CHUNKED, status)
        significant = match[1].lstrip(b"0")
        if not significant:
            break
        if len(significant) > len(format(MAX_DETAIL_BYTES, "x")) or chunks == _MAX_CHUNKS:
            raise CaptureFramingError(_RejectionReason.CHUNKED_LIMIT_EXCEEDED, status)
        size = int(significant, 16)
        if size > MAX_DETAIL_BYTES - len(body):
            raise CaptureFramingError(_RejectionReason.CHUNKED_LIMIT_EXCEEDED, status)
        reader.read_into(body, size)
        reader.chunk_delimiter()
        chunks += 1

    trailers = 0
    while line := reader.framing_line():
        trailers += 1
        if trailers > _MAX_TRAILER_FIELDS:
            raise CaptureFramingError(_RejectionReason.CHUNKED_LIMIT_EXCEEDED, status)
        if _FIELD_LINE.fullmatch(line) is None or line.partition(b":")[0].lower() in _FORBIDDEN_TRAILERS:
            raise CaptureFramingError(_RejectionReason.MALFORMED_CHUNKED, status)
    response.check_read_deadline()
    if not body:
        raise CaptureFramingError(_RejectionReason.BODY_LENGTH_MISMATCH, status)
    return bytes(body)


def _read_full_response(response: DetailResponse) -> tuple[bytes, ResponseFrame]:
    status = response.status
    if not isinstance(response, DetailResponse) or response.protocol_token not in HTTP_VERSIONS:
        raise CaptureFramingError(_RejectionReason.UNMEASURED_RESPONSE, status)
    headers = response.headers
    transfers = headers.get_all("Transfer-Encoding", [])
    lengths = headers.get_all("Content-Length", [])
    encodings = headers.get_all("Content-Encoding", [])
    types = headers.get_all("Content-Type", [])
    # The headers-only parser can flag multipart bodies as defective before any body read.
    if len(types) == 1 and types[0].split(";", 1)[0].strip().lower() == "multipart/byteranges":
        raise CaptureFramingError(_RejectionReason.MULTIPART_BYTE_RANGES, status)
    if headers.defects:
        raise CaptureFramingError(_RejectionReason.MALFORMED_HEADERS, status)
    if transfers:
        if (response.protocol_token != "HTTP/1.1" or lengths or len(transfers) != 1
                or transfers[0].strip(" \t").lower() != "chunked"):
            raise CaptureFramingError(_RejectionReason.TRANSFER_ENCODING_PRESENT, status)
        if not response.strict_headers:
            raise CaptureFramingError(_RejectionReason.MALFORMED_HEADERS, status)
    else:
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
    if transfers:
        try:
            body = _read_chunked(response)
        except TimeoutError:
            raise CaptureFramingError(_RejectionReason.CHUNKED_READ_TIMEOUT, status) from None
        except OSError:
            raise CaptureFramingError(_RejectionReason.INCOMPLETE_CHUNKED, status) from None
        return body, ChunkedCaptureFrame(len(body))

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
    response.check_read_deadline()
    if len(body) != expected:
        raise CaptureFramingError(_RejectionReason.BODY_LENGTH_MISMATCH, status)
    return body, CaptureFrame(response.protocol_token, expected)


class F05CaptureTransport:
    """Synchronous transport; a measurement is consumed once for its exact URL."""

    def __init__(self):
        self._frame: tuple[str, ResponseFrame] | None = None

    def take_frame(self, url: str) -> ResponseFrame | None:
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
