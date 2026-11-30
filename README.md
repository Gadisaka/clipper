<h1 align="center">clipper</h1>

<p align="center">
  <b>Turn the last minute of a YouTube livestream into a Short.</b> Paste a live link, press Clip, and get a vertical 1080×1920 MP4 in seconds. It can also watch the chat and clip hype moments on its own.
</p>

<p align="center">
  <a href="#usage">Usage</a> •
  <a href="#how-it-works">How it works</a> •
  <a href="#web-dashboard-vps">Dashboard</a> •
  <a href="#auto-clip-chat-watcher-admins">Auto-clip</a> •
  <a href="SECURITY.md">Security</a>
</p>

<p align="center">
  <a href="https://github.com/gadisaka/clipper/actions/workflows/test.yml"><img alt="Tests" src="https://img.shields.io/github/actions/workflow/status/gadisaka/clipper/test.yml?style=flat-square&label=tests"></a>
  <img alt="Python 3.12" src="https://img.shields.io/badge/python-3.12-3776AB?style=flat-square">
  <img alt="ffmpeg" src="https://img.shields.io/badge/ffmpeg-H.264-555?style=flat-square">
  <img alt="FastAPI" src="https://img.shields.io/badge/web-FastAPI-009688?style=flat-square">
  <a href="LICENSE"><img alt="License: MIT" src="https://img.shields.io/badge/license-MIT-green?style=flat-square"></a>
</p>

## Requirements

```bash
brew install ffmpeg
python3.12 -m venv .venv && .venv/bin/pip install yt-dlp
```

`clip.py` uses `.venv/bin/yt-dlp` when it exists, or falls back to any `yt-dlp` on your PATH.

## Usage

```bash
python3 clip.py "https://www.youtube.com/watch?v=VIDEO_ID"
```

The clip is saved to `clips/clip-<timestamp>.mp4`.

Options:

| flag | default | what it does |
|---|---|---|
| `-s, --seconds` | `60` | how many seconds to grab from the live edge |
| `-m, --mode` | `blur` | `blur`: the full 16:9 frame centred on a blurred fill. `crop`: a centre crop that fills the whole 9:16 frame. `stack`: the facecam on the top 40%, a centre crop of the gameplay below |
| `--cam` | `0.822,0.017,0.168,0.31` | facecam region for `stack` mode, as fractions of the source frame: left, top, width, height. The default is a top-right webcam box |
| `-o, --output` | `clips/clip-<timestamp>.mp4` | where to write the file |

Example: a 30-second centre-cropped clip

```bash
python3 clip.py "https://youtu.be/VIDEO_ID" -s 30 -m crop -o highlight.mp4
```

## How it works

1. `yt-dlp` finds the stream's live HLS playlist.
2. The script downloads the newest segments covering the last N seconds, in parallel, so it finishes in seconds instead of recording for 60s.
3. `ffmpeg` trims the clip to exactly N seconds and converts it to 1080×1920 H.264/AAC at 30fps with `+faststart`.

The stream has to be live. For finished videos and VODs, use `yt-dlp --download-sections` instead.

### Finding the `--cam` values for a different streamer

Pause the stream on a frame where the webcam is visible and estimate where the box is, as a share of the whole picture. A webcam in the bottom-left corner, a fifth of the width and a quarter of the height, would be:

```bash
python3 clip.py "https://youtu.be/VIDEO_ID" -m stack --cam 0,0.75,0.2,0.25
```

If YouTube replies "Sign in to confirm you're not a bot", it has rate-limited your IP after many requests. Wait a while and try again.

## Web dashboard (VPS)

Live at https://clipper.nextbid.et.

- `server/app.py`: FastAPI app. It fetches the stream the moment you press Clip, then renders one clip at a time.
- `server/static/index.html`: the dashboard.
- `deploy/`: systemd unit, nginx site, and `deploy.sh`.

Deploy changes:

```bash
cp deploy/local.env.example deploy/local.env   # once: your server's SSH address
./deploy/deploy.sh
```

To run your own copy, set `CLIPPER_BASE_URL` and `CLIPPER_ADMINS` in `deploy/clipper.service`, change the domain in `deploy/nginx-clipper.conf`, and save your Google OAuth client as `youtube_client.json` in the data folder (`/var/lib/clipper` on the server).

Run the dashboard locally without Google sign-in:

```bash
CLIPPER_DEV_USER=you@example.com .venv/bin/uvicorn server.app:app --port 8090
```

On the server: code is in `/opt/clipper`, clips and cookies in `/var/lib/clipper`, and the service is `clipper` (`journalctl -u clipper -f`). It keeps the newest 60 clips.

## Accounts

- Sign-in is "Continue with Google", using the same Google OAuth client and redirect URI (`/oauth/callback`) as YouTube posting.
- `CLIPPER_ADMINS` (in `deploy/clipper.service`) lists the owner admins. They have no clip limit, can post to the connected YouTube channel, and see `/admin`.
- Everyone else can keep 5 clips (failed ones don't count), makes one clip at a time, and can't post to YouTube.
- Live buffers are shared per stream. Non-admins can have 3 streams recording at once in total. Buffer files are deleted when the last person disarms, and a cleanup task removes leftovers every 5 minutes.
- Each clip is stored as the full 1080×1920 MP4 for download, a 540×960 preview for watching in the browser, and a JPEG thumbnail. nginx serves them via `X-Accel-Redirect` after the app checks who's asking.

## Auto-clip (chat watcher, admins)

`server/watcher.py`: for each watched stream, one yt-dlp process reads only the live chat (about 85 MB of memory, no video). Every 2 seconds it compares the last 10 seconds of chat with the median pace over the last 5 minutes (learned only from chat it has seen). It fires when chat is 2.2× / 3× / 4× normal (more sensitive / normal / less sensitive) with enough different people typing. Hype words and emoji boost the score, and a single spammer doesn't count. A cooldown stops repeat clips. On a spike it starts a normal clip job of the last N seconds (from the live buffer if armed, otherwise the ~30s YouTube exposes).

Limits: 6 watched streams at once (`CLIPPER_MAX_WATCHES`), and new spikes are skipped while 3 auto-clips are waiting for the encoder. Chat reaches the server about 10s late, so a 30s clip at the spike usually covers the moment.

## Tests

```bash
python3 -m unittest discover -s tests
```

GitHub Actions runs them on every push, checks every file compiles, and makes sure the app starts.

## License

[MIT](LICENSE). Security reports: see [SECURITY.md](SECURITY.md). Contributions: see [CONTRIBUTING.md](CONTRIBUTING.md).
