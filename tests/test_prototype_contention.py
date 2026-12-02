import asyncio
import json
import threading

import httpx
import pytest
from starlette.requests import ClientDisconnect, Request

from src.api import routes
from src.infra import event_hub, procs
from src.storage import event_log, work_store


@pytest.mark.asyncio
async def test_slow_card_write_does_not_hold_another_cards_drain(sandbox, monkeypatch):
    started, release = threading.Event(), threading.Event()
    write = event_log._append_locked

    def delayed(work_id, card_id, record):
        if card_id == "card_001" and record["type"] == "slow":
            started.set()
            assert release.wait(5)
        return write(work_id, card_id, record)

    async def no_flush(_):
        return 0

    monkeypatch.setattr(event_log, "_append_locked", delayed)
    monkeypatch.setattr(event_hub, "maybe_flush", no_flush)
    wid = "work_997"
    event_log.append_bg(wid, "card_001", {"type": "slow"})
    event_log.append_bg(wid, "card_001", {"type": "next"})
    try:
        assert await asyncio.to_thread(started.wait, 2)
        event_log.append_bg(wid, "card_002", {"type": "other"})
        assert await asyncio.wait_for(event_log.drain(wid, "card_002"), timeout=2) == 1
        assert [row["type"] for row in event_log.read(wid, "card_002")] == ["other"]
        assert event_log.read(wid, "card_001") == []
    finally:
        release.set()
        await event_log.drain(wid)
    assert [(r["seq"], r["type"]) for r in event_log.read(wid, "card_001")] == [
        (1, "slow"), (2, "next"),
    ]


@pytest.mark.asyncio
async def test_card_stream_reconnect_resumes_each_channel(sandbox, monkeypatch):
    from src.api import event_stream

    monkeypatch.setattr(work_store, "read_work", lambda _: {"work_id": "work_001"})
    cursors = {}

    async def process(_wid, _cid, from_seq):
        cursors["process"] = from_seq
        yield {"seq": 21, "type": "context"}

    async def tokens(_wid, _cid, from_seq):
        cursors["token"] = from_seq
        yield {"seq": 11, "type": "content_chunk"}

    monkeypatch.setattr(event_stream, "subscribe", process)
    monkeypatch.setattr(event_stream, "subscribe_tokens", tokens)
    request = Request({"type": "http", "headers": [(b"last-event-id", b"20:10")]})
    response = await routes.stream_card_events(
        request, "work_001", "card_001", frm=0, from_t=0, tokens=1, replay=1, session="")
    stream = response.body_iterator
    try:
        await anext(stream)  # retry directive
        frames = [await anext(stream), await anext(stream)]
        assert cursors == {"process": 21, "token": 11}
        assert frames[-1].startswith("id: 21:11\n")
        assert sorted(json.loads(f.split("data: ")[1])["seq"] for f in frames) == [11, 21]
    finally:
        await stream.aclose()


@pytest.mark.asyncio
@pytest.mark.parametrize("disconnect_at", ["idle", "sending", "send_error"])
async def test_fanin_disconnect_joins_pumps_and_closes_upstream(monkeypatch, disconnect_at):
    connected = asyncio.Event()
    sending = asyncio.Event()
    pumps = {}
    closed = set()

    class Stream(httpx.AsyncByteStream):
        def __init__(self, host):
            self.host = host

        async def __aiter__(self):
            pumps[self.host] = asyncio.current_task()
            if len(pumps) == 2:
                connected.set()
            if self.host == "r0" and disconnect_at != "idle":
                await connected.wait()
                yield b"data: 1\n\n"
            await asyncio.Future()

        async def aclose(self):
            await asyncio.sleep(0)
            closed.add(self.host)

    def upstream(request):
        return httpx.Response(200, stream=Stream(request.url.host),
                              headers={"Content-Type": "text/event-stream"})

    async def receive():
        await (connected if disconnect_at == "idle" else sending).wait()
        return {"type": "http.disconnect"}

    async def send(message):
        if message["type"] != "http.response.body":
            return
        assert message["body"] == b"data: 1\n\n"
        if disconnect_at == "send_error":
            raise OSError("disconnected")
        sending.set()
        await asyncio.Future()

    monkeypatch.setattr(procs, "_RUNNER_COUNT", 2)
    monkeypatch.setattr(procs, "runner_url", lambda i: f"http://r{i}")
    async with httpx.AsyncClient(transport=httpx.MockTransport(upstream)) as client:
        monkeypatch.setattr(procs, "_loop_clients", lambda: {"sse": client})
        response = await procs._fanin_sse_stream("work_001", "")
        asgi_version = "2.4" if disconnect_at == "send_error" else "2.3"
        scope = {"type": "http", "asgi": {"spec_version": asgi_version}}
        try:
            if disconnect_at == "send_error":
                with pytest.raises(ClientDisconnect):
                    await asyncio.wait_for(response(scope, receive, send), 2)
            else:
                await asyncio.wait_for(response(scope, receive, send), 2)
            assert closed == {"r0", "r1"}
            assert all(pump.done() for pump in pumps.values())
            assert not client.is_closed
        finally:
            # 断言失败时也释放旧实现遗留的测试任务。
            await response.body_iterator.aclose()
            for pump in pumps.values():
                if not pump.done():
                    pump.cancel()
            await asyncio.gather(*pumps.values(), return_exceptions=True)


@pytest.mark.asyncio
async def test_fanin_buffers_whole_frames_and_reports_recovered_runner(monkeypatch):
    got = {}

    class Stream(httpx.AsyncByteStream):
        async def __aiter__(self):
            yield b'data: {"ok":true}\n'
            await asyncio.sleep(0.01)
            yield b'\n'
            await asyncio.Future()

    def upstream(request):
        host = request.url.host
        got[host] = got.get(host, 0) + 1
        if host == "r1" and got[host] == 1:
            return httpx.Response(200, text="html", headers={"Content-Type": "text/html"})
        return httpx.Response(200, stream=Stream(), headers={"Content-Type": "text/event-stream"})

    monkeypatch.setattr(procs, "_RUNNER_COUNT", 2)
    monkeypatch.setattr(procs, "runner_url", lambda i: f"http://r{i}")
    async with httpx.AsyncClient(transport=httpx.MockTransport(upstream)) as client:
        monkeypatch.setattr(procs, "_loop_clients", lambda: {"sse": client})
        response = await procs._fanin_sse_stream("work_001", "")
        stream = response.body_iterator
        try:
            for _ in range(2):
                assert await asyncio.wait_for(anext(stream), 3) == b'data: {"ok":true}\n\n'
            assert await asyncio.wait_for(anext(stream), 1) == b'event: fanin-recovered\ndata: {}\n\n'
            assert got == {"r0": 1, "r1": 2}
        finally:
            await stream.aclose()


@pytest.mark.asyncio
async def test_forwarded_read_bypasses_occupied_round_pool(monkeypatch):
    started, release = asyncio.Event(), asyncio.Event()

    async def run_round(_request):
        started.set()
        await release.wait()
        return httpx.Response(200, json={"done": True})

    def make_request(method, suffix):
        async def receive():
            return {"type": "http.request", "body": b""}
        return Request({"type": "http", "method": method, "headers": [],
                        "path": f"/api/works/work_001/cards/card_001/{suffix}",
                        "query_string": b""}, receive)

    async with (
        httpx.AsyncClient(transport=httpx.MockTransport(run_round)) as relay,
        httpx.AsyncClient(transport=httpx.MockTransport(
            lambda _: httpx.Response(200, json={"active": True}))) as read,
    ):
        monkeypatch.setattr(procs, "_loop_clients", lambda: {"relay": relay, "read": read})
        write = asyncio.create_task(procs._forward(make_request("POST", "messages"), "http://runner"))
        try:
            await asyncio.wait_for(started.wait(), 1)
            response = await asyncio.wait_for(
                procs._forward(make_request("GET", "progress"), "http://runner"), 1)
            assert response.status_code == 200
            assert not write.done()
        finally:
            release.set()
            await write


@pytest.mark.asyncio
async def test_nav_computes_activity_once_and_keeps_project_order(sandbox, monkeypatch):
    from src.storage import activity

    entries = [
        {"work_id": "work_001", "title": "old", "work_card_id": "card_001", "created_at": "2026-01-01"},
        {"work_id": "work_002", "title": "fallback", "work_card_id": "card_001", "created_at": "2026-02-01"},
    ]
    scans = []
    monkeypatch.setattr(work_store, "list_work_headers", lambda: entries)
    monkeypatch.setattr(activity, "nav_card_metas", lambda wid: [
        {"card_id": "card_001", "title": f"Root {wid}"},
        {"card_id": "card_002", "title": "Child", "parent": "card_001"},
    ])

    def tail(wid, cid):
        scans.append((wid, cid))
        return {"ts": "2026-03-01" if wid == "work_001" and cid == "card_002" else ""}

    monkeypatch.setattr(activity.session_facade, "scan_tail", tail)
    data = await routes._build_nav()
    assert sorted(scans) == [
        ("work_001", "card_001"), ("work_001", "card_002"),
        ("work_002", "card_001"), ("work_002", "card_002"),
    ]
    assert [(p["work_id"], p["title"], p["last_active_at"], p["card_count"])
            for p in data["projects"]] == [
        ("work_001", "Root work_001", "2026-03-01", 2),
        ("work_002", "Root work_002", "2026-02-01", 2),
    ]


@pytest.mark.asyncio
async def test_cold_nav_can_open_cards_before_full_scan_finishes(sandbox, monkeypatch, work):
    from src.storage import card_store

    wid, root = work["work_id"], work["work_card_id"]
    card = await card_store.create_card(wid, "目标卡", "用户直接创建", parent=root)
    cid = card["meta"]["card_id"]
    started = asyncio.Event()
    release = asyncio.Event()
    old_build = routes._build_nav

    async def blocked_scan():
        started.set()
        await release.wait()
        return await old_build()

    monkeypatch.setattr(routes, "_nav_cache", {"at": 0, "payload": None})
    monkeypatch.setattr(routes, "_nav_tasks", {})
    monkeypatch.setattr(routes, "_nav_last_done", {})
    monkeypatch.setattr(routes, "_nav_preview_tasks", {})
    monkeypatch.setattr(routes, "_build_nav", blocked_scan)
    preview = await asyncio.wait_for(routes.get_nav("bootstrap"), 3)
    await asyncio.wait_for(started.wait(), 1)
    rebuild = routes._nav_rebuild()
    try:
        assert preview["nav_pending"] is True
        assert [(p["work_id"], p["cards"][0]["card_id"]) for p in preview["projects"]] == [(wid, cid)]
        assert await routes.get_nav("bootstrap") is preview
        assert not rebuild.done()
        meta = await routes.get_work_card(wid, cid, projection="meta")
        assert meta["meta"]["card_id"] == cid
    finally:
        release.set()
        await asyncio.wait_for(rebuild, 5)
    complete = await routes.get_nav("bootstrap")
    assert "nav_pending" not in complete
    assert complete["projects"][0]["cards"][0]["card_id"] == cid
