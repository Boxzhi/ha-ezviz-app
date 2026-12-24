"""Exercise real bridge HTTP requests against a persistent in-memory registry."""
import asyncio
import types
from aiohttp import web
from go2rtc_bridge_smoke import Go2rtcBridge, BridgeError, DOMAIN, configured


async def main():
    streams = {}
    writes = []

    async def api(request):
        if request.method == "GET":
            return web.json_response(streams)
        assert request.method == "PATCH"
        name = request.query["name"]
        writes.append(name)
        streams[name] = {"producers": [{"url": request.query["src"]}]}
        return web.Response(status=200)

    app = web.Application()
    app.router.add_route("*", "/api/streams", api)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    endpoint = f"http://127.0.0.1:{runner.addresses[0][1]}/api/streams"
    hass = types.SimpleNamespace(data={DOMAIN: {}})
    previous = {}
    try:
        for cycle in range(3):
            bridge = Go2rtcBridge(hass, api=endpoint)
            try:
                for owner in ("camera-a", "camera-b"):
                    session = configured()
                    session.entry.entry_id = owner
                    session.hass = hass
                    session.media_codec = "hevc"
                    hass.data[DOMAIN][owner] = session
                    for compatible in (False, True):
                        opts = dict(mode="webrtc", hevc=not compatible, viewer=("user", "viewer-1111111111111"))
                        result = await bridge.prepare(session, **opts)
                        base = result["stream"].removesuffix("_rtc")
                        url = streams[base]["producers"][0]["url"]
                        assert session.capability in url
                        if cycle:
                            assert previous[owner, compatible][0] == base
                            assert previous[owner, compatible][1] != url
                        previous[owner, compatible] = (base, url)
                        assert await bridge.prepare(session, **opts) == result
                assert len(streams) == 8 and len(writes) == 8 + 4 * cycle
                await bridge.revoke(owner)
                session = configured()
                session.entry.entry_id = owner
                session.media_codec = "hevc"
                hass.data[DOMAIN][owner] = session
                for target in (base, base + "_rtc"):
                    streams[target]["consumers"] = [{"id": 1}]
                    try:
                        await bridge.prepare(session, **opts)
                    except BridgeError as exc:
                        assert str(exc) == "stream_name_conflict"
                    else:
                        raise AssertionError("busy stream replaced")
                    del streams[target]["consumers"]
                assert len(writes) == 8 + 4 * cycle
                if cycle == 2:
                    # Legacy v1.5.0 bare http:// source rotates in-place to ffmpeg:http://... without go2rtc restart.
                    legacy_url = streams[base]["producers"][0]["url"].removeprefix("ffmpeg:").split("#")[0]
                    streams[base]["producers"][0]["url"] = legacy_url
                    assert (await bridge.prepare(session, **opts))["stream"] == base + "_rtc"
                    assert streams[base]["producers"][0]["url"].endswith("#video=copy#audio=copy#output=-f mpegts -#starttimeout=35#timeout=35")
                    v151_url = f"ffmpeg:{legacy_url}#video=copy#audio=copy#starttimeout=35#timeout=35"
                    await bridge.revoke(owner)
                    session = configured()
                    session.entry.entry_id = owner
                    session.media_codec = "hevc"
                    hass.data[DOMAIN][owner] = session
                    streams[base]["producers"][0]["url"] = v151_url
                    assert (await bridge.prepare(session, **opts))["stream"] == base + "_rtc"
                    assert streams[base]["producers"][0]["url"].endswith("#video=copy#audio=copy#output=-f mpegts -#starttimeout=35#timeout=35")
                    assert len(streams) == 8
            finally:
                await bridge.close()
    finally:
        await runner.cleanup()
    print("PASS stable aliases, rotating sources, busy stream protection, reload")


if __name__ == "__main__":
    asyncio.run(main())
