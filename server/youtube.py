"""
YouTube posting: one-time Google sign-in (OAuth), then uploads through the YouTube Data API.

Files in the data dir (owner-only):
    youtube_client.json  the OAuth client you download from Google Cloud
    youtube_token.json   the saved sign-in (refresh token) for your channel
"""
import json
import os
import secrets
import threading
import time

from google.auth.transport.requests import Request
from google.oauth2.credentials import Credentials
from google_auth_oauthlib.flow import Flow
from googleapiclient.discovery import build
from googleapiclient.errors import HttpError
from googleapiclient.http import MediaFileUpload

SCOPES = ["https://www.googleapis.com/auth/youtube.upload",
          "https://www.googleapis.com/auth/youtube.readonly"]


class YouTube:
    def __init__(self, data_dir, base_url):
        self.client_path = os.path.join(data_dir, "youtube_client.json")
        self.token_path = os.path.join(data_dir, "youtube_token.json")
        self.redirect_uri = base_url.rstrip("/") + "/oauth/callback"
        self.pending = {}      # state -> Flow, while a sign-in is in progress
        self.lock = threading.Lock()
        self.channel = None
        self._load_channel()

    # ---------- setup ----------

    def has_client(self):
        return os.path.exists(self.client_path)

    def save_client(self, text):
        try:
            data = json.loads(text)
        except ValueError:
            raise ValueError("That file isn't valid JSON. Download the OAuth client JSON from Google Cloud.")
        conf = data.get("web") or data.get("installed")
        if not conf or "client_id" not in conf or "client_secret" not in conf:
            raise ValueError("That JSON doesn't look like a Google OAuth client file (no client_id/client_secret).")
        if "web" not in data:
            raise ValueError("This is a Desktop-app client. Create the OAuth client with type "
                             "\"Web application\" instead.")
        if self.redirect_uri not in conf.get("redirect_uris", []):
            raise ValueError(f"Add this exact Authorized redirect URI to the OAuth client in Google Cloud, "
                             f"then download the JSON again: {self.redirect_uri}")
        self._write(self.client_path, data)

    def connected(self):
        return self._creds() is not None

    def start_auth(self):
        if not self.has_client():
            raise ValueError("Upload the Google OAuth client JSON first.")
        flow = Flow.from_client_secrets_file(self.client_path, scopes=SCOPES, redirect_uri=self.redirect_uri)
        state = secrets.token_urlsafe(24)
        url, _ = flow.authorization_url(access_type="offline", prompt="consent",
                                        include_granted_scopes="true", state=state)
        with self.lock:
            # forget abandoned attempts
            self.pending = {k: v for k, v in self.pending.items() if time.time() - v[1] < 900}
            self.pending[state] = (flow, time.time())
        return url

    def finish_auth(self, state, full_callback_url):
        with self.lock:
            entry = self.pending.pop(state, None)
        if not entry:
            raise ValueError("That sign-in link expired or didn't start here. Click Connect YouTube again.")
        flow = entry[0]
        flow.fetch_token(authorization_response=full_callback_url)
        creds = flow.credentials
        if not creds.refresh_token:
            raise ValueError("Google didn't return a refresh token. Remove Clipper's access at "
                             "myaccount.google.com/permissions and connect again.")
        self._write(self.token_path, json.loads(creds.to_json()))
        self._load_channel(force=True)
        return self.channel

    def disconnect(self):
        for p in (self.token_path,):
            try:
                os.remove(p)
            except FileNotFoundError:
                pass
        self.channel = None

    # ---------- upload ----------

    def upload(self, path, title, description, privacy, progress=None):
        creds = self._creds()
        if not creds:
            raise ValueError("YouTube isn't connected.")
        yt = build("youtube", "v3", credentials=creds, cache_discovery=False)
        body = {
            "snippet": {"title": title[:100], "description": description[:5000], "categoryId": "20"},  # Gaming
            "status": {"privacyStatus": privacy, "selfDeclaredMadeForKids": False},
        }
        media = MediaFileUpload(path, mimetype="video/mp4", chunksize=8 * 1024 * 1024, resumable=True)
        req = yt.videos().insert(part="snippet,status", body=body, media_body=media)
        resp, retries = None, 0
        while resp is None:
            try:
                status, resp = req.next_chunk()
                retries = 0
                if status and progress:
                    progress(status.progress())
            except HttpError as e:
                if e.resp.status in (500, 502, 503, 504) and retries < 5:
                    retries += 1
                    time.sleep(2 ** retries)
                    continue
                raise ValueError(explain(e))
        return {"video_id": resp["id"], "url": f"https://youtube.com/shorts/{resp['id']}",
                "privacy": resp.get("status", {}).get("privacyStatus", privacy)}

    # ---------- internals ----------

    def _creds(self):
        if not os.path.exists(self.token_path):
            return None
        try:
            creds = Credentials.from_authorized_user_file(self.token_path, SCOPES)
            if not creds.valid and creds.refresh_token:
                creds.refresh(Request())
                self._write(self.token_path, json.loads(creds.to_json()))
            return creds if creds.valid else None
        except Exception:
            return None

    def _load_channel(self, force=False):
        if self.channel and not force:
            return
        creds = self._creds()
        if not creds:
            return
        try:
            yt = build("youtube", "v3", credentials=creds, cache_discovery=False)
            items = yt.channels().list(part="snippet", mine=True).execute().get("items", [])
            if items:
                sn = items[0]["snippet"]
                self.channel = sn.get("customUrl") or sn.get("title")
        except Exception:
            self.channel = self.channel or "connected"

    @staticmethod
    def _write(path, data):
        fd = os.open(path + ".tmp", os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as f:
            json.dump(data, f)
        os.replace(path + ".tmp", path)


def explain(e):
    try:
        reason = json.loads(e.content)["error"]["errors"][0].get("reason", "")
        msg = json.loads(e.content)["error"].get("message", "")
    except Exception:
        reason, msg = "", str(e)
    if reason in ("quotaExceeded", "rateLimitExceeded", "uploadLimitExceeded"):
        return "YouTube's daily upload limit for this API project is used up. It resets at midnight Pacific time."
    if reason in ("forbidden", "insufficientPermissions"):
        return "Google refused the upload. Disconnect and connect YouTube again. (" + msg + ")"
    return f"YouTube error: {msg or reason}"
