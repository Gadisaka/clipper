"""
Clipper web app: sign in with Google, paste a YouTube live link, press Clip, get a vertical Short.

Run locally:
    CLIPPER_DEV_USER=you@example.com .venv/bin/uvicorn server.app:app --port 8090

Env:
    CLIPPER_DATA        where clips and state live (default ./data)
    CLIPPER_COOKIES     YouTube cookies.txt for yt-dlp (default <data>/cookies.txt)
    CLIPPER_ADMINS      comma-separated emails that are always admin
    CLIPPER_BASE_URL    public URL (default https://clipper.nextbid.et)
    CLIPPER_ACCEL       "1" when nginx serves files via X-Accel-Redirect
    CLIPPER_USER_CLIPS  clips a non-admin can keep (default 5)
    CLIPPER_MAX_BUFFERS live buffers allowed at once (default 3; admins can always arm)
    CLIPPER_DEV_USER    local testing only: skip Google and act as this email
"""
import html
import json
import os
import shutil
import sys
import tempfile
import threading
import time
import uuid

from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, HTMLResponse, RedirectResponse, Response
from pydantic import BaseModel, Field
from starlette.middleware.sessions import SessionMiddleware

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
import clip  # noqa: E402
from server import buffer as livebuf  # noqa: E402
from server.auth import Accounts  # noqa: E402
from server.watcher import ChatWatcher, SENSITIVITY  # noqa: E402
from server.youtube import YouTube  # noqa: E402

STATIC = os.path.join(os.path.dirname(__file__), "static")
DATA = os.path.abspath(os.environ.get("CLIPPER_DATA", os.path.join(ROOT, "data")))
CLIPS = os.path.join(DATA, "clips")
FRAMES = os.path.join(DATA, "frames")
STATE = os.path.join(DATA, "clips.json")
BUF_DIR = os.path.join(DATA, "buffer")
BUF_STATE = os.path.join(DATA, "buffers.json")
WATCH_DIR = os.path.join(DATA, "watch")
WATCH_STATE = os.path.join(DATA, "watches.json")
MAX_WATCHES = int(os.environ.get("CLIPPER_MAX_WATCHES", "6"))   # each chat reader uses ~85 MB
MAX_AUTO_QUEUE = 3   # auto-clips waiting for the encoder before new spikes are skipped
MAX_SECONDS = 180  # YouTube Shorts limit
USER_CLIPS = int(os.environ.get("CLIPPER_USER_CLIPS", "5"))
MAX_BUFFERS = int(os.environ.get("CLIPPER_MAX_BUFFERS", "3"))
MIN_FREE_GB = 3
ACCEL = os.environ.get("CLIPPER_ACCEL") == "1"
DEV_USER = os.environ.get("CLIPPER_DEV_USER", "").lower()
BASE_URL = os.environ.get("CLIPPER_BASE_URL", "https://clipper.nextbid.et").rstrip("/")
ADMINS = os.environ.get("CLIPPER_ADMINS", "gadisaka04@gmail.com").split(",")
for d in (CLIPS, FRAMES, BUF_DIR, WATCH_DIR):
    os.makedirs(d, exist_ok=True)
clip.COOKIES = clip.COOKIES or os.path.join(DATA, "cookies.txt")

yt = YouTube(DATA, BASE_URL)
accounts = Accounts(DATA, yt.client_path, yt.redirect_uri, ADMINS)

lock = threading.Lock()
render_slot = threading.Semaphore(1)   # one ffmpeg render at a time: the VPS has 2 cores
fetch_slots = threading.Semaphore(3)   # downloads are light, but don't stampede YouTube
jobs = {}
buffers = {}      # stream key -> livebuf.Buffer
arms = {}         # email -> stream key that person has armed
buf_notes = {}    # email -> why their buffer stopped on its own
watches = {}      # stream key -> ChatWatcher (auto-clip)


# ---------- clip state ----------

def save():
    with lock:
        data = sorted(jobs.values(), key=lambda j: j["created"], reverse=True)
    tmp = STATE + ".tmp"
    with open(tmp, "w") as f:
        json.dump(data, f, indent=1)
    os.replace(tmp, STATE)


def load():
    if not os.path.exists(STATE):
        return
    with open(STATE) as f:
        for j in json.load(f):
            j.setdefault("owner", ADMINS[0].strip().lower())  # clips from before accounts belong to the owner
            if j["status"] in ("queued", "fetching", "rendering"):
                j["status"], j["error"] = "error", "interrupted by a server restart"
            if (j.get("youtube") or {}).get("state") == "uploading":
                j["youtube"].update(state="error", error="upload interrupted by a server restart; try again")
            jobs[j["id"]] = j


def update(job_id, **fields):
    with lock:
        if job_id not in jobs:
            return
        jobs[job_id].update(fields)
    save()


def clip_files(job_id):
    return [os.path.join(CLIPS, f"{job_id}{ext}") for ext in (".mp4", ".preview.mp4", ".jpg")]


def extra_files(job_id):
    """Originals kept so text can be edited or removed: clean clip, its preview and poster, the text layer."""
    return [os.path.join(CLIPS, f"{job_id}{ext}")
            for ext in (".orig.mp4", ".orig.preview.mp4", ".orig.jpg", ".overlay.png")]


def remove_clip(job_id):
    with lock:
        jobs.pop(job_id, None)
    for p in clip_files(job_id) + extra_files(job_id):
        try:
            os.remove(p)
        except FileNotFoundError:
            pass
    save()


def public(j):
    """What the dashboard gets for a clip."""
    out = {k: v for k, v in j.items() if k not in ("cam",)}
    out["has_preview"] = os.path.exists(os.path.join(CLIPS, f"{j['id']}.preview.mp4"))
    out["has_poster"] = os.path.exists(os.path.join(CLIPS, f"{j['id']}.jpg"))
    return out


# ---------- clipping ----------

def run_job(job_id):
    j = jobs[job_id]
    work = tempfile.mkdtemp(prefix="clipper-")
    try:
        # Grab right away so the clip ends at the moment Clip was pressed.
        buf = buffers.get(livebuf.video_key(j["url"]))
        if buf and buf.matches(j["url"]):
            update(job_id, status="fetching", step="cutting from the live buffer", source="buffer")
            inputs, have = buf.export(j["seconds"], work)
        else:
            buf = None
            with fetch_slots:
                update(job_id, status="fetching", step="reading the stream", source="direct")
                inputs, have = clip.fetch_window(j["url"], j["seconds"], work,
                                                 log=lambda m: update(job_id, step=m))
        seconds = min(j["seconds"], have)
        src_h = clip.source_height(inputs[0])
        note = None
        if src_h and src_h < 1080:
            note = (f"This stream only offered {src_h}p right now, so the clip is upscaled to 1080×1920 "
                    f"and won't be as sharp. ")
        if have < j["seconds"] - 0.5:
            note = (note or "") + f"Only {have:.0f}s was available, so this clip is shorter than the {j['seconds']:.0f}s you asked for."
            note += (" The buffer hadn't been recording that long yet." if buf
                     else " Arm the live buffer to clip up to 3 minutes.")
        update(job_id, status="queued", step="waiting for the encoder", seconds=round(seconds, 2),
               requested=j["seconds"], note=note, source_height=src_h)
        with render_slot:
            update(job_id, status="rendering", step="rendering", progress=0)
            out, prev, poster = clip_files(job_id)
            last = [0.0]

            def prog(p):
                if p - last[0] >= 0.02 or p >= 1:
                    last[0] = p
                    update(job_id, progress=round(p, 3))

            clip.render(inputs, have, seconds, j["mode"], out + ".part.mp4", j["cam"], progress=prog,
                        preview=prev + ".part.mp4")
            os.replace(prev + ".part.mp4", prev)
            os.replace(out + ".part.mp4", out)
            clip.make_poster(prev, poster, at=min(1.0, seconds / 2))
        if job_id not in jobs:  # deleted while rendering
            for p in clip_files(job_id):
                if os.path.exists(p):
                    os.remove(p)
            return
        update(job_id, status="done", step="", progress=1, size=os.path.getsize(out), finished=time.time())
    except clip.ClipError as e:
        update(job_id, status="error", error=str(e))
    except Exception as e:  # keep the app alive whatever happens in a job
        update(job_id, status="error", error=f"{type(e).__name__}: {e}")
    finally:
        shutil.rmtree(work, ignore_errors=True)


def backfill_previews():
    """Give clips made before previews existed a thumbnail and small preview."""
    for j in sorted(list(jobs.values()), key=lambda j: j["created"], reverse=True):
        if j["status"] != "done":
            continue
        out, prev, poster = clip_files(j["id"])
        try:
            if os.path.exists(out) and not os.path.exists(prev):
                with render_slot:
                    clip.make_preview(out, prev + ".part.mp4")
                    os.replace(prev + ".part.mp4", prev)
            if os.path.exists(prev) and not os.path.exists(poster):
                clip.make_poster(prev, poster)
        except clip.ClipError:
            pass


def run_overlay(job_id, png_bytes):
    """Re-render a finished clip with the text layer (or without, if png_bytes is None)."""
    out, prev, poster = clip_files(job_id)
    o_out, o_prev, o_poster, layer = extra_files(job_id)
    try:
        # First edit: keep the clean versions so the text can be changed or removed later.
        if not os.path.exists(o_out):
            shutil.copyfile(out, o_out)
            if os.path.exists(prev):
                shutil.copyfile(prev, o_prev)
            if os.path.exists(poster):
                shutil.copyfile(poster, o_poster)
        if png_bytes is None:
            for a, b in ((o_out, out), (o_prev, prev), (o_poster, poster)):
                if os.path.exists(a):
                    shutil.copyfile(a, b)
            for f in (layer,):
                if os.path.exists(f):
                    os.remove(f)
            update(job_id, status="done", step="", progress=1, size=os.path.getsize(out), text=None)
            return
        with open(layer, "wb") as f:
            f.write(png_bytes)
        update(job_id, status="rendering", step="waiting for the encoder", progress=0)
        with render_slot:
            update(job_id, step="adding text")
            last = [0.0]

            def prog(p):
                if p - last[0] >= 0.02 or p >= 1:
                    last[0] = p
                    update(job_id, progress=round(p, 3))

            clip.burn_overlay(o_out, layer, out + ".part.mp4", preview=prev + ".part.mp4", progress=prog)
            os.replace(prev + ".part.mp4", prev)
            os.replace(out + ".part.mp4", out)
            clip.make_poster(prev, poster)
        update(job_id, status="done", step="", progress=1, size=os.path.getsize(out))
    except Exception as e:
        # Leave the clip usable: put the last good version back.
        if os.path.exists(o_out) and not os.path.exists(out):
            shutil.copyfile(o_out, out)
        update(job_id, status="done", step="", progress=1, text_error=str(e))


# ---------- live buffers (one per stream, shared by everyone who armed it) ----------

def save_buffers():
    with lock:
        data = {k: {"url": b.url, "armed_at": b.armed_at, "users": sorted(e for e, kk in arms.items() if kk == k)}
                for k, b in buffers.items() if b.state != "stopped"}
    with open(BUF_STATE + ".tmp", "w") as f:
        json.dump(data, f)
    os.replace(BUF_STATE + ".tmp", BUF_STATE)


def on_buffer_change(key):
    def cb():
        b = buffers.get(key)
        if b and b.state == "stopped":
            with lock:
                for e, k in list(arms.items()):
                    if k == key:
                        arms.pop(e)
                        if b.reason not in ("disarmed", "nobody is using it"):
                            buf_notes[e] = b.reason
                buffers.pop(key, None)
        save_buffers()
    return cb


def arm(email, url, admin, armed_at=None):
    key = livebuf.video_key(url)
    disarm(email)
    with lock:
        b = buffers.get(key)
        if not b:
            if not admin and len(buffers) >= MAX_BUFFERS:
                raise HTTPException(429, f"The server is already recording {len(buffers)} streams. "
                                         "Try again later, or clip without the buffer (about 30s).")
            b = buffers[key] = livebuf.Buffer(url, os.path.join(BUF_DIR, safe(key)),
                                              on_change=on_buffer_change(key), armed_at=armed_at)
        arms[email] = key
        buf_notes.pop(email, None)
    save_buffers()
    return b


def disarm(email):
    with lock:
        key = arms.pop(email, None)
        b = buffers.get(key) if key else None
        still_used = key in arms.values()
    if b and not still_used:
        b.stop("nobody is using it")
    save_buffers()


def restore_buffers():
    try:
        with open(BUF_STATE) as f:
            data = json.load(f)
    except (FileNotFoundError, ValueError):
        data = {}
    shutil.rmtree(BUF_DIR, ignore_errors=True)  # leftovers from before a restart
    os.makedirs(BUF_DIR, exist_ok=True)
    for key, d in (data or {}).items():
        if time.time() - d["armed_at"] < livebuf.MAX_HOURS * 3600:
            for e in d.get("users", []):
                try:
                    arm(e, d["url"], True, d["armed_at"])
                except HTTPException:
                    pass


def buffer_view(email):
    key = arms.get(email)
    b = buffers.get(key) if key else None
    if b:
        st = b.status()
        st["shared_with"] = sum(1 for k in arms.values() if k == key) - 1
        return st
    note = buf_notes.get(email)
    return {"state": "stopped", "reason": note} if note else None


def safe(name):
    return "".join(c if c.isalnum() or c in "-_" else "_" for c in name)[:80]


# ---------- auto-clip (chat watchers) ----------

def save_watches():
    data = [{"url": w.url, **w.settings} for w in list(watches.values()) if w.state != "stopped"]
    with open(WATCH_STATE + ".tmp", "w") as f:
        json.dump(data, f, indent=1)
    os.replace(WATCH_STATE + ".tmp", WATCH_STATE)


def on_spike(w, reason):
    s = w.settings
    with lock:
        waiting = sum(1 for j in jobs.values() if j.get("auto") and j["status"] in ("queued", "fetching"))
    if waiting >= MAX_AUTO_QUEUE:
        w.log("skip", "Skipped: the encoder is busy with other auto-clips.")
        return
    j = start_job(s["owner"], w.url, s.get("seconds", 30), s.get("mode", "blur"), s.get("cam") or clip.parse_cam(
        "0.822,0.017,0.168,0.31"), auto=True, reason=reason, stream_title=w.title)
    w.log("clip", f"Clip started ({j['seconds']:.0f}s, {j['mode']}).")


def add_watch(url, settings):
    key = livebuf.video_key(url)
    if key in watches:
        return watches[key]
    if len(watches) >= MAX_WATCHES:
        raise HTTPException(429, f"Already watching {MAX_WATCHES} streams, the most this server can handle. "
                                 "Remove one first.")
    w = watches[key] = ChatWatcher(key, url, os.path.join(WATCH_DIR, safe(key)), settings, on_spike,
                                   on_change=save_watches)
    save_watches()
    return w


def restore_watches():
    try:
        with open(WATCH_STATE) as f:
            data = json.load(f)
    except (FileNotFoundError, ValueError):
        data = []
    shutil.rmtree(WATCH_DIR, ignore_errors=True)
    os.makedirs(WATCH_DIR, exist_ok=True)
    for d in data:
        url = d.pop("url")
        try:
            add_watch(url, d)
        except HTTPException:
            pass


# ---------- housekeeping ----------

def janitor():
    """Every few minutes: delete stray buffer folders, old screenshots and abandoned temp files."""
    while True:
        try:
            active = {os.path.basename(b.dir) for b in list(buffers.values())}
            for name in os.listdir(BUF_DIR):
                if name not in active:
                    shutil.rmtree(os.path.join(BUF_DIR, name), ignore_errors=True)
            watched = {os.path.basename(w.dir) for w in list(watches.values())}
            for name in os.listdir(WATCH_DIR):
                base = name[: -len(".cookies.txt")] if name.endswith(".cookies.txt") else name
                if base not in watched:
                    p = os.path.join(WATCH_DIR, name)
                    shutil.rmtree(p, ignore_errors=True) if os.path.isdir(p) else os.remove(p)
            now = time.time()
            for name in os.listdir(FRAMES):
                p = os.path.join(FRAMES, name)
                if now - os.path.getmtime(p) > 1800:
                    os.remove(p)
            for name in os.listdir(CLIPS):
                p = os.path.join(CLIPS, name)
                if ".part." in name and now - os.path.getmtime(p) > 3600:
                    os.remove(p)
            tmp = tempfile.gettempdir()
            for name in os.listdir(tmp):
                p = os.path.join(tmp, name)
                if name.startswith("clipper-") and now - os.path.getmtime(p) > 7200:
                    shutil.rmtree(p, ignore_errors=True)
        except Exception:
            pass
        time.sleep(300)


def cookies_failing():
    st = clip.COOKIE_STATE
    return st["last_bot"] > st["last_ok"]


def disk_free_gb():
    st = os.statvfs(DATA)
    return st.f_bavail * st.f_frsize / 1e9


def dir_mb(path):
    total = 0
    for root, _, files in os.walk(path):
        for f in files:
            try:
                total += os.path.getsize(os.path.join(root, f))
            except OSError:
                pass
    return round(total / 1048576, 1)


# ---------- app + auth ----------

app = FastAPI(title="Clipper", docs_url=None, redoc_url=None)
app.add_middleware(SessionMiddleware, secret_key=accounts.secret, session_cookie="clipper",
                   max_age=30 * 24 * 3600, same_site="lax", https_only=BASE_URL.startswith("https"))
load()
restore_buffers()
restore_watches()
threading.Thread(target=backfill_previews, daemon=True).start()
threading.Thread(target=janitor, daemon=True).start()


def session_user(request: Request):
    if DEV_USER:
        u = accounts.get(DEV_USER)
        if not u:
            accounts.users[DEV_USER] = {"email": DEV_USER, "name": DEV_USER.split("@")[0], "role": "user",
                                        "blocked": False, "created": time.time(), "last_login": time.time()}
            u = accounts.get(DEV_USER)
        return u
    email = request.session.get("email")
    u = accounts.get(email) if email else None
    if not u or u.get("blocked"):
        return None
    return u


def current_user(request: Request):
    u = session_user(request)
    if not u:
        raise HTTPException(401, "Please sign in.")
    u["admin"] = accounts.is_admin(u)
    return u


def admin_user(user=Depends(current_user)):
    if not user["admin"]:
        raise HTTPException(403, "Admins only.")
    return user


def own_job(job_id, user):
    j = jobs.get(job_id)
    if not j or (j.get("owner") != user["email"] and not user["admin"]):
        raise HTTPException(404, "No such clip.")
    return j


def serve(path, media_type, download_name=None):
    """Let nginx send files (fast, handles seeking); fall back to Python locally."""
    if not os.path.exists(path):
        raise HTTPException(404, "File not found.")
    if ACCEL:
        rel = os.path.relpath(path, DATA)
        headers = {"X-Accel-Redirect": "/_media/" + rel, "Content-Type": media_type,
                   "Cache-Control": "private, max-age=86400"}
        if download_name:
            headers["Content-Disposition"] = f'attachment; filename="{download_name}"'
        return Response(headers=headers)
    return FileResponse(path, media_type=media_type, filename=download_name,
                        headers={"Cache-Control": "private, max-age=86400"})


# ---------- pages ----------

@app.get("/")
def index(request: Request):
    page_ = "index.html" if session_user(request) else "login.html"
    return FileResponse(os.path.join(STATIC, page_), headers={"Cache-Control": "no-cache"})


@app.get("/admin")
def admin_page(request: Request):
    u = session_user(request)
    if not u:
        return RedirectResponse("/")
    if not accounts.is_admin(u):
        return HTMLResponse(message_page("That page is for admins."), status_code=403)
    return FileResponse(os.path.join(STATIC, "admin.html"), headers={"Cache-Control": "no-cache"})


@app.get("/login")
def login():
    try:
        return RedirectResponse(accounts.start())
    except ValueError as e:
        return HTMLResponse(message_page(str(e)), status_code=503)


@app.post("/logout")
def logout(request: Request):
    request.session.clear()
    return {"ok": True}


@app.get("/oauth/callback")
def oauth_callback(request: Request, state: str = "", error: str = ""):
    """One redirect URI for both Google sign-in and connecting the YouTube channel."""
    if error:
        return HTMLResponse(message_page(f"Google sign-in was cancelled or failed ({error})."), status_code=400)
    full = BASE_URL + "/oauth/callback?" + request.url.query
    if accounts.owns_state(state):
        try:
            user, nxt = accounts.finish(state, full)
        except Exception as e:
            return HTMLResponse(message_page(f"Couldn't sign you in: {e}"), status_code=400)
        request.session.clear()
        request.session["email"] = user["email"]
        return RedirectResponse(nxt or "/")
    u = session_user(request)
    if not u or not accounts.is_admin(u):
        return HTMLResponse(message_page("Only an admin can connect the YouTube channel."), status_code=403)
    try:
        channel = yt.finish_auth(state, full)
    except Exception as e:
        return HTMLResponse(message_page(f"Couldn't connect YouTube: {e}"), status_code=400)
    return HTMLResponse(message_page(f"Connected to {channel or 'your channel'}. Taking you back…", ok="/admin"))


def message_page(msg, ok=None):
    return (f"<!doctype html><meta charset=utf-8><meta name=viewport content='width=device-width'>"
            f"<title>Clipper</title><body style='background:#0e0f12;color:#e9ebf0;font:16px system-ui;"
            f"display:grid;place-items:center;min-height:90vh'><div style='max-width:560px;padding:16px'>"
            f"<p>{html.escape(msg)}</p><p><a style='color:#ff5c77' href='/'>Back to Clipper</a></p></div>"
            + (f"<script>setTimeout(()=>location.href='{ok}',1500)</script>" if ok else ""))


@app.get("/privacy")
def privacy():
    return FileResponse(os.path.join(STATIC, "privacy.html"))


# ---------- clips ----------

class ClipRequest(BaseModel):
    url: str = Field(min_length=8, max_length=500)
    seconds: float = Field(60, ge=5, le=MAX_SECONDS)
    mode: str = Field("blur", pattern="^(blur|crop|stack)$")
    cam: str = "0.822,0.017,0.168,0.31"


class UrlRequest(BaseModel):
    url: str = Field(min_length=8, max_length=500)


def check_url(url):
    u = url.strip()
    if not any(h in u for h in ("youtube.com/", "youtu.be/")):
        raise HTTPException(400, "That doesn't look like a YouTube link.")
    return u


@app.get("/api/me")
def me(user=Depends(current_user)):
    with lock:
        mine = [j for j in jobs.values() if j.get("owner") == user["email"]]
    return {"email": user["email"], "name": user.get("name"), "picture": user.get("picture"),
            "admin": user["admin"], "clip_limit": None if user["admin"] else USER_CLIPS,
            "clip_count": sum(1 for j in mine if j["status"] != "error"),
            "can_post": user["admin"] and yt.connected(), "channel": yt.channel if user["admin"] else None,
            "cookies": bool(clip.COOKIES and os.path.exists(clip.COOKIES)), "cookies_failing": cookies_failing(),
            "max_seconds": MAX_SECONDS,
            "buffer_max_hours": livebuf.MAX_HOURS}


@app.get("/api/clips")
def list_clips(user=Depends(current_user)):
    with lock:
        mine = [public(j) for j in jobs.values() if j.get("owner") == user["email"]]
    return sorted(mine, key=lambda j: j["created"], reverse=True)


@app.post("/api/clips")
def create_clip(req: ClipRequest, user=Depends(current_user)):
    url = check_url(req.url)
    try:
        cam = clip.parse_cam(req.cam)
    except clip.ClipError as e:
        raise HTTPException(400, str(e))
    if disk_free_gb() < MIN_FREE_GB:
        raise HTTPException(507, "The server is almost out of disk space. Ask the admin to free some up.")
    with lock:
        mine = [j for j in jobs.values() if j.get("owner") == user["email"]]
        if not user["admin"]:
            if sum(1 for j in mine if j["status"] != "error") >= USER_CLIPS:  # failed clips don't count
                raise HTTPException(403, f"You can keep {USER_CLIPS} clips. Delete one to make a new clip.")
            if any(j["status"] not in ("done", "error") for j in mine):
                raise HTTPException(429, "Your last clip is still being made. Wait for it to finish.")
    return public(start_job(user["email"], url, req.seconds, req.mode, cam))


def start_job(owner, url, seconds, mode, cam, **extra):
    job_id = time.strftime("%Y%m%d-%H%M%S-") + uuid.uuid4().hex[:6]
    with lock:
        jobs[job_id] = {"id": job_id, "owner": owner, "url": url, "seconds": seconds, "mode": mode, "cam": cam,
                        "status": "queued", "step": "starting", "progress": 0, "error": None,
                        "created": time.time(), "youtube": None, **extra}
    save()
    threading.Thread(target=run_job, args=(job_id,), daemon=True).start()
    return jobs[job_id]


@app.delete("/api/clips/{job_id}")
def delete_clip(job_id: str, user=Depends(current_user)):
    j = own_job(job_id, user)
    if j["status"] not in ("done", "error"):
        raise HTTPException(409, "That clip is still being made.")
    remove_clip(job_id)
    return {"ok": True}


@app.get("/files/{name}")
def get_clip_file(name: str, download: int = 0, user=Depends(current_user)):
    """/files/<id>.mp4 (full), <id>.preview.mp4, <id>.jpg (thumbnail), <id>.orig.jpg (thumbnail without text)."""
    for suffix, kind in ((".preview.mp4", "preview"), (".orig.jpg", "orig_poster"), (".mp4", "full"), (".jpg", "poster")):
        if name.endswith(suffix):
            job_id = name[: -len(suffix)]
            break
    else:
        raise HTTPException(404, "File not found.")
    own_job(job_id, user)
    out, prev, poster = clip_files(job_id)
    if kind == "full":
        return serve(out, "video/mp4", f"clip-{job_id}.mp4" if download else None)
    if kind == "preview":
        return serve(prev if os.path.exists(prev) else out, "video/mp4")
    if kind == "orig_poster":
        o = extra_files(job_id)[2]
        return serve(o if os.path.exists(o) else poster, "image/jpeg")
    return serve(poster, "image/jpeg")


@app.post("/api/frame")
def frame(req: UrlRequest, user=Depends(current_user)):
    url = check_url(req.url)
    name = f"{int(time.time())}-{uuid.uuid4().hex}.jpg"
    work = tempfile.mkdtemp(prefix="clipper-frame-")
    src = None
    try:
        b = buffers.get(livebuf.video_key(url))
        src = b.newest_video_segment(work) if b and b.matches(url) else None
        with fetch_slots:
            clip.grab_frame(url, os.path.join(FRAMES, name), source=src)
    except clip.ClipError as e:
        raise HTTPException(502, str(e))
    finally:
        shutil.rmtree(work, ignore_errors=True)
    return {"frame": f"/frames/{name}", "from_buffer": bool(src)}


@app.get("/frames/{name}")
def get_frame(name: str, user=Depends(current_user)):
    return serve(os.path.join(FRAMES, os.path.basename(name)), "image/jpeg")


# ---------- text & emoji ----------

class OverlayRequest(BaseModel):
    png: str = Field(min_length=100, max_length=4_000_000)   # data:image/png;base64,...
    layers: list = Field(default_factory=list, max_length=20)  # the editor's text boxes, to edit again later


@app.post("/api/clips/{job_id}/text")
def set_text(job_id: str, req: OverlayRequest, user=Depends(current_user)):
    import base64
    j = own_job(job_id, user)
    if j["status"] != "done":
        raise HTTPException(409, "That clip isn't ready.")
    if (j.get("youtube") or {}).get("state") == "uploading":
        raise HTTPException(409, "Wait for the YouTube upload to finish.")
    head, _, b64 = req.png.partition(",")
    if head != "data:image/png;base64":
        raise HTTPException(400, "The text layer must be a PNG.")
    try:
        png = base64.b64decode(b64, validate=True)
    except ValueError:
        raise HTTPException(400, "The text layer couldn't be read.")
    if not png.startswith(b"\x89PNG"):
        raise HTTPException(400, "The text layer must be a PNG.")
    update(job_id, status="rendering", step="adding text", progress=0, text=req.layers, text_error=None)
    threading.Thread(target=run_overlay, args=(job_id, png), daemon=True).start()
    return public(jobs[job_id])


@app.delete("/api/clips/{job_id}/text")
def remove_text(job_id: str, user=Depends(current_user)):
    j = own_job(job_id, user)
    if j["status"] != "done":
        raise HTTPException(409, "That clip isn't ready.")
    run_overlay(job_id, None)
    return public(jobs[job_id])


# ---------- buffer ----------

@app.get("/api/buffer")
def buffer_status(user=Depends(current_user)):
    return buffer_view(user["email"])


@app.post("/api/buffer")
def buffer_arm(req: UrlRequest, user=Depends(current_user)):
    arm(user["email"], check_url(req.url), user["admin"])
    return buffer_view(user["email"])


@app.delete("/api/buffer")
def buffer_disarm(user=Depends(current_user)):
    disarm(user["email"])
    buf_notes.pop(user["email"], None)
    return buffer_view(user["email"])


# ---------- auto-clip API (admins) ----------

class WatchRequest(BaseModel):
    url: str = Field(min_length=8, max_length=500)
    sensitivity: str = Field("medium", pattern="^(low|medium|high)$")
    cooldown: int = Field(120, ge=30, le=1800)
    seconds: float = Field(30, ge=10, le=MAX_SECONDS)
    mode: str = Field("blur", pattern="^(blur|crop|stack)$")
    cam: str = "0.822,0.017,0.168,0.31"


class WatchPatch(BaseModel):
    enabled: bool | None = None
    sensitivity: str | None = Field(None, pattern="^(low|medium|high)$")
    cooldown: int | None = Field(None, ge=30, le=1800)
    seconds: float | None = Field(None, ge=10, le=MAX_SECONDS)
    mode: str | None = Field(None, pattern="^(blur|crop|stack)$")
    cam: str | None = None


def get_watch(key):
    w = watches.get(key)
    if not w:
        raise HTTPException(404, "Not watching that stream.")
    return w


@app.get("/api/watches")
def list_watches(user=Depends(admin_user)):
    return {"watches": [w.status() for w in watches.values()], "max": MAX_WATCHES,
            "sensitivity": SENSITIVITY}


@app.post("/api/watches")
def create_watch(req: WatchRequest, user=Depends(admin_user)):
    url = check_url(req.url)
    try:
        cam = clip.parse_cam(req.cam)
    except clip.ClipError as e:
        raise HTTPException(400, str(e))
    w = add_watch(url, {"owner": user["email"], "enabled": True, "sensitivity": req.sensitivity,
                        "cooldown": req.cooldown, "seconds": req.seconds, "mode": req.mode, "cam": cam})
    return w.status()


@app.patch("/api/watches/{key}")
def update_watch(key: str, patch: WatchPatch, user=Depends(admin_user)):
    w = get_watch(key)
    fields = {k: v for k, v in patch.model_dump().items() if v is not None}
    if "cam" in fields:
        try:
            fields["cam"] = clip.parse_cam(fields["cam"])
        except clip.ClipError as e:
            raise HTTPException(400, str(e))
    w.settings.update(fields)
    save_watches()
    return w.status()


@app.post("/api/watches/{key}/clip")
def watch_clip_now(key: str, user=Depends(admin_user)):
    w = get_watch(key)
    w.fire("pressed Clip now", manual=True)
    return w.status()


@app.delete("/api/watches/{key}")
def delete_watch(key: str, user=Depends(admin_user)):
    w = watches.pop(key, None)
    if w:
        w.stop()
    save_watches()
    return {"ok": True}


# ---------- YouTube posting (admin's channel) ----------

class PostRequest(BaseModel):
    title: str = Field(min_length=1, max_length=100)
    description: str = Field("", max_length=5000)
    privacy: str = Field("private", pattern="^(private|unlisted|public)$")


def run_post(job_id, req):
    try:
        res = yt.upload(clip_files(job_id)[0], req.title, req.description, req.privacy,
                        progress=lambda p: update(job_id, youtube={**jobs[job_id]["youtube"], "progress": round(p, 3)}))
        update(job_id, youtube={**jobs[job_id]["youtube"], "state": "done", "progress": 1, **res})
    except Exception as e:
        update(job_id, youtube={**jobs[job_id]["youtube"], "state": "error", "error": str(e)})


@app.post("/api/clips/{job_id}/youtube")
def post_clip(job_id: str, req: PostRequest, user=Depends(admin_user)):
    j = own_job(job_id, user)
    if j["status"] != "done":
        raise HTTPException(404, "That clip isn't ready.")
    if (j.get("youtube") or {}).get("state") in ("uploading", "done"):
        raise HTTPException(409, "That clip is already posted or uploading.")
    if not yt.connected():
        raise HTTPException(400, "Connect YouTube first (Admin page).")
    update(job_id, youtube={"state": "uploading", "progress": 0, "title": req.title,
                            "description": req.description, "privacy": req.privacy,
                            "requested_privacy": req.privacy})
    threading.Thread(target=run_post, args=(job_id, req), daemon=True).start()
    return public(jobs[job_id])


# ---------- admin ----------

class TextUpload(BaseModel):
    text: str = Field(min_length=20, max_length=500_000)


class UserPatch(BaseModel):
    role: str | None = Field(None, pattern="^(admin|user)$")
    blocked: bool | None = None


class SettingsPatch(BaseModel):
    signups: str = Field(pattern="^(open|closed)$")


@app.get("/api/admin/overview")
def admin_overview(user=Depends(admin_user)):
    with lock:
        all_jobs = [public(j) for j in jobs.values()]
    per = {}
    for j in all_jobs:
        p = per.setdefault(j["owner"], {"clips": 0, "mb": 0.0})
        p["clips"] += 1
        p["mb"] += (j.get("size") or 0) / 1048576
    users = []
    for u in accounts.all():
        users.append({**u, "admin": accounts.is_admin(u), "owner": u["email"] in accounts.owner_admins,
                      "clips": per.get(u["email"], {}).get("clips", 0),
                      "mb": round(per.get(u["email"], {}).get("mb", 0), 1),
                      "armed": buffers[arms[u["email"]]].url if u["email"] in arms and arms[u["email"]] in buffers else None})
    with lock:
        bufs = [{**b.status(), "key": key, "users": sorted(e for e, k in arms.items() if k == key)} for key, b in buffers.items()]
    busy = [j for j in all_jobs if j["status"] not in ("done", "error")]
    return {
        "users": sorted(users, key=lambda u: -(u.get("last_login") or 0)),
        "clips": sorted(all_jobs, key=lambda j: j["created"], reverse=True),
        "buffers": bufs,
        "queue": len(busy),
        "disk": {"free_gb": round(disk_free_gb(), 1), "clips_mb": dir_mb(CLIPS), "buffer_mb": dir_mb(BUF_DIR),
                 "frames_mb": dir_mb(FRAMES)},
        "settings": accounts.settings,
        "limits": {"user_clips": USER_CLIPS, "max_buffers": MAX_BUFFERS},
        "youtube": {"connected": yt.connected(), "channel": yt.channel, "client": yt.has_client(),
                    "redirect_uri": yt.redirect_uri},
        "cookies": bool(clip.COOKIES and os.path.exists(clip.COOKIES)),
        "cookies_failing": cookies_failing(),
    }


@app.patch("/api/admin/users/{email}")
def admin_user_update(email: str, patch: UserPatch, user=Depends(admin_user)):
    fields = {k: v for k, v in patch.model_dump().items() if v is not None}
    if email.lower() == user["email"] and (fields.get("role") == "user" or fields.get("blocked")):
        raise HTTPException(400, "You can't remove your own admin access or block yourself.")
    try:
        u = accounts.update(email, **fields)
    except KeyError:
        raise HTTPException(404, "No such user.")
    except ValueError as e:
        raise HTTPException(400, str(e))
    if fields.get("blocked"):
        disarm(email.lower())
    return u


@app.delete("/api/admin/users/{email}/clips")
def admin_delete_user_clips(email: str, user=Depends(admin_user)):
    with lock:
        ids = [j["id"] for j in jobs.values() if j.get("owner") == email.lower() and j["status"] in ("done", "error")]
    for i in ids:
        remove_clip(i)
    return {"deleted": len(ids)}


@app.delete("/api/admin/clips/{job_id}")
def admin_delete_clip(job_id: str, user=Depends(admin_user)):
    j = jobs.get(job_id)
    if not j:
        raise HTTPException(404, "No such clip.")
    if j["status"] not in ("done", "error"):
        raise HTTPException(409, "That clip is still being made.")
    remove_clip(job_id)
    return {"ok": True}


@app.delete("/api/admin/buffers/{key}")
def admin_stop_buffer(key: str, user=Depends(admin_user)):
    b = buffers.get(key)
    if b:
        b.stop("stopped by the admin")
    return {"ok": True}


@app.patch("/api/admin/settings")
def admin_settings(patch: SettingsPatch, user=Depends(admin_user)):
    accounts.set_setting("signups", patch.signups)
    return accounts.settings


@app.post("/api/admin/cookies")
def set_cookies(req: TextUpload, user=Depends(admin_user)):
    text = req.text.replace("\r\n", "\n")
    lines = [l for l in text.split("\n") if l.strip() and not l.startswith("#")]
    if not any(".youtube.com" in l and len(l.split("\t")) >= 7 for l in lines):
        raise HTTPException(400, "That doesn't look like a cookies.txt export with YouTube cookies in it "
                                 "(Netscape format, exported while on youtube.com).")
    fd = os.open(clip.COOKIES + ".tmp", os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        f.write(text if text.startswith("# ") else "# Netscape HTTP Cookie File\n" + text)
    os.replace(clip.COOKIES + ".tmp", clip.COOKIES)
    shutil.copyfile(clip.COOKIES, clip.COOKIES + ".uploaded")  # pristine copy to fall back on
    os.chmod(clip.COOKIES + ".uploaded", 0o600)
    clip.COOKIE_STATE["last_bot"] = 0
    return {"ok": True}


@app.delete("/api/admin/cookies")
def delete_cookies(user=Depends(admin_user)):
    for p in (clip.COOKIES, clip.COOKIES + ".uploaded"):
        try:
            os.remove(p)
        except FileNotFoundError:
            pass
    return {"ok": True}


@app.post("/api/admin/youtube/client")
def youtube_client(req: TextUpload, user=Depends(admin_user)):
    try:
        yt.save_client(req.text)
    except ValueError as e:
        raise HTTPException(400, str(e))
    return {"ok": True}


@app.get("/oauth/start")
def oauth_start(user=Depends(admin_user)):
    try:
        return RedirectResponse(yt.start_auth())
    except ValueError as e:
        raise HTTPException(400, str(e))


@app.delete("/api/admin/youtube")
def youtube_disconnect(user=Depends(admin_user)):
    yt.disconnect()
    return {"ok": True}
