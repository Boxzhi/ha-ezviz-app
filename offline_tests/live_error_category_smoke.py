"""No HA/cloud; validate safe bounded error categories and trace export."""
from __future__ import annotations
import asyncio
import json
import lifecycle_smoke as harness
from ezviz_app import stream

checks = [
    (stream.LiveError("Cloud stream idle timeout"), "cloud_stream_idle_timeout"),
    (stream.LiveError("Cloud stream stopped before playable video"), "cloud_stream_stopped_early"),
    (stream.LiveError("Unable to decode or receive camera video"), "source_media_error"),
    (stream.LiveError("vtm_streaminfo_rejected_6001"), "vtm_streaminfo_rejected"),
    (stream.LiveError("secret or sensitive source error"), "live_error_unspecified"),
    (ConnectionError("secret"), "connection_closed"),
    (BrokenPipeError("secret"), "connection_closed"),
    (ValueError("secret"), "media_value_error"),
]
for exc, expected in checks:
    category=stream.classify_live_feed_error(exc)
    assert category==expected, (category,expected)
    assert "secret" not in category
trace=stream.HttpViewTrace(1,0.0)
trace.feed_end_reason="source_or_mux_error:LiveError"
trace.feed_error_category=stream.classify_live_feed_error(stream.LiveError("Cloud stream idle timeout"))
data=trace.as_diagnostic(3.5)
assert data["feed_error_category"]=="cloud_stream_idle_timeout"
assert data["feed_end_reason"]=="source_or_mux_error:LiveError"
print(json.dumps({"categories_checked":len(checks),"trace_export":data["feed_error_category"],"no_credential_text":True}))
