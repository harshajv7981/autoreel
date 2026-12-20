"""Chat-only capture (record/chatonly.py): chat through the API with no video, the
live checks that note each broadcast's start, and the closed loop with the importer:
capture the re-streamer's chat alone, import the source file, get the source back."""
import asyncio
import json

import pytest
from aiohttp import web

from livecart.bench.common import canonical, schemas
from livecart.bench.replay.corpus import ledger as ledger_mod
from livecart.bench.replay.record import chat, chatonly, importfile, loop, many, twitch

from .conftest import needs_ffmpeg
from .test_import import ZERO_MS, _chat_rows, _video


@needs_ffmpeg
def test_chat_only_capture_then_import_gives_the_source_back(sports_recording, tmp_path):
    from livecart.bench.replay.serve.server import Restreamer, ServerThread, StreamSpec

    want = len(canonical.read_jsonl(sports_recording / "chat.jsonl"))
    out = tmp_path / "chat"
    checks = []

    def status():
        """Live until every chat message has arrived, then offline, as Helix would say."""
        path = out / "chat_capture.jsonl"
        n = len(path.read_bytes().splitlines()) if path.exists() else 0
        checks.append(n)
        return {"stream_id": "40792901445", "started_at": "2026-01-01T00:00:01Z"} if n < want else None

    restreamer = Restreamer([StreamSpec("loop", sports_recording, 1000)], speed="turbo")
    with ServerThread(restreamer) as server:
        url = server.url("loop").replace("http://", "ws://") + "/eventsub"
        job = chatonly.ChatOnlyJob(out_dir=out, session_id="sports_chat", category="sports", rights_id="loopback",
                                   channel="loop", platform="file", chat_url=url, chat_user_key=chat.keep_login,
                                   stream_status=status, status_every_s=0.05, until_offline=True,
                                   offline_grace_s=0.2, max_wall_s=60, tick_s=0.02)
        sess, summary = chatonly.record_chat(job, loop.loopback_ledger("loop"), "2026-12-20")
    assert sess["stop_reason"] == "offline", (summary, checks[-5:])
    assert sess["chat"]["messages"] == want and sess["chat"]["skipped"] == 0
    assert [(s["stream_id"], s["started_unix_ms"]) for s in sess["streams"]] == [("40792901445", ZERO_MS)]
    assert json.loads((out / "chat_session.json").read_bytes()) == sess
    assert not any(p.suffix in (".ts", ".m3u8") for p in out.rglob("*"))  # no video was fetched
    stats = restreamer.stats["loop"]
    assert stats["fetches"] == [] and stats["playlist_requests"] == 0 and stats["chat_sent"] == want

    importfile.import_file(_video(sports_recording), tmp_path / "rec", recording_id="sports_0001",
                           category="sports", rights_id="loopback", channel="loop", platform="file",
                           ledger=loop.loopback_ledger("loop"), as_of="2026-12-20", chat_session=out,
                           start="stream-start")
    assert _chat_rows(tmp_path / "rec") == _chat_rows(sports_recording)


def test_stream_log_notes_each_broadcast_and_when_it_ended():
    log = chatonly.StreamLog()
    log.update(None, 1000, 1.0)
    assert log.offline_for(2.0) is None  # never live: nothing has ended
    log.update({"stream_id": "a", "started_at": "2026-01-01T00:00:01Z"}, 2000, 2.0)
    log.update({"stream_id": "a", "started_at": "2026-01-01T00:00:01Z"}, 3000, 3.0)
    log.update(None, 4000, 4.0)
    log.update(None, 5000, 5.0)
    assert log.offline_for(9.0) == 5.0  # since the first offline check
    log.update({"stream_id": "b", "started_at": "2026-01-01T01:00:00Z"}, 6000, 6.0)
    assert log.offline_for(9.0) is None and log.live
    assert log.streams == [
        {"stream_id": "a", "started_unix_ms": ZERO_MS, "first_seen_unix_ms": 2000, "last_seen_unix_ms": 3000},
        {"stream_id": "b", "started_unix_ms": ZERO_MS + 3_599_000, "first_seen_unix_ms": 6000,
         "last_seen_unix_ms": 6000}]


def test_stream_checker_against_a_stand_in_for_helix():
    seen = []

    async def streams(request):
        if request.headers.get("Authorization") != "Bearer tok":
            return web.json_response({"message": "bad auth"}, status=401)
        seen.append(dict(request.query))
        if request.query["user_login"] == "onair":
            return web.json_response({"data": [{"id": "40792901445", "user_login": "onair", "type": "live",
                                                "started_at": "2026-12-20T15:00:00Z"}]})
        return web.json_response({"data": []})

    async def scenario():
        app = web.Application()
        app.router.add_get("/helix/streams", streams)
        runner = web.AppRunner(app)
        await runner.setup()
        site = web.TCPSite(runner, "127.0.0.1", 0)
        await site.start()
        base = f"http://127.0.0.1:{site._server.sockets[0].getsockname()[1]}/helix"
        try:
            live = await twitch.stream_checker("onair", twitch.Tokens("cid", "tok"), base)()
            off = await twitch.stream_checker("quiet", twitch.Tokens("cid", "tok"), base)()
            with pytest.raises(twitch.TwitchError, match="HTTP 401"):
                await twitch.stream_checker("onair", twitch.Tokens("cid", "wrong"), base)()
        finally:
            await runner.cleanup()
        return live, off

    live, off = asyncio.run(scenario())
    assert live == {"stream_id": "40792901445", "started_at": "2026-12-20T15:00:00Z"} and off is None
    assert seen[0] == {"user_login": "onair", "type": "live"}


def test_chat_only_refuses_before_touching_the_network(tmp_path):
    rec = {"schema_version": 1, "rights_id": "r1", "owner": "x", "granted_by": "x", "document_ref": "DOC-1",
           "allows": "internal_benchmark", "regions": ["IN"], "channels": ["allowed"], "valid_from": "2026-01-01",
           "expires": None, "status": "active"}
    led = ledger_mod.Ledger({"r1": rec}, "0" * 64)
    called = []
    job = chatonly.ChatOnlyJob(out_dir=tmp_path / "out", session_id="s", category="gear", rights_id="r1",
                               channel="other", chat_url="ws://192.0.2.1/never",
                               stream_status=lambda: called.append(1))
    with pytest.raises(ledger_mod.RightsError, match="doesn't cover channel"):
        chatonly.record_chat(job, led, "2026-12-20")
    assert called == [] and not (tmp_path / "out").exists()


def test_chat_only_cli_guards(tmp_path, capsys):
    led = tmp_path / "rights.jsonl"
    led.write_bytes(canonical.dumps_line({
        "schema_version": 1, "rights_id": "r1", "owner": "x", "granted_by": "x", "document_ref": "DOC-1",
        "allows": "internal_benchmark", "regions": ["IN"], "channels": ["allowed"], "valid_from": "2026-01-01",
        "expires": None, "status": "revoked"}))
    base = [str(tmp_path / "out"), "--session-id", "s", "--category", "gear", "--rights-id", "r1",
            "--ledger", str(led), "--channel", "allowed", "--as-of", "2026-12-20"]
    assert chatonly.main(base) == 2
    assert "r1 is revoked" in capsys.readouterr().err
    led.write_bytes(led.read_bytes().replace(b'"revoked"', b'"active"'))
    with pytest.raises(SystemExit, match="loopback"):
        chatonly.main(base + ["--chat", "wss://example.com/ws"])
    with pytest.raises(SystemExit, match="needs --chat twitch"):
        chatonly.main(base + ["--chat", "ws://127.0.0.1:9/x", "--until-offline"])
    with pytest.raises(SystemExit, match="loopback"):
        chatonly.main(base + ["--keep-user-keys"])
    assert not (tmp_path / "out").exists()


def test_many_takes_chat_only_recordings(tmp_path, capsys):
    led = tmp_path / "rights.jsonl"
    led.write_bytes(canonical.dumps_line({
        "schema_version": 1, "rights_id": "r1", "owner": "x", "granted_by": "x", "document_ref": "DOC-1",
        "allows": "internal_benchmark", "regions": ["IN"], "channels": ["allowed"], "valid_from": "2026-01-01",
        "expires": None, "status": "active"}))
    chat_only = {"chat_only": True, "out_dir": str(tmp_path / "c1"), "recording_id": "gear_0001_chat",
                 "category": "gear", "rights_id": "r1", "channel": "allowed", "until_offline": True}
    full = {"source": "https://www.twitch.tv/allowed", "out_dir": str(tmp_path / "v1"), "recording_id": "gear_0002",
            "category": "gear", "rights_id": "r1", "channel": "allowed"}
    recs = tmp_path / "recordings.json"
    recs.write_text(json.dumps([chat_only, full]))
    assert [e["recording_id"] for e in many.load(recs)] == ["gear_0001_chat", "gear_0002"]
    recs.write_text(json.dumps([{**chat_only, "source": "https://www.twitch.tv/allowed"}]))
    with pytest.raises(SystemExit, match="unknown"):
        many.load(recs)
    recs.write_text(json.dumps([chat_only]))
    with pytest.raises(SystemExit, match="--no-chat"):
        many.main([str(recs), "--ledger", str(led), "--no-chat"])
    recs.write_text(json.dumps([{**chat_only, "channel": "other"}]))
    assert many.main([str(recs), "--ledger", str(led), "--as-of", "2026-12-20"]) == 2
    assert "gear_0001_chat" in capsys.readouterr().err and not (tmp_path / "c1").exists()


def test_session_schema_matches_what_the_recorder_writes():
    sample = json.loads((schemas.SCHEMA_DIR / "chat_session.schema.json").read_text())
    assert sample["properties"]["chat"]["properties"]["file"]["const"] == chatonly.CHAT_FILE
