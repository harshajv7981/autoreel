"""Speech captions for narrated footage: hear what the film says (whisper.cpp, runs locally),
move the cut to whole sentences, and caption what is said.

Old narration gets misheard, and names worst of all, so doubtful words are listed for the reviewer.
"""
import json
import re
import shutil
import tempfile
from pathlib import Path
from typing import NamedTuple

from .copywriter import _stopwords
from .ff import has_audio, run

MIN_WPM = 60          # fewer words than this is music, crowd noise or a stray shout
MIN_CONFIDENCE = 0.6
UNSURE = 0.5
MAX_LINE = 34
RUSHED = 0.12         # seconds a word; nobody talks faster than this for several words
ABBREVIATION = re.compile(r"^(mr|mrs|ms|dr|st|gen|col|lt|capt|sgt|sen|gov|rev|prof|jr|sr|vs|no|([a-z]\.)*[a-z])\.$", re.I)


class Word(NamedTuple):
    text: str
    start: float      # seconds into the film
    end: float
    p: float          # Whisper's confidence in the least certain part of the word


def problem(cfg) -> str | None:
    """Why speech captions can't run, or None."""
    if not shutil.which("whisper-cli"):
        return "whisper-cli is not installed (brew install whisper-cpp)"
    model = (cfg.get("speech") or {}).get("model")
    if not model or not Path(model).exists():
        return f"no speech model at {model} (see README, Speech captions)"
    return None


def transcribe(video: Path, cfg) -> list[Word]:
    if not has_audio(video):
        return []
    with tempfile.TemporaryDirectory() as tmp:
        wav, out = Path(tmp) / "a.wav", Path(tmp) / "a"
        run(["ffmpeg", "-v", "error", "-i", video, "-vn", "-ac", "1", "-ar", "16000", wav])
        run(["whisper-cli", "-m", cfg.speech.model, "-f", wav, "-ojf", "-of", out, "-np"], capture_bytes=True)
        # a character split over two tokens is not valid UTF-8 on its own
        return parse(json.loads(out.with_suffix(".json").read_text(encoding="utf-8", errors="replace")))


def words_in(video: Path, cfg) -> list[Word]:
    """Every word heard in the film, kept next to it so a film is only transcribed once per model."""
    saved = video.with_name(f"{video.stem}.{Path(cfg.speech.model).stem}.words.json")
    if saved.exists():
        return [Word(*w) for w in json.loads(saved.read_text(encoding="utf-8"))]
    words = transcribe(video, cfg)
    tmp = saved.with_suffix(".part")
    tmp.write_text(json.dumps(words), encoding="utf-8")
    tmp.rename(saved)
    return words


def parse(data: dict) -> list[Word]:
    words = []
    for seg in data.get("transcription", []):
        merged = []
        for t in seg.get("tokens", []):
            text = t["text"]
            if text.startswith("[_"):
                continue
            a, b = t["offsets"]["from"] / 1000, t["offsets"]["to"] / 1000
            p = t["p"] if any(c.isalnum() for c in text) else 1.0
            if merged and not text.startswith(" "):
                w = merged[-1]
                merged[-1] = Word(w.text + text, w.start, b, min(w.p, p))
            else:
                merged.append(Word(text.strip(), a, b, p))
        note = False                                     # inside "(light music)" or "[MUSIC]"
        for w in merged:
            note = note or w.text[:1] in ("(", "[")
            if not note and any(c.isalnum() for c in w.text):
                words.append(w)
            if w.text.rstrip(".,")[-1:] in (")", "]"):
                note = False
    # Whisper sometimes squeezes words into an instant and gives their time to the next one: share it out evenly
    i = 0
    while i < len(words):
        j = i
        while (j < len(words) - 1 and not _ends_sentence(words[j])
               and words[j].end - words[i].start < RUSHED * (j - i + 1)):
            j += 1
        a, step = words[i].start, (words[j].end - words[i].start) / (j - i + 1)
        if j > i:
            for k in range(i, j + 1):
                words[k] = words[k]._replace(start=a + (k - i) * step, end=a + (k - i + 1) * step)
        i = j + 1
    return words


def _ends_sentence(word: Word) -> bool:
    text = word.text.rstrip("\"'”’")
    return text[-1:] in (".", "?", "!") and not ABBREVIATION.match(text)


def sentences(words: list[Word]) -> list[list[Word]]:
    out, cur = [], []
    for w in words:
        cur.append(w)
        if _ends_sentence(w):
            out.append(cur)
            cur = []
    return out + ([cur] if cur else [])


def _bare(text: str) -> str:
    return re.sub(r"['’]s?$", "", re.sub(r"^\W+|\W+$", "", text.lower()))


def has_blocked(words: list[Word], blocked) -> bool:
    blocked = {b.lower() for b in blocked}
    return any(_bare(w.text) in blocked for w in words)


def fit(words: list[Word], start: float, end: float, lo: float, hi: float,
        avoid=()) -> tuple[float, float, list[Word]] | None:
    """The run of whole sentences that best matches the moment, as (start, end, words); None if there isn't one."""
    sents = sentences(words)
    best, best_match = None, 0.0
    for i in range(len(sents)):
        for j in range(i, len(sents)):
            if not _ends_sentence(sents[j][-1]):
                break
            run_ = [w for s in sents[i:j + 1] for w in s]
            a = max(sents[i - 1][-1].end if i else 0.0, run_[0].start - 0.15, 0.0)
            b = run_[-1].end + 0.3
            if j + 1 < len(sents):
                b = max(run_[-1].end, min(b, sents[j + 1][0].start))
            length = b - a
            if length > hi:
                break
            overlap = min(b, end) - max(a, start)
            if (length < lo or overlap < 0.5 * min(length, end - start)
                    or len(run_) / length * 60 < MIN_WPM
                    or sum(w.p for w in run_) / len(run_) < MIN_CONFIDENCE
                    or any(a < y and b > x for x, y in avoid)):
                continue
            # shared time over total time; lead-in counts twice, because a Short must open on the moment
            match = overlap / (max(b, end) - min(a, start) + max(0.0, start - a))
            if match > best_match:
                best, best_match = (round(a, 2), round(b, 2), run_), match
    return best


def _wrap(sentence: list[Word], width: int) -> list[list[Word]]:
    groups: list[list[Word]] = []
    for w in sentence:
        g = groups[-1] if groups else None
        if g is None or w.start - g[-1].end > 0.8 or len(" ".join(x.text for x in g)) + 1 + len(w.text) > width:
            groups.append([w])
        else:
            g.append(w)
    return groups


def lines(words: list[Word], clip_start: float, length: float) -> list[tuple[float, float, str]]:
    """Caption lines as (start, end, text) in seconds from the start of the clip."""
    groups = []
    for sentence in sentences(words):
        width = MAX_LINE                 # narrow it while the line count holds, so no last word is left alone
        while width > 1 and len(_wrap(sentence, width - 1)) == len(_wrap(sentence, MAX_LINE)):
            width -= 1
        groups += _wrap(sentence, width)
    out = []
    for i, g in enumerate(groups):
        nxt = groups[i + 1][0].start if i + 1 < len(groups) else clip_start + length
        out.append((g[0].start - clip_start, min(nxt, g[-1].end + 0.4, clip_start + length) - clip_start,
                    " ".join(w.text for w in g)))
    return out


def to_check(words: list[Word], facts: str) -> list[str]:
    """Words a person should listen for: Whisper was unsure, or it's a name the source never mentions."""
    known, out = facts.lower(), []
    for i, w in enumerate(words):
        bare = re.sub(r"^\W+|\W+$", "", w.text)
        if _bare(bare) in _stopwords():
            continue
        mid_sentence = i > 0 and not _ends_sentence(words[i - 1])
        if w.p < UNSURE or (mid_sentence and bare[:1].isupper() and _bare(bare) not in known):
            out.append(bare)
    return list(dict.fromkeys(out))
