"""Mixed mode: AI-designed scenes around real footage, declared honestly, varied per video."""
import base64
import io
import json

import yaml
from PIL import Image

from autoreel import variety, visuals
from autoreel.agent import Agent
from autoreel.config import load_config
from autoreel.db import DB
from autoreel.ff import duration, has_audio, probe, video_size
from autoreel.llm import NullLLM
from autoreel.publisher import build_body
from autoreel.visuals import illustration, motion

FACTS = "Heavyweight boxing bout 1935 knockout in the third round"


class SceneLLM:
    def __init__(self, spec):
        self.spec = spec
        self.prompts = []

    def available(self):
        return True

    def text(self, prompt, as_json=False):
        self.prompts.append(prompt)
        return json.dumps(self.spec)


def spec(texts, background="rays"):
    return {"palette": ["#101418", "#22303C", "#FFD60A", "#FFFFFF"], "background": background,
            "camera": "zoom_in", "exit": "wipe", "texts": texts,
            "shapes": [{"shape": "star", "x": 0.2, "y": 0.2, "size": 160, "color": "accent", "anim": "spin"},
                       {"shape": "ring", "x": 0.8, "y": 0.85, "size": 220, "color": "ink", "anim": "draw"},
                       {"shape": "blob", "x": 0.5, "y": 0.5}],                     # unknown -> dropped
            "illustration": "an empty boxing ring under arena lights"}


def test_scene_text_must_be_grounded():
    llm = SceneLLM(spec([{"text": "1935", "anim": "count", "size": 200, "y": 0.4},
                         {"text": "Babe Ruth's 1927 swing", "anim": "rise"},          # not in the facts
                         {"text": "Third round knockout", "anim": "pop", "color": "ink"}]))
    s = motion.design(llm, "opener", ["1935", "Knockout"], FACTS, 1.5, seed=3, recent_bgs=[])
    assert [t["text"] for t in s["texts"]] == ["1935", "Third round knockout"]
    assert len(s["shapes"]) == 2 and s["designer"] == "claude"
    assert "Babe Ruth" not in json.dumps(s)


def test_design_avoids_the_last_two_looks():
    llm = SceneLLM(spec([{"text": "Knockout", "anim": "pop"}], background="rays"))
    s = motion.design(llm, "opener", ["Knockout"], FACTS, 1.5, seed=3, recent_bgs=["rays", "grid"])
    assert s["background"] not in ("rays", "grid")


def test_fallback_scene_renders(tmp_path):
    s = motion.design(NullLLM(), "opener", ["1935", "Knockout", "Heavyweight bout"], FACTS, 1.2, seed=5,
                      recent_bgs=list(motion.BACKGROUNDS[:-1]))
    assert s["designer"] == "template" and s["background"] == motion.BACKGROUNDS[-1]   # least-used look
    out = motion.render(s, tmp_path / "scene.mp4", 1.2, (1080, 1920),
                        ["-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p", "-r", "30",
                         "-c:a", "aac", "-ar", "48000", "-ac", "2"], seed=5)
    assert video_size(out) == (1080, 1920) and has_audio(out)
    assert abs(duration(out) - 1.2) < 0.15


def test_every_look_draws(tmp_path):
    for i, bg in enumerate(motion.BACKGROUNDS):
        s = spec([{"text": "Knockout", "anim": motion.TEXT_ANIMS[i % 5].replace("count", "pop")}], background=bg)
        s = motion.validate(s, ["Knockout"], FACTS, 0.5)
        s["camera"], s["exit"] = motion.CAMERAS[i % 4], motion.EXITS[i % 4]
        frames = list(motion.frames(s, 0.5, 540, 960))
        assert len(frames) == 15 and frames[-1].size == (540, 960)


def test_upload_flag_follows_realism(project):
    cfg = load_config(project / "config.yaml")
    base = {"title": "t", "description": "d", "tags": []}
    assert build_body(cfg, base, None)["status"]["containsSyntheticMedia"] is False
    assert build_body(cfg, {**base, "ai_media": "stylized"}, None)["status"]["containsSyntheticMedia"] is False
    assert build_body(cfg, {**base, "ai_media": "realistic"}, None)["status"]["containsSyntheticMedia"] is True
    assert visuals.strongest("none", "stylized", "realistic", "stylized") == "realistic"


def test_illustration_rules_and_api(tmp_path, monkeypatch):
    pal = ["#101418", "#22303C", "#FFD60A", "#FFFFFF"]
    # people are never drawn photoreal, distress is never requested
    p, ai = illustration.build_prompt("Babe Ruth swinging at Yankee Stadium", pal, FACTS, "realistic", True, 0)
    assert ai == "stylized" and "no recognisable real people" in p
    p, ai = illustration.build_prompt("an empty boxing ring under arena lights", pal, FACTS, "realistic", True, 0)
    assert ai == "realistic" and "photorealistic" in p
    assert illustration.build_prompt("a dog trapped and crying", pal, FACTS, "stylized", True, 0) is None

    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    assert illustration.generate("x", "m", tmp_path) is None              # no key: motion scenes only

    buf = io.BytesIO()
    Image.new("RGB", (90, 160), "#335577").save(buf, "PNG")
    payload = json.dumps({"candidates": [{"content": {"parts": [
        {"text": "here"}, {"inlineData": {"mimeType": "image/png", "data": base64.b64encode(buf.getvalue()).decode()}}]}}]})
    calls = []

    class Resp(io.BytesIO):
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    def fake_urlopen(req, timeout=0):
        calls.append(req)
        assert req.get_header("X-goog-api-key") == "k"
        body = json.loads(req.data)
        assert body["generationConfig"]["responseModalities"] == ["IMAGE"]
        return Resp(payload.encode())

    monkeypatch.setenv("GEMINI_API_KEY", "k")
    monkeypatch.setattr(illustration.urllib.request, "urlopen", fake_urlopen)
    img = illustration.generate("a ring", "gemini-3.1-flash-image", tmp_path)
    assert img.size == (90, 160)
    illustration.generate("a ring", "gemini-3.1-flash-image", tmp_path)   # cached: no second call
    assert len(calls) == 1 and "gemini-3.1-flash-image:generateContent" in calls[0].full_url


def test_variety_checks():
    copy = {"title": "The 1935 knockout nobody saw coming",
            "alternates": [{"title": "The 1935 knockout nobody expected", "hook": "", "score": 1},
                           {"title": "Third round, one punch, lights out", "hook": "", "score": 1}]}
    new, note = variety.fresh_title(copy, ["The 1935 knockout nobody saw coming!", "Something else"])
    assert new["title"] == "Third round, one punch, lights out" and "swapped" in note
    alt = {"title": "Sai Sudharsan leads", "hook": "48.37 average / tops the list", "keyword": "48.37"}
    new, _ = variety.fresh_title({"title": "V Kohli sits fifth", "hook_line1": "9,336 runs", "hook_line2": "only fifth",
                                  "alternates": [alt]}, ["V Kohli sits fifth"])
    assert (new["hook_line1"], new["hook_line2"], new["keyword"]) == ("48.37 average", "tops the list", "48.37")
    same, note = variety.fresh_title(copy, ["A rocket launch in 1969"])
    assert same is copy and note is None
    layouts = ["a", "b", "c", "a", "b"]
    s = variety.look_seed(0, lambda k: layouts[(k // 7919) % 5], ["a", "b"])
    assert layouts[(s // 7919) % 5] not in ("a", "b")


def test_archive_short_opens_with_a_scene(project):
    data = yaml.safe_load((project / "config.yaml").read_text())
    data["visuals"]["shorts_share"] = 1.0
    (project / "config.yaml").write_text(yaml.safe_dump(data, sort_keys=False))
    cfg = load_config(project / "config.yaml")
    db = DB(cfg.paths.state_db)
    assert Agent(cfg, db).fill_channel(cfg.channels[0]) >= 1
    row = db.clips("review")[0]
    meta = json.loads(row["meta"])
    assert meta["ai_media"] == "stylized" and meta["scenes"][0]["kind"] == "opener"
    assert "made with AI tools" in meta["description"] and "footage and numbers are real" in meta["description"]
    assert duration(row["video"]) > (row["end"] - row["start"]) + 1.0          # opener + the real clip
    assert duration(row["video"]) <= 58
    assert not probe(row["video"])["format"].get("tags", {}).get("encoder")
    assert build_body(cfg, meta, None)["status"]["containsSyntheticMedia"] is False
    assert meta["style"]["layout"]


def test_visuals_off_means_no_ai(project):
    data = yaml.safe_load((project / "config.yaml").read_text())
    data["visuals"]["enabled"] = False
    (project / "config.yaml").write_text(yaml.safe_dump(data, sort_keys=False))
    cfg = load_config(project / "config.yaml")
    db = DB(cfg.paths.state_db)
    Agent(cfg, db).fill_channel(cfg.channels[0])
    meta = json.loads(db.clips("review")[0]["meta"])
    assert meta["ai_media"] == "none" and not meta["scenes"] and "AI" not in meta["description"]


def test_ranking_gets_opener_and_reveal(project, film):
    from autoreel import ranking, sources
    from tests.test_ranking import boxing_project
    cfg = boxing_project(project, film)
    ch = cfg.channels[0]
    a = Agent(cfg, DB(cfg.paths.state_db))
    for item in sources.discover(ch.sources[0]):
        a.process_item(ch, item, 1)
    row = a.db.clip(ranking.build(a, ch, ch.ranking.themes[0], seed=21))
    meta = json.loads(row["meta"])
    assert [sc["role"] for sc in meta["scenes"]] == ["intro", "reveal"]
    assert meta["ai_media"] == "stylized"
    items = sum(i["end"] - i["start"] for i in meta["items"])
    assert items + 1.5 < duration(row["video"]) <= 58
    assert has_audio(row["video"])


def test_weekly_longform_uses_motion_cards(project):
    from autoreel.longform import build_weekly
    cfg = load_config(project / "config.yaml")
    db = DB(cfg.paths.state_db)
    a = Agent(cfg, db)
    a.fill_channel(cfg.channels[0])
    for r in db.clips("review"):
        db.set_clip(r["id"], status="approved")
    if len(db.clips("approved")) < cfg.longform.min_parts:
        a.fill_channel(cfg.channels[0])
        for r in db.clips("review"):
            db.set_clip(r["id"], status="approved")
    cid = build_weekly(cfg, db, a.llm, cfg.channels[0], force=True)
    meta = json.loads(db.clip(cid)["meta"])
    assert meta["ai_media"] == "stylized" and len(meta["scenes"]) >= 4      # intro, chapters, outro
    assert video_size(db.clip(cid)["video"]) == (1920, 1080)
