"""Chat surge signal (blueprint 3.3, P1).

The surge score is a Kleinberg two-state burst on messages per second plus a lexicon
rate, z-scored against a rolling baseline. Chat is cut into bins of bin_ms by the time
the message reached the pipeline (received_media_ms), and every decision is made when a
bin closes, from that bin and older ones only, so the signal is causal: it never looks
at chat that hasn't arrived yet.

At each closed bin:
- Burst state. An online Kleinberg automaton with two states: quiet, where messages
  arrive at the baseline rate per bin, and burst, at burst_scale_milli / 1000 times
  that rate. Each bin costs the Poisson negative log likelihood of its count in each
  state, entering the burst state costs gamma_milli / 1000 nats, and the state is the
  end of the cheapest path so far (Viterbi with no look-ahead).
- Rate z. Messages in the last window_ms, against the mean and spread of per-bin
  counts over the baseline (up to baseline_ms of bins just before the window). When
  the newest local_baseline_ms of the baseline ran busier than the whole of it, that
  recent mean is used instead (for the burst state too), so a channel whose chat climbs
  slowly over minutes isn't read as surging.
- Lexicon z. The same for messages that match the category's lexicon or are emote
  spam (one word repeated at least emote_repeat times).
A chatter counts at most once per user_cooldown_ms (0: every message counts), so one
person spamming can't make a surge on their own.

A bin is hot when it is in the burst state or the lexicon z reaches lexicon_z_min_milli
/ 1000 with at least min_lexicon_hits matching messages in the window. A surge starts
at a hot bin whose rate z reaches z_min_milli / 1000, or whose lexicon z made it hot,
and ends once end_quiet_ms of bins in a row are not hot. Nothing fires until the
baseline holds min_baseline_ms of chat history.

Everything is integer arithmetic except ln(burst scale), worked out once and rounded
to micro-nats, so the same chat gives the same surges on every run. The surges go to
surges.jsonl and the counts to summary.json; they don't move any event yet (in the
blueprint a chat burst only pre-warms a page, which is P3). The defaults were chosen on
the chat-only scenarios in replay/synth/chatgen.py (see harness/chatbench.py) and need
tuning on real chat.
"""
from __future__ import annotations

import math
import re
from collections import deque
from collections.abc import Iterable
from dataclasses import dataclass

_TOKEN = re.compile(r"[a-z0-9]+")
_RUN = re.compile(r"([a-z])\1+")


def tokens(text: str) -> list[str]:
    """Lowercase words with apostrophes dropped and repeated letters collapsed, so
    "GOOOAL", "goal!" and "Goal" all read "goal" and "let's go" reads "lets go"."""
    return [_RUN.sub(r"\1", t) for t in _TOKEN.findall(text.lower().replace("'", "").replace("\u2019", ""))]


def _phrase(p: str) -> tuple[str, ...]:
    return tuple(tokens(p))


class Lexicon:
    def __init__(self, phrases: Iterable[str], emote_repeat: int):
        self.phrases = sorted({_phrase(p) for p in phrases if _phrase(p)})
        self.emote_repeat = emote_repeat

    def matches(self, text: str) -> bool:
        toks = tokens(text)
        if not toks:
            return False
        if self.emote_repeat and len(toks) >= self.emote_repeat and len(set(toks)) == 1:
            return True  # emote spam: the same word over and over
        for ph in self.phrases:
            n = len(ph)
            for i in range(len(toks) - n + 1):
                if tuple(toks[i : i + n]) == ph:
                    return True
        return False


@dataclass
class Surge:
    start_ms: int  # close time of the bin that started it
    end_ms: int | None = None  # close time of its first bin that wasn't hot; None if the chat ended mid-surge
    messages: int = 0  # messages in the bins of the surge
    lexicon_hits: int = 0
    peak_rate_z_milli: int = 0
    peak_lexicon_z_milli: int = 0


def _z_milli(r: int, w: int, n: int, s: int, ss: int, floor_milli: int, mean: tuple[int, int] | None = None) -> int:
    """z of a window sum r over w bins against n baseline bins with sum s and sum of
    squares ss, times 1000; the per-bin spread is at least floor_milli / 1000. mean is
    the per-bin mean as (numerator, denominator) when it isn't s / n."""
    num, den = mean or (s, n)
    var = w * (n * ss - s * s) * 1_000_000
    floor = w * n * n * floor_milli * floor_milli
    return (r * den - w * num) * n * 1_000_000 // (den * math.isqrt(max(var, floor, 1)))


class ChatSurge:
    """Feed messages in arrival order with add(); close bins with advance(); surges
    collects what fired."""

    def __init__(self, cfg: dict, category: str):
        self.bin_ms = cfg["bin_ms"]
        self.window = max(1, cfg["window_ms"] // self.bin_ms)
        self.baseline = max(1, cfg["baseline_ms"] // self.bin_ms)
        self.min_baseline = max(1, cfg["min_baseline_ms"] // self.bin_ms)
        self.scale_milli = cfg["burst_scale_milli"]
        self.ln_scale_u = round(math.log(self.scale_milli / 1000) * 1_000_000)
        self.gamma_u = cfg["gamma_milli"] * 1000
        self.min_rate_u = cfg["min_rate_milli_per_s"] * self.bin_ms  # micro-messages per bin
        self.z_min = cfg["z_min_milli"]
        self.lex_z_min = cfg["lexicon_z_min_milli"]
        self.min_lex_hits = cfg["min_lexicon_hits"]
        self.end_quiet = max(1, cfg["end_quiet_ms"] // self.bin_ms)
        self.quiet = 0
        self.floor = cfg["min_spread_milli"]
        self.lex_floor = cfg["min_lexicon_spread_milli"]
        self.local = cfg["local_baseline_ms"] // self.bin_ms
        self.lexicon = Lexicon(cfg["lexicon"].get(category, []), cfg["emote_repeat"])
        self.win: deque = deque()  # (count, lexicon hits) of the last window bins
        self.base: deque = deque()  # and of up to baseline bins before them
        self.recent: deque = deque()  # counts of the newest local bins of base
        self.sums = [0, 0, 0, 0]  # base: count, count squared, hits, hits squared
        self.recent_sum = 0
        self.next_bin = 0  # index of the bin still open
        self.open = [0, 0]
        self.cost = [0, 0]  # cheapest path cost ending quiet / burst, micro-nats
        self.state = 0
        self.surges: list[Surge] = []
        self.active: Surge | None = None
        self.bins_closed = 0
        self.burst_bins = 0
        self.messages = 0
        self.lexicon_hits = 0
        self.cooldown = cfg["user_cooldown_ms"]
        self.last_counted: dict[str, int] = {}
        self.skipped = 0  # messages inside their user's cooldown

    def add(self, received_ms: int, text: str, user: str) -> None:
        self.advance(received_ms)
        k = received_ms // self.bin_ms
        if k < self.next_bin:
            raise ValueError("chat must be fed in arrival order")
        if self.cooldown:
            last = self.last_counted.get(user)
            if last is not None and received_ms - last < self.cooldown:
                self.skipped += 1
                return
            self.last_counted[user] = received_ms
        hit = self.lexicon.matches(text)
        self.open[0] += 1
        self.open[1] += hit
        self.messages += 1
        self.lexicon_hits += hit

    def advance(self, up_to_ms: int) -> None:
        """Close every bin that ends at or before up_to_ms."""
        while (self.next_bin + 1) * self.bin_ms <= up_to_ms:
            self._close()

    def finish(self, end_ms: int) -> list[Surge]:
        self.advance(end_ms)
        return self.surges

    def _close(self) -> None:
        count, hits = self.open
        close_ms = (self.next_bin + 1) * self.bin_ms
        self.win.append((count, hits))
        if len(self.win) > self.window:
            self._to_base(self.win.popleft())
        self.next_bin += 1
        self.open = [0, 0]
        self.bins_closed += 1
        n = len(self.base)
        if n < self.min_baseline:
            return  # warming up: not enough history for a baseline
        s, ss, ls, lss = self.sums
        mean = (s, n)
        if self.local and n > self.local and self.recent_sum * n > s * self.local:
            # a channel that has been climbing: measure the jump from its recent rate
            mean = (self.recent_sum, self.local)
        lam0_u = max(mean[0] * 1_000_000 // mean[1], self.min_rate_u)
        # Kleinberg: cost(burst) - cost(quiet) for this bin, micro-nats
        d = (self.scale_milli - 1000) * lam0_u // 1000 - count * self.ln_scale_u
        c0, c1 = self.cost
        n0 = min(c0, c1)
        n1 = min(c0 + self.gamma_u, c1) + d
        low = min(n0, n1)
        self.cost = [n0 - low, n1 - low]
        self.state = 1 if n1 < n0 else 0
        self.burst_bins += self.state
        win = list(self.win)
        lw = sum(h for _, h in win)
        rz = _z_milli(sum(c for c, _ in win), self.window, n, s, ss, self.floor, mean)
        lz = _z_milli(lw, self.window, n, ls, lss, self.lex_floor)
        lex_hot = lz >= self.lex_z_min and lw >= self.min_lex_hits
        hot = self.state == 1 or lex_hot
        if self.active is not None:
            if hot:
                self.quiet = 0
                self._grow(count, hits, rz, lz)
                return
            self.quiet += 1
            if self.quiet == 1:
                self.active.end_ms = close_ms
            if self.quiet >= self.end_quiet:
                self.active = None
            return
        if (self.state == 1 and rz >= self.z_min) or lex_hot:
            self.active = Surge(close_ms)
            self.quiet = 0
            self.surges.append(self.active)
            # the window that made the z count is part of the surge
            for c, h in win[:-1]:
                self._grow(c, h, 0, 0)
            self._grow(count, hits, rz, lz)

    def _to_base(self, b: tuple[int, int]) -> None:
        c, h = b
        self.base.append(b)
        self.sums[0] += c
        self.sums[1] += c * c
        self.sums[2] += h
        self.sums[3] += h * h
        if self.local:
            self.recent.append(c)
            self.recent_sum += c
            if len(self.recent) > self.local:
                self.recent_sum -= self.recent.popleft()
        if len(self.base) > self.baseline:
            oc, oh = self.base.popleft()
            self.sums[0] -= oc
            self.sums[1] -= oc * oc
            self.sums[2] -= oh
            self.sums[3] -= oh * oh

    def _grow(self, count: int, hits: int, rz: int, lz: int) -> None:
        a = self.active
        a.end_ms = None
        a.messages += count
        a.lexicon_hits += hits
        a.peak_rate_z_milli = max(a.peak_rate_z_milli, rz)
        a.peak_lexicon_z_milli = max(a.peak_lexicon_z_milli, lz)


def run_chat(messages: list[dict], cfg: dict, category: str, end_ms: int) -> ChatSurge:
    """Run a whole recording's chat in arrival order (ties by msg_id)."""
    det = ChatSurge(cfg, category)
    for m in sorted(messages, key=lambda m: (m["received_media_ms"], m["msg_id"])):
        det.add(m["received_media_ms"], m["text"], m["user_key"])
    det.finish(end_ms)
    return det
