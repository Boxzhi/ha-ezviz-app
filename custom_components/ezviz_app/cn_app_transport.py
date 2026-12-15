"""Independent EZVIZ App VTM -> VTDU live transport, without VtmStreamClient.

Protocol specification: cceloto/ha-ezviz-live docs/protocol.md and ysproto.py
(MIT, attribution in LICENSE-HA-EZVIZ-LIVE.txt). We keep the existing CN
account/MFA and device-discovery APIs; this module handles only the on-wire
stream negotiation and media packets. No cloud credentials are logged.

This is an interoperability implementation, not official EZVIZ documentation.
"""
from __future__ import annotations

import base64
import contextlib
import socket
import struct
import time
from dataclasses import dataclass
from typing import Any, Callable, Iterator
from urllib.parse import urlsplit, parse_qsl

from .cn_ecdh import _CommandCrypto, _MediaCrypto, CNVtmCryptoError

SDK_VERSION = "v3.10.1.20260710"
INFO_REQ = 0x13B
INFO_RSP = 0x13C
KEEPALIVE_REQ = 0x132
KEEPALIVE_RSP = 0x133
STOP_REQ = 0x130
GOTO_VTDU = 5302
MAX_CONTROL_PACKETS = 20
MAX_REDIRECTS = 2
MAX_BODY = 65535


class CNAppTransportError(Exception):
    """A fixed, credential-free error ID only."""


@dataclass(frozen=True)
class Packet:
    channel: int
    sequence: int
    message_code: int
    body: bytes
    @property
    def encrypted(self) -> bool:
        return self.channel in (0x0A, 0x0B)


@dataclass(frozen=True)
class StreamInfo:
    result: int
    streamssn: str = ""
    streamhead: str = ""
    vtmstreamkey: str = ""
    streamurl: str = ""


def _varint(value: int) -> bytes:
    if value < 0:
        raise CNAppTransportError("native_invalid_varint")
    out = bytearray()
    while value > 127:
        out.append((value & 127) | 128)
        value >>= 7
    out.append(value)
    return bytes(out)


def _pb_encode(fields: list[tuple[int, int | str | None]]) -> bytes:
    output = bytearray()
    for number, value in fields:
        if value is None:
            continue
        if isinstance(value, int):
            output.extend(_varint(number << 3))
            output.extend(_varint(value))
        else:
            binary = value.encode("utf-8")
            output.extend(_varint((number << 3) | 2))
            output.extend(_varint(len(binary)))
            output.extend(binary)
    return bytes(output)


def build_info_request(url: str, stream_key: str | None = None) -> bytes:
    """Complete observed Android 2026 StreamInfoReq, including field 8=10."""
    return _pb_encode([
        (1, url), (2, stream_key), (3, SDK_VERSION),
        (4, 0), (6, SDK_VERSION), (8, 10),
    ])


def _decode_varint(body: bytes, offset: int) -> tuple[int, int]:
    value, shift = 0, 0
    for _ in range(10):
        if offset >= len(body):
            raise CNAppTransportError("native_bad_protobuf")
        b = body[offset]
        offset += 1
        value |= (b & 0x7f) << shift
        if not b & 0x80:
            return value, offset
        shift += 7
    raise CNAppTransportError("native_bad_protobuf")


def parse_info_response(body: bytes) -> StreamInfo:
    """Read known fields only; reject malformed/oversized protobuf."""
    if len(body) > MAX_BODY:
        raise CNAppTransportError("native_response_oversized")
    fields: dict[int, list[int | bytes]] = {}
    pos = 0
    while pos < len(body):
        header, pos = _decode_varint(body, pos)
        field, wire = header >> 3, header & 7
        if field < 1:
            raise CNAppTransportError("native_bad_protobuf")
        if wire == 0:
            v, pos = _decode_varint(body, pos)
        elif wire == 2:
            length, pos = _decode_varint(body, pos)
            if length > MAX_BODY or pos + length > len(body):
                raise CNAppTransportError("native_bad_protobuf")
            v = body[pos:pos+length]
            pos += length
        elif wire in (1, 5):
            width = 8 if wire == 1 else 4
            if pos + width > len(body):
                raise CNAppTransportError("native_bad_protobuf")
            pos += width
            continue
        else:
            raise CNAppTransportError("native_bad_protobuf")
        fields.setdefault(field, []).append(v)

    def field_str(number: int) -> str:
        val = (fields.get(number) or [b""])[-1]
        if not isinstance(val, bytes):
            raise CNAppTransportError("native_bad_protobuf")
        try:
            return val.decode("utf-8")
        except UnicodeDecodeError as err:
            raise CNAppTransportError("native_bad_protobuf") from err

    status = (fields.get(1) or [None])[-1]
    if type(status) is not int:
        raise CNAppTransportError("native_status_missing")
    return StreamInfo(
        result=status,
        streamhead=field_str(3),
        streamssn=field_str(4),
        vtmstreamkey=field_str(5),
        streamurl=field_str(7),
    )


def _parse_target(url: str) -> tuple[str, int]:
    try:
        x = urlsplit(url)
        if x.scheme != "ysproto" or x.path != "/live" or not x.hostname or not x.port:
            raise CNAppTransportError("native_invalid_server_url")
        if x.username or x.password or x.fragment:
            raise CNAppTransportError("native_invalid_server_url")
        if len(url) > 16000:
            raise CNAppTransportError("native_invalid_server_url")
        return x.hostname, x.port
    except (ValueError, TypeError) as err:
        raise CNAppTransportError("native_invalid_server_url") from err


def _auth_label(url: str) -> str:
    q = [v for k, v in parse_qsl(urlsplit(url).query, keep_blank_values=True) if k == "auth"]
    if len(q) != 1:
        return "missing" if not q else "duplicate"
    return q[0] if q[0] in {"0", "1", "2"} else "other"


class CNAppWireStream:
    """Synchronous transport with independent framing, redirect, ECDH, media.

    The sole purpose of this object is a streaming protocol session. It never
    handles account credentials, stores media, or touches the Open Platform.
    """
    ezviz_native_transport = True

    def __init__(
        self,
        stream_url: str,
        *,
        timeout: float = 20.0,
        socket_factory: Callable = socket.create_connection,
        server_key: bytes | None = None,
        key_version: int = 0,
        ecdh: bool = True,
        on_decrypted: Callable[[str], None] | None = None,
    ) -> None:
        _parse_target(stream_url)
        self.stream_url = stream_url
        self.timeout = timeout
        self.socket_factory = socket_factory
        self.server_key = server_key
        self.key_version = key_version
        self.ecdh = ecdh
        self.on_decrypted = on_decrypted
        self._socket = None
        self._seq = 0
        self._private_key = None
        self._cmd = None
        self._media = None
        self.stream_info: StreamInfo | None = None
        self.ezviz_wire_profile = "independent_native_ysproto"
        self._last_keepalive = time.monotonic()

    @property
    def connected(self):
        return self._socket is not None

    def connect(self):
        if self._socket is not None:
            return self
        host, port = _parse_target(self.stream_url)
        raw = self.socket_factory((host, port), self.timeout)
        raw.settimeout(self.timeout)
        self._socket = raw
        self._seq = 0
        self._last_keepalive = time.monotonic()
        if self.ecdh:
            if self.server_key is None:
                self.close()
                raise CNAppTransportError("native_ecdh_public_key_missing")
            if self._private_key is None:
                from cryptography.hazmat.primitives.asymmetric import ec
                self._private_key = ec.generate_private_key(ec.SECP256R1())
            self._cmd = _CommandCrypto(self.server_key, self.key_version, self._private_key)
            self._media = _MediaCrypto(self._private_key)
        return self

    def close(self):
        sock = self._socket
        self._socket = None
        if sock is not None:
            with contextlib.suppress(OSError):
                sock.shutdown(socket.SHUT_RDWR)
            with contextlib.suppress(OSError):
                sock.close()

    def __enter__(self):
        return self.connect()

    def __exit__(self, *_exc):
        self.stop()

    def _read_exact(self, length: int) -> bytes:
        if self._socket is None:
            raise CNAppTransportError("native_socket_closed")
        out = bytearray()
        while len(out) < length:
            try:
                data = self._socket.recv(length - len(out))
            except socket.timeout as err:
                # A timeout after a partial read cannot be retried at the next
                # packet boundary without keeping the partial buffer.
                raise CNAppTransportError(
                    "native_partial_packet_timeout" if out else "native_socket_timeout"
                ) from err
            if not data:
                raise CNAppTransportError("native_socket_closed")
            out.extend(data)
        return bytes(out)

    def send_packet(self, body: bytes, *, message_code: int = INFO_REQ, channel: int = 0) -> int:
        if not self.connected:
            raise CNAppTransportError("native_socket_closed")
        if channel == 0 and self.ecdh:
            if self._cmd is None:
                raise CNAppTransportError("native_crypto_missing")
            body = self._cmd.encrypt(body)
            channel = 0x0a
        if len(body) > MAX_BODY:
            raise CNAppTransportError("native_request_oversized")
        self._seq = (self._seq + 1) & 65535
        packet = struct.pack(">BBHHH", 0x24, channel, len(body), self._seq, message_code) + body
        self._socket.sendall(packet)
        return self._seq

    def read_packet(self) -> Packet:
        header = self._read_exact(8)
        magic, channel, length, seq, code = struct.unpack(">BBHHH", header)
        if magic != 0x24 or channel not in (0, 1, 2, 3, 0x0a, 0x0b, 0x0c):
            raise CNAppTransportError("native_invalid_frame")
        if length > MAX_BODY:
            raise CNAppTransportError("native_invalid_frame")
        body = self._read_exact(length)
        if channel == 0x0a:
            if not self._cmd:
                raise CNAppTransportError("native_encrypted_control_unexpected")
            body = self._cmd.decrypt(body)
            channel = 0
            if self.on_decrypted:
                self.on_decrypted("control")
        elif channel == 0x0b:
            if not self._media:
                raise CNAppTransportError("native_encrypted_media_unexpected")
            body = self._media.decrypt(body)
            channel = 1
            if self.on_decrypted:
                self.on_decrypted("media")
        return Packet(channel, seq, code, body)

    def start(self, *, on_response=None, max_redirects: int = MAX_REDIRECTS) -> StreamInfo:
        """Use one fresh App token, VTM 5302 redirect then VTDU 0 session.

        Preserve the *server returned URL and vtmstreamkey exactly*. No guessed
        endpoints, query rewrites, or fabricated response codes.
        """
        redirect_key = None
        for hop in range(max_redirects + 1):
            self.connect()
            self.send_packet(build_info_request(self.stream_url, redirect_key))
            for _ in range(MAX_CONTROL_PACKETS):
                pkt = self.read_packet()
                if pkt.channel != 0 or pkt.message_code != INFO_RSP:
                    continue
                resp = parse_info_response(pkt.body)
                self.stream_info = resp
                if on_response:
                    on_response(result=resp.result, hop=hop)
                if resp.result == GOTO_VTDU:
                    if hop >= max_redirects or not resp.streamurl or not resp.vtmstreamkey:
                        raise CNAppTransportError("native_redirect_invalid")
                    _parse_target(resp.streamurl)
                    if on_response:
                        on_response(result=resp.result, hop=hop,
                                    redirect_auth=_auth_label(resp.streamurl),
                                    redirect_auth_corrected=False)
                    self.close()
                    self.stream_url = resp.streamurl
                    redirect_key = resp.vtmstreamkey
                    break
                return resp
            else:
                raise CNAppTransportError("native_control_response_missing")
        raise CNAppTransportError("native_redirect_limit")

    def iter_payloads(self) -> Iterator[bytes]:
        """Deliver MPEG-PS payloads, responding to keepalives and closing promptly.

        Encrypted command/media frames are authenticated before delivery. Packets
        need not align to PES/NAL boundaries; the caller owns reassembly.
        """
        if not self.stream_info or self.stream_info.result != 0:
            raise CNAppTransportError("native_stream_not_started")
        # Keep a shorter socket timeout than keepalive interval so a dead camera
        # does not block cancellation indefinitely.
        if self._socket is not None:
            self._socket.settimeout(5.0)
        self._last_keepalive = time.monotonic()
        while self.connected:
            if time.monotonic() - self._last_keepalive >= 15:
                if self.stream_info.streamssn:
                    self.send_packet(_pb_encode([(1, self.stream_info.streamssn)]),message_code=KEEPALIVE_REQ)
                self._last_keepalive = time.monotonic()
            try:
                pkt = self.read_packet()
            except CNAppTransportError as e:
                if str(e) == "native_socket_timeout":
                    continue
                raise
            if pkt.message_code == KEEPALIVE_REQ:
                if self.stream_info.streamssn:
                    self.send_packet(_pb_encode([(1, self.stream_info.streamssn)]),message_code=KEEPALIVE_RSP)
                continue
            if pkt.channel == 0x0c:
                # Native encrypted-RTP transport needs an IDMX/RTP decoder;
                # never mislabel such frames as MPEG-PS to the HA stream worker.
                raise CNAppTransportError("native_encrypted_rtp_not_supported")
            if pkt.channel == 1 and pkt.body:
                yield pkt.body
            elif pkt.channel == 0 and pkt.message_code == STOP_REQ:
                return

    def stop(self):
        if self.connected and self.stream_info and self.stream_info.streamssn:
            with contextlib.suppress(Exception):
                self.send_packet(_pb_encode([(1, self.stream_info.streamssn)]), message_code=STOP_REQ)
        self.close()
