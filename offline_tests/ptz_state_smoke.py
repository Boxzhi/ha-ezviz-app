"""Physical PTZ capability and transaction tests; no cloud calls."""
import asyncio
import importlib.util
from pathlib import Path

path = Path(__file__).resolve().parents[1] / "custom_components/ezviz_app/cn_ptz.py"
spec = importlib.util.spec_from_file_location("ptz", path)
ptz = importlib.util.module_from_spec(spec)
spec.loader.exec_module(ptz)
rows = [
    {"deviceSerial": "H8TEST", "resourceId": "r8", "localIndex": 1},
    {"deviceSerial": "H5TEST", "resourceId": "r5", "localIndex": 1},
]
payload = {"resourceInfos": rows, "deviceInfos": [
    {"deviceSerial": "H8TEST", "jsonSupportStr": '{"154":"1","30":"1","31":"1"}',
     "ezDeviceCapability": {"ptz_left_right": "0", "ptz_top_bottom": "0"}},
    {"deviceSerial": "H5TEST", "jsonSupportStr": '{"30":"0","31":"0"}'},
]}
assert ptz.ptz_by_channel(payload, "H8TEST") == {"1": list(ptz.DIRECTIONS)}
assert ptz.ptz_by_channel(payload, "H5TEST") == {"1": []}
assert ptz.ptz_by_channel(payload, "OTHER") == {}
assert ptz.ptz_by_channel({"resources": [rows[0], {**rows[0], "localIndex": 2}], "deviceInfos": payload["deviceInfos"]}, "H8TEST") == {}
assert ptz.ptz_by_channel({"resources": [rows[0]], "deviceInfos": {"H8TEST":{"deviceSerial":"OTHER","supportExt":{"154":"1","30":"1"}}}}, "H8TEST") == {}
assert ptz.ptz_by_channel({"resources": [rows[0]], "deviceInfos": {"H8TEST":{"supportExt":{"154":"1","30":"0","31":"1"}}}}, "H8TEST") == {"1":["LEFT","RIGHT"]}
assert ptz.response_ok({"meta":{"code":200}})
assert ptz.response_ok({"resultCode":"0"})
assert not ptz.response_ok({"meta":{"code":400},"resultCode":0})
assert not ptz.response_ok({})
async def run():
    calls=[]
    failures=set()
    async def send(d,a):
        calls.append((d,a))
        return (d,a) not in failures
    c=ptz.PtzController(ptz.DIRECTIONS,send,min_pulse=.02,max_move=.1,retry_delay=.001)
    assert await c.request("a","RIGHT")=="moving"
    assert await c.request("a","RIGHT")=="moving"
    assert calls==[("RIGHT","START")]
    assert await c.request("b","UP")=="busy"
    assert await c.request("b","STOP")=="busy"
    assert await c.request("a","UP")=="moving"
    assert calls==[("RIGHT","START"),("RIGHT","STOP"),("UP","START")]
    assert await c.request("a","STOP")=="idle"
    assert calls[-1]==("UP","STOP")
    assert await c.request("a","LEFT")=="moving"
    await asyncio.sleep(.15)
    assert c.state=="idle" and calls[-1]==("LEFT","STOP")
    failures.add(("DOWN","START"))
    assert await c.request("a","DOWN")=="start_failed"
    assert calls[-2:]==[("DOWN","START"),("DOWN","STOP")]
    assert await c.request("a","RIGHT")=="moving"
    failures.add(("RIGHT","STOP"))
    assert await c.request("a","UP")=="stop_unconfirmed"
    assert calls[-3:]==[("RIGHT","STOP")]*3
    assert await c.request("a","UP")=="stop_unconfirmed"
    assert c.state=="unknown"
    failures.clear()
    assert await c.request("b","LEFT")=="moving"
    assert calls[-2:]==[("RIGHT","STOP"),("LEFT","START")]
    assert await c.close()
    assert await c.request("b","UP")=="unsupported"
    # Cancellation during START must not strand motion.
    entered=asyncio.Event(); proceed=asyncio.Event()
    async def delayed(d,a):
        calls.append((d,a))
        if a=="START":
            entered.set()
            await proceed.wait()
        return True
    c=ptz.PtzController(ptz.DIRECTIONS,delayed,min_pulse=0,max_move=.05)
    task=asyncio.create_task(c.request("a","UP"))
    await entered.wait()
    task.cancel()
    try:
        await task
    except asyncio.CancelledError:
        pass
    proceed.set()
    await asyncio.sleep(.12)
    assert c.state=="idle" and calls[-1]==("UP","STOP")
    await c.close()
asyncio.run(run())
print("PASS PTZ capabilities, channel isolation, strict response, ownership, direction switch, watchdog, START failure, STOP retry/unknown, cancellation, close")
