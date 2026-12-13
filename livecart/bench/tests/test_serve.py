"""The re-streamer: live playlists on the clock, faults, chat, feed, many streams, and
real clients at 10x."""
import asyncio
import json
import shutil
import time
import urllib.error
import urllib.request
from fractions import Fraction

import aiohttp
import pytest
from aiohttp import web

from livecart.bench.common import canonical, schemas
from livecart.bench.replay.serve import faults
from livecart.bench.replay.serve.probe import run_probe
from livecart.bench.replay.serve.server import Restreamer, ServerThread, StreamSpec
from livecart.bench.replay.serve.stream import LiveStream, iso_ms

SEG = 2000  # the synthetic recording has 2 s segments


def entries_in(playlist: str) -> list[str]:
    return [line for line in playlist.splitlines() if line and not line.startswith("#")]


def tag_value(playlist: str, tag: str) -> str:
    return next(line.split(":", 1)[1] for line in playlist.splitlines() if line.startswith(tag + ":"))


def get(url: str) -> tuple[int, bytes]:
    try:
        with urllib.request.urlopen(url, timeout=10) as resp:
            return resp.status, resp.read()
    except urllib.error.HTTPError as exc:
        return exc.code, b""


# -- playlists as a function of media time ----------------------------------------------

def test_live_window_moves_with_media_time(sports_recording):
    s = LiveStream("a", sports_recording)
    n = len(s.segments)
    assert n == 20
    p = s.playlist(SEG - 1, window=6)
    assert entries_in(p) == [] and "#EXT-X-ENDLIST" not in p
    p = s.playlist(SEG, window=6)
    assert entries_in(p) == ["seg_000000.ts"] and tag_value(p, "#EXT-X-MEDIA-SEQUENCE") == "0"
    p = s.playlist(10 * SEG + 500, window=6)
    assert entries_in(p) == [f"seg_{i:06d}.ts" for i in range(4, 10)]
    assert tag_value(p, "#EXT-X-MEDIA-SEQUENCE") == "4"
    assert tag_value(p, "#EXT-X-TARGETDURATION") == "2"
    assert tag_value(p, "#EXT-X-PROGRAM-DATE-TIME") == iso_ms(4 * SEG)
    p = s.playlist(n * SEG, window=6)
    assert p.endswith("#EXT-X-ENDLIST\n") and len(entries_in(p)) == 6


def test_turbo_shows_everything_at_once(sports_recording):
    s = LiveStream("a", sports_recording)
    p = s.playlist(0, window=6, turbo=True)
    assert len(entries_in(p)) == len(s.segments) and p.endswith("#EXT-X-ENDLIST\n")


def test_scaled_extinf(sports_recording):
    p = LiveStream("a", sports_recording).playlist(5 * SEG, window=6, speed=Fraction(10))
    assert "#EXTINF:0.200," in p and tag_value(p, "#EXT-X-TARGETDURATION") == "1"


def test_offset_shifts_program_date_time(sports_recording):
    s = LiveStream("b", sports_recording, offset_ms=5000)
    assert s.local_ms(5000 + SEG) == SEG
    assert tag_value(s.playlist(SEG, window=6), "#EXT-X-PROGRAM-DATE-TIME") == iso_ms(5000)


SCHEDULE = {"schema_version": 1, "seed": 0, "faults": [
    {"stream": "a", "segment": 3, "kind": "discontinuity"},
    {"stream": "a", "segment": 5, "kind": "ad_break", "length": 2},
    {"stream": "a", "segment": 9, "kind": "late", "delay_ms": 1500},
    {"stream": "a", "segment": 11, "kind": "missing"},
    {"stream": "a", "segment": 13, "kind": "stall", "delay_ms": 3000},
    {"stream": "a", "segment": 15, "kind": "repeat"},
    {"stream": "other", "segment": 2, "kind": "missing"},
]}


def test_faults_shape_the_playlist(sports_recording):
    schemas.validate("fault_schedule", SCHEDULE)
    s = LiveStream("a", sports_recording, schedule=SCHEDULE)
    full = s.playlist(10**9, window=100)
    lines = full.splitlines()

    def before(name):
        return lines[lines.index(name) - 3]  # tag, PDT, EXTINF, name

    assert before("seg_000003.ts") == "#EXT-X-DISCONTINUITY"
    assert before("seg_000005.ts") == "#EXT-X-CUE-OUT:DURATION=4.000"
    assert before("seg_000007.ts") == "#EXT-X-CUE-IN"
    # late: segment 9 is due at 20 s but appears at 21.5 s, and holds back nothing else
    assert "seg_000009.ts" not in entries_in(s.playlist(20_000, window=100))
    assert "seg_000009.ts" in entries_in(s.playlist(21_500, window=100))
    assert "seg_000010.ts" in entries_in(s.playlist(22_000, window=100))
    # missing: listed, served as 404 (checked over HTTP below)
    assert 11 in s.missing and "seg_000011.ts" in entries_in(full)
    # stall: 503 from when segment 13 is due (28 s) for 3 s
    assert not s.stalled(27_999) and s.stalled(28_000) and s.stalled(30_999) and not s.stalled(31_000)
    # repeat: segment 15 twice in a row, under two media sequence numbers
    names = entries_in(full)
    assert names.count("seg_000015.ts") == 2 and len(names) == len(s.segments) + 1
    # the discontinuity sequence counts discontinuities that left the window
    assert tag_value(s.playlist(10 * SEG, window=3), "#EXT-X-DISCONTINUITY-SEQUENCE") == "1"
    assert tag_value(s.playlist(3 * SEG, window=3), "#EXT-X-DISCONTINUITY-SEQUENCE") == "0"


def test_seeded_schedules_repeat_and_validate(tmp_path):
    a = faults.make_schedule(42, {"s1": 300, "s2": 40})
    assert a == faults.make_schedule(42, {"s1": 300, "s2": 40})
    assert a != faults.make_schedule(43, {"s1": 300, "s2": 40})
    for stream in ("s1", "s2"):
        assert {f["kind"] for f in faults.for_stream(a, stream)} == set(faults.KINDS)
    faults.save(tmp_path / "f.json", a)
    assert faults.load(tmp_path / "f.json") == a
    assert (tmp_path / "f.json").read_bytes() == canonical.dumps_line(a)


# -- over HTTP --------------------------------------------------------------------------

def test_http_turbo_serves_segments_and_faults(sports_recording):
    r = Restreamer([StreamSpec("a", sports_recording)], speed="turbo", schedule=SCHEDULE)
    with ServerThread(r) as srv:
        code, body = get(srv.url("a/index.m3u8"))
        assert code == 200 and body.decode().endswith("#EXT-X-ENDLIST\n")
        code, seg = get(srv.url("a/seg_000000.ts"))
        assert code == 200 and seg == (sports_recording / "video" / "seg_000000.ts").read_bytes()
        assert get(srv.url("a/seg_000011.ts"))[0] == 404  # missing fault
        assert get(srv.url("a/seg_000999.ts"))[0] == 404
        assert get(srv.url("a/manifest.json"))[0] == 404  # only segments are served
        assert get(srv.url("nope/index.m3u8"))[0] == 404
        status = json.loads(get(srv.url("status"))[1])
        assert status["streams"]["a"]["ended"] is True


def test_http_live_hides_future_segments(sports_recording):
    r = Restreamer([StreamSpec("a", sports_recording)], speed="10x")
    with ServerThread(r) as srv:
        assert get(srv.url("a/seg_000019.ts"))[0] == 404  # not published yet
        time.sleep(r.clock.wall_seconds_until(SEG) + 0.05)
        assert get(srv.url("a/seg_000000.ts"))[0] == 200


def test_many_streams_on_one_clock(sports_recording):
    specs = [StreamSpec(f"s{i}", sports_recording, offset_ms=i * 10_000) for i in range(4)]
    r = Restreamer(specs, speed="20x")
    with ServerThread(r) as srv:
        assert get(srv.url("s3/index.m3u8"))[0] == 404  # starts 30 s in
        time.sleep(r.clock.wall_seconds_until(31_000) + 0.05)
        status = json.loads(get(srv.url("status"))[1])["streams"]
        counts = [status[f"s{i}"]["available"] for i in range(4)]
        assert counts == sorted(counts, reverse=True) and counts[3] >= 0 and counts[0] > counts[3]
        assert get(srv.url("s3/index.m3u8"))[0] == 200


def test_stall_answers_503(sports_recording):
    r = Restreamer([StreamSpec("a", sports_recording)], speed="20x", schedule=SCHEDULE)
    with ServerThread(r) as srv:
        time.sleep(r.clock.wall_seconds_until(28_500))
        assert get(srv.url("a/index.m3u8"))[0] == 503
        time.sleep(r.clock.wall_seconds_until(31_100))
        assert get(srv.url("a/index.m3u8"))[0] == 200


# -- chat and feed ----------------------------------------------------------------------

async def _read_chat(url: str, count: int) -> list[dict]:
    out = []
    async with aiohttp.ClientSession() as session, session.ws_connect(url) as ws:
        while len(out) < count:
            msg = await asyncio.wait_for(ws.receive(), timeout=20)
            assert msg.type == aiohttp.WSMsgType.TEXT
            data = json.loads(msg.data)
            data["_wall"] = time.monotonic()
            out.append(data)
    return out


def test_chat_arrives_as_eventsub_notifications(sports_recording):
    chat = canonical.read_jsonl(sports_recording / "chat.jsonl")
    r = Restreamer([StreamSpec("a", sports_recording)], speed="turbo")
    with ServerThread(r) as srv:
        msgs = asyncio.run(_read_chat(srv.url("a/eventsub").replace("http", "ws", 1), len(chat) + 1))
    assert msgs[0]["metadata"]["message_type"] == "session_welcome"
    notes = msgs[1:]
    assert all(m["metadata"]["subscription_type"] == "channel.chat.message" for m in notes)
    assert [m["payload"]["event"]["message_id"] for m in notes] == [
        m["msg_id"] for m in sorted(chat, key=lambda m: (m["received_media_ms"], m["msg_id"]))]
    first = notes[0]["payload"]["event"]
    assert first["message"]["text"] == first["message"]["fragments"][0]["text"]


def test_chat_is_released_on_the_clock(sports_recording):
    chat = sorted(canonical.read_jsonl(sports_recording / "chat.jsonl"), key=lambda m: m["received_media_ms"])
    r = Restreamer([StreamSpec("a", sports_recording)], speed="20x")
    with ServerThread(r) as srv:
        start = time.monotonic()
        msgs = asyncio.run(_read_chat(srv.url("a/eventsub").replace("http", "ws", 1), 6))
    for m, src in zip(msgs[1:], chat, strict=False):
        due_wall = src["received_media_ms"] / 20 / 1000
        assert m["_wall"] - start >= due_wall - 0.05, "a message arrived before its time"


def test_feed_is_posted_as_its_time_comes(sports_recording):
    feed = canonical.read_jsonl(sports_recording / "feed.jsonl")

    async def scenario():
        got = []

        async def hook(request):
            got.append((request.headers["X-Livecart-Media-Ms"], await request.json(), time.monotonic()))
            return web.Response(text="ok")

        app = web.Application()
        app.router.add_post("/hook", hook)
        runner = web.AppRunner(app)
        await runner.setup()
        site = web.TCPSite(runner, "127.0.0.1", 0)
        await site.start()
        port = site._server.sockets[0].getsockname()[1]
        r = Restreamer([StreamSpec("a", sports_recording)], speed="20x", feed_url=f"http://127.0.0.1:{port}/hook")
        await r.start()
        started = time.monotonic()
        await asyncio.sleep(r.clock.wall_seconds_until(feed[-1]["media_ms"]) + 0.3)
        await r.stop()
        await runner.cleanup()
        return got, started, r.stats["a"]["feed_posts"]

    got, started, posts = asyncio.run(scenario())
    assert [body for _, body, _ in got] == feed
    assert [p["status"] for p in posts] == [200] * len(feed)
    for (header, _body, wall), msg in zip(got, feed, strict=True):
        assert int(header) == msg["media_ms"]
        assert wall - started >= msg["media_ms"] / 20 / 1000 - 0.05


# -- real clients at 10x ----------------------------------------------------------------

def _keeps_up(result):
    # 40 s of media is only 4 s of wall time at 10x, so a single 0.2 s reload gap moves
    # the measured speed by a few percent; the 99% mark is for the hour-long gate run.
    return (result["client_exit"] == 0 and not result["missing"] and result["max_lag_segments"] <= 3
            and result["achieved_speed"] >= 9.0)


def test_ffmpeg_keeps_up_at_10x_with_scaled_playlists(sports_recording):
    result = run_probe(sports_recording, "10x", "ffmpeg", scale_extinf=True)
    assert _keeps_up(result), result


def test_ffmpeg_falls_behind_at_10x_with_plain_playlists(sports_recording):
    # The finding behind scale_extinf: ffmpeg reloads every target duration (2 s of
    # wall time), while ten segments appear in that time.
    result = run_probe(sports_recording, "10x", "ffmpeg", scale_extinf=False)
    assert result["missing"] or result["max_lag_segments"] > 3, result


@pytest.mark.skipif(shutil.which("streamlink") is None, reason="streamlink is not installed")
def test_streamlink_keeps_up_at_10x_with_scaled_playlists(sports_recording):
    result = run_probe(sports_recording, "10x", "streamlink", scale_extinf=True)
    assert _keeps_up(result), result


def test_ffmpeg_plays_through_faults_at_10x(sports_recording):
    schedule = {"schema_version": 1, "seed": 0, "faults": [
        dict(f, stream="probe") for f in SCHEDULE["faults"]
        if f["stream"] == "a" and f["kind"] in ("discontinuity", "ad_break", "late", "repeat", "missing")]}
    result = run_probe(sports_recording, "10x", "ffmpeg", scale_extinf=True, schedule=schedule)
    assert result["missing"] == [], result  # the missing fault's segment is expected, so not counted
    assert result["fetched"] == 19
