"""R5 acceptance for genuine F05 code paths, entirely synthetic and offline."""

from contextlib import ExitStack
from copy import deepcopy
from dataclasses import replace
from datetime import timedelta
from html import escape
from http.client import HTTPResponse
import io
import json
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from ejs.apps.evidence_review import __main__ as review_cli
from ejs.services import detail_verification as dv, f05_capture_transport, inventory_eligibility, standing_guard
from ejs.services.f05_capture_transport import (
    CaptureFramingError, DetailResponse, F05CaptureTransport, _DetailConnection,
)
from ejs.services.f05_qualification_source import (
    DETAIL_FILENAME, INCOMPLETE, QualificationSource,
    build_qualification_source_record, capture_receipt_sha256, qualification_record_name, verify_qualification_source,
)
from tests import test_function05_detail_verification as f05
from tests.test_function05_detail_verification import files  # noqa: F401
from tests.test_route_b_admission import (
    DESIGNATED_LINES, assert_denied, evidence_report, route_world, set_package,
)
from tests.test_standing_admission import (
    LINES, NOW, OBSERVED, World, admit, digest, encode, package_document, reject, source_for,
)
from tests.test_standing_guard import rig, make_world, private_write  # noqa: F401


class _Socket(io.BytesIO):
    """Wire fixture only. Real HTTPResponse parsing without a socket."""

    def __init__(self, raw, timeout=False):
        super().__init__(raw)
        self._body_start = raw.index(b"\r\n\r\n") + 4 if timeout else None
        self._read_timeout = None

    def makefile(self, *args, **kwargs):
        return self

    def settimeout(self, timeout):
        self._read_timeout = timeout

    def gettimeout(self):
        return self._read_timeout

    def read1(self, size=-1):
        if self._body_start is not None:
            remaining = self._body_start - self.tell()
            if not remaining:
                raise TimeoutError("synthetic early timeout")
            size = min(size, remaining)
        return super().read1(size)


class _Opener:
    def __init__(self, url, wire, timeout, calls, socket_factory):
        self.url, self.wire, self.timeout, self.calls = url, wire, timeout, calls
        self.socket_factory = socket_factory

    def open(self, request, *, timeout):
        assert request.full_url == self.url and request.get_method() == "GET"
        assert request.get_header("Accept-encoding") == "identity"
        self.calls.append(request.full_url)
        socket = self.socket_factory(self.wire, self.timeout)
        socket.settimeout(timeout)
        response = DetailResponse(socket)
        response.begin()
        return response


@pytest.fixture
def capture(files):
    base, common, _ = files
    cli = f05.load_cli()
    out = base / "allow"
    assert cli.main(["prepare", *common, "--pilot-country", "NL", "--limit", "1",
                     "--out-dir", str(out)]) == 0
    allow_path = out / "detail-allowlist.json"
    allowlist = json.loads(allow_path.read_bytes())
    approved, = allowlist["targets"]
    owner_allowlist_pin = dv.allowlist_digest(allowlist)

    def run(lines=LINES, *, status="200 OK", protocol="HTTP/1.1", headers=None,
            payload=None, wire_body=None, timeout=False, interrupted=None, measured=True, text=None,
            socket_factory=_Socket):
        html = "".join(f"<p>{escape(line)}</p>" for line in lines)
        target = {
            "ats_family": approved["ats"], "company": approved["tenant"], "posting_id": approved["posting_id"],
            "apply_url": approved["canonical_url"], "opportunity_key": "opp:example:sr:" + approved["posting_id"],
            "requisition_id": "REQ-1",
        }
        body = f05.sr(1, tenant=target["company"], posting=target["posting_id"], ref="REQ-1",
                      qualifications=html, **({"text": text} if text is not None else {}))
        if payload is not None:
            body = payload(body)
        if headers is None:
            headers = lambda size: f"Content-Length: {size}\r\n"
        wire = f"{protocol} {status}\r\n{headers(len(body))}\r\n".encode() + (wire_body(body) if wire_body else body)
        capture_dir = base / "observed"
        calls = []
        opts = dict(now=lambda: OBSERVED, clock=f05.Clock(), sleep=lambda s: None)
        if not measured:
            opts["live_transport"] = f05.Net({approved["detail_url"]: f05.ok(body)})
        with ExitStack() as mutations:
            mutations.enter_context(patch("urllib.request.build_opener", return_value=
                                          _Opener(approved["detail_url"], wire, timeout, calls, socket_factory)))
            if interrupted == "after-start":
                real_start = cli._Journal.start

                def stop_after_start(journal, event):
                    real_start(journal, event)
                    raise KeyboardInterrupt

                mutations.enter_context(patch.object(cli._Journal, "start", stop_after_start))
            elif interrupted == "after-raw":
                real_write = cli.write_private_file

                def stop_after_raw(directory, name, data):
                    result = real_write(directory, name, data)
                    if directory.name == "raw":
                        raise KeyboardInterrupt
                    return result

                mutations.enter_context(patch.object(cli, "write_private_file", stop_after_raw))
            elif interrupted == "after-finish":
                mutations.enter_context(patch.object(cli, "verify_details", side_effect=KeyboardInterrupt))
            argv = f05.live_argv(common, allow_path, owner_allowlist_pin, base / "budget", capture_dir)
            if interrupted:
                with pytest.raises(KeyboardInterrupt):
                    cli.main(argv, **opts)
            else:
                assert cli.main(argv, **opts) == 0
                assert cli.main(argv[:-1] + [str(base / "second")], **opts) == 2
            assert len(calls) == int(measured and interrupted != "after-start")
        return capture_dir, allow_path.read_bytes(), target, body

    return run


def bind_capture(folder, allow, target, raw, *, archive_journal=None, archive_manifest=None, owner_pin=None):
    journal = (folder / "attempt-journal.jsonl").read_bytes()
    url = dv.detail_url(target["company"], target["posting_id"])
    expected = dv.allowlist_digest(json.loads(allow))
    pin = owner_pin if owner_pin is not None else capture_receipt_sha256(journal, sequence=1, api_url=url)
    manifest = (folder / "evidence-manifest.json").read_bytes()
    return QualificationSource(build_qualification_source_record(
        allow, archive_journal if archive_journal is not None else journal,
        archive_manifest if archive_manifest is not None else manifest, raw, target,
        sequence=1, expected_allowlist_sha256=expected, expected_capture_sha256=pin, reviewed_at=OBSERVED,
    ), raw)


@pytest.mark.parametrize(("variant", "reason", "status"), (
    ("short", "body_length_mismatch", 200),
    ("partial", "unexpected_success_status", 206),
    ("range", "content_range_present", 200),
    ("multipart", "multipart_byte_ranges", 200),
    ("too-large", "content_length_out_of_bounds", 200),
    ("timeout", None, None),
    ("no-length", "missing_content_length", 200),
    ("duplicate", "multiple_content_lengths", 200),
    ("comma", "invalid_content_length", 200),
    ("both-framing", "transfer_encoding_present", 200),
    ("bad-version", "unsupported_http_version", 200),
    ("chunked-wrong-delimiter", "malformed_chunked", 200),
    ("short-chunked", "incomplete_chunked", 200),
    ("bad-length", "invalid_content_length", 200),
    ("gzip", "non_identity_content_encoding", 200),
    ("empty-transfer", "transfer_encoding_present", 200),
    ("empty", "content_length_out_of_bounds", 200),
    ("folded-length", "folded_line", 200),
    ("folded-short", "folded_line", 200),
    ("malformed-headers", "malformed_headers", 200),
    ("duplicate-encoding", "multiple_content_encodings", 200),
    ("duplicate-type", "multiple_content_types", 200),
    ("unparsed-status", "folded_line", None),
    ("unparsed-after-continue", "folded_line", None),
))
def test_Y2_Y3_invalid_http_never_produces_capture(capture, variant, reason, status):
    options = {
        "short": dict(headers=lambda n: f"Content-Length: {n + 20}\r\n"),
        "partial": dict(status="206 Partial Content"),
        "range": dict(headers=lambda n: f"Content-Length: {n}\r\nContent-Range: bytes 0-{n-1}/{n+20}\r\n"),
        "multipart": dict(headers=lambda n: f"Content-Length: {n}\r\nContent-Type: multipart/byteranges\r\n"),
        "too-large": dict(headers=lambda n: "Content-Length: 1000001\r\n"),
        "timeout": dict(timeout=True),
        "no-length": dict(headers=lambda n: "Connection: close\r\n"),
        "duplicate": dict(headers=lambda n: f"Content-Length: {n}\r\nContent-Length: {n}\r\n"),
        "comma": dict(headers=lambda n: f"Content-Length: {n}, {n}\r\n"),
        "both-framing": dict(headers=lambda n: f"Transfer-Encoding: chunked\r\nContent-Length: {n}\r\n"),
        "bad-version": dict(protocol="HTTP/1.9"),
        "chunked-wrong-delimiter": dict(headers=lambda n: "Transfer-Encoding: chunked\r\n",
                                        wire_body=lambda raw: f"{len(raw):x}\r\n".encode() + raw + b"xx0\r\n\r\n"),
        "short-chunked": dict(headers=lambda n: "Transfer-Encoding: chunked\r\n",
                              wire_body=lambda raw: f"{len(raw):x}\r\n".encode() + raw + b"\r\n0\r\n"),
        "bad-length": dict(headers=lambda n: f"Content-Length: +{n}\r\n"),
        "gzip": dict(headers=lambda n: f"Content-Length: {n}\r\nContent-Encoding: gzip\r\n"),
        "empty-transfer": dict(headers=lambda n: f"Content-Length: {n}\r\nTransfer-Encoding:\r\n"),
        "empty": dict(headers=lambda n: "Content-Length: 0\r\n", payload=lambda raw: b""),
        "folded-length": dict(headers=lambda n: f"Content-Length:\r\n {n}\r\n"),
        "folded-short": dict(headers=lambda n: f"Content-Length:\r\n\t{n + 1}\r\n"),
        "malformed-headers": dict(headers=lambda n: f"Content-Length: {n}\r\nMissing-colon\r\n"),
        "duplicate-encoding": dict(headers=lambda n: f"Content-Length: {n}\r\n"
                                   "Content-Encoding: identity\r\nContent-Encoding: identity\r\n"),
        "duplicate-type": dict(headers=lambda n: f"Content-Length: {n}\r\n"
                                "Content-Type: application/json\r\nContent-Type: application/json\r\n"),
        "unparsed-status": dict(protocol=" HTTP/1.1"),
        "unparsed-after-continue": dict(status="100 Continue\r\n\r\n HTTP/1.1 200 OK"),
    }
    assert_capture_rejected(capture(**options[variant]), reason, status)


def assert_capture_rejected(result, reason, status):
    folder, allow, target, raw = result
    assert not list((folder / "raw").iterdir())
    entry, = json.loads((folder / "evidence-manifest.json").read_bytes())["entries"]
    assert entry["outcome"] != "ok" and entry["sha256"] is None and "http_capture" not in entry
    assert "capture_rejection" not in entry
    _, _, finish, _ = map(json.loads, (folder / "attempt-journal.jsonl").read_bytes().splitlines())
    assert finish["event"] == "attempt_finished"
    assert finish["response_bytes"] == 0 and finish["response_sha256"] is None
    assert finish["stored_as"] is None and "http_capture" not in finish
    if reason is None:
        assert finish["outcome"] == "discovery_error" and finish["http_status"] == "error"
        assert "capture_rejection" not in finish
    else:
        assert finish["outcome"] == finish["http_status"] == "detail_http_incomplete"
        expected = {"reason": reason}
        if status is not None:
            expected["http_status"] = status
        assert finish["capture_rejection"] == expected
    with pytest.raises(PermissionError):
        bind_capture(folder, allow, target, raw)


def _chunked_headers(_):
    return "tRaNsFeR-EnCoDiNg:\tChUnKeD \t\r\n"


def _wire_chunk(data, extension=b""):
    return f"{len(data):X}".encode() + extension + b"\r\n" + data + b"\r\n"


def _chunked_body(raw):
    return (_wire_chunk(raw[:31], b'; flag ; note="a;b\\\"c"') + _wire_chunk(raw[31:])
            + b"00; end\r\nX-Synthetic: ignored\r\n\r\n")


@pytest.mark.parametrize("at_limit", (False, True))
def test_r8_complete_chunked_evidence_binds_decoded_bytes(capture, at_limit):
    folder, allow, target, raw = capture(
        headers=_chunked_headers, wire_body=_chunked_body,
        payload=lambda body: body.ljust(1_000_000, b" ") if at_limit else body,
    )
    record = json.loads(bind_capture(folder, allow, target, raw).record)
    frame = dict(schema_version="EJS-F05-HTTP-CAPTURE-2", http_version="HTTP/1.1",
                 framing="chunked", decoded_bytes=len(raw))
    entry, = json.loads((folder / "evidence-manifest.json").read_bytes())["entries"]
    _, _, finish, _ = map(json.loads, (folder / "attempt-journal.jsonl").read_bytes().splitlines())
    assert record["http_capture"] == entry["http_capture"] == finish["http_capture"] == frame
    assert record["body_bytes"] == entry["bytes"] == finish["response_bytes"] == len(raw)
    assert record["detail_sha256"] == entry["sha256"] == finish["response_sha256"] == digest(raw)
    assert (folder / finish["stored_as"]).read_bytes() == raw
    assert "capture_rejection" not in finish


@pytest.mark.parametrize(("protocol", "headers", "reason"), (
    ("HTTP/1.0", "Transfer-Encoding: chunked\r\n", "transfer_encoding_present"),
    ("HTTP/1.1", "Transfer-Encoding: \r\n", "transfer_encoding_present"),
    ("HTTP/1.1", "Transfer-Encoding: gzip\r\n", "transfer_encoding_present"),
    ("HTTP/1.1", "Transfer-Encoding: gzip, chunked\r\n", "transfer_encoding_present"),
    ("HTTP/1.1", "Transfer-Encoding: chunked, gzip\r\n", "transfer_encoding_present"),
    ("HTTP/1.1", "Transfer-Encoding: chunked, chunked\r\n", "transfer_encoding_present"),
    ("HTTP/1.1", "Transfer-Encoding: chunked,\r\n", "transfer_encoding_present"),
    ("HTTP/1.1", "Transfer-Encoding: chunked; a=b\r\n", "transfer_encoding_present"),
    ("HTTP/1.1", "Transfer-Encoding: chunked\r\nTransfer-Encoding: chunked\r\n", "transfer_encoding_present"),
    ("HTTP/1.1", "Transfer-Encoding: chunked\n", "malformed_headers"),
    ("HTTP/1.1", "Transfer-Encoding: chunked\r\nX-Synthetic: \x00\r\n", "malformed_headers"),
    ("HTTP/1.1", "Transfer-Encoding: chunked\r\nContent-Encoding: gzip\r\n", "non_identity_content_encoding"),
    ("HTTP/1.1", "Transfer-Encoding: chunked\r\nContent-Range: bytes 0-2/10\r\n", "content_range_present"),
))
def test_r8_disallowed_transfer_headers(capture, protocol, headers, reason):
    assert_capture_rejected(capture(protocol=protocol, headers=lambda _: headers, wire_body=_chunked_body),
                            reason, 200)


@pytest.mark.parametrize(("wire", "reason"), (
    (b"+2\r\n{}\r\n0\r\n\r\n", "malformed_chunked"),
    (b"0x2\r\n{}\r\n0\r\n\r\n", "malformed_chunked"),
    (b"0_2\r\n{}\r\n0\r\n\r\n", "malformed_chunked"),
    (b'2; comment="unclosed\r\n{}\r\n0\r\n\r\n', "malformed_chunked"),
    (b"2\n{}\r\n0\r\n\r\n", "malformed_chunked"),
    (b"2\r\n{}\r\n0\r\n\n", "malformed_chunked"),
    (b"3\r\n{}", "incomplete_chunked"),
    (b"2\r\n{}\r\n", "incomplete_chunked"),
    (b"2\r\n{}\r\n0\r\nX-Synthetic: unfinished\r\n", "incomplete_chunked"),
    (b"2\r\n{}\r\n0\r\n folded\r\n\r\n", "malformed_chunked"),
    (b"2\r\n{}\r\n0\r\nmissing-colon\r\n\r\n", "malformed_chunked"),
    (b"2\r\n{}\r\n0\r\ncontent-LENGTH: 2\r\n\r\n", "malformed_chunked"),
    (b"0\r\n\r\n", "body_length_mismatch"),
))
def test_r8_bad_chunked_body_cannot_establish_evidence(capture, wire, reason):
    assert_capture_rejected(capture(headers=_chunked_headers, wire_body=lambda _: wire), reason, 200)


def _wire_urllib(monkeypatch, stream):
    def connect(connection):
        connection.sock = SimpleNamespace(makefile=stream.makefile, sendall=lambda data: None,
                                          close=lambda: None, settimeout=stream.settimeout,
                                          gettimeout=lambda: connection.timeout)

    monkeypatch.setattr(_DetailConnection, "connect", connect)
    return F05CaptureTransport(), dv.detail_url("ExampleCo", "744000000000001")


_CHUNKED_RESPONSE_HEADERS = b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n"


@pytest.mark.parametrize("over_limit", (False, True))
@pytest.mark.parametrize("limit", ("body", "chunks", "size-line", "framing", "trailers"))
def test_r8_chunked_resource_limits(monkeypatch, limit, over_limit):
    extra = int(over_limit)
    body = b"x"
    terminal = b"0\r\n\r\n"
    if limit == "body":
        body = b"x" * (1_000_000 + extra)
        framed = _wire_chunk(body[:500_000]) + _wire_chunk(body[500_000:]) + terminal
    elif limit == "chunks":
        body *= 4_096 + extra
        framed = _wire_chunk(b"x") * len(body) + terminal
    elif limit == "size-line":
        extension = b";" + b"a" * (8_188 + extra)
        framed = _wire_chunk(body, extension) + terminal
    elif limit == "framing":
        # Leave ten framing bytes for the size line, data delimiter, zero line and blank line.
        trailer = b"X:" + b"a" * 8_188 + b"\r\n"
        framed = _wire_chunk(body) + b"0\r\n" + trailer * 15 + trailer[:8_180 + extra] + b"\r\n\r\n"
    else:
        framed = _wire_chunk(body) + b"0\r\n" + b"X: a\r\n" * (32 + extra) + b"\r\n"
    transport, url = _wire_urllib(monkeypatch, _Socket(_CHUNKED_RESPONSE_HEADERS + framed))
    if over_limit:
        with pytest.raises(CaptureFramingError) as rejected:
            transport(url, {}, 20)
        assert rejected.value.diagnostic() == {"reason": "chunked_limit_exceeded", "http_status": 200}
        assert transport.take_frame(url) is None
    else:
        assert transport(url, {}, 20) == (200, body)
        assert transport.take_frame(url).body_bytes == len(body)


def test_r8_oversized_hex_fails_before_requesting_chunk_data(monkeypatch):
    class SizeOnly(_Socket):
        def read1(self, size):
            if not self.tell():
                return super().read1(len(_CHUNKED_RESPONSE_HEADERS))
            assert self.tell() == len(_CHUNKED_RESPONSE_HEADERS)
            assert 0 < size <= 8_192
            return super().read1(size)

    stream = SizeOnly(_CHUNKED_RESPONSE_HEADERS + b"f" * 8_190 + b"\r\n")
    transport, url = _wire_urllib(monkeypatch, stream)
    with pytest.raises(CaptureFramingError) as rejected:
        transport(url, {}, 20)
    assert rejected.value.diagnostic() == {"reason": "chunked_limit_exceeded", "http_status": 200}
    assert transport.take_frame(url) is None


@pytest.mark.parametrize("mode", ("complete", "slow-drip", "socket-timeout"))
def test_r8_chunked_read_deadline(monkeypatch, mode):
    class SlowStream(_Socket):
        def __init__(self, wire):
            super().__init__(wire)
            self.elapsed = 0
            self.timeouts = []

        def settimeout(self, timeout):
            self.timeouts.append(timeout)

        def read1(self, size):
            if not self.tell():
                return super().read1(len(_CHUNKED_RESPONSE_HEADERS))
            if mode == "socket-timeout":
                raise TimeoutError("synthetic private exception")
            self.elapsed += 0.25 if mode == "slow-drip" else 0.0625
            return super().read1(min(1, size))

    stream = SlowStream(_CHUNKED_RESPONSE_HEADERS + _wire_chunk(b"x") + b"0\r\n\r\n")
    monkeypatch.setattr(f05_capture_transport, "monotonic", lambda: stream.elapsed)
    transport, url = _wire_urllib(monkeypatch, stream)
    if mode == "complete":
        assert transport(url, {}, 1) == (200, b"x")
        assert transport.take_frame(url).body_bytes == 1
        assert transport.take_frame(url) is None
        assert stream.timeouts == [1] + [1 - i * 0.0625 for i in range(11)]
    else:
        with pytest.raises(CaptureFramingError) as rejected:
            transport(url, {}, 1)
        assert rejected.value.diagnostic() == {"reason": "chunked_read_timeout", "http_status": 200}
        assert stream.timeouts == [1] + ([1, 0.75, 0.5, 0.25] if mode == "slow-drip" else [1])
        assert transport.take_frame(url) is None


@pytest.mark.parametrize(("mode", "durations", "reason"), (
    ("status-line", (11, 10, 0, 0, 0, 0, 0), None),
    ("headers", (1, 1, 10, 9, 0, 0, 0), None),
    ("chunked-body", (1, 1, 5, 7, 7, 0, 0), "chunked_read_timeout"),
    ("trailer-end", (1, 1, 4, 4, 4, 3, 4), "chunked_read_timeout"),
    ("content-length-body", (1, 1, 5, 7, 7), None),
    ("complete", (1, 1, 4, 4, 4, 3, 2), None),
))
def test_r9_one_read_deadline_for_all_response_phases(capture, monkeypatch, mode, durations, reason):
    trailer = b"X-Synthetic: ignored\r\n\r\n"
    streams = []

    class TimedStream(_Socket):
        def __init__(self, wire, timeout):
            super().__init__(wire, timeout)
            status_end = wire.index(b"\r\n") + 2
            headers_end = wire.index(b"\r\n\r\n") + 4
            boundaries = [5, status_end, status_end + 8, headers_end]
            if mode != "content-length-body":
                boundaries.extend((len(wire) - len(trailer), len(wire) - 2))
            self._segments = iter(zip([*boundaries, len(wire)], durations, strict=True))
            self._segment_end = 0
            self.elapsed = 0
            self.read_limits = []
            self.blocked = False
            streams.append(self)

        def read1(self, size):
            if self.tell() == self._segment_end:
                self._segment_end, duration = next(self._segments)
                limit = self.gettimeout()
                self.read_limits.append(limit)
                if duration >= limit:
                    self.blocked = True
                    self.elapsed += limit
                    raise TimeoutError("synthetic read stopped by socket timeout")
                self.elapsed += duration
            return super().read1(min(size, self._segment_end - self.tell()))

    monkeypatch.setattr(f05_capture_transport, "monotonic", lambda: streams[-1].elapsed)
    options = {} if mode == "content-length-body" else {
        "headers": _chunked_headers,
        "wire_body": lambda raw: _wire_chunk(raw) + b"0\r\n" + trailer,
    }
    result = capture(socket_factory=TimedStream, **options)
    stream, = streams
    expected_limits = []
    remaining = 20
    for duration in durations:
        expected_limits.append(remaining)
        remaining -= duration
        if remaining <= 0:
            break
    assert stream.read_limits == expected_limits
    if mode == "complete":
        assert stream.elapsed == 19 and not stream.blocked
        assert bind_capture(*result)
    else:
        assert stream.elapsed == 20 and stream.blocked
        assert_capture_rejected(result, reason, 200)


@pytest.mark.parametrize("field", (b"Content-Language", b"cOnTeNt-LaNgUaGe", b"X-Synthetic"))
def test_r9_rejects_content_language_trailers(capture, field):
    result = capture(headers=_chunked_headers,
                     wire_body=lambda raw: _wire_chunk(raw) + b"0\r\n" + field + b": en\r\n\r\n")
    if field == b"X-Synthetic":
        assert bind_capture(*result)
    else:
        assert_capture_rejected(result, "malformed_chunked", 200)


def test_capture_rejection_does_not_expose_wire_values(capture, capsys):
    folder, _, _, _ = capture(
        status="200 private-status-phrase",
        headers=lambda size: f"Content-Length: {size}\r\nContent-Encoding: private-encoding-value\r\n"
        "Set-Cookie: private-cookie-value\r\n",
        payload=lambda _: b"private-response-body",
    )
    _, _, finish, _ = map(json.loads, (folder / "attempt-journal.jsonl").read_bytes().splitlines())
    assert finish["capture_rejection"] == {"reason": "non_identity_content_encoding", "http_status": 200}
    stdout, stderr = capsys.readouterr()
    saved = b"\n".join(path.read_bytes() for path in folder.rglob("*") if path.is_file())
    for value in ("private-status-phrase", "private-encoding-value", "private-cookie-value", "private-response-body"):
        assert value.encode() not in saved
        assert value not in stdout and value not in stderr


@pytest.mark.parametrize("protocol", ("HTTP/1.0", "HTTP/1.1"))
@pytest.mark.parametrize("at_limit", (False, True))
def test_Y2_complete_http_produces_bound_capture(capture, protocol, at_limit):
    folder, allow, target, raw = capture(protocol=protocol, payload=lambda raw: (
        raw.ljust(1_000_000, b" ") if at_limit else raw))
    source = bind_capture(folder, allow, target, raw)
    record = json.loads(source.record)
    assert record["http_capture"]["http_version"] == protocol
    assert record["body_bytes"] == record["http_capture"]["declared_bytes"] == len(raw)
    assert record["detail_sha256"] == digest(raw)
    assert b"capture_rejection" not in (folder / "attempt-journal.jsonl").read_bytes()
    assert (folder / "raw" / f"{target['company']}__{target['posting_id']}.json").read_bytes() == raw


@pytest.mark.parametrize("variant", ("shorter-repinned", "duplicate-start", "duplicate-end", "wrong-url",
                                     "wrong-seq", "missing-start", "missing-end", "wrong-allowlist",
                                     "manifest-conflict", "wrong-time", "wrong-status", "wrong-count",
                                     "wrong-hash", "unknown-capture-version"))
def test_Y1_capture_requires_original_independent_receipt(capture, variant):
    folder, allow, target, raw = capture()
    original = (folder / "attempt-journal.jsonl").read_bytes()
    manifest = json.loads((folder / "evidence-manifest.json").read_bytes())
    owner_pin = capture_receipt_sha256(original, sequence=1,
                                        api_url=dv.detail_url(target["company"], target["posting_id"]))
    assert bind_capture(folder, allow, target, raw)
    events = [json.loads(line) for line in original.splitlines()]
    entry, = manifest["entries"]
    if variant == "shorter-repinned":
        doc = json.loads(raw)
        key = doc["jobAd"]["sections"]["qualifications"]
        key["text"] = f"<p>{LINES[0]}</p>"
        raw = encode(doc)
        events[2].update(response_sha256=digest(raw), response_bytes=len(raw))
        events[2]["http_capture"]["declared_bytes"] = len(raw)
        entry.update(sha256=digest(raw), bytes=len(raw), http_capture=events[2]["http_capture"])
    elif variant == "duplicate-start":
        events.insert(1, events[1])
    elif variant == "duplicate-end":
        events.append(events[-1])
    elif variant == "wrong-url":
        events[2]["detail_url"] += "9"
    elif variant == "wrong-seq":
        events[2]["sequence"] = 2
    elif variant == "missing-start":
        del events[1]
    elif variant == "missing-end":
        events.pop()
    elif variant == "wrong-allowlist":
        events[0]["allowlist_sha256"] = "f" * 64
    elif variant == "manifest-conflict":
        manifest["entries"].append(entry)
    elif variant == "wrong-time":
        events[2]["completed_at"] = NOW.isoformat()
    elif variant == "wrong-status":
        events[2]["http_status"] = 206
    elif variant == "wrong-count":
        events[2]["response_bytes"] -= 1
    elif variant == "wrong-hash":
        events[2]["response_sha256"] = "f" * 64
    else:
        events[2]["http_capture"]["schema_version"] = "unknown"
    changed = b"\n".join(map(encode, events)) + b"\n"
    with pytest.raises(PermissionError):
        bind_capture(folder, allow, target, raw, archive_journal=changed,
                     archive_manifest=encode(manifest), owner_pin=owner_pin)


@pytest.mark.parametrize("mode", ("unmeasured", "after-start", "after-raw", "after-finish"))
def test_Y4_unfinished_or_unmeasured_attempt_is_not_publishable(capture, mode):
    folder, allow, target, raw = capture(interrupted=None if mode == "unmeasured" else mode,
                                        measured=mode != "unmeasured")
    if mode != "unmeasured":
        assert not (folder / "evidence-manifest.json").exists()
        assert b"attempt_started" in (folder / "attempt-journal.jsonl").read_bytes()
        assert bool(list((folder / "raw").iterdir())) == (mode != "after-start")
    with pytest.raises(PermissionError):
        bind_capture(folder, allow, target, raw)


def captured_world(capture, lines, **options):
    folder, allow, target, detail = capture(lines, **options)
    world = make_world()
    world.template["target"] = target
    world.snapshot["target"] = deepcopy(target)
    world.template["submit_key"] = f"submit:{target['opportunity_key']}:{target['requisition_id']}:profile-2026-11-16"
    world.handoff = json.loads((folder / "f06-handoff.json").read_bytes())
    world.qualification_source = bind_capture(folder, allow, target, detail)
    return world


def look_at_rig(rig, worlds, monkeypatch, *, handoff_pin=None):
    class FrozenClock:
        @staticmethod
        def now(tz=None):
            return NOW

    monkeypatch.setattr(review_cli, "datetime", FrozenClock)
    output = rig.tmp / "review"
    output.mkdir(mode=0o700)

    def pin(path):
        return [str(path), digest(path.read_bytes())]

    folders = [rig.root / "packages" / standing_guard.package_name(world.template["execution_id"])
               for world in worlds]
    arguments = ["--out", str(output), "--envelope", *pin(rig.approval / "envelope.json"),
                 "--inventory", *pin(folders[0] / "inventory.json")]
    for folder in folders:
        handoff = pin(folder / "handoff.json")
        if handoff_pin is not None:
            handoff[1] = handoff_pin
        arguments += ["--target", *handoff, *pin(folder / "eligibility.json"),
                      *pin(folder / "country-attestation.json")]
    status = review_cli.main(arguments)
    return status, json.loads((output / "evidence-review-report.json").read_bytes()) if status == 0 else None


@pytest.mark.parametrize("invalid_record", (False, True))
def test_r8_chunked_evidence_reaches_both_independent_verification_paths(capture, rig, monkeypatch, invalid_record):
    world = captured_world(capture, LINES, headers=_chunked_headers, wire_body=_chunked_body)
    set_package(world, LINES)
    manifest = rig.add(world)
    rig.publish()
    if invalid_record:
        record = json.loads(world.qualification_source.record)
        record["http_capture"]["declared_bytes"] = record["body_bytes"]
        path = rig.approval / qualification_record_name(world.template["target"])
        private_write(path, encode(record), 0o644)
        with pytest.raises(PermissionError, match="STANDING_GUARD_DENIED"):
            standing_guard.StandingRun(rig.root, rig.cv_dir, manifest, rig.clock)
    else:
        standing_guard.StandingRun(rig.root, rig.cv_dir, manifest, rig.clock).check("synthetic")
    status, review = look_at_rig(rig, [world], monkeypatch)
    assert status == 0
    assert review["targets"][0]["exceptions"] == ([INCOMPLETE] if invalid_record else [])
    assert review["targets"][0]["status"] == ("not_reviewable" if invalid_record else "reviewable")


@pytest.mark.parametrize("change", (
    "v1-with-decoded-bytes", "v2-with-declared-bytes", "wrong-framing", "wrong-http-version",
    "unknown-version", "missing-size", "extra-size", "boolean-size", "zero-size", "wrong-size",
))
def test_r8_invalid_capture_schema_fails_with_matching_synthetic_pin(capture, change):
    folder, allow, target, raw = capture(headers=_chunked_headers, wire_body=_chunked_body)
    source = bind_capture(folder, allow, target, raw)
    record = json.loads(source.record)
    frame = record["http_capture"]
    if change == "v1-with-decoded-bytes":
        frame.update(schema_version="EJS-F05-HTTP-CAPTURE-1", framing="content-length")
    elif change == "v2-with-declared-bytes":
        frame["declared_bytes"] = frame.pop("decoded_bytes")
    elif change in ("missing-size", "extra-size"):
        if change == "missing-size":
            del frame["decoded_bytes"]
        else:
            frame["declared_bytes"] = len(raw)
    else:
        key, value = {
            "wrong-framing": ("framing", "content-length"),
            "wrong-http-version": ("http_version", "HTTP/1.0"),
            "unknown-version": ("schema_version", "EJS-F05-HTTP-CAPTURE-3"),
            "boolean-size": ("decoded_bytes", True),
            "zero-size": ("decoded_bytes", 0),
            "wrong-size": ("decoded_bytes", len(raw) + 1),
        }[change]
        frame[key] = value

    journal = [json.loads(line) for line in (folder / "attempt-journal.jsonl").read_bytes().splitlines()]
    journal[2]["http_capture"] = frame
    altered = b"\n".join(map(encode, journal)) + b"\n"
    manifest = json.loads((folder / "evidence-manifest.json").read_bytes())
    manifest["entries"][0]["http_capture"] = frame
    pin = capture_receipt_sha256(altered, sequence=1, api_url=record["detail_url"])
    with pytest.raises(PermissionError):
        bind_capture(folder, allow, target, raw, archive_journal=altered,
                     archive_manifest=encode(manifest), owner_pin=pin)

    row, = json.loads((folder / "f06-handoff.json").read_bytes())["candidates"]
    assert verify_qualification_source(source, target, row, NOW)[1] is None
    assert verify_qualification_source(replace(source, record=encode(record)), target, row, NOW) == (None, INCOMPLETE)


def test_r8_chunked_requires_original_owner_receipt_manifest_and_decoded_body(capture):
    folder, allow, target, raw = capture(headers=_chunked_headers, wire_body=_chunked_body)
    journal = [json.loads(line) for line in (folder / "attempt-journal.jsonl").read_bytes().splitlines()]
    manifest = json.loads((folder / "evidence-manifest.json").read_bytes())
    altered_finish = deepcopy(journal[2])
    altered_finish["duration_ms"] += 1
    altered_journal = b"\n".join(map(encode, [*journal[:2], altered_finish, journal[3]])) + b"\n"
    manifest["entries"][0]["http_capture"]["decoded_bytes"] -= 1
    for changes in (
        dict(owner_pin=""),
        dict(archive_journal=altered_journal),
        dict(archive_manifest=encode(manifest)),
    ):
        with pytest.raises(PermissionError):
            bind_capture(folder, allow, target, raw, **changes)
    with pytest.raises(PermissionError):
        bind_capture(folder, allow, target, raw[:-1] + b" ")


@pytest.mark.parametrize("mode", ("B-01-C-01", "C-03"), ids=("B-01-C-01", "C-03"))
def test_Y5_complete_capture_works_in_both_normal_entries(capture, rig, monkeypatch, mode):
    selected = LINES if mode == "B-01-C-01" else DESIGNATED_LINES
    world = captured_world(capture, selected)
    set_package(world, selected)
    if mode == "C-03":
        assert world.handoff["candidates"][0]["mandatory_qualification_lines"] == []
        _, inputs, evidence = world.build()
        draft = inventory_eligibility.draft_eligibility_package(
            inputs.inventory, evidence.handoff, evidence.country_attestation, inputs.manifest, evidence.snapshot,
            expected_inventory_sha256=digest(inputs.inventory), envelope_id="env-synthetic-1", generation=3,
            now=NOW, designated_mandatory_lines=selected, qualification_source=evidence.qualification_source,
        )
        world.package = json.loads(draft)
    manifest = rig.add(world)
    rig.publish()
    standing_guard.StandingRun(rig.root, rig.cv_dir, manifest, rig.clock).check("synthetic")
    status, review = look_at_rig(rig, [world], monkeypatch)
    assert status == 0
    assert review["approved"] is False and review["owner_action_required"] is True
    assert review["targets"][0]["exceptions"] == []
    assert review["targets"][0]["status"] == "reviewable"
    assert [row["text"] for row in review["targets"][0]["mandatory_lines"]] == selected
    rig.enqueue(manifest)
    (result,), _ = rig.run()
    assert result.status == "EMPLOYER_CONFIRMED" and rig.browsers[0].clicks == 1


@pytest.mark.parametrize("variant", (
    "listed-41st-mandatory", "width-241", "interior-mandatory",
    "valid-format-wrong-detail-digest", "C2-co-omission",
), ids=("P1-01", "P1-02", "P1-03", "P1-04", "P1-05"))
def test_original_counterexamples_with_fixed_root_and_rehashed_outer_chain(capture, rig, monkeypatch, variant):
    extra = "Another synthetic certificate is mandatory."
    mandatory = list(LINES)
    if variant == "listed-41st-mandatory":
        mandatory += [f"Optional item {i}." for i in range(38)] + [extra]
        projected = mandatory[:40]
    elif variant == "width-241":
        mandatory[1] += " " + "X" * (240 - len(mandatory[1]))
        projected = [line[:240] for line in mandatory]
    elif variant == "interior-mandatory":
        mandatory.insert(1, extra)
        projected = list(LINES)
    elif variant == "C2-co-omission":
        mandatory = [*DESIGNATED_LINES, extra]
        projected = DESIGNATED_LINES
    else:
        projected = mandatory
    world = captured_world(capture, mandatory)
    original = world.qualification_source
    row = world.handoff["candidates"][0]
    assert row["detail_sha256"] == digest(original.detail)
    extracted = dv.mandatory_lines_from_qualifications(projected)
    row.update(qualification_lines=list(projected), qualification_lines_truncated=False,
               mandatory_qualification_lines=extracted)
    if variant == "valid-format-wrong-detail-digest":
        row["detail_sha256"] = digest(b"Wrong synthetic detail")
    world.handoff["first_candidate_for_review"] = dict(row)
    set_package(world, extracted or DESIGNATED_LINES)
    if variant == "C2-co-omission":
        world.package["designated_mandatory_lines"] = DESIGNATED_LINES
    manifest = rig.add(world)
    rig.publish()
    assert world.qualification_source is original
    folder = rig.root / "packages" / standing_guard.package_name(world.template["execution_id"])
    handoff = (folder / "handoff.json").read_bytes()
    package = (folder / "eligibility.json").read_bytes()
    index = (rig.approval / "eligibility-index.json").read_bytes()
    assert json.loads(package)["handoff_sha256"] == digest(handoff)
    assert json.loads((folder / "country-attestation.json").read_bytes())["source_ref"] == f"sha256:{digest(handoff)}"
    assert json.loads(index)["entries"][world.template["execution_id"]] == digest(package)
    assert json.loads((rig.approval / "current.json").read_bytes())["eligibility_index_sha256"] == digest(index)
    with pytest.raises(PermissionError, match="STANDING_GUARD_DENIED"):
        standing_guard.StandingRun(rig.root, rig.cv_dir, manifest, rig.clock)
    status, review = look_at_rig(rig, [world], monkeypatch)
    assert status == 0 and review["targets"][0]["exceptions"] == [INCOMPLETE]
    assert review["targets"][0]["status"] == "not_reviewable" and review["proposed_pool"]["targets"] == []
    rig.enqueue(manifest)
    rig.run()
    assert not rig.browsers and rig.status(world) is None


@pytest.mark.parametrize("count,width", ((1, None), (39, None), (40, None), (1, 239), (1, 240)))
def test_B02_complete_exact_qualification_limits(monkeypatch, count, width):
    mandatory = LINES[0] if width is None else "Required " + "é" * (width - len("Required "))
    lines = [mandatory, *[f"Optional line {i}." for i in range(count - 1)]]
    world = route_world(monkeypatch, lines)
    set_package(world, [mandatory])
    world.package["requirements"] = world.package["requirements"][:1]
    assert admit(world)
    assert evidence_report(world)["exceptions"] == []


@pytest.mark.parametrize("scenario", ("missing", "null", "empty", "whitespace", "wrong-type", "bad-json", "duplicate"))
def test_B07_missing_or_invalid_original_qualification_section(monkeypatch, scenario):
    world = route_world(monkeypatch, LINES)
    data = json.loads(world.qualification_source.detail)
    sections = data["jobAd"]["sections"]
    if scenario == "missing":
        del sections["qualifications"]
    else:
        sections["qualifications"]["text"] = {
            "null": None, "empty": "", "whitespace": "  \t", "wrong-type": [],
        }.get(scenario, "")
    detail = encode(data)
    if scenario == "bad-json":
        detail = detail[:-1]
    if scenario == "duplicate":
        detail = b'{"jobAd":{},' + detail[1:]
    world.qualification_source = source_for(world.template["target"], detail=detail)
    world.handoff["candidates"][0]["detail_sha256"] = digest(detail)
    set_package(world, LINES)
    assert_denied(world, INCOMPLETE)


@pytest.mark.parametrize("damage", ("missing-record", "missing-body", "unreadable", "wrong-version", "pin", "broken",
                                    "no-http-proof", "contradictory-http"))
def test_B08_source_failure_is_local_to_one_normal_review_target(rig, monkeypatch, damage):
    first = make_world()
    second = make_world(second_target=True, execution_id="exec-20261117-example-2")
    second.handoff["candidates"][0]["handoff_rank"] = 2
    manifest = rig.add(first)
    rig.add(second)
    rig.publish()
    record_path = rig.approval / qualification_record_name(first.template["target"])
    body_path = rig.root / "packages" / standing_guard.package_name(first.template["execution_id"]) / DETAIL_FILENAME
    if damage == "missing-record":
        record_path.unlink()
    elif damage == "missing-body":
        body_path.unlink()
    elif damage == "unreadable":
        body_path.chmod(0o644)
    elif damage == "broken":
        private_write(record_path, b"{", 0o644)
    else:
        doc = json.loads(first.qualification_source.record)
        if damage == "wrong-version":
            doc["schema_version"] = "unknown"
        elif damage == "pin":
            doc["detail_sha256"] = "9" * 64
        elif damage == "no-http-proof":
            del doc["http_capture"]
        else:
            doc["http_capture"]["declared_bytes"] += 1
        private_write(record_path, encode(doc), 0o644)
    with pytest.raises(PermissionError):
        standing_guard.StandingRun(rig.root, rig.cv_dir, manifest, rig.clock)
    status, report = look_at_rig(rig, [first, second], monkeypatch)
    assert status == 0 and report["counts"] == {"not_reviewable": 1, "reviewable": 1}
    assert report["targets"][0]["exceptions"] == [INCOMPLETE]
    assert report["targets"][1]["exceptions"] == []
    assert report["proposed_pool"]["targets"] == [second.template["target"]]


@pytest.mark.parametrize("field,value", (
    ("ats_family", "other"), ("company", "OtherTenant"), ("posting_id", "744000000000099"),
    ("requisition_id", "OTHER-REQ"), ("apply_url", "https://jobs.smartrecruiters.com/ExampleCo/744000000000001"),
    ("detail_url", "https://api.smartrecruiters.com/other"),
    ("observed_at", (OBSERVED - timedelta(seconds=1)).isoformat()),
))
def test_B10_protected_record_must_match_exact_target_and_observation(field, value):
    world = World()
    record = json.loads(world.qualification_source.record)
    assert record[field] != value
    record[field] = value
    world.qualification_source = replace(world.qualification_source, record=encode(record))
    assert_denied(world, INCOMPLETE)


@pytest.mark.parametrize("field", ("id", "identifier", "refNumber", "postingUrl"))
def test_B10_bound_digest_does_not_override_raw_identity(field):
    world = World()
    target = world.template["target"]
    detail = json.loads(world.qualification_source.detail)
    if field == "identifier":
        detail["company"][field] = "OtherTenant"
    else:
        detail[field] = "https://jobs.smartrecruiters.com/Other/744000000000005" if field == "postingUrl" else "OTHER"
    source = source_for(target, detail=encode(detail))
    world.qualification_source = source
    world.handoff["candidates"][0]["detail_sha256"] = digest(source.detail)
    assert_denied(world, INCOMPLETE)


@pytest.mark.parametrize("variant", ("duplicate", "multiple", "run-id", "sequence-bool"))
def test_B11_protected_record_must_identify_one_capture(variant):
    world = World()
    raw = world.qualification_source.record
    record = json.loads(raw)
    if variant == "duplicate":
        raw = b'{"sequence":2,' + raw[1:]
    elif variant == "multiple":
        raw = encode([record, dict(record, sequence=2)])
    elif variant == "run-id":
        raw = encode(dict(record, capture_run_id=""))
    else:
        raw = encode(dict(record, sequence=True))
    world.qualification_source = replace(world.qualification_source, record=raw)
    assert_denied(world, INCOMPLETE)


@pytest.mark.parametrize("field", ("qualification_lines", "mandatory_qualification_lines"))
@pytest.mark.parametrize("edit", ("extra", "omit", "shorten", "replace", "reverse", "empty"))
def test_B12_B13_exact_full_source_and_mandatory_order(monkeypatch, field, edit):
    world = route_world(monkeypatch, LINES)
    row = world.handoff["candidates"][0]
    lines = list(LINES)
    if edit == "extra":
        lines.append("Synthetic license is mandatory.")
    elif edit == "omit":
        lines.pop(0)
    elif edit == "shorten":
        lines[-1] = lines[-1][1:]
    elif edit == "replace":
        lines[-1] = "Different certificate required"
    elif edit == "reverse":
        lines.reverse()
    else:
        lines = []
    row[field] = lines
    if field == "qualification_lines":
        row["mandatory_qualification_lines"] = dv.mandatory_lines_from_qualifications(lines)
    set_package(world, LINES)
    assert_denied(world, INCOMPLETE)


@pytest.mark.parametrize("variant", ("exact", "older", "future", "repackaged"))
def test_B14_source_clock_and_diagnostics(variant):
    world = World()
    time = {
        "exact": NOW - timedelta(hours=48), "older": NOW - timedelta(hours=48, microseconds=1),
        "future": NOW + timedelta(seconds=1), "repackaged": NOW - timedelta(days=3),
    }[variant]
    world.qualification_source = source_for(world.template["target"], observed=time, reviewed=time)
    row = world.handoff["candidates"][0]
    row["observed_at"] = (OBSERVED if variant == "repackaged" else time).isoformat()
    if variant == "exact":
        assert admit(world)
        assert evidence_report(world)["exceptions"] == []
    else:
        assert_denied(world, {"older": "evidence_stale", "future": "evidence_future",
                              "repackaged": INCOMPLETE}[variant])


@pytest.mark.parametrize("variant", ("before-observation", "before-review"))
def test_B15_source_chronology_applies_to_standing_not_review(variant):
    world = World()
    if variant == "before-observation":
        world.envelope["issued_at"] = (OBSERVED - timedelta(seconds=1)).isoformat()
        world.envelope["expires_at"] = (OBSERVED + timedelta(hours=23)).isoformat()
    else:
        world.qualification_source = source_for(world.template["target"], reviewed=NOW - timedelta(minutes=4))
    reject(world)
    assert evidence_report(world)["exceptions"] == []


@pytest.mark.parametrize("origin", (dv.REPLAY_ORIGIN, dv.DERIVED_ORIGIN))
@pytest.mark.parametrize("where", ("source", "handoff"))
def test_B16_neither_replay_nor_reassessment_supplies_a_live_source(origin, where):
    world = World()
    if where == "source":
        record = json.loads(world.qualification_source.record)
        world.qualification_source = replace(world.qualification_source, record=encode(dict(record, evidence_origin=origin)))
    else:
        world.handoff.update(evidence_origin=origin)
        world.handoff["candidates"][0].update(evidence_origin=origin)
    assert_denied(world, INCOMPLETE if where == "source" else "origin_not_live")


@pytest.mark.parametrize("mode", ("changed-handoff", "original-cli-pin", "wrong-index", "bound-invalid-json"))
def test_B17_C02_review_cli_pin_diagnostics_and_parse_boundary(rig, monkeypatch, mode):
    world = make_world()
    if mode == "bound-invalid-json":
        raw = world.raw

        def malformed():
            template, registry, snapshot, inventory, _, _ = raw()
            broken = b'{"candidates": [error]}'
            package = package_document(world.template, inventory, broken, snapshot)
            return template, registry, snapshot, inventory, broken, encode(package)

        monkeypatch.setattr(world, "raw", malformed)
    manifest = rig.add(world)
    rig.publish()
    original_pin = None
    if mode in ("changed-handoff", "original-cli-pin"):
        folder = rig.root / "packages" / standing_guard.package_name(world.template["execution_id"])
        if mode == "original-cli-pin":
            original_pin = digest((folder / "handoff.json").read_bytes())
        private_write(folder / "handoff.json", b"not JSON")
    elif mode == "wrong-index":
        index_path = rig.approval / "eligibility-index.json"
        index = json.loads(index_path.read_bytes())
        index["entries"][world.template["execution_id"]] = "0" * 64
        private_write(index_path, encode(index), 0o644)
        pointer_path = rig.approval / "current.json"
        pointer = json.loads(pointer_path.read_bytes())
        pointer["eligibility_index_sha256"] = digest(index_path.read_bytes())
        private_write(pointer_path, encode(pointer), 0o644)
    with pytest.raises(PermissionError):
        standing_guard.StandingRun(rig.root, rig.cv_dir, manifest, rig.clock)
    status, report = look_at_rig(rig, [world], monkeypatch, handoff_pin=original_pin)
    if mode == "bound-invalid-json":
        assert status == 2 and report is None
    else:
        assert status == 0
        expected = [] if mode == "wrong-index" else ["handoff_not_bound"]
        assert report["targets"][0]["exceptions"] == expected


@pytest.mark.parametrize("edit", (
    lambda row: row.pop("mandatory_qualification_lines"),
    lambda row: row.update(mandatory_qualification_lines="invalid"),
    lambda row: row.update(mandatory_qualification_lines=[" bad "]),
    lambda row: row.update(mandatory_qualification_lines=["X"] * 41),
), ids=("missing", "not-list", "bad-line", "bounds"))
def test_C04_malformed_extraction_is_diagnosed_even_with_valid_selection(monkeypatch, edit):
    world = route_world(monkeypatch, DESIGNATED_LINES)
    row = world.handoff["candidates"][0]
    edit(row)
    set_package(world, DESIGNATED_LINES)
    world.package["designated_mandatory_lines"] = DESIGNATED_LINES
    reject(world)
    exceptions = evidence_report(world)["exceptions"]
    assert "designated_mandatory_lines_invalid" in exceptions
    if type(row.get("mandatory_qualification_lines")) is list:
        assert "mandatory_lines_malformed" in exceptions


@pytest.mark.parametrize("mode", ("unknown", "unmet", "wrong-result", "wrong-key", "order", "count"))
def test_C06_independent_inventory_and_package_results(mode):
    world = World()
    set_package(world, LINES)
    claims = world.package["requirements"]
    if mode in ("unknown", "unmet"):
        if mode == "unknown":
            world.inventory["entries"][0]["requirement_texts"] = ["Other qualification"]
            claims[0].update(result="unknown", inventory_key=None)
        else:
            world.inventory["entries"][0]["held"] = False
            world.inventory["evidence_texts"] = []
            claims[0]["result"] = "unmet"
        world.package["inventory_sha256"] = digest(encode(world.inventory))
        expected = f"mandatory_line_{mode}"
    else:
        if mode == "wrong-result":
            claims[0]["result"] = "unknown"
        elif mode == "wrong-key":
            claims[0]["inventory_key"] = "other.key"
        elif mode == "order":
            claims.reverse()
        else:
            claims.pop()
        expected = "mandatory_line_contradictory"
    assert_denied(world, expected)


def test_Q1_reviewable_source_is_not_standing_authority(rig, monkeypatch):
    world = make_world()
    manifest = rig.add(world)
    rig.publish()
    (rig.approval / "current.json").unlink()
    status, review = look_at_rig(rig, [world], monkeypatch)
    assert status == 0 and review["targets"][0]["status"] == "reviewable"
    rig.enqueue(manifest)
    reports, _ = rig.run()
    assert all(report.status == "BLOCKED" for report in reports)
    assert not rig.browsers and rig.status(world) is None


@pytest.mark.parametrize("request_kind", ("application", "upload"))
@pytest.mark.parametrize("change", ("delete-body", "replace-body", "delete-record", "replace-record", "rotate-valid"))
def test_Q3_source_loss_or_rotation_aborts_next_transport(rig, request_kind, change):
    from ejs.services import engine_queue
    from tests.test_standing_guard import ABORTED, _Route, production_route, ready

    world, manifest = ready(rig)
    context, browser = production_route()
    standing = standing_guard.StandingRun(rig.root, rig.cv_dir, manifest, rig.clock)
    browser.bind_guard(engine_queue.item_guard(rig.root, engine_queue.runtime_guard(rig.root), standing))
    browser.boundary.set_publication("12345678-1234-4abc-8def-123456789abc")
    if request_kind == "application":
        browser.boundary.begin_submit()
        url = browser.boundary.application_url()
    else:
        browser.boundary.begin_upload()
        url = (f"https://jobs.smartrecruiters.com/oneclick-ui/api/company/{'a' * 24}/attachment/resume"
               "?filename=Synthetic_CV.pdf")
    body = rig.root / "packages" / standing_guard.package_name(world.template["execution_id"]) / DETAIL_FILENAME
    record = rig.approval / qualification_record_name(world.template["target"])
    if change == "delete-body":
        body.unlink()
    elif change == "replace-body":
        private_write(body, world.qualification_source.detail + b" ")
    elif change == "delete-record":
        record.unlink()
    elif change == "replace-record":
        private_write(record, b"{", 0o644)
    else:
        changed = dict(json.loads(record.read_bytes()), capture_run_id="3" * 32)
        private_write(record, encode(changed), 0o644)
        standing_guard.StandingRun(rig.root, rig.cv_dir, manifest, rig.clock)  # new independent admission
    route = _Route("POST", url, False, "fetch")
    context.handler(route)
    assert route.events == ABORTED


@pytest.mark.parametrize("field,value", (
    ("qualification_lines", None), ("qualification_lines_truncated", "false"),
))
def test_B06_missing_type_is_not_complete(field, value):
    world = World()
    world.handoff["candidates"][0][field] = value
    assert_denied(world, INCOMPLETE)


@pytest.mark.parametrize("selection", ("not a list", [" invalid "]))
def test_C04_invalid_selection_shape_preserves_required_diagnostic(monkeypatch, selection):
    world = route_world(monkeypatch, DESIGNATED_LINES)
    set_package(world, DESIGNATED_LINES)
    world.package["designated_mandatory_lines"] = selection
    code = "mandatory_lines_missing" if isinstance(selection, str) else "mandatory_lines_malformed"
    assert_denied(world, code)


def test_C05_verified_repeated_mandatory_line_is_still_denied(monkeypatch):
    world = route_world(monkeypatch, [LINES[0], LINES[0]])
    set_package(world, LINES)
    assert_denied(world, "mandatory_line_duplicate")


def test_C07_real_incomplete_F05_row_is_not_upgraded_by_good_source(capture):
    world = captured_world(capture, LINES, text="<p>Working language is English.</p>")
    row, = world.handoff["candidates"]
    assert row["status"] == "incomplete_evidence"
    assert row["status_reasons"] == ["f04_verified_incomplete"]
    assert_denied(world, "vacancy_identity_mismatch")


def test_Y4_torn_journal_and_torn_raw_are_refused(capture):
    folder, allow, target, detail = capture()
    journal = (folder / "attempt-journal.jsonl").read_bytes()
    assert bind_capture(folder, allow, target, detail)
    with pytest.raises(PermissionError):
        bind_capture(folder, allow, target, detail[:-1])
    with pytest.raises(PermissionError):
        bind_capture(folder, allow, target, detail, archive_journal=journal[:-3])


@pytest.mark.parametrize(("protocol", "response_class", "reason"), (
    ("HTTP/1.1", DetailResponse, None),
    ("HTTP/1.9", DetailResponse, "unsupported_http_version"),
    ("HTTP/1.1", HTTPResponse, "unmeasured_response"),
))
def test_Y2_Y3_actual_urllib_handler_preserves_wire_protocol(monkeypatch, protocol, response_class, reason):
    wire = _Socket(f"{protocol} 200 OK\r\nContent-Length: 00000002\r\n\r\n{{}}".encode())
    transport, url = _wire_urllib(monkeypatch, wire)
    monkeypatch.setattr(_DetailConnection, "response_class", response_class)
    if reason is None:
        assert transport(url, {}, 1) == (200, b"{}")
        assert transport.take_frame(url).http_version == protocol
    else:
        with pytest.raises(CaptureFramingError) as rejected:
            transport(url, {}, 1)
        assert rejected.value.diagnostic() == {"reason": reason, "http_status": 200}
        assert transport.take_frame(url) is None


@pytest.mark.parametrize(("headers", "accepted"), (
    (b"Content-Length: 3\r\n", True),
    (b"Content-Length:\t3\r\n", True),
    (b"Content-Length:\r\n 3\r\n", False),
    (b"Content-Length:\r\n\t3\r\n", False),
    (b"Content-Length: 0\r\n 3\r\n", False),
    (b"Content-Length: 3\r\nX-Synthetic: value\r\n more\r\n", False),
), ids=("plain", "inline-tab", "folded-space", "folded-tab", "folded-value", "folded-other-header"))
def test_Y3_actual_urllib_rejects_folded_wire_headers(monkeypatch, headers, accepted):
    body = b" {}"
    wire = _Socket(b"HTTP/1.1 200 OK\r\n" + headers + b"\r\n" + body)
    transport, url = _wire_urllib(monkeypatch, wire)
    if accepted:
        # Header checking stops before the body, where leading whitespace is valid.
        assert transport(url, {}, 1) == (200, body)
        assert transport.take_frame(url).declared_bytes == len(body)
    else:
        with pytest.raises(CaptureFramingError):
            transport(url, {}, 1)
        assert transport.take_frame(url) is None
