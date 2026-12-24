"""v1.4.9 offline tests: API-driven CN Talk capability discovery, G.711, exclusivity.

No network or real credentials. Verifies:
1. Real-world CN ``ttsServers`` + ``jsonSupportStr`` discovery enables Talk ONLY
   when both SupportTalk flags and a valid TTS relay + SECP256R1 public key are
   advertised (e.g. a camera withttsServers but empty SupportTalk flags stays
   ``supported=False``; never inferred from model or name).
2. G.711 A-law / mu-law encoding and 16 kHz <-> 8 kHz resampling fidelity.
3. ``TalkController`` exclusivity (second viewer gets ``busy``), audio routing,
   WebSocket disconnect auto-stop, and clean teardown.
"""
from __future__ import annotations

import asyncio
import base64
import math
import struct
import sys
import types
from pathlib import Path

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec

sys.path.insert(0, str(Path(__file__).resolve().parent))
import lifecycle_smoke as harness  # noqa: F401
from ezviz_app import cn_client, cn_talk
from pyezvizapi.streaming.cloud._tts import read_tts_start_reply
from pyezvizapi.streaming.cloud._tts_demux import _HEADER
from pyezvizapi.streaming.cloud._tts_protection import _decode_data, _decode_request, _encode_data, _encode_request

ns = types.SimpleNamespace


def _make_secp256r1_b64() -> str:
    priv = ec.generate_private_key(ec.SECP256R1())
    der = priv.public_key().public_bytes(
        serialization.Encoding.DER,
        serialization.PublicFormat.SubjectPublicKeyInfo,
    )
    assert len(der) == 91
    return base64.b64encode(der).decode("ascii")


def test_capability_discovery_strictly_api_driven():
    key_b64 = _make_secp256r1_b64()
    # Mirror real CN /v3/devices/resources response shape:
    # BOTH cameras receive a ttsServers node, even with identical/swapped models!
    # Capability must follow ONLY jsonSupportStr / supportExt + valid TTS + key.
    raw_cn = {
        "meta": {"code": 200},
        "resources": [
            {"deviceSerial": "CAM_WITH_TALK", "resourceId": "r1", "localIndex": 1},
            {"deviceSerial": "CAM_NO_TALK", "resourceId": "r2", "localIndex": 1},
            {"deviceSerial": "CAM_HALF", "resourceId": "r3", "localIndex": 1},
            {"deviceSerial": "CAM_BAD_HOST", "resourceId": "r4", "localIndex": 1},
        ],
        "cameraInfos": [
            {"cameraId": "r1", "deviceSerial": "CAM_WITH_TALK", "channelNo": 1,
             "vtmInfo": {"domain": "vtm.ys7.com", "port": 8554}},
            {"cameraId": "r2", "deviceSerial": "CAM_NO_TALK", "channelNo": 1,
             "vtmInfo": {"domain": "vtm.ys7.com", "port": 8554}},
            {"cameraId": "r3", "deviceSerial": "CAM_HALF", "channelNo": 1,
             "vtmInfo": {"domain": "vtm.ys7.com", "port": 8554}},
            {"cameraId": "r4", "deviceSerial": "CAM_BAD_HOST", "channelNo": 1,
             "vtmInfo": {"domain": "vtm.ys7.com", "port": 8554}},
        ],
        "deviceInfos": [
            # Intentionally give CAM_NO_TALK a PTZ-looking model name and
            # CAM_WITH_TALK a generic bullet name to prove zero model hardcoding.
            {"deviceSerial": "CAM_WITH_TALK", "deviceType": "CS-H5-1F4EFL",
             "jsonSupportStr": '{"2":"1","51":"1","287":"1","455":"1"}'},
            {"deviceSerial": "CAM_NO_TALK", "deviceType": "CS-H8-V100-1J5WKFL",
             "jsonSupportStr": '{}'},
            {"deviceSerial": "CAM_HALF", "deviceType": "GENERIC",
             "jsonSupportStr": '{"2":"3","51":"2"}'},
            {"deviceSerial": "CAM_BAD_HOST", "deviceType": "GENERIC",
             "jsonSupportStr": '{"2":"1","51":"1"}'},
        ],
        "ttsServers": {
            "CAM_WITH_TALK": {
                "domain": "xytts.ys7.com", "port": 8664,
                "publicKey": {"key": key_b64, "version": 1},
            },
            "CAM_NO_TALK": {
                "domain": "xytts.ys7.com", "port": 8664,
                "publicKey": {"key": key_b64, "version": 1},
            },
            "CAM_HALF": {
                "domain": "xytts.ys7.com", "port": 8664,
                "publicKey": {"key": key_b64, "version": 1},
            },
            "CAM_BAD_HOST": {
                "domain": "evil.example.org", "port": 8664,
                "publicKey": {"key": key_b64, "version": 1},
            },
        },
    }
    normalized = cn_client.normalize_resources(raw_cn)
    assert "TTS" in normalized

    cap_full = cn_talk.talk_by_channel(normalized, "CAM_WITH_TALK")
    assert cap_full == {"1": {"supported": True, "mode": "full_duplex"}}, cap_full

    cap_none = cn_talk.talk_by_channel(normalized, "CAM_NO_TALK")
    assert cap_none == {"1": {"supported": False, "mode": "none"}}, cap_none

    cap_half = cn_talk.talk_by_channel(normalized, "CAM_HALF")
    assert cap_half == {"1": {"supported": True, "mode": "half_duplex"}}, cap_half

    # Non-vendor relay domains are rejected even when SupportTalk == "1".
    cap_bad = cn_talk.talk_by_channel(normalized, "CAM_BAD_HOST")
    assert cap_bad == {"1": {"supported": False, "mode": "none"}}, cap_bad

    # Multi-channel NVR must not inherit device-wide flags ambiguously unless channel has flags.
    nvr = {
        "resources": [
            {"deviceSerial": "NVR1", "resourceId": "n1", "localIndex": 1,
             "supportExt": {"192": "1"}},
            {"deviceSerial": "NVR1", "resourceId": "n2", "localIndex": 2,
             "supportExt": {"192": "0"}},
        ],
        "ttsServers": {
            "NVR1": {"domain": "xytts.ys7.com", "port": 8664,
                     "publicKey": {"key": key_b64, "version": 1}},
        },
    }
    nvr_caps = cn_talk.talk_by_channel(cn_client.normalize_resources(nvr), "NVR1")
    assert nvr_caps["1"] == {"supported": True, "mode": "full_duplex"}
    assert nvr_caps["2"] == {"supported": False, "mode": "none"}
    print("API-driven talk_by_channel + ttsServers normalization + host/key checks: PASS")


def test_g711_and_resampler():
    # 20 ms at 8 kHz = 160 samples = 320 bytes PCM -> 160 bytes G.711
    tone_8k = b"".join(
        struct.pack("<h", int(12000 * math.sin(2 * math.pi * 440 * i / 8000)))
        for i in range(160)
    )
    alaw = cn_talk.encode_g711(tone_8k, ulaw=False)
    ulaw = cn_talk.encode_g711(tone_8k, ulaw=True)
    assert len(alaw) == 160 and len(ulaw) == 160 and alaw != ulaw
    # Positive zero (0) encodes to 0xD5 ^ 0x80 = 0x55 in G.711 A-law and 0xFF in mu-law
    silence = b"\x00\x00" * 160
    assert cn_talk.encode_g711(silence, ulaw=False) == bytes([0x55]) * 160
    assert cn_talk.encode_g711(silence, ulaw=True) == bytes([0xFF]) * 160

    tone_16k = b"".join(
        struct.pack("<h", int(10000 * math.sin(2 * math.pi * 440 * i / 16000)))
        for i in range(320)
    )
    down = cn_talk.resample_pcm16le_mono(tone_16k, 16000, 8000)
    assert len(down) == 320
    up = cn_talk.resample_pcm16le_mono(down, 8000, 16000)
    assert len(up) == 640
    print("G.711 A-law/mu-law encoder + 16k<->8k PCM resampler: PASS")


def test_worker_real_ecdh_handshake_and_pacing():
    import os
    import socket
    import threading
    from unittest.mock import patch

    server_priv = ec.generate_private_key(ec.SECP256R1())
    server_der = server_priv.public_key().public_bytes(
        serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo
    )
    server_b64 = base64.b64encode(server_der).decode("ascii")
    dev_priv = ec.generate_private_key(ec.SECP256R1())

    client_raw, server_sock = socket.socketpair()
    class _TcpSocketProxy:
        def __init__(self, sock): self._s = sock
        def setsockopt(self, level, optname, value):
            if level == socket.IPPROTO_TCP: return
            return self._s.setsockopt(level, optname, value)
        def __getattr__(self, name): return getattr(self._s, name)
    client_sock = _TcpSocketProxy(client_raw)
    received_audio = []
    stop_received = threading.Event()

    def fake_relay_peer():
        try:
            # 1. Read extended START frame (kind=5, selector=4)
            hdr = server_sock.recv(16)
            kind, sel, status, size = _HEADER.unpack(hdr)
            assert (kind, sel, status) == (5, 4, 0)
            wire = server_sock.recv(size)
            client_pub = wire[43:134]
            cmd_key, start_plain = _decode_request(server_priv, client_pub, 1, wire)
            assert b"tts://xytts.ys7.com:8664/talk" in start_plain

            # 2. Build START reply (kind=6, selector=1, status=0) with embedded device ECDH + G711_A (code 2)
            dev_session_key = os.urandom(32)
            embedded = _encode_request(dev_priv, client_pub, 1, dev_session_key, b"ok")
            eb64 = base64.b64encode(embedded)
            meta = b"audio_code_value=2;ecdh=" + eb64 + b";"
            reply_wire = _encode_data(cmd_key, 1, meta)
            server_sock.sendall(_HEADER.pack(6, 1, 0, len(reply_wire)) + reply_wire)

            # 3. Read audio frames (kind=7, selector=0x4100) and final STOP (kind=5, selector=2)
            dev_seq = 1
            while True:
                h = server_sock.recv(16)
                if not h or len(h) < 16:
                    break
                k, s, _st, sz = _HEADER.unpack(h)
                b = b""
                while len(b) < sz:
                    c = server_sock.recv(sz - len(b))
                    if not c:
                        break
                    b += c
                if (k, s) == (7, 0x4100):
                    dev_seq, pcm_alaw = _decode_data(dev_session_key, dev_seq, b)
                    received_audio.append(pcm_alaw)
                elif (k, s) == (5, 2):
                    _, stop_body = _decode_data(cmd_key, 1, b)
                    assert stop_body.startswith(b"tts://xytts.ys7.com:8664/talk")
                    stop_received.set()
                    break
        finally:
            server_sock.close()

    peer_thread = threading.Thread(target=fake_relay_peer, daemon=True)
    peer_thread.start()

    payload = cn_client.normalize_resources({
        "meta": {"code": 200},
        "resources": [{"deviceSerial": "CAM_LIVE", "resourceId": "r1", "localIndex": 1}],
        "deviceInfos": [{"deviceSerial": "CAM_LIVE", "jsonSupportStr": '{"2":"1","51":"1"}'}],
        "ttsServers": {"CAM_LIVE": {"domain": "xytts.ys7.com", "port": 8664,
                                    "publicKey": {"key": server_b64, "version": 1}}},
    })

    fake_tok = {"session_id": "S1", "rf_session_id": "R1", "api_url": "api.ys7.com", "feature_code": "a" * 32}
    with (
        patch("ezviz_app.cn_client.get_cn_resources_with_http_500_probes", return_value=payload),
        patch("ezviz_app.cn_vtm._get_session_bound_stream_token", return_value="MockStreamToken123"),
        patch("pyezvizapi.streaming.cloud._tts_control._connect_relay", return_value=client_sock),
    ):
        worker = cn_talk._CnRelayTalkWorker(
            credentials_fn=lambda: (fake_tok, None),
            refresh_fn=None,
            serial="CAM_LIVE",
            channel=1,
            talk_mode="full_duplex",
        )
        info = worker.start(timeout=4.0)
        assert info["codec"] == "pcm_alaw" and info["sample_rate"] == 8000 and info["max_seconds"] == 0
        # Push 60 ms of 8 kHz PCM (3 units * 320 bytes = 960 bytes)
        assert worker.push_pcm(b"\x00\x00" * 480, 8000)
        for _ in range(30):
            if len(received_audio) >= 3:
                break
            import time as _t
            _t.sleep(0.02)
        worker.stop()
    peer_thread.join(timeout=2.0)
    assert len(received_audio) == 3 and all(len(u) == 160 for u in received_audio)
    assert stop_received.is_set()
    print("End-to-end ECDH TTS handshake + G.711 framing + STOP wire test: PASS")


async def test_controller_exclusivity_and_ws_cleanup():
    loop = asyncio.get_running_loop()
    tasks = []
    hass = ns(
        loop=loop,
        async_add_executor_job=lambda fn, *a: loop.run_in_executor(None, fn, *a),
        async_create_background_task=lambda coro, _name: tasks.append(asyncio.create_task(coro)),
    )

    class FakeWorker:
        fail_code = None

        def __init__(self, *, on_ended=None, **_kw):
            self.on_ended = on_ended
            self.sample_rate = 8000
            self.samples_per_unit = 160
            self.sent_units = 0
            self.chunks = []
            self.stopped = False

        def start(self):
            if FakeWorker.fail_code:
                raise cn_talk.TalkError(FakeWorker.fail_code)
            return {
                "codec": "pcm_alaw",
                "sample_rate": 8000,
                "samples_per_unit": 160,
                "max_seconds": 60,
            }

        def push_pcm(self, pcm, rate):
            self.chunks.append((rate, len(pcm)))
            self.sent_units += 1
            return True

        def stop(self):
            self.stopped = True

    statuses = []
    ctrl = cn_talk.TalkController(
        hass,
        supported=True,
        mode="full_duplex",
        serial="CAM1",
        channel=1,
        credentials_fn=lambda: ({}, None),
        worker_factory=FakeWorker,
        on_status=lambda: statuses.append(ctrl.state),
    )

    conn_a = ns(subscriptions={})
    ok, info = await ctrl.start(("user1", "viewer-aaaaaaaaaaaaaaaa"), conn_a)
    assert ok and info["codec"] == "pcm_alaw" and ctrl.state == "talking"
    assert len(conn_a.subscriptions) == 1

    # Second viewer is rejected with busy
    ok2, err2 = await ctrl.start(("user2", "viewer-bbbbbbbbbbbbbbbb"))
    assert not ok2 and err2 == "busy"
    # Second viewer cannot stop user1's session or inject audio
    ok_audio, reason = ctrl.send_audio(("user2", "viewer-bbbbbbbbbbbbbbbb"), b"\x00\x00" * 160, 8000)
    assert not ok_audio and reason == "not_active"
    ok_stop, reason_stop = await ctrl.stop(("user2", "viewer-bbbbbbbbbbbbbbbb"))
    assert not ok_stop and reason_stop == "busy"

    # Owner can send audio
    ok_audio, _ = ctrl.send_audio(("user1", "viewer-aaaaaaaaaaaaaaaa"), b"\x00\x00" * 160, 8000)
    assert ok_audio and ctrl.sent_units == 1

    # Simulate WebSocket disconnect -> automatic stop
    disconnect_cb = next(iter(conn_a.subscriptions.values()))
    disconnect_cb()
    if tasks:
        await asyncio.gather(*tasks)
    assert ctrl.state == "idle" and not conn_a.subscriptions

    # Failure propagation
    FakeWorker.fail_code = "talk_handshake_rejected"
    ok3, err3 = await ctrl.start(("user1", "viewer-cccccccccccccccc"))
    assert not ok3 and err3 == "talk_handshake_rejected" and ctrl.state == "idle"
    assert ctrl.last_error == "talk_handshake_rejected"
    FakeWorker.fail_code = None

    # Unsupported controller refuses immediately
    disabled = cn_talk.TalkController(
        hass, supported=False, mode="none", serial="CAM2", channel=1,
        credentials_fn=lambda: ({}, None), worker_factory=FakeWorker,
    )
    ok4, err4 = await disabled.start(("user1", "viewer-dddddddddddddddd"))
    assert not ok4 and err4 == "not_supported"
    print("TalkController exclusivity, audio routing, WS disconnect cleanup: PASS")


async def main():
    test_capability_discovery_strictly_api_driven()
    test_g711_and_resampler()
    test_worker_real_ecdh_handshake_and_pacing()
    await test_controller_exclusivity_and_ws_cleanup()
    print("v1.4.9 talk smoke: PASS")


if __name__ == "__main__":
    asyncio.run(main())
