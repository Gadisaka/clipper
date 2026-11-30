"""
Chat watcher: reads a live stream's chat (text only, no video) and fires when chat "goes wild".

Each watched stream runs one yt-dlp process that appends the live chat to a JSON-lines file;
a thread tails that file, buckets messages per second by their own timestamps, and every couple
of seconds compares the last 10 seconds against the stream's normal pace over the last 5 minutes.
"""
import collections
import json
import os
import re
import shutil
import signal
import statistics
import subprocess
import threading
import time

import clip

WINDOW = 10            # seconds of chat that make up "right now"
BASELINE = 300         # seconds of chat that make up "normal"
WARMUP = 90            # seconds of chat needed before it can fire (to learn what "normal" is)
MIN_RATE = 0.3         # msgs/s floor for "normal", so a quiet chat doesn't fire on 3 messages
SENSITIVITY = {        # how far above normal counts as wild
    "low": {"ratio": 4.0, "chatters": 12},
    "medium": {"ratio": 3.0, "chatters": 8},
    "high": {"ratio": 2.2, "chatters": 5},
}
HYPE = re.compile(
    r"\b(lol+|lmao+|lmfao+|rofl|ha(ha)+|omg+|wtf|w+|no way|clip( it|ped)?|insane|crazy|bro+|wha+t+|holy)\b"
    r"|💀|😂|🤣|😭|😱|🔥|🤯|😮|‼|!!+|:face-with-tears-of-joy:|:skull:|:fire:|:loudly-crying-face:",
    re.IGNORECASE)


def _walk(o, key):
    if isinstance(o, dict):
        for k, v in o.items():
            if k == key:
                yield v
            else:
                yield from _walk(v, key)
    elif isinstance(o, list):
        for v in o:
            yield from _walk(v, key)


def parse_line(line):
    """yt-dlp live_chat JSON line -> [(timestamp_s, author_id, text)]."""
    try:
        d = json.loads(line)
    except ValueError:
        return []
    out = []
    for kind in ("liveChatTextMessageRenderer", "liveChatPaidMessageRenderer"):
        for r in _walk(d, kind):
            try:
                ts = int(r.get("timestampUsec", 0)) / 1e6
            except ValueError:
                ts = 0
            runs = (r.get("message") or {}).get("runs") or []
            text = "".join(x.get("text") or ((x.get("emoji") or {}).get("shortcuts") or [""])[0] for x in runs)
            out.append((ts or time.time(), r.get("authorExternalChannelId", ""), text))
    return out


class ChatWatcher:
    def __init__(self, key, url, workdir, settings, on_spike, on_change=None):
        self.key, self.url, self.dir = key, url, workdir
        self.settings = settings          # dict, shared with the app: enabled, sensitivity, cooldown
        self.on_spike = on_spike          # called with (watcher, reason) when chat goes wild
        self.on_change = on_change or (lambda: None)
        self.state, self.reason, self.title = "starting", "", None
        self.secs = collections.defaultdict(lambda: [0, set(), 0])  # second -> [msgs, authors, hype]
        self.first_ts = None
        self.latest_ts = 0.0      # newest chat message seen: chat arrives in batches, so "now" is up to here
        self.last_fire = 0.0
        self.events = collections.deque(maxlen=40)
        self.history = collections.deque(maxlen=120)   # (time, msgs/s over WINDOW, normal msgs/s)
        self.now_stats = {}
        self.lock = threading.Lock()
        self.stop_evt = threading.Event()
        self.proc = None
        shutil.rmtree(self.dir, ignore_errors=True)
        os.makedirs(self.dir, exist_ok=True)
        threading.Thread(target=self._run, daemon=True).start()
        threading.Thread(target=self._judge_loop, daemon=True).start()

    # ---------- public ----------

    def stop(self, reason="removed"):
        self.stop_evt.set()
        self._kill()
        self.state, self.reason = "stopped", reason
        shutil.rmtree(self.dir, ignore_errors=True)
        try:
            os.remove(self._cookie_copy())
        except FileNotFoundError:
            pass

    def _cookie_copy(self):
        return os.path.join(os.path.dirname(self.dir), f"{os.path.basename(self.dir)}.cookies.txt")

    def status(self):
        with self.lock:
            hist = list(self.history)
            events = list(self.events)
        return {"key": self.key, "url": self.url, "title": self.title, "state": self.state, "reason": self.reason,
                "now": self.now_stats, "history": hist, "events": events[::-1],
                "cooldown_left": max(0, round(self.last_fire + self.settings.get("cooldown", 120) - time.time())),
                **{k: self.settings.get(k) for k in ("enabled", "sensitivity", "cooldown", "mode", "seconds")}}

    def log(self, kind, text):
        with self.lock:
            self.events.append({"t": time.time(), "kind": kind, "text": text})
        self.on_change()

    def fire(self, reason, manual=False):
        self.last_fire = time.time()
        self.log("clip", ("Clip now: " if manual else "Chat spike: ") + reason)
        try:
            self.on_spike(self, reason)
        except Exception as e:
            self.log("error", f"couldn't start the clip: {e}")

    # ---------- reading chat ----------

    def _kill(self):
        p = self.proc
        if p and p.poll() is None:
            try:
                os.killpg(p.pid, signal.SIGTERM)
            except (ProcessLookupError, PermissionError):
                pass

    def _run(self):
        failures = 0
        while not self.stop_evt.is_set():
            # Is it live, and what's it called? (also catches "stream ended" between restarts)
            try:
                meta = subprocess.run(self._ytdlp_cmd(["--print", "%(is_live)s\t%(title)s", "--skip-download"]),
                                      capture_output=True, text=True, timeout=90)
                live, _, title = meta.stdout.strip().partition("\t")
                if meta.returncode != 0:
                    raise RuntimeError(("not a bot" in meta.stderr and "YouTube wants fresh cookies")
                                       or meta.stderr.strip().splitlines()[-1][-160:] if meta.stderr.strip() else "yt-dlp failed")
                self.title = title or self.title
                if live != "True":
                    self.state, self.reason = "ended", "the stream isn't live"
                    self.log("info", "Stream isn't live (ended or not started). Checking again in 2 minutes.")
                    self.stop_evt.wait(120)
                    continue
            except Exception as e:
                failures += 1
                self.state, self.reason = "error", str(e)
                self.log("error", str(e))
                self.stop_evt.wait(min(300, 20 * failures))
                continue

            for f in os.listdir(self.dir):
                os.remove(os.path.join(self.dir, f))
            self.proc = subprocess.Popen(
                self._ytdlp_cmd(["--skip-download", "--write-subs", "--sub-langs", "live_chat",
                                 "-o", os.path.join(self.dir, "chat")]),
                stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True, start_new_session=True)
            self.state, self.reason = "watching", ""
            self.log("info", "Watching chat.")
            self.on_change()
            started = time.time()
            self._tail()
            err = (self.proc.stderr.read() or "").strip() if self.proc.stderr else ""
            if self.stop_evt.is_set():
                return
            failures = 0 if time.time() - started > 300 else failures + 1
            self.state, self.reason = "reconnecting", (err.splitlines()[-1][-160:] if err else "chat reader stopped")
            self.log("info", "Chat reader stopped; reconnecting.")
            self.stop_evt.wait(min(120, 5 * (failures + 1)))

    def _ytdlp_cmd(self, extra):
        cmd = [clip.YTDLP, "--no-warnings", "--js-runtimes", "node"]
        if clip.COOKIES and os.path.exists(clip.COOKIES):
            # a copy, so a chat session can never damage the cookies clipping depends on
            mine = self._cookie_copy()
            try:
                shutil.copyfile(clip.COOKIES, mine)
                os.chmod(mine, 0o600)
                cmd += ["--cookies", mine]
            except OSError:
                pass
        return cmd + extra + ["--", clip.youtube_url(self.url)]

    def _tail(self):
        path, fh, buf = None, None, ""
        while not self.stop_evt.is_set() and self.proc.poll() is None:
            if fh is None:
                for f in os.listdir(self.dir):
                    if "live_chat" in f:
                        path = os.path.join(self.dir, f)
                if path and os.path.exists(path):
                    fh = open(path, "r", encoding="utf-8", errors="replace")
                else:
                    time.sleep(1)
                    continue
            chunk = fh.read()
            if not chunk:
                # yt-dlp renames .part -> final at the end; follow it
                if not os.path.exists(path):
                    fh.close()
                    fh = None
                time.sleep(0.5)
                continue
            buf += chunk
            *lines, buf = buf.split("\n")
            for line in lines:
                for ts, author, text in parse_line(line):
                    self._count(ts, author, text)
        if fh:
            fh.close()
        self._kill()

    def _count(self, ts, author, text):
        now = time.time()
        if ts < now - BASELINE - 30 or ts > now + 30:
            ts = now  # pinned/old messages in the first batch, or clock oddities
        sec = int(ts)
        with self.lock:
            if self.first_ts is None:
                self.first_ts = now
            self.latest_ts = max(self.latest_ts, min(ts, now))
            b = self.secs[sec]
            b[0] += 1
            b[1].add(author or text[:20])
            if HYPE.search(text):
                b[2] += 1

    # ---------- deciding ----------

    def _judge_loop(self):
        while not self.stop_evt.wait(2):
            if self.state != "watching":
                continue
            try:
                self._judge()
            except Exception as e:
                self.log("error", f"detector: {e}")

    def _judge(self):
        # Chat arrives in batches, so measure up to the newest message received (if chat went quiet, the clock).
        t = time.time()
        now = int(self.latest_ts) + 1 if t - self.latest_ts < 20 else int(t) - 4
        with self.lock:
            for s in [s for s in self.secs if s < now - BASELINE - WINDOW]:
                del self.secs[s]
            recent = [self.secs.get(s) for s in range(now - WINDOW, now)]
            msgs = sum(b[0] for b in recent if b)
            authors = set().union(*(b[1] for b in recent if b)) if any(recent) else set()
            hype = sum(b[2] for b in recent if b)
            # normal pace: median of 10-second windows over the baseline, not counting right now,
            # and only over time we've actually been reading chat (silence before we started isn't "normal")
            windows = []
            since = max(now - BASELINE, int(self.first_ts or now) + 5)
            for start in range(since, now - WINDOW - WINDOW + 1, WINDOW):
                windows.append(sum(self.secs[s][0] for s in range(start, start + WINDOW) if s in self.secs))
            watched_for = time.time() - (self.first_ts or time.time())
        normal = max(MIN_RATE, (statistics.median(windows) / WINDOW) if windows else MIN_RATE)
        rate = msgs / WINDOW
        ratio = rate / normal
        hype_share = hype / msgs if msgs else 0
        score = ratio * (1 + 0.5 * hype_share)   # hype words/emoji make a spike count for more
        cfg = SENSITIVITY.get(self.settings.get("sensitivity", "medium"), SENSITIVITY["medium"])
        self.now_stats = {"rate": round(rate, 2), "normal": round(normal, 2), "ratio": round(ratio, 2),
                          "chatters": len(authors), "hype": round(hype_share, 2), "score": round(score, 2),
                          "threshold": cfg["ratio"], "warming_up": watched_for < WARMUP}
        with self.lock:
            self.history.append((time.time(), round(rate, 2), round(normal, 2)))
        if (watched_for >= WARMUP and self.settings.get("enabled", True)
                and score >= cfg["ratio"] and len(authors) >= cfg["chatters"]):
            if time.time() - self.last_fire < self.settings.get("cooldown", 120):
                return
            self.fire(f"chat {ratio:.1f}× normal, {len(authors)} people, {int(hype_share * 100)}% hype")
