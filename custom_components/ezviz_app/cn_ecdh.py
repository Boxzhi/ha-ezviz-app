"""Experimental ECDH-capable EZVIZ VTM/VTDU transport adapter.

Protocol based on documented real-device observations from
cceloto/ha-ezviz-live (MIT) and its docs/protocol.md. It operates only on the
owner's authenticated stream and never records keys, raw media, or tickets.

The upstream pyezvizapi VtmStreamClient currently handles the clear command
path only. This adapter optionally wraps its send/read packet methods for
ECDH command channels (0x0a) and media channels (0x0b), without modifying
login, token discovery, or the rest of its lifecycle logic.
"""
from __future__ import annotations

import base64
import binascii
import hmac
import os
import struct
import zlib
from hashlib import sha256
from typing import Any, Callable

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes


class CNVtmCryptoError(Exception):
    """Safe, fixed ECDH diagnostic codes only."""


def _aes_ecb(key: bytes, value: bytes, *, decrypt: bool = False) -> bytes:
    if len(value) % 16:
        raise CNVtmCryptoError("ecdh_invalid_aes_block")
    cipher = Cipher(algorithms.AES(key), modes.ECB())
    op = cipher.decryptor() if decrypt else cipher.encryptor()
    return op.update(value) + op.finalize()


def _chacha(key: bytes, seq: int, payload: bytes) -> bytes:
    # cryptography ChaCha20 needs a 16-byte nonce: LE32 counter then LE32 seq + zeros.
    nonce = struct.pack("<II", 0, seq) + bytes(8)
    return Cipher(algorithms.ChaCha20(key, nonce), mode=None).encryptor().update(payload)


def _mac(key: bytes, header: bytes, ciphertext: bytes) -> bytes:
    message = ("%u%u" % (zlib.crc32(header), zlib.crc32(ciphertext))).encode()[:8].ljust(8, b"\x00")
    return hmac.new(key, message, sha256).digest()


def _unpack(raw: bytes) -> tuple[int, int, int, int, int]:
    if len(raw) < 11 or raw[0] != 0x24:
        raise CNVtmCryptoError("ecdh_bad_packet")
    ext = raw[2]
    header_length = 11 + ext
    if len(raw) < header_length + 32:
        raise CNVtmCryptoError("ecdh_short_packet")
    seq = struct.unpack(">I", raw[7 + ext:11 + ext])[0]
    length = struct.unpack(">H", raw[3:5])[0]
    return raw[1], ext, length, seq, header_length


def _open_data(raw: bytes, session: bytes, master: bytes | None = None) -> bytes:
    kind, _ext, count, seq, header_length = _unpack(raw)
    if kind != 2:
        raise CNVtmCryptoError("ecdh_unexpected_data_type")
    if len(raw) != header_length + count + 32:
        raise CNVtmCryptoError("ecdh_data_length_mismatch")
    header = raw[:header_length]
    ct = raw[header_length:header_length+count]
    tag = raw[header_length+count:]
    if not any(k and hmac.compare_digest(_mac(k, header, ct), tag) for k in (session, master)):
        raise CNVtmCryptoError("ecdh_authentication_failed")
    return _chacha(session, seq, ct)


def _open_request(raw: bytes, private_key: ec.EllipticCurvePrivateKey):
    kind, ext, count, seq, prefix = _unpack(raw)
    if kind != 1 or seq != 1:
        raise CNVtmCryptoError("ecdh_unexpected_handshake")
    wrapped_key = raw[prefix:prefix+32]
    remote_key_der = raw[prefix+32:prefix+123]
    body_start = prefix + 123
    if len(raw) != body_start + count + 32:
        raise CNVtmCryptoError("ecdh_handshake_length_mismatch")
    try:
        remote_key = serialization.load_der_public_key(remote_key_der)
        if not isinstance(remote_key, ec.EllipticCurvePublicKey):
            raise CNVtmCryptoError("ecdh_invalid_remote_key")
        master = private_key.exchange(ec.ECDH(), remote_key)
        session = _aes_ecb(master, wrapped_key, decrypt=True)
    except CNVtmCryptoError:
        raise
    except Exception as err:
        raise CNVtmCryptoError("ecdh_invalid_remote_key") from err
    header, ct, tag = raw[:body_start], raw[body_start:body_start+count], raw[body_start+count:]
    if not hmac.compare_digest(_mac(master, header, ct), tag):
        raise CNVtmCryptoError("ecdh_handshake_authentication_failed")
    return _chacha(session, seq, ct), master, session


class _CommandCrypto:
    def __init__(self, server_key: bytes, version: int, private_key: ec.EllipticCurvePrivateKey):
        try:
            other = serialization.load_der_public_key(server_key)
            if not isinstance(other, ec.EllipticCurvePublicKey):
                raise ValueError("not ec")
            self.master = private_key.exchange(ec.ECDH(), other)
            self.client_pub = private_key.public_key().public_bytes(
                serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo
            )
        except Exception as err:
            raise CNVtmCryptoError("ecdh_invalid_server_public_key") from err
        if len(self.client_pub) != 91:
            raise CNVtmCryptoError("ecdh_unexpected_key_size")
        self.version = version
        self.private_key = private_key
        self.session = os.urandom(32)
        self.established = False
        self.sequence = 1

    def encrypt(self, plain: bytes) -> bytes:
        if not self.established:
            header = (b"$\x01\x00" + struct.pack(">H", len(plain))
                      + bytes([1, self.version & 0xff]) + struct.pack(">I", 1))
            header += _aes_ecb(self.master, self.session) + self.client_pub
            ct = _chacha(self.session, 1, plain)
            return header + ct + _mac(self.master, header, ct)
        self.sequence += 1
        header = b"$\x02\x00" + struct.pack(">H", len(plain)) + b"\x00\x00" + struct.pack(">I", self.sequence)
        ct = _chacha(self.session, self.sequence, plain)
        return header + ct + _mac(self.session, header, ct)

    def decrypt(self, raw: bytes) -> bytes:
        if raw[1:2] == b"\x01":
            plain, _, _ = _open_request(raw, self.private_key)
        else:
            plain = _open_data(raw, self.session, self.master)
        self.established = True
        return plain


class _MediaCrypto:
    def __init__(self, private_key: ec.EllipticCurvePrivateKey):
        self.private_key = private_key
        self.session = None
        self.master = None

    def decrypt(self, raw: bytes) -> bytes:
        if raw[1:2] == b"\x01":
            plain, self.master, self.session = _open_request(raw, self.private_key)
            return plain
        if self.session is None:
            raise CNVtmCryptoError("ecdh_media_key_missing")
        return _open_data(raw, self.session, self.master)


def read_public_key_from_resources(client: Any, serial: str, channel: int):
    """Return (DER key, version) or None. Never expose key bytes in sensors/logs.

    Uses the exact resourceId/localIndex mapping used by the selected CN VTM
    bootstrap, not a guessed server IP or an authentication side channel.
    """
    from .cn_client import get_cn_vtm_page_list
    doc = get_cn_vtm_page_list(client)
    resources = doc.get("resourceInfos") or []
    vtm_map = doc.get("VTM") or {}
    for item in resources:
        if not isinstance(item, dict):
            continue
        if item.get("deviceSerial") != serial or str(item.get("localIndex")) != str(channel):
            continue
        vtm = vtm_map.get(item.get("resourceId"))
        if not isinstance(vtm, dict):
            continue
        public = vtm.get("publicKey")
        if not isinstance(public, dict):
            continue
        key, ver = public.get("key"), public.get("version")
        if not isinstance(key, str) or not str(ver).isdigit():
            raise CNVtmCryptoError("ecdh_invalid_public_metadata")
        try:
            decoded = base64.b64decode(key, validate=True)
        except (ValueError, binascii.Error) as err:
            raise CNVtmCryptoError("ecdh_invalid_public_metadata") from err
        return decoded, int(ver)
    return None


def install_optional_ecdh(stream: Any, key: bytes, version: int,
                          *, on_decrypted: Callable[[str], None] | None = None):
    """Wrap the existing VTM transport with authenticated ECDH crypto.

    The stream's context-management, VTM->VTDU redirect, packet framing and
    keepalive remain owned by upstream. A fresh ECDH context is generated for
    each new socket/redirect; the client ECDH key is one ephemeral key per play.
    """
    try:
        from pyezvizapi import VtmPacket
    except ImportError:
        from pyezvizapi.stream import VtmPacket
    private = ec.generate_private_key(ec.SECP256R1())
    original_connect = stream.connect
    original_send = stream.send_packet
    original_read = stream.read_packet
    state: dict[str, Any] = {"target": None, "command": None, "media": None}

    def connect(*args, **kwargs):
        was_connected = bool(getattr(stream, "connected", False))
        result = original_connect(*args, **kwargs)
        target = stream.stream_url.split("?", 1)[0]
        if not was_connected or target != state["target"]:
            state["target"] = target
            state["command"] = _CommandCrypto(key, version, private)
            state["media"] = _MediaCrypto(private)
        return result

    def send(body, *, channel=0, message_code=0x13b, **kwargs):
        if int(channel) == 0:
            command = state["command"]
            if command is None:
                raise CNVtmCryptoError("ecdh_not_connected")
            body = command.encrypt(body)
            channel = 0x0a
        return original_send(body, channel=channel, message_code=message_code, **kwargs)

    def read(*args, **kwargs):
        pkt = original_read(*args, **kwargs)
        if int(pkt.channel) == 0x0a:
            command = state["command"]
            if command is None:
                raise CNVtmCryptoError("ecdh_context_missing")
            clear = command.decrypt(pkt.body)
            if callable(on_decrypted):
                on_decrypted("control")
            return VtmPacket(channel=0, length=len(clear), sequence=pkt.sequence,
                             message_code=pkt.message_code, body=clear)
        if int(pkt.channel) == 0x0b:
            media = state["media"]
            if media is None:
                raise CNVtmCryptoError("ecdh_media_context_missing")
            clear = media.decrypt(pkt.body)
            if callable(on_decrypted):
                on_decrypted("media")
            return VtmPacket(channel=1, length=len(clear), sequence=pkt.sequence,
                             message_code=pkt.message_code, body=clear)
        return pkt

    stream.connect = connect
    stream.send_packet = send
    stream.read_packet = read
    return stream
