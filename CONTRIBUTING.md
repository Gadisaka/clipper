# Contributing

Thanks for helping. Bug reports, ideas, docs fixes and pull requests are all welcome.

## Reporting bugs

[Open an issue](https://github.com/gadisaka/clipper/issues/new) with:
- the kind of stream (a normal live, a premiere, a 24/7 stream) and the mode you used
- what you expected and what happened
- the error shown on the dashboard, or the output of `clip.py` or `journalctl -u clipper`. Remove cookies, emails and tokens first.

For security problems, follow [SECURITY.md](SECURITY.md) instead.

## Development setup

```sh
git clone https://github.com/gadisaka/clipper.git && cd clipper
brew install ffmpeg node        # or your system's package manager
python3.12 -m venv .venv && .venv/bin/pip install -r requirements.txt
python3 -m unittest discover -s tests
CLIPPER_DEV_USER=you@example.com .venv/bin/uvicorn server.app:app --port 8090
```

`CLIPPER_DEV_USER` skips Google sign-in so you can try the dashboard at http://localhost:8090.

## Guidelines

- **Keep it small.** The dashboard is plain HTML and JavaScript, and the server is FastAPI plus the standard library. Avoid new dependencies unless they pull real weight.
- **Anything that reaches yt-dlp or ffmpeg** goes through `clip.youtube_url()` and an argument list, never a shell string.
- **Changes to who can see, delete or post a clip** need a test and a note in the pull request explaining the risk.
- **The server has 2 cores.** Keep renders to one at a time, and measure memory before adding long-running processes.
- **Never commit** cookies, OAuth clients or tokens, the `data/` folder, `deploy/local.env` or clips.
