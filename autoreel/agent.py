"""The agent loop.

For each channel it keeps a buffer of finished Shorts ahead of the posting schedule:
  (trends ->) discover -> licence check -> download -> find moments -> judge (vision model)
  -> write copy: hook + fact beats (draft, lint, retry) -> compose -> review queue -> scheduled upload.

Decisions an LLM is good at (which trend has real archival footage behind it, is this moment
worth posting, how would a person caption it) go to the model. Everything that must be reliable
(licences, facts allowed in captions, timing, files, uploads) is plain code.
"""
import hashlib
import json
import random
from pathlib import Path

from . import copywriter, log, sources, speech, trends, variety, visuals
from .compose import compose, pick_music, style_for
from .db import DB
from .ff import grab_frames
from .finder import find_moments
from .llm import make_llm, parse_json
from .review import notify_new_clip
from .sources.base import Policy

JUDGE_PROMPT = """You are screening clips for a YouTube Shorts channel. Channel voice: {voice}
These {n} frames are from one {length:.0f}-second clip of "{title}" ({year}), in order.
{topic}
Return JSON:
"what_happens": one plain factual sentence describing the action you can see (no guessing names),
"score": 0-10, how likely a viewer is to watch to the end (clear action, a gag, a reveal, motion){fit},
"keep": true or false,
"reason": short reason.

{hint}
Set keep=false if the frames are mostly a title card or text, blank or dark, show a TV-channel logo or
watermark, show real injury or cruelty, or show nothing happening."""


def seed_for(*parts) -> int:
    return int(hashlib.sha1("|".join(map(str, parts)).encode()).hexdigest()[:8], 16)


class Agent:
    def __init__(self, cfg, db: DB | None = None):
        self.cfg = cfg
        self.db = db or DB(cfg.paths.state_db)
        self.llm = make_llm(cfg.llm)
        self.policy = Policy(cfg)
        self.downloads = cfg.paths.data / "downloads"
        self.work = cfg.paths.data / "work"
        self.renders = cfg.paths.data / "renders"
        self.scenes = visuals.Scenes(cfg, self.llm, self.db)

    # ------------------------------------------------------------ judging
    def judge(self, video: Path, start: float, end: float, item, voice: str, topic=None, hint: str = "") -> dict:
        motion_only = {"what_happens": "", "score": None, "keep": True, "reason": "motion score only"}
        if not self.llm.available():
            return motion_only
        L = end - start
        frames = grab_frames(video, [start + L * f for f in (0.12, 0.38, 0.62, 0.88)],
                             self.work / f"frames_{seed_for(item.source_id, start)}")
        topic_line = f"The Short is about today's topic: {topic.title}. Angle: {topic.angle}\n" if topic else ""
        fit = " and how well it fits the topic" if topic else ""
        raw = self.llm.vision(JUDGE_PROMPT.format(voice=voice, n=len(frames), length=L, title=item.title,
                                                  year=item.year or "unknown", topic=topic_line, fit=fit,
                                                  hint=hint),
                              frames, as_json=True)
        verdict = parse_json(raw)
        if not verdict:
            return motion_only
        verdict["keep"] = bool(verdict.get("keep", True)) and float(verdict.get("score") or 0) >= 5
        return verdict

    def _audio(self, item) -> tuple[bool, Path | None, int]:
        """(use original audio, music track, seed salt) following compose.audio."""
        mode = self.cfg.compose.get("audio", "original")
        if mode == "original":
            silent_era = item.year and item.year < self.cfg.compose.get("mute_before_year", 1928)
            # A pre-talkie film's soundtrack was added decades later and is usually copyrighted.
            return (not silent_era), None, 0
        return False, None, 1 if mode == "none" else 2

    def listen(self, ch, item, video: Path) -> list | None:
        """Words spoken in the film ([] when not captioning speech), or None if it must not be used.

        One blocked word rules out the whole film: Whisper mishears the next one ("Jeff" for a slur)."""
        if not ch.get("speech_captions") or not self._audio(item)[0]:
            return []
        words = speech.words_in(video, self.cfg)
        if speech.has_blocked(words, self.cfg.speech.get("blocked_words") or []):
            log.info("skip %s: blocked word in the narration", item.source_id)
            return None
        return words

    # ------------------------------------------------------------ one source -> clips
    def clips_from_source(self, ch, item, source_row: int, video: Path, want: int, topic=None) -> int:
        lo, hi = ch.clip_seconds
        existing = self.db.clips_from_source(source_row)
        room = self.cfg.policy.max_clips_per_source - len(existing)
        if room <= 0:
            return 0
        words = self.listen(ch, item, video)
        if words is None:
            return 0
        made = 0
        for m in find_moments(video, lo, hi, top_k=self.cfg.finder.candidates_per_source,
                              fps=self.cfg.finder.analysis_fps, skip_edges=self.cfg.finder.skip_edges):
            if made >= min(want, room):
                break
            used = self.db.used_spans(source_row)
            if any(m.start < b and m.end > a for a, b in used):
                continue
            spoken = speech.fit(words, m.start, m.end, lo * 0.85, hi, avoid=used) if words else None
            if spoken:
                m.start, m.end, said = spoken
            verdict = self.judge(video, m.start, m.end, item, ch.voice, topic, ch.get("judge_hint") or "")
            if not verdict["keep"]:
                log.info("judge rejected %.0f-%.0fs: %s", m.start, m.end, verdict.get("reason"))
                continue
            seed = seed_for(ch.name, item.source_id, m.start)
            heard = said if spoken else [w for w in words if w.start >= m.start and w.end <= m.end]
            copy = copywriter.write(self.llm, item, verdict, ch.voice, seed, topic=topic,
                                    heard=heard if len(heard) >= 8 else [])      # fewer words tell no story
            if spoken and not item.year and getattr(topic, "kind", "") == "sport" and \
                    copywriter.era_cue_missing({**copy, "beats": []}):
                spoken = None                    # only the written captions say how old this footage is
            recent = variety.recent_meta(self.db, ch.name)
            copy, similar = variety.fresh_title(copy, [r.get("title", "") for r in recent])
            layouts, frames = self.cfg.compose.get("layouts"), self.cfg.compose.get("frames")
            look = variety.look_seed(seed, lambda s: style_for(s, layouts, frames)["layout"],
                                     [(r.get("style") or {}).get("layout") for r in recent])
            style = style_for(look, layouts, frames)
            original, _, salt = self._audio(item)
            music = pick_music(self.cfg.paths.music, random.Random(seed)) if salt == 2 else None
            music_credit = self._music_credit(music)
            credit = f"{item.title[:48]}{f' ({item.year})' if item.year else ''} · {self._short_licence(item)}"
            label = f"{(topic.title if topic else 'From the archive')[:30]}" + (f" · {item.year}" if item.year else "")
            out_dir = self.renders / ch.name
            out_dir.mkdir(parents=True, exist_ok=True)
            out = out_dir / f"{seed:08x}.mp4"
            scene = None
            if self.scenes.roll(ch, "shorts_share", seed):
                sec = self.scenes.intro_seconds(ch, seed)
                if (m.end - m.start) + sec <= self.cfg.shorts.get("max_seconds", 58):
                    lines = [str(item.year) if item.year else "", copy["hook_line1"], copy["hook_line2"]]
                    if topic is not None:
                        lines.append(topic.title[:28])
                    facts = f"{item.title} {item.year or ''} {item.text or ''} {' '.join(copy.get('beats') or [])}"
                    scene = self.scenes.make(ch, "opener", lines, facts, seed, out_dir / f"{seed:08x}.scene.mp4", sec)
            body = out.with_name(out.stem + ".body.mp4") if scene else out
            compose(video, m.start, m.end, copy, credit, body, self.cfg, look, music,
                    original_audio=original, label=label, year=item.year,
                    speech=speech.lines(said, m.start, m.end - m.start) if spoken else None)
            if scene:
                visuals.prepend(scene.path, body, out, self.cfg, mute_scene=not original and not music)
                body.unlink(missing_ok=True)
                scene.path.unlink(missing_ok=True)
            ai_media = scene.ai_media if scene else visuals.NONE
            meta = {
                "title": copy["title"], "hook": [copy["hook_line1"], copy["hook_line2"]],
                "keyword": copy.get("keyword"), "beats": copy.get("beats", []), "copy_source": copy.get("source"),
                "packaging_score": copy.get("score"), "alternates": copy.get("alternates", []),
                "description": visuals.add_note(
                    copywriter.description(copy, item, music_credit, list(ch.tags), topic.url if topic else None),
                    ai_media, visuals.settings(self.cfg, ch).get("describe", True)),
                "ai_media": ai_media, "scenes": [scene.look] if scene else [],
                "style": {"layout": style["layout"], "frame": style["frame"], "accent": style["accent"]},
                "variety_note": similar,
                "tags": list(ch.tags) + ([topic.title] if topic else []), "music": str(music) if music else None,
                "audio": "original" if original else ("music" if music else "none"),
                "source_title": item.title, "source_url": item.page_url, "licence": item.licence,
                "topic": topic.to_json() if topic else None, "moment": m.features,
            }
            if spoken:
                meta["speech"] = " ".join(w.text for w in said)
                meta["speech_check"] = speech.to_check(
                    said, f"{item.title} {item.text} {topic.title + ' ' + topic.facts if topic else ''}")
            status = "review" if self.cfg.review.require_approval else "approved"
            clip_id = self.db.add_clip(ch.name, source_row, m.start, m.end, m.score, verdict, out, meta, status)
            existing = self.db.clips_from_source(source_row)
            made += 1
            log.info("clip #%d ready for %s: %r", clip_id, ch.name, copy["title"])
            if status == "review":
                notify_new_clip(self.cfg, self.db.clip(clip_id))
        return made

    @staticmethod
    def _short_licence(item) -> str:
        return {"internet_archive": "Public domain", "nasa": "Footage: NASA"}.get(item.source, item.licence[:40])

    @staticmethod
    def _music_credit(music: Path | None) -> str | None:
        if not music:
            return None
        side = music.with_suffix(".txt")
        return side.read_text().strip() if side.exists() else music.stem.replace("_", " ")

    # ------------------------------------------------------------ one candidate item
    def process_item(self, ch, item, want: int, topic=None) -> int:
        row = self.db.get_source(item.source, item.source_id)
        if row and row["status"] in ("rejected", "failed", "exhausted"):
            return 0
        ok, reason = self.policy.check(item)
        if not ok:
            self.db.upsert_source(item, "rejected", reason)
            log.info("skip %s: %s", item.source_id, reason)
            return 0
        try:
            path = sources.fetch(item, self.downloads)
        except Exception as e:  # noqa: BLE001
            self.db.upsert_source(item, "failed", f"download: {e}")
            log.warning("download failed %s: %s", item.source_id, e)
            return 0
        sid = self.db.upsert_source(item, "ok", reason, str(path))
        try:
            got = self.clips_from_source(ch, item, sid, path, want, topic)
        except Exception as e:  # noqa: BLE001
            log.exception("processing failed for %s", item.source_id)
            self.db.upsert_source(item, "failed", f"processing: {e}")
            return 0
        if got == 0 and not topic:
            self.db.upsert_source(item, "exhausted", "no more usable moments")
        return got

    def _spec_items(self, spec, pages=(1, 2, 3)):
        for page in pages:
            try:
                items = list(sources.discover(spec, page))
            except Exception as e:  # noqa: BLE001
                log.warning("source %s unavailable: %s", spec.get("type"), e)
                return
            if not items:
                return
            yield from items

    # ------------------------------------------------------------ one channel
    def fill_channel(self, ch) -> int:
        need = ch.buffer - self.db.pipeline_count(ch.name)
        if need <= 0:
            log.info("%s: buffer full", ch.name)
            return 0
        if ch.get("speech_captions") and (why := speech.problem(self.cfg)):
            log.error("%s: skipped, speech captions are on but %s", ch.name, why)
            return 0
        log.info("%s: making %d new Short(s)", ch.name, need)
        rk = ch.get("ranking") or {}
        n_rank = round(need * float(rk.get("share", 0.34))) if rk.get("enabled") else 0
        made = 0
        if n_rank and self.db.usable_sources():         # footage already on disk: rankings first
            from . import ranking
            made += ranking.make(self, ch, n_rank)
        stats = [s for s in ch.sources if s["type"] == "stats"]
        for spec in ch.sources:
            if made >= need:
                break
            if spec["type"] == "trends":
                made += self._fill_from_trends(ch, spec, need - made)
                continue
            if spec["type"] == "stats":
                from .stats import maker
                while stats and made < need:            # one each in turn, the sport made longest ago first
                    recent = [m.get("tags", []) for m in variety.recent_meta(self.db, ch.name)]
                    turn = max(stats, key=lambda s: next((i for i, tags in enumerate(recent)
                                                          if f"{s['sport']} stats" in tags), len(recent)))
                    if maker.make(self, ch, turn, 1):
                        made += 1
                    else:
                        stats.remove(turn)              # no unused charts: the others fill the gap
                continue
            for item in self._spec_items(spec):
                if made >= need:
                    break
                made += self.process_item(ch, item, need - made)
        return made

    def _fill_from_trends(self, ch, spec, need: int) -> int:
        topics = trends.todays_topics(self.cfg, self.llm, self.cfg.paths.data, self.policy.cutoff,
                                      max_topics=self.cfg.trends.max_topics,
                                      allow_sports=bool(spec.get("allow_sports")),
                                      sports_only=bool(spec.get("sports_only")))
        made = 0
        per_topic = max(1, int(spec.get("per_topic", 1)))
        for topic in topics:
            if made >= need:
                break
            got = 0
            for archive in spec.get("archives", ["internet_archive", "nasa"]):
                q = topic.queries.get(archive)
                if not q or got >= per_topic:
                    continue
                for item in self._spec_items({"type": archive, "query": q, "rows": 12}, pages=(1,)):
                    if got >= per_topic or made + got >= need:
                        break
                    if not trends.relevant(item, q):
                        continue
                    got += self.process_item(ch, item, min(per_topic - got, need - made - got), topic)
            if got:
                log.info("trend %r -> %d Short(s)", topic.title, got)
            made += got
        return made

    def fill_all(self) -> dict:
        return {ch.name: self.fill_channel(ch) for ch in self.cfg.channels if ch.get("enabled", True)}


def describe_clip(row) -> str:
    meta = json.loads(row["meta"])
    kind = row["kind"] if "kind" in row.keys() else "short"
    span = (f"{row['start']:.0f}-{row['end']:.0f}s" if kind == "short"
            else f"{len(meta.get('parts', []))} parts, {meta.get('duration', 0) / 60:.1f} min")
    topic = f"\n   trend: {meta['topic']['title']}" if meta.get("topic") else ""
    return (f"#{row['id']} [{row['channel']}] {kind} {row['status']}: {meta['title']}\n"
            f"   hook: {' / '.join(meta.get('hook', []))}\n   from: {meta.get('source_title', 'compilation')} "
            f"{span}{topic}\n   file: {row['video']}")
