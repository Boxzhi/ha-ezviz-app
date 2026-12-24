"""CN consumer quality control, separately from the read-only parser.

POST is the legacy Studio path, confirmed on a CN H8 App account.
Never log the request, retry a write, guess a level, or follow redirects.
"""
from __future__ import annotations
import time
from .cn_quality import highest_quality_option, sanitized_quality_capabilities, mapped_stream


def read_quality(client, serial, channel):
    from .cn_client import _direct_resource_probe, RESOURCE_FILTER
    status, raw = _direct_resource_probe(client, resource_filter=RESOURCE_FILTER)
    if status != 200 or not isinstance(raw, dict) or str((raw.get("meta") or {}).get("code")) != "200":
        raise ValueError("quality_read_failed")
    matches = [r for r in raw.get("resourceInfos", []) if isinstance(r, dict)
               and r.get("deviceSerial") == serial and str(r.get("localIndex")) == str(channel)]
    if len(matches) != 1:
        raise ValueError("quality_resource_mismatch")
    resource = matches[0]
    snapshot = sanitized_quality_capabilities(raw, resource, serial=serial, channel=channel)
    camera = raw.get("CHANNEL", {}).get(resource.get("resourceId"))
    camera_id = camera.get("cameraId") if isinstance(camera, dict) else None
    if snapshot["state"] in ("camera_mismatch", "resource_mismatch"):
        raise ValueError("quality_resource_mismatch")
    if not isinstance(camera_id, str) or not camera_id or camera_id != resource.get("resourceId"):
        camera_id = None
    return snapshot, camera_id


def quality_transaction(token, serial, channel, target=None, on_token_updated=None):
    """One read or one write plus bounded readback. Return only sanitized data."""
    from .cn_client import make_cn_client
    c = None
    before = None
    attempted = False
    try:
        c = make_cn_client(token, timeout=5, on_token_updated=on_token_updated)
        before, rid = read_quality(c, serial, channel)
        if target is None:
            return {"status": "read", "snapshot": before}
        if type(target) is not int or mapped_stream(before, target) is None or rid is None:
            return {"status": "unsupported", "snapshot": before}
        if before["current_video_level"] == target:
            return {"status": "unchanged", "snapshot": before}
        attempted = True
        accepted = False
        try:
            response = c._session.post("https://api.ys7.com/api/camera/setVideoLevel",
                data={"clientType": 3, "sessionId": token["session_id"], "cameraId": rid,
                      "deviceSerialNo": serial, "channelNo": channel, "videoLevel": target},
                timeout=5, allow_redirects=False)
            if response.status_code == 200:
                body = response.json()
                accepted = isinstance(body, dict) and str(body.get("resultCode")) == "0"
        except Exception:
            pass
        # Even a lost response may have changed the device. Read back, never
        # blindly repeat the POST. A known level is not a playable-frame claim.
        latest = None
        for _ in range(3):
            time.sleep(1)
            try:
                latest, _ = read_quality(c, serial, channel)
                if latest["current_video_level"] == target and mapped_stream(latest, target) is not None:
                    return {"status": "changed", "snapshot": latest}
            except Exception:
                pass
        return {"status": "unconfirmed" if accepted or latest is None else "rejected",
                "snapshot": latest, "attempted": True}
    except Exception:
        return {"status": "unconfirmed" if attempted else "read_failed", "snapshot": None}
    finally:
        if c is not None:
            try:
                c.close_session()
            except Exception:
                pass


def promote_highest_quality_in_place(client, pagelist, resource, *, serial: str, channel: int, snapshot: dict) -> dict:
    """Best-effort upgrade to the highest advertised quality during fresh stream open."""
    if not isinstance(snapshot, dict):
        return snapshot
    best = highest_quality_option(snapshot)
    if best is None or snapshot.get("current_video_level") == best["video_level"]:
        return snapshot
    rid = resource.get("resourceId") if isinstance(resource, dict) else None
    camera = (pagelist.get("CHANNEL") or {}).get(rid) if isinstance(pagelist, dict) and isinstance(rid, str) else None
    camera_id = camera.get("cameraId") if isinstance(camera, dict) else None
    if not isinstance(rid, str) or not rid or camera_id != rid:
        return snapshot
    session_id = getattr(client, "_ezviz_session_id", None)
    if not isinstance(session_id, str) or not session_id:
        tok = getattr(client, "_token", None)
        session_id = tok.get("session_id") if isinstance(tok, dict) else None
    session_http = getattr(client, "_session", None)
    if not isinstance(session_id, str) or not session_id or session_http is None:
        return snapshot
    accepted = False
    try:
        response = session_http.post(
            "https://api.ys7.com/api/camera/setVideoLevel",
            data={
                "clientType": 3,
                "sessionId": session_id,
                "cameraId": rid,
                "deviceSerialNo": serial,
                "channelNo": channel,
                "videoLevel": best["video_level"],
            },
            timeout=3.5,
            allow_redirects=False,
        )
        if response.status_code == 200:
            body = response.json()
            accepted = isinstance(body, dict) and str(body.get("resultCode")) == "0"
    except Exception:
        return snapshot
    if not accepted:
        return snapshot
    for _ in range(2):
        time.sleep(0.35)
        try:
            latest, _ = read_quality(client, serial, channel)
            if (
                latest.get("current_video_level") == best["video_level"]
                and mapped_stream(latest, best["video_level"]) is not None
            ):
                return latest
        except Exception:
            pass
    return {**snapshot, "current_video_level": best["video_level"]}
