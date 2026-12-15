"""Read-only cancellation evidence; no attribution and no secret propagation."""
from __future__ import annotations
import asyncio
from pathlib import Path
import sys
import types
sys.path.insert(0,str(Path(__file__).resolve().parent))
import lifecycle_smoke # HA module stubs
from ezviz_app import stream

class Transport:
    def is_closing(self):return False

async def main():
    e=types.SimpleNamespace(data={'serial':'SECRET'},options={})
    session=stream.CameraSession(object(), e)
    session.note_stream_source()
    assert len(session.stream_source_recent)==1
    assert session.stream_source_recent[-1]['active_http']==0
    trace=session._begin_http_view()
    now=asyncio.get_running_loop().time()
    trace.phase='streaming'
    trace.last_output_at=now-0.1
    trace.last_ffmpeg_output_at=now-0.11
    trace.last_stdin_at=now-0.12
    trace.last_input_at=now-0.13
    trace.last_progress_at=now-0.2
    trace.output_bytes=123456
    trace.frames=84
    trace.ffmpeg_running=True
    req=types.SimpleNamespace(transport=Transport(),headers={'Authorization':'SECRET'},path='/api/SECRET',remote='SECRET')
    record=stream._safe_cancel_context(req,session,trace)
    assert record['phase_before_teardown']=='streaming'
    assert record['request_transport_state']=='open'
    assert record['request_output_age_s'] < 0.5
    assert record['ffmpeg_running_before_teardown'] is True
    assert record['output_bytes_before_teardown']==123456
    assert record['source_calls_at_cancel']==1
    assert record['origin']=='unknown_task_cancellation'
    assert 'SECRET' not in repr(record)
    trace.cancel_context=record;trace.close_reason='request_cancelled'
    trace.ffmpeg_running=False
    session._end_http_view(trace)
    assert session.last_http_cancel_context is record
    assert session.recent_http_views[-1]['cancel_context']['request_transport_state']=='open'
    session.note_stream_source()
    assert session.stream_source_recent[-1]['since_http_close_s'] is not None
    assert session.stream_source_recent[-1]['last_http_close_reason']=='request_cancelled'
    assert 'SECRET' not in repr(session.recent_http_views)
    assert 'SECRET' not in repr(session.stream_source_recent)
    missing=stream._safe_cancel_context(types.SimpleNamespace(transport=None),session,trace)
    assert missing['request_transport_state']=='missing'
    print('PASS cancellation pre-teardown state, source timing and sanitized diagnostics')

if __name__=='__main__':asyncio.run(main())
