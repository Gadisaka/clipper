#!/usr/bin/env python3
"""
clip.py: grab the last N seconds of a YouTube livestream as a vertical
1080x1920 MP4 ready for YouTube Shorts.

    python3 clip.py <youtube-live-url> [--seconds 60] [--mode blur|crop|stack] [-o out.mp4]

How it works:
  1. yt-dlp resolves the stream's live HLS media playlist.
  2. We read the playlist and take segments from the end until we have
     at least N seconds, then download those segments in parallel.
  3. ffmpeg trims to exactly the last N seconds and makes it vertical:
       blur: the whole frame centred over a blurred, zoomed copy (default)
       crop: a centre crop that fills the 9:16 frame
       stack: the facecam on the top 40%, gameplay centre-cropped below
"""
import argparse
import concurrent.futures as cf
import datetime as dt
import os
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.parse
import urllib.request

UA = "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120 Safari/537.36"
W, H = 1080, 1920
_LOCAL_YTDLP = os.path.join(os.path.dirname(os.path.abspath(__file__)), ".venv", "bin", "yt-dlp")
YTDLP = os.environ.get("CLIPPER_YTDLP") or (_LOCAL_YTDLP if os.path.exists(_LOCAL_YTDLP) else "yt-dlp")
# Optional Netscape cookies.txt for a YouTube account; helps when YouTube asks "are you a bot?"
COOKIES = os.environ.get("CLIPPER_COOKIES")
COOKIE_STATE = {"last_ok": 0, "last_bot": 0}  # when YouTube last accepted / bot-checked us


class ClipError(Exception):
    pass


def die(msg):
    raise ClipError(msg)


def need(tool):
    if not shutil.which(tool):
        die(f"'{tool}' not found. Install it (macOS: brew install {tool}, Ubuntu: apt install {tool})")


def fetch(url, timeout=30):
    req = urllib.request.Request(url, headers={"User-Agent": UA})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read()


YOUTUBE_HOSTS = {"youtube.com", "www.youtube.com", "m.youtube.com", "music.youtube.com", "youtu.be"}


def youtube_url(text):
    """Return a clean https YouTube link, or raise ClipError. Anything else never reaches yt-dlp."""
    u = (text or "").strip()
    if "://" not in u:
        u = "https://" + u
    try:
        parts = urllib.parse.urlsplit(u)
        host = (parts.hostname or "").lower()
        ok = parts.scheme in ("http", "https") and host in YOUTUBE_HOSTS and not parts.username and parts.port is None
    except ValueError:
        ok = False
    if not ok or any(c.isspace() for c in u):
        raise ClipError("that doesn't look like a YouTube link")
    return urllib.parse.urlunsplit(("https", host, parts.path, parts.query, ""))


def resolve_playlists(url, max_height=1080):
    """Ask yt-dlp for the live HLS media playlist(s): [video+audio] or [video, audio]."""
    cmd = [YTDLP, "-g", "--no-warnings",
           "-f", f"bv*[height<={max_height}][protocol*=m3u8]+ba[protocol*=m3u8]/b[protocol*=m3u8]",
           "--", youtube_url(url)]
    if not shutil.which("deno") and shutil.which("node"):
        cmd[1:1] = ["--js-runtimes", "node"]  # yt-dlp needs a JS runtime for YouTube; it only tries deno by default
    p = _run_ytdlp(cmd)
    if p.returncode != 0 and "not a bot" in p.stderr and _restore_uploaded_cookies():
        p = _run_ytdlp(cmd)  # yt-dlp may have saved a broken session over the file; retry with the original
    if p.returncode != 0:
        err = p.stderr.strip()
        if "format is not available" in err:
            die("no live HLS feed found. Is the stream live right now?")
        if "not a bot" in err:
            COOKIE_STATE["last_bot"] = time.time()
            die("YouTube is asking this server to prove it isn't a bot. The admin needs to upload fresh YouTube cookies.")
        die("yt-dlp couldn't read that URL:\n" + err[-800:])
    COOKIE_STATE["last_ok"] = time.time()
    urls = [u for u in p.stdout.split() if u.startswith("http")]
    if not urls:
        die("yt-dlp returned no stream URL")
    return urls


def _run_ytdlp(cmd):
    full = list(cmd)
    if COOKIES and os.path.exists(COOKIES):
        full[1:1] = ["--cookies", COOKIES]
    return subprocess.run(full, capture_output=True, text=True, timeout=120)


def _restore_uploaded_cookies():
    """Put back the cookies exactly as uploaded (kept as <cookies>.uploaded). True if anything changed."""
    orig = (COOKIES or "") + ".uploaded"
    if not COOKIES or not os.path.exists(orig):
        return False
    with open(orig, "rb") as a:
        good = a.read()
    try:
        with open(COOKIES, "rb") as b:
            if b.read() == good:
                return False
    except FileNotFoundError:
        pass
    shutil.copyfile(orig, COOKIES)
    os.chmod(COOKIES, 0o600)
    return True


def parse_playlist(url):
    """Return {sequence_number: (duration, segment_url)}. Follows a master playlist if given one."""
    text = fetch(url).decode("utf-8", "replace")
    lines = [l.strip() for l in text.splitlines() if l.strip()]
    if any(l.startswith("#EXT-X-STREAM-INF") for l in lines):
        # master playlist: pick the highest-bandwidth variant
        best, best_bw = None, -1
        for i, l in enumerate(lines):
            if l.startswith("#EXT-X-STREAM-INF"):
                bw = 0
                for part in l.split(":", 1)[1].split(","):
                    if part.startswith("BANDWIDTH="):
                        bw = int(part.split("=")[1])
                if bw > best_bw and i + 1 < len(lines):
                    best, best_bw = lines[i + 1], bw
        return parse_playlist(urllib.parse.urljoin(url, best))

    return parse_media(lines, url)[0]


def parse_media(lines, url):
    """Parse media playlist lines -> ({seq: (duration, segment_url)}, stream_ended)."""
    segs, seq, dur, ended = {}, 0, None, False
    for l in lines:
        if l.startswith("#EXT-X-MEDIA-SEQUENCE:"):
            seq = int(l.split(":", 1)[1])
        elif l.startswith("#EXT-X-ENDLIST"):
            ended = True
        elif l.startswith("#EXTINF:"):
            dur = float(l.split(":", 1)[1].split(",")[0])
        elif not l.startswith("#") and dur is not None:
            segs[seq] = (dur, urllib.parse.urljoin(url, l))
            seq += 1
            dur = None
    return segs, ended


def pick_window(tracks, seconds):
    """Newest sequence numbers, present in every track, covering at least `seconds`."""
    common = sorted(set.intersection(*(set(t) for t in tracks)))
    picked, total = [], 0.0
    for s in reversed(common):
        picked.append(s)
        total += tracks[0][s][0]
        if total >= seconds:
            break
    picked.reverse()
    return picked, total


def download_track(track, seqs, workdir, name):
    paths = [os.path.join(workdir, f"{name}{i:05d}.ts") for i in range(len(seqs))]

    def grab(i):
        for attempt in range(3):
            try:
                data = fetch(track[seqs[i]][1])
                with open(paths[i], "wb") as f:
                    f.write(data)
                return
            except Exception as e:  # retry flaky segment fetches
                if attempt == 2:
                    raise RuntimeError(f"{name} segment {seqs[i]} failed: {e}")

    with cf.ThreadPoolExecutor(max_workers=8) as ex:
        list(ex.map(grab, range(len(seqs))))

    joined = os.path.join(workdir, f"{name}.ts")
    with open(joined, "wb") as out:
        for p in paths:
            with open(p, "rb") as f:
                shutil.copyfileobj(f, out)
    return joined


def fetch_window(url, seconds, workdir, log=print):
    """Download the newest `seconds` of a live stream into workdir. Returns (inputs, seconds_available)."""
    log("resolving stream...")
    tracks = [parse_playlist(u) for u in resolve_playlists(url)]
    if not all(tracks):
        die("the stream's playlist had no segments")
    seqs, have = pick_window(tracks, seconds)
    if not seqs:
        die("couldn't line up the stream's video and audio segments")
    if have < seconds:
        log(f"note: the stream only exposes {have:.1f}s right now; clipping all of it.")
    log(f"downloading {len(seqs)} segments x {len(tracks)} track(s) ({have:.1f}s)...")
    names = ["video", "audio"] if len(tracks) > 1 else ["av"]
    return [download_track(t, seqs, workdir, n) for t, n in zip(tracks, names)], have


def grab_frame(url, out_png, source=None):
    """Save one recent frame of a live stream as a PNG (used to pick the facecam box).
    `source` is an already-downloaded segment to use instead of fetching from YouTube."""
    with tempfile.TemporaryDirectory(prefix="clipper-frame-") as work:
        if not source:
            inputs, _ = fetch_window(url, 1, work, log=lambda *_: None)
            source = inputs[0]
        # Read the first frame. (Seeking from the end with -sseof silently writes nothing on short segments.)
        p = subprocess.run(["ffmpeg", "-v", "error", "-y", "-i", source, "-frames:v", "1",
                            "-vf", "scale=1280:-2", "-q:v", "4", "-update", "1", out_png],
                           capture_output=True, text=True)
        if p.returncode != 0 or not os.path.exists(out_png):
            die("couldn't grab a frame" + (": " + p.stderr.strip()[-300:] if p.stderr.strip() else ""))


PREVIEW_W, PREVIEW_H = 540, 960


def render(inputs, have, seconds, mode, out, cam=None, progress=None, preview=None):
    """Make the vertical MP4. `progress`, if given, is called with 0..1 as ffmpeg works.
    `preview`, if given, is a path for a small 540x960 copy made in the same pass (for slow connections)."""
    start = max(0.0, have - seconds)
    # Drop to 30fps first so every later filter does half the work on 60fps streams.
    if mode == "crop":
        vf = f"[0:v:0]fps=30,scale=-2:{H},crop={W}:{H},setsar=1[v]"
    elif mode == "stack":
        # Facecam region on the top 40%, centre crop of the gameplay below it.
        cx, cy, cw, ch = cam
        top = int(H * 0.4) // 2 * 2
        bot = H - top
        vf = (f"[0:v:0]fps=30,split[a][b];"
              f"[a]crop=iw*{cw}:ih*{ch}:iw*{cx}:ih*{cy},"
              f"scale={W}:{top}:force_original_aspect_ratio=increase,crop={W}:{top}:0:(ih-{top})*0.25[cam];"
              f"[b]scale=-2:{bot},crop={W}:{bot}[game];"
              f"[cam][game]vstack,setsar=1[v]")
    else:
        # Blur a quarter-size copy and scale it back up: looks the same, ~16x fewer pixels to blur.
        bw, bh = W // 4, H // 4
        vf = (f"[0:v:0]fps=30,split[a][b];"
              f"[a]scale={bw}:{bh}:force_original_aspect_ratio=increase,crop={bw}:{bh},"
              f"boxblur=6:2,scale={W}:{H}[bg];"
              f"[b]scale={W}:-2[fg];"
              f"[bg][fg]overlay=(W-w)/2:(H-h)/2,setsar=1[v]")
    audio = "1:a:0" if len(inputs) > 1 else "0:a:0?"
    if preview:
        vf += f";[v]split[v][vp];[vp]scale={PREVIEW_W}:{PREVIEW_H}[vprev]"
    cmd = ["ffmpeg", "-hide_banner", "-loglevel", "error", "-y"]
    cmd += ["-progress", "pipe:1", "-nostats"] if progress else ["-stats"]
    for i in inputs:
        # Trim on the input side so every output gets the same window.
        cmd += ["-ss", f"{start:.3f}", "-t", f"{seconds:.3f}", "-i", i]
    cmd += ["-filter_complex", vf,
            "-map", "[v]", "-map", audio,
            # High quality for YouTube's own re-encode (it recommends ~8-12 Mbps for 1080p).
            "-c:v", "libx264", "-preset", "veryfast", "-crf", "18", "-maxrate", "12M", "-bufsize", "24M",
            "-profile:v", "high", "-level", "4.2",
            "-pix_fmt", "yuv420p", "-r", "30",
            "-c:a", "aac", "-b:a", "128k", "-ar", "48000",
            "-movflags", "+faststart", out]
    if preview:
        cmd += ["-map", "[vprev]", "-map", audio,
                "-c:v", "libx264", "-preset", "veryfast", "-crf", "30", "-maxrate", "900k", "-bufsize", "1800k",
                "-pix_fmt", "yuv420p", "-r", "30",
                "-c:a", "aac", "-b:a", "64k", "-ac", "2", "-ar", "44100",
                "-movflags", "+faststart", preview]
    if not progress:
        if subprocess.run(cmd).returncode != 0:
            die("ffmpeg failed")
        return
    p = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    for line in p.stdout:
        if line.startswith("out_time_us=") and line.strip()[12:].isdigit():
            progress(min(1.0, int(line.strip()[12:]) / 1e6 / seconds))
    err = p.stderr.read()
    if p.wait() != 0:
        die("ffmpeg failed: " + err.strip()[-300:])
    progress(1.0)


def burn_overlay(src, overlay_png, out, preview=None, progress=None):
    """Put a transparent 1080x1920 PNG (text/emoji drawn in the browser) on top of a finished clip."""
    dur = 0.0
    p = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0", src],
                       capture_output=True, text=True)
    try:
        dur = float(p.stdout.strip())
    except ValueError:
        pass
    vf = f"[1:v]scale={W}:{H},format=rgba[ov];[0:v][ov]overlay=0:0:format=auto,format=yuv420p[v]"
    if preview:
        vf += f";[v]split[v][vp];[vp]scale={PREVIEW_W}:{PREVIEW_H}[vprev]"
    cmd = ["ffmpeg", "-hide_banner", "-loglevel", "error", "-y", "-progress", "pipe:1", "-nostats",
           "-i", src, "-loop", "1", "-i", overlay_png, "-filter_complex", vf,
           "-map", "[v]", "-map", "0:a?", "-shortest",
           "-c:v", "libx264", "-preset", "veryfast", "-crf", "18", "-maxrate", "12M", "-bufsize", "24M",
           "-profile:v", "high", "-level", "4.2", "-r", "30", "-c:a", "copy", "-movflags", "+faststart", out]
    if preview:
        cmd += ["-map", "[vprev]", "-map", "0:a?", "-shortest",
                "-c:v", "libx264", "-preset", "veryfast", "-crf", "30", "-maxrate", "900k", "-bufsize", "1800k",
                "-r", "30", "-c:a", "aac", "-b:a", "64k", "-ac", "2", "-movflags", "+faststart", preview]
    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    for line in proc.stdout:
        if progress and dur and line.startswith("out_time_us=") and line.strip()[12:].isdigit():
            progress(min(1.0, int(line.strip()[12:]) / 1e6 / dur))
    err = proc.stderr.read()
    if proc.wait() != 0:
        die("couldn't add the text: " + err.strip()[-300:])


def source_height(path):
    """Height in pixels of the first video stream, or 0 if unknown."""
    p = subprocess.run(["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries", "stream=height",
                        "-of", "csv=p=0", path], capture_output=True, text=True)
    try:
        return int(p.stdout.strip().split()[0])
    except (ValueError, IndexError):
        return 0


def make_poster(video, out_jpg, at=1.0):
    """Small JPEG thumbnail for a clip card."""
    p = subprocess.run(["ffmpeg", "-v", "error", "-y", "-ss", str(at), "-i", video, "-frames:v", "1",
                        "-vf", f"scale={PREVIEW_W // 2 * 2}:-2", "-q:v", "5", "-update", "1", out_jpg],
                       capture_output=True, text=True)
    if p.returncode != 0 or not os.path.exists(out_jpg):
        die("couldn't make a thumbnail")


def make_preview(video, out):
    """Small copy of an existing clip, for clips made before previews existed."""
    p = subprocess.run(["ffmpeg", "-v", "error", "-y", "-i", video, "-vf", f"scale={PREVIEW_W}:{PREVIEW_H}",
                        "-c:v", "libx264", "-preset", "veryfast", "-crf", "30", "-maxrate", "900k",
                        "-bufsize", "1800k", "-pix_fmt", "yuv420p", "-c:a", "aac", "-b:a", "64k",
                        "-movflags", "+faststart", out], capture_output=True, text=True)
    if p.returncode != 0:
        die("couldn't make a preview: " + p.stderr.strip()[-200:])


def main():
    ap = argparse.ArgumentParser(description="Clip the last N seconds of a YouTube livestream as a 9:16 Short.")
    ap.add_argument("url", help="YouTube live URL (watch?v=..., youtu.be/..., or /live/...)")
    ap.add_argument("-s", "--seconds", type=float, default=60, help="how many seconds to clip (default 60)")
    ap.add_argument("-m", "--mode", choices=["blur", "crop", "stack"], default="blur",
                    help="blur = full frame on blurred background (default); crop = centre crop to fill; "
                         "stack = facecam on top, gameplay below")
    ap.add_argument("--cam", default="0.822,0.017,0.168,0.31", metavar="X,Y,W,H",
                    help="facecam region for stack mode, as fractions of the source frame "
                         "(left,top,width,height). Default is a top-right webcam box.")
    ap.add_argument("-o", "--output", help="output file (default clips/clip-<timestamp>.mp4)")
    args = ap.parse_args()

    try:
        args.url = youtube_url(args.url)
        cam = parse_cam(args.cam)
        if YTDLP == "yt-dlp":
            need("yt-dlp")
        need("ffmpeg")

        out = args.output
        if not out:
            os.makedirs("clips", exist_ok=True)
            out = os.path.join("clips", "clip-" + dt.datetime.now().strftime("%Y%m%d-%H%M%S") + ".mp4")

        with tempfile.TemporaryDirectory(prefix="clipper-") as work:
            inputs, have = fetch_window(args.url, args.seconds, work)
            print(f"rendering {W}x{H} ({args.mode})...")
            render(inputs, have, min(args.seconds, have), args.mode, out, cam)
    except ClipError as e:
        print(f"error: {e}", file=sys.stderr)
        sys.exit(1)

    print(f"done: {os.path.abspath(out)}")


def parse_cam(text):
    try:
        cam = [float(v) for v in str(text).split(",")]
        assert len(cam) == 4 and all(0 <= v <= 1 for v in cam)
        assert cam[2] > 0 and cam[3] > 0 and cam[0] + cam[2] <= 1.0001 and cam[1] + cam[3] <= 1.0001
        return cam
    except (ValueError, AssertionError):
        die("cam must be four fractions X,Y,W,H between 0 and 1 that stay inside the frame")


if __name__ == "__main__":
    main()
