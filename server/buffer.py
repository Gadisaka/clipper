"""
Live buffer: keeps recording the newest few minutes of one armed stream, so a clip can
reach further back than the ~30s YouTube's live playlist exposes to this server.

Segments live on disk as  <dir>/<track>/<seq>.ts  and are pruned as they age out.
"""
import os
import re
import shutil
import threading
import time
import urllib.error

import clip

KEEP_SECONDS = 200            # a bit more than the 180s clip limit
MAX_HOURS = float(os.environ.get("CLIPPER_BUFFER_MAX_HOURS", "4"))
HEIGHT = int(os.environ.get("CLIPPER_BUFFER_HEIGHT", "1080"))
REFRESH_URLS_EVERY = 90 * 60  # stream URLs expire after a few hours; re-resolve well before
MAX_ERRORS = 8                # consecutive failures before giving up


def video_key(url):
    """Something stable to compare two links to the same stream by."""
    m = re.search(r"(?:v=|youtu\.be/|/live/|/shorts/)([A-Za-z0-9_-]{11})", url)
    return m.group(1) if m else url.strip().rstrip("/")


class Buffer:
    def __init__(self, url, root, on_change=None, armed_at=None):
        self.url = url
        self.key = video_key(url)
        self.dir = root
        self.on_change = on_change or (lambda: None)
        self.armed_at = armed_at or time.time()
        self.state = "starting"       # starting | recording | stopped
        self.reason = ""              # why it stopped, or the latest hiccup
        self.durs = {}                # seq -> seconds, for segments on disk in every track
        self.tracks = 0
        self.bytes = 0
        self.lock = threading.Lock()
        self.stop_evt = threading.Event()
        shutil.rmtree(self.dir, ignore_errors=True)
        os.makedirs(self.dir, exist_ok=True)
        self.thread = threading.Thread(target=self._run, daemon=True)
        self.thread.start()

    # ---------- public ----------

    def stop(self, reason="disarmed"):
        self.stop_evt.set()
        self._finish(reason)

    def status(self):
        with self.lock:
            have = sum(self.durs.values())
        return {"url": self.url, "state": self.state, "reason": self.reason,
                "buffered": round(have, 1), "armed_at": self.armed_at,
                "auto_off_at": self.armed_at + MAX_HOURS * 3600,
                "mb": round(self.bytes / 1048576, 1), "height": HEIGHT}

    def matches(self, url):
        return self.state == "recording" and video_key(url) == self.key

    def export(self, seconds, workdir):
        """Copy the newest contiguous `seconds` into workdir. Returns (inputs, seconds_available)."""
        with self.lock:
            seqs = sorted(self.durs)
            picked, total = [], 0.0
            for s in reversed(seqs):
                if picked and s != picked[-1] - 1:
                    break  # stop at a gap so the clip doesn't jump
                picked.append(s)
                total += self.durs[s]
                if total >= seconds:
                    break
            picked.reverse()
            names = self._names()
            # Copy while holding the lock so pruning can't delete a file mid-copy.
            inputs = []
            for n in names:
                out = os.path.join(workdir, f"{n}.ts")
                with open(out, "wb") as dst:
                    for s in picked:
                        with open(os.path.join(self.dir, n, f"{s}.ts"), "rb") as src:
                            shutil.copyfileobj(src, dst)
                inputs.append(out)
        if not picked:
            raise clip.ClipError("the buffer is empty so far; give it a few seconds")
        return inputs, total

    def newest_video_segment(self, workdir):
        """Copy the newest buffered video segment into workdir and return its path (or None)."""
        with self.lock:
            if not self.durs:
                return None
            s = max(self.durs)
            src = os.path.join(self.dir, self._names()[0], f"{s}.ts")
            dst = os.path.join(workdir, "frame-src.ts")
            shutil.copyfile(src, dst)
            return dst

    # ---------- internals ----------

    def _names(self):
        return ["video", "audio"] if self.tracks > 1 else ["av"]

    def _finish(self, reason):
        if self.state != "stopped":
            self.state, self.reason = "stopped", reason
            self.on_change()
        shutil.rmtree(self.dir, ignore_errors=True)
        with self.lock:
            self.durs.clear()

    def _resolve(self):
        urls = clip.resolve_playlists(self.url, max_height=HEIGHT)
        self.tracks = len(urls)
        for n in self._names():
            os.makedirs(os.path.join(self.dir, n), exist_ok=True)
        return urls, time.time()

    def _run(self):
        errors, urls, resolved_at = 0, None, 0
        while not self.stop_evt.is_set():
            if time.time() - self.armed_at > MAX_HOURS * 3600:
                return self._finish(f"auto-off after {MAX_HOURS:g} hours")
            try:
                if not urls or time.time() - resolved_at > REFRESH_URLS_EVERY:
                    urls, resolved_at = self._resolve()
                lists = []
                ended = False
                for u in urls:
                    text = clip.fetch(u, timeout=15).decode("utf-8", "replace")
                    lines = [l.strip() for l in text.splitlines() if l.strip()]
                    segs, e = clip.parse_media(lines, u)
                    lists.append(segs)
                    ended = ended or e
                self._grab_new(lists)
                if ended:
                    return self._finish("the stream ended")
                if self.state != "recording":
                    self.state, self.reason = "recording", ""
                    self.on_change()
                errors = 0
                wait = 2.0
            except clip.ClipError as e:
                errors += 1
                self.reason = str(e)
                urls = None
                wait = min(30, 3 * errors)
            except urllib.error.HTTPError as e:
                errors += 1
                self.reason = f"YouTube answered {e.code}; refreshing the stream link"
                urls = None  # expired or rotated URL: re-resolve
                wait = 2
            except Exception as e:
                errors += 1
                self.reason = f"{type(e).__name__}: {e}"
                wait = min(30, 3 * errors)
            if errors >= MAX_ERRORS:
                return self._finish("stopped after repeated errors: " + self.reason)
            self.stop_evt.wait(wait)

    def _grab_new(self, lists):
        names = self._names()
        common = sorted(set.intersection(*(set(t) for t in lists)))
        with self.lock:
            have = set(self.durs)
        new = [s for s in common if s not in have]
        for s in new:
            if self.stop_evt.is_set():
                return
            for n, t in zip(names, lists):
                path = os.path.join(self.dir, n, f"{s}.ts")
                data = clip.fetch(t[s][1], timeout=20)
                with open(path + ".part", "wb") as f:
                    f.write(data)
                os.replace(path + ".part", path)
                self.bytes += len(data)
            with self.lock:
                self.durs[s] = lists[0][s][0]
        self._prune()

    def _prune(self):
        with self.lock:
            seqs = sorted(self.durs, reverse=True)
            total, drop = 0.0, []
            for s in seqs:
                if total >= KEEP_SECONDS:
                    drop.append(s)
                else:
                    total += self.durs[s]
            for s in drop:
                del self.durs[s]
                for n in self._names():
                    try:
                        os.remove(os.path.join(self.dir, n, f"{s}.ts"))
                    except FileNotFoundError:
                        pass
