"""The recorder (milestone 5, plan piece 3): HLS parsing, chat keys, converters, the
rights check, and the closed loop against the local re-streamer."""
import asyncio
import json
import shutil
from pathlib import Path

import aiohttp
import pytest
from aiohttp import web

from livecart.bench.common import canonical, schemas
from livecart.bench.replay.corpus import corpus
from livecart.bench.replay.corpus import ledger as ledger_mod
from livecart.bench.replay.record import __main__ as record_cli
from livecart.bench.replay.record import chat, hls, loop, twitch, youtube_chat
from livecart.bench.replay.record.assemble import assemble
from livecart.bench.replay.record.recorder import Job, is_loopback, record

from .conftest import needs_ffmpeg

LIVE = """#EXTM3U
#EXT-X-VERSION:6
#EXT-X-TARGETDURATION:2
#EXT-X-MEDIA-SEQUENCE:40
#EXT-X-DISCONTINUITY-SEQUENCE:1
#EXT-X-PROGRAM-DATE-TIME:2026-01-01T00:01:20.000Z
#EXTINF:2.000,
seg_000040.ts?token=abc
#EXT-X-CUE-OUT:DURATION=4
#EXTINF:2.000,
seg_000041.ts
#EXT-X-CUE-IN
#EXT-X-DISCONTINUITY
#EXT-X-PROGRAM-DATE-TIME:2026-01-01T00:01:30.500Z
#EXTINF:1.5,
seg_000042.ts
"""


def test_parse_keeps_segment_tags_and_carries_program_date_time():
    pl = hls.parse(LIVE)
    assert pl.first_msn == 40 and not pl.ended and pl.unsupported is None
    assert [i.msn for i in pl.items] == [40, 41, 42]
    assert pl.items[0].tags == []  # playlist-level tags, DISCONTINUITY-SEQUENCE included, are not kept
    assert pl.items[1].tags == ["#EXT-X-CUE-OUT:DURATION=4"]
    assert pl.items[2].tags == ["#EXT-X-CUE-IN", "#EXT-X-DISCONTINUITY"]
    assert [i.pdt for i in pl.items] == ["2026-01-01T00:01:20.000Z", "2026-01-01T00:01:22.000Z",
                                         "2026-01-01T00:01:30.500Z"]
    assert [i.extinf_us for i in pl.items] == [2_000_000, 2_000_000, 1_500_000]
    assert hls.strip_query(pl.items[0].uri) == "seg_000040.ts"
    assert hls.parse(LIVE + "#EXT-X-ENDLIST\n").ended


def test_program_date_time_round_trips():
    ms = hls.pdt_to_unix_ms("2026-01-01T00:01:30.500Z")
    assert hls.unix_ms_to_pdt(ms) == "2026-01-01T00:01:30.500Z"
    assert hls.pdt_to_unix_ms("2026-01-01T05:31:30.500+05:30") == ms


def test_parse_reads_master_playlists_and_refuses_what_it_cant_hold():
    master = "#EXTM3U\n#EXT-X-STREAM-INF:BANDWIDTH=800000,RESOLUTION=640x360\nlow.m3u8\n" \
             "#EXT-X-STREAM-INF:RESOLUTION=1280x720,BANDWIDTH=3000000\nhigh.m3u8\n"
    assert hls.parse(master).variants == [(800000, "low.m3u8"), (3000000, "high.m3u8")]
    assert "encrypted" in hls.parse(LIVE.replace("#EXTINF:2.000,\nseg_000040",
                                                 '#EXT-X-KEY:METHOD=AES-128,URI="k"\n#EXTINF:2.000,\nseg_000040')
                                    ).unsupported
    assert hls.parse(LIVE.replace("#EXT-X-VERSION:6", "#EXT-X-VERSION:6\n#EXT-X-KEY:METHOD=NONE")).unsupported is None
    assert "fragmented MP4" in hls.parse(LIVE.replace("#EXT-X-VERSION:6", '#EXT-X-VERSION:6\n#EXT-X-MAP:URI="i.mp4"')
                                         ).unsupported
    with pytest.raises(hls.CaptureError):
        hls.parse("not a playlist")


def test_user_keys_are_pseudonymous():
    a = chat.pseudonymizer(b"0123456789abcdef", "twitch")
    assert a("12345") == a("12345")
    assert a("12345") != a("12346")
    assert a("12345") != chat.pseudonymizer(b"0123456789abcdeX", "twitch")("12345")
    assert a("12345") != chat.pseudonymizer(b"0123456789abcdef", "youtube")("12345")
    assert chat.KEY_RE.match(a("12345")) and "12345" not in a("12345")
    event = {"chatter_user_id": "12345", "chatter_user_login": "someone"}
    assert chat.twitch_user_key(b"0123456789abcdef")(event) == a("12345")
    with pytest.raises(ValueError):
        chat.pseudonymizer(b"short", "twitch")
    assert chat.keep_login(event) == "someone"
    with pytest.raises(ValueError):
        chat.keep_login({"chatter_user_login": "Has Spaces"})


def _yt_line(msg_id, author, usec, runs):
    item = {"liveChatTextMessageRenderer": {"id": msg_id, "authorExternalChannelId": author,
                                            "timestampUsec": str(usec), "message": {"runs": runs},
                                            "authorName": {"simpleText": "Real Name"}}}
    return json.dumps({"replayChatItemAction": {"actions": [{"addChatItemAction": {"item": item}}]}})


def test_youtube_chat_converts_text_messages_only(tmp_path):
    paid = json.dumps({"replayChatItemAction": {"actions": [{"addChatItemAction": {"item": {
        "liveChatPaidMessageRenderer": {"id": "p1"}}}}]}})
    src = tmp_path / "chat.live_chat.json"
    src.write_text("\n".join([
        _yt_line("ChwKGk/abc=", "UCx", 1767225600123456, [{"text": "nice "}, {"emoji": {"shortcuts": [":fire:"]}}]),
        _yt_line("ChwKGk/abc=", "UCx", 1767225600123456, [{"text": "again"}]),  # the same message twice
        paid,
        _yt_line("m2", "UCy", 1767225601000000, [{"text": "hi"}]),
        _yt_line("m3", "UCz", "not a number", [{"text": "bad"}]),
    ]) + "\n")
    out = tmp_path / "chat_capture.jsonl"
    key = chat.pseudonymizer(b"0123456789abcdef", "youtube")
    kept, skipped = youtube_chat.convert(src, out, key)
    lines = canonical.read_jsonl(out)
    assert (kept, len(lines)) == (2, 2) and skipped >= 1
    for line in lines:
        schemas.validate("chat_capture", line)
    assert lines[0]["msg_id"] == "ChwKGk_abc_" and lines[0]["text"] == "nice :fire:"
    assert lines[0]["sent_unix_ms"] == 1767225600123 and lines[0]["user_key"] == key("UCx")
    assert "Real Name" not in out.read_text() and "UCx" not in out.read_text()


def test_twitch_subscriber_against_a_stand_in_for_helix():
    seen = {}

    async def users(request):
        if request.headers.get("Client-Id") != "cid" or request.headers.get("Authorization") != "Bearer tok":
            return web.json_response({"message": "bad auth"}, status=401)
        login = request.query.get("login")
        if login == "missing":
            return web.json_response({"data": []})
        return web.json_response({"data": [{"id": "111" if login else "222"}]})

    async def subscriptions(request):
        seen["body"] = await request.json()
        return web.json_response({"data": []}, status=202)

    async def scenario():
        app = web.Application()
        app.router.add_get("/helix/users", users)
        app.router.add_post("/helix/eventsub/subscriptions", subscriptions)
        runner = web.AppRunner(app)
        await runner.setup()
        site = web.TCPSite(runner, "127.0.0.1", 0)
        await site.start()
        base = f"http://127.0.0.1:{site._server.sockets[0].getsockname()[1]}/helix"
        try:
            await twitch.subscriber("SomeChannel", "cid", "tok", base)("session-1")
            with pytest.raises(twitch.TwitchError, match="no Twitch user"):
                await twitch.subscriber("missing", "cid", "tok", base)("session-1")
            with pytest.raises(twitch.TwitchError, match="HTTP 401"):
                await twitch.subscriber("SomeChannel", "cid", "wrong", base)("session-1")
        finally:
            await runner.cleanup()

    asyncio.run(scenario())
    assert seen["body"] == {"type": "channel.chat.message", "version": "1",
                            "condition": {"broadcaster_user_id": "111", "user_id": "222"},
                            "transport": {"method": "websocket", "session_id": "session-1"}}


def test_twitch_credentials_come_from_the_environment(monkeypatch):
    monkeypatch.delenv("TWITCH_CLIENT_ID", raising=False)
    monkeypatch.delenv("TWITCH_USER_TOKEN", raising=False)
    with pytest.raises(twitch.TwitchError):
        twitch.credentials()
    monkeypatch.setenv("TWITCH_CLIENT_ID", "cid")
    monkeypatch.setenv("TWITCH_USER_TOKEN", "tok")
    assert twitch.credentials() == ("cid", "tok")


def test_record_refuses_before_touching_the_network(tmp_path):
    rec = {"schema_version": 1, "rights_id": "r1", "owner": "x", "granted_by": "x", "document_ref": "DOC-1",
           "allows": "internal_benchmark", "regions": ["IN"], "channels": ["allowed"], "valid_from": "2027-01-01",
           "expires": None, "status": "active"}
    led = ledger_mod.Ledger({"r1": rec}, "0" * 64)
    called = []
    for kw, as_of in (({"rights_id": "r1", "channel": "other"}, "2027-06-01"),
                      ({"rights_id": "r1", "channel": "allowed"}, "2026-06-01"),
                      ({"rights_id": "nope", "channel": "allowed"}, "2027-06-01")):
        job = Job(source="http://192.0.2.1/never.m3u8", out_dir=tmp_path / "out", recording_id="x",
                  category="gear", platform="twitch", on_ready=lambda url: called.append(url), **kw)
        with pytest.raises(ledger_mod.RightsError, match="refusing"):
            record(job, led, as_of)
    assert called == [] and list(tmp_path.iterdir()) == []


def test_cli_refuses_without_rights_and_guards_user_keys(tmp_path, capsys):
    led = tmp_path / "rights.jsonl"
    led.write_bytes(canonical.dumps_line({
        "schema_version": 1, "rights_id": "r1", "owner": "x", "granted_by": "x", "document_ref": "DOC-1",
        "allows": "internal_benchmark", "regions": ["IN"], "channels": ["allowed"], "valid_from": "2027-01-01",
        "expires": None, "status": "revoked"}))
    base = ["https://www.twitch.tv/allowed", str(tmp_path / "out"), "--recording-id", "x", "--category", "gear",
            "--rights-id", "r1", "--ledger", str(led), "--channel", "allowed", "--platform", "twitch",
            "--as-of", "2027-06-01"]
    assert record_cli.main(base) == 2
    assert "r1 is revoked" in capsys.readouterr().err
    led.write_bytes(led.read_bytes().replace(b'"revoked"', b'"active"'))
    with pytest.raises(SystemExit, match="loopback"):
        record_cli.main(base + ["--keep-user-keys", "--chat", "twitch"])
    assert is_loopback("http://127.0.0.1:8080/x.m3u8") and not is_loopback("https://www.twitch.tv/x")
    assert not (tmp_path / "out").exists()


@needs_ffmpeg
def test_assemble_without_program_date_time(sports_recording, tmp_path):
    """A stream with no program-date-time: times come from the playlist durations, and a
    missing segment still advances the clock and marks a discontinuity."""
    src = canonical.read_jsonl(sports_recording / "video" / "segments.jsonl")
    raw = tmp_path / "raw"
    raw.mkdir()
    entries = []
    for s in src:
        e = {"msn": s["index"], "uri": Path(s["file"]).name, "tags": [], "program_date_time": None,
             "extinf_us": s["duration_ms"] * 1000, "status": "ok", "file": None, "bytes": None, "sha256": None,
             "not_found": 0, "unavailable": 0, "received_unix_ms": 1_800_000_000_000 + s["start_ms"]}
        if s["index"] == 5:
            e["status"], e["not_found"] = "missing", 3
        else:
            name = f"seg_{len([x for x in entries if x['status'] == 'ok']):06d}.ts"
            shutil.copyfile(sports_recording / s["file"], raw / name)
            e.update(file=name, bytes=s["bytes"], sha256=s["sha256"])
        schemas.validate("capture_entry", e)
        entries.append(e)
    canonical.write_jsonl(raw / "capture.jsonl", entries)
    feed = canonical.read_jsonl(sports_recording / "feed.jsonl")
    body = {k: v for k, v in feed[0].items() if k != "recording_id"}
    (raw / "feed_capture.jsonl").write_text(json.dumps({"received_unix_ms": 1, "body": body}) + "\n"
                                            + json.dumps({"received_unix_ms": 2, "body": {"vendor": "format"}}) + "\n")
    out = tmp_path / "rec"
    manifest, summary = assemble(raw, out, recording_id="nopdt_s1", category="sports", rights_id="synthetic",
                                 source_kind="synthetic", platform="file", channel=None)
    got = canonical.read_jsonl(out / "video" / "segments.jsonl")
    want = [s for s in src if s["index"] != 5]
    assert summary["timing"] == "playlist_durations"
    assert [g["start_ms"] for g in got] == [w["start_ms"] for w in want]
    assert [g["sha256"] for g in got] == [w["sha256"] for w in want]
    assert got[5]["tags"] == ["#EXT-X-DISCONTINUITY"] and "tags" not in got[4]
    assert summary["feed"] == {"kept": 1, "unconverted": 1}
    assert canonical.read_jsonl(out / "feed.jsonl")[0]["recording_id"] == "nopdt_s1"
    assert not raw.exists()
    _, problems = corpus.verify_recording(out)
    assert problems == [] and manifest["has_feed"] and not manifest["has_chat"]


@needs_ffmpeg
@pytest.mark.parametrize("speed", ["turbo", "10x"])
def test_closed_loop_records_the_source_exactly(sports_recording, tmp_path, speed):
    result = loop.run(sports_recording, tmp_path / "work", speed)
    assert result["passed"], json.dumps(result["segments"])[:2000]
    assert result["segments"]["identical"] and result["frames_identical"]
    assert result["chat"]["identical"] and result["feed"]["identical"]
    assert result["chat"]["recorded"] > 0 and result["feed"]["recorded"] > 0
    rec = tmp_path / "work" / "recording"
    assert (rec / "video" / "index.m3u8").read_bytes() == (sports_recording / "video" / "index.m3u8").read_bytes()
    assert corpus.verify_recording(rec)[1] == []
    assert json.loads((tmp_path / "work" / "loop.json").read_bytes())["passed"]


@needs_ffmpeg
def test_closed_loop_through_faults(sports_recording, tmp_path):
    schedule = {"schema_version": 1, "seed": 0, "faults": [
        {"stream": "loop", "kind": "ad_break", "segment": 2, "length": 3},
        {"stream": "loop", "kind": "discontinuity", "segment": 8},
        {"stream": "loop", "kind": "missing", "segment": 12},
        {"stream": "loop", "kind": "repeat", "segment": 13},
        {"stream": "loop", "kind": "stall", "segment": 15, "delay_ms": 3000},
    ]}
    path = tmp_path / "faults.json"
    canonical.write_json(path, schedule)
    result = loop.run(sports_recording, tmp_path / "work", "10x", path)
    assert result["passed"], json.dumps(result["segments"])[:2000]
    assert result["segments"]["recorded"] == result["segments"]["source"] == 19
    tags = result["tags"]
    assert tags.get("#EXT-X-CUE-OUT", 0) >= 1 and tags.get("#EXT-X-CUE-IN", 0) >= 1
    assert tags.get("#EXT-X-DISCONTINUITY", 0) >= 2  # the scheduled one, and the one after the missing segment
    entries = result["summary"]["capture"]
    assert entries["missing"] == 1 and entries["repeat"] >= 1


def test_chat_keeps_listening_after_the_video_ends():
    """At 1x a message about the last second of video can arrive just after the last
    segment; the recorder keeps reading for chat_tail_s before it waits for quiet."""
    import time

    class Quiet:
        last_message_mono = 0.0

    thread = chat.ChatThread.__new__(chat.ChatThread)
    thread.chat = Quiet()
    t0 = time.monotonic()
    thread.wait_quiet(0.05, 2.0)
    assert time.monotonic() - t0 < 0.2
    t0 = time.monotonic()
    thread.wait_quiet(0.05, 2.0, min_s=0.3)
    assert 0.3 <= time.monotonic() - t0 < 1.0


async def _start(app: web.Application) -> tuple[web.AppRunner, str]:
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    return runner, f"http://127.0.0.1:{site._server.sockets[0].getsockname()[1]}"


def _token_stand_in(seen: dict, refresh_status: int = 200) -> web.Application:
    """Helix and the OAuth endpoints, accepting only the token "fresh"."""

    def authed(request) -> bool:
        return request.headers.get("Authorization") in ("Bearer fresh", "OAuth fresh")

    async def users(request):
        seen.setdefault("auth", []).append(request.headers.get("Authorization"))
        if not authed(request):
            return web.json_response({"status": 401, "message": "Invalid OAuth token"}, status=401)
        return web.json_response({"data": [{"id": "111" if request.query.get("login") else "222"}]})

    async def subscriptions(request):
        if not authed(request):
            return web.json_response({"message": "Invalid OAuth token"}, status=401)
        return web.json_response({"data": [{"id": "sub-1"}]}, status=202)

    async def delete(request):
        seen["deleted"] = request.query.get("id")
        return web.Response(status=204)

    async def token(request):
        seen.setdefault("refresh_forms", []).append(dict(await request.post()))
        if refresh_status != 200:
            return web.json_response({"status": 400, "message": "Invalid refresh token"}, status=refresh_status)
        return web.json_response({"access_token": "fresh", "refresh_token": "r2", "expires_in": 14000,
                                  "scope": ["user:read:chat"], "token_type": "bearer"})

    async def validate(request):
        if not authed(request):
            return web.json_response({"status": 401, "message": "invalid access token"}, status=401)
        return web.json_response({"client_id": "cid", "login": "bot", "user_id": "222",
                                  "scopes": ["user:read:chat"], "expires_in": 14000})

    app = web.Application()
    app.router.add_get("/helix/users", users)
    app.router.add_post("/helix/eventsub/subscriptions", subscriptions)
    app.router.add_delete("/helix/eventsub/subscriptions", delete)
    app.router.add_post("/oauth2/token", token)
    app.router.add_get("/oauth2/validate", validate)
    return app


def test_twitch_token_refreshes_on_401_and_keeps_the_new_pair(tmp_path):
    seen = {}
    token_file = tmp_path / "twitch_tokens.json"

    async def scenario():
        runner, root = await _start(_token_stand_in(seen))
        try:
            tokens = twitch.Tokens("cid", "expired", "r1", "secret", token_file, id_base=f"{root}/oauth2")
            subscribe = twitch.subscriber("SomeChannel", "cid", tokens, f"{root}/helix")
            assert await subscribe("session-1") == "111"
            await subscribe.unsubscribe()
            return tokens
        finally:
            await runner.cleanup()

    tokens = asyncio.run(scenario())
    assert tokens.refreshes == 1 and tokens.access_token == "fresh" and tokens.refresh_token == "r2"
    assert seen["refresh_forms"] == [{"grant_type": "refresh_token", "refresh_token": "r1", "client_id": "cid",
                                      "client_secret": "secret"}]
    assert seen["auth"][0] == "Bearer expired" and seen["deleted"] == "sub-1"
    assert json.loads(token_file.read_text()) == {"access_token": "fresh", "refresh_token": "r2"}
    assert token_file.stat().st_mode & 0o777 == 0o600
    assert repr(tokens) == "Tokens(client_id='cid', can_refresh=True)"  # no token in it


def test_twitch_token_validation_and_a_dead_refresh_token(tmp_path):
    seen = {}

    async def scenario():
        runner, root = await _start(_token_stand_in(seen))
        dead_runner, dead_root = await _start(_token_stand_in({}, refresh_status=400))
        try:
            tokens = twitch.Tokens("cid", "expired", "r1", id_base=f"{root}/oauth2")
            async with aiohttp.ClientSession() as session:
                assert (await tokens.validate(session))["login"] == "bot"
                assert tokens.access_token == "fresh"
                dead = twitch.Tokens("cid", "expired", "gone", id_base=f"{dead_root}/oauth2")
                with pytest.raises(twitch.TwitchError, match="sign the bot account in again"):
                    await dead.validate(session)
                no_refresh = twitch.Tokens("cid", "expired", id_base=f"{root}/oauth2")
                with pytest.raises(twitch.TwitchError, match="HTTP 401"):
                    await no_refresh.validate(session)
            stop = asyncio.Event()
            checker = asyncio.ensure_future(twitch.keep_valid(dead, stop, every_s=0.05))
            await asyncio.sleep(0.2)
            stop.set()
            await asyncio.wait_for(checker, 2)  # failures are logged, not raised
        finally:
            await runner.cleanup()
            await dead_runner.cleanup()

    asyncio.run(scenario())
    assert "client_secret" not in seen["refresh_forms"][0]


def test_twitch_tokens_from_the_environment_and_token_file(tmp_path, monkeypatch):
    for name in ("TWITCH_REFRESH_TOKEN", "TWITCH_CLIENT_SECRET", "TWITCH_TOKEN_FILE"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("TWITCH_CLIENT_ID", "cid")
    monkeypatch.setenv("TWITCH_USER_TOKEN", "tok")
    plain = twitch.tokens_from_env()
    assert (plain.access_token, plain.can_refresh, plain.token_file) == ("tok", False, None)
    token_file = tmp_path / "tokens.json"
    monkeypatch.setenv("TWITCH_REFRESH_TOKEN", "r1")
    monkeypatch.setenv("TWITCH_CLIENT_SECRET", "secret")
    monkeypatch.setenv("TWITCH_TOKEN_FILE", str(token_file))
    first = twitch.tokens_from_env()
    assert (first.access_token, first.refresh_token, first.client_secret) == ("tok", "r1", "secret")
    token_file.write_text(json.dumps({"access_token": "newer", "refresh_token": "r9"}))
    later = twitch.tokens_from_env()
    assert (later.access_token, later.refresh_token) == ("newer", "r9")


def _chat_notification(mid: str, broadcaster: str, chatter: str, text: str) -> dict:
    return {"metadata": {"message_id": f"n-{mid}", "message_type": "notification",
                         "message_timestamp": "2026-01-01T00:00:01.000Z",
                         "subscription_type": "channel.chat.message", "subscription_version": "1"},
            "payload": {"subscription": {"type": "channel.chat.message"},
                        "event": {"broadcaster_user_id": broadcaster, "chatter_user_id": chatter,
                                  "chatter_user_login": chatter, "message_id": mid, "message": {"text": text}}}}


def test_chat_hub_carries_several_channels_on_one_connection(tmp_path):
    """Two recordings share one EventSub connection; each gets only its own channel's
    chat, and a channel nobody records is dropped."""
    import threading
    import time

    subscribed: list[tuple[str, str]] = []
    connections = []
    ready = threading.Event()
    state = {}

    async def eventsub(request):
        ws = web.WebSocketResponse()
        await ws.prepare(request)
        connections.append(ws)
        await ws.send_json({"metadata": {"message_id": "w", "message_type": "session_welcome",
                                         "message_timestamp": "2026-01-01T00:00:00.000Z"},
                            "payload": {"session": {"id": "s-1", "status": "connected"}}})
        while len(subscribed) < 2:
            await asyncio.sleep(0.02)
        for note in (_chat_notification("m1", "111", "alice", "first channel"),
                     _chat_notification("m2", "222", "bob", "second channel"),
                     _chat_notification("m3", "333", "carol", "nobody records this"),
                     _chat_notification("m1", "111", "alice", "first channel")):  # repeated
            await ws.send_json(note)
        async for _ in ws:
            pass
        return ws

    def serve():
        loop = asyncio.new_event_loop()
        state["loop"] = loop
        app = web.Application()
        app.router.add_get("/eventsub", eventsub)
        runner, root = loop.run_until_complete(_start(app))
        state["url"] = root.replace("http://", "ws://") + "/eventsub"
        ready.set()
        loop.run_forever()
        loop.run_until_complete(runner.cleanup())
        loop.close()

    server = threading.Thread(target=serve, daemon=True)
    server.start()
    assert ready.wait(5)

    def fake_subscribe(broadcaster):
        async def subscribe(session_id):
            subscribed.append((session_id, broadcaster))
            return broadcaster
        return subscribe

    hub = chat.ChatHub(state["url"]).start()
    try:
        (tmp_path / "a").mkdir()
        (tmp_path / "b").mkdir()
        a = hub.add(tmp_path / "a" / "chat_capture.jsonl", chat.keep_login, fake_subscribe("111"))
        b = hub.add(tmp_path / "b" / "chat_capture.jsonl", chat.keep_login, fake_subscribe("222"))
        deadline = time.monotonic() + 5
        while (a.count, b.count, hub.chat.unrouted) != (1, 1, 1) and time.monotonic() < deadline:
            time.sleep(0.02)
        hub.remove(a)
        hub.remove(b)
    finally:
        hub.stop()
        state["loop"].call_soon_threadsafe(state["loop"].stop)
        server.join(5)
    assert subscribed == [("s-1", "111"), ("s-1", "222")] and len(connections) == 1
    a_lines = canonical.read_jsonl(tmp_path / "a" / "chat_capture.jsonl")
    b_lines = canonical.read_jsonl(tmp_path / "b" / "chat_capture.jsonl")
    assert [(r["user_key"], r["text"]) for r in a_lines] == [("alice", "first channel")]
    assert [(r["user_key"], r["text"]) for r in b_lines] == [("bob", "second channel")]
    assert hub.chat.unrouted == 1 and not hub.chat.sinks


def test_many_checks_every_rights_record_first(tmp_path, capsys):
    from livecart.bench.replay.record import many

    led = tmp_path / "rights.jsonl"
    led.write_bytes(canonical.dumps_line({
        "schema_version": 1, "rights_id": "r1", "owner": "x", "granted_by": "x", "document_ref": "DOC-1",
        "allows": "internal_benchmark", "regions": ["IN"], "channels": ["allowed"], "valid_from": "2027-01-01",
        "expires": None, "status": "active"}))

    def entry(i, channel):
        return {"source": f"https://www.twitch.tv/{channel}", "out_dir": str(tmp_path / f"out{i}"),
                "recording_id": f"gear_{i}", "category": "gear", "rights_id": "r1", "channel": channel}

    recs = tmp_path / "recordings.json"
    recs.write_text(json.dumps([entry(1, "allowed"), entry(2, "other")]))
    assert many.main([str(recs), "--ledger", str(led), "--as-of", "2027-06-01"]) == 2
    assert "gear_2" in capsys.readouterr().err
    assert not (tmp_path / "out1").exists() and not (tmp_path / "out2").exists()
    recs.write_text(json.dumps([entry(1, "allowed"), entry(1, "allowed")]))
    with pytest.raises(SystemExit, match="used twice"):
        many.main([str(recs), "--ledger", str(led)])
    recs.write_text(json.dumps([{**entry(1, "allowed"), "platform": "youtube"}]))
    with pytest.raises(SystemExit, match="only Twitch"):
        many.main([str(recs), "--ledger", str(led)])
