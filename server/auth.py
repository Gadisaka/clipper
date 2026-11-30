"""
Accounts: "Continue with Google" sign-in, users, roles and site settings.

Reuses the same Google OAuth client as YouTube posting (and the same redirect URI), with only the
basic sign-in scopes, so other people see a normal Google sign-in screen.

Files in the data dir:
    users.json      {email: {email, name, picture, role, blocked, created, last_login}}
    settings.json   {"signups": "open" | "closed"}
    session_secret  key that signs the login cookie
"""
import json
import os
import secrets
import threading
import time

os.environ.setdefault("OAUTHLIB_RELAX_TOKEN_SCOPE", "1")  # Google returns the scopes in a different spelling

from google.auth.transport.requests import Request as GoogleRequest  # noqa: E402
from google.oauth2 import id_token  # noqa: E402
from google_auth_oauthlib.flow import Flow  # noqa: E402

LOGIN_SCOPES = ["openid", "https://www.googleapis.com/auth/userinfo.email",
                "https://www.googleapis.com/auth/userinfo.profile"]


class Accounts:
    def __init__(self, data_dir, client_path, redirect_uri, admin_emails):
        self.users_path = os.path.join(data_dir, "users.json")
        self.settings_path = os.path.join(data_dir, "settings.json")
        self.client_path = client_path
        self.redirect_uri = redirect_uri
        self.owner_admins = {e.strip().lower() for e in admin_emails if e.strip()}
        self.lock = threading.Lock()
        self.pending = {}   # state -> (Flow, created)
        self.users = self._read(self.users_path, {})
        self.settings = {"signups": "open", **self._read(self.settings_path, {})}
        for e in self.owner_admins:
            if e in self.users:
                self.users[e]["role"] = "admin"
        secret_path = os.path.join(data_dir, "session_secret")
        if not os.path.exists(secret_path):
            self._write(secret_path, secrets.token_urlsafe(48), raw=True)
        with open(secret_path) as f:
            self.secret = f.read().strip()

    # ---------- users ----------

    def get(self, email):
        u = self.users.get((email or "").lower())
        return dict(u) if u else None

    def is_admin(self, user):
        return bool(user) and (user["role"] == "admin" or user["email"] in self.owner_admins)

    def all(self):
        with self.lock:
            return [dict(u) for u in self.users.values()]

    def update(self, email, **fields):
        email = email.lower()
        with self.lock:
            if email not in self.users:
                raise KeyError(email)
            if email in self.owner_admins and (fields.get("role") == "user" or fields.get("blocked")):
                raise ValueError("That's an owner account; it always stays an unblocked admin.")
            self.users[email].update(fields)
            self._write(self.users_path, self.users)
        return self.get(email)

    def set_setting(self, key, value):
        with self.lock:
            self.settings[key] = value
            self._write(self.settings_path, self.settings)

    # ---------- Google sign-in ----------

    def ready(self):
        return os.path.exists(self.client_path)

    def start(self, next_url="/"):
        if not self.ready():
            raise ValueError("Google sign-in isn't set up yet.")
        flow = Flow.from_client_secrets_file(self.client_path, scopes=LOGIN_SCOPES, redirect_uri=self.redirect_uri)
        state = "login." + secrets.token_urlsafe(24)
        url, _ = flow.authorization_url(state=state, prompt="select_account")
        with self.lock:
            self.pending = {k: v for k, v in self.pending.items() if time.time() - v[1] < 900}
            self.pending[state] = (flow, time.time(), next_url)
        return url

    def owns_state(self, state):
        return state.startswith("login.")

    def finish(self, state, callback_url):
        """Complete sign-in. Returns (user, next_url) or raises ValueError with a message for the person."""
        with self.lock:
            entry = self.pending.pop(state, None)
        if not entry:
            raise ValueError("That sign-in link expired. Please try again.")
        flow, _, next_url = entry
        flow.fetch_token(authorization_response=callback_url)
        info = id_token.verify_oauth2_token(flow.credentials.id_token, GoogleRequest(),
                                            flow.client_config["client_id"], clock_skew_in_seconds=10)
        email = (info.get("email") or "").lower()
        if not email or not info.get("email_verified"):
            raise ValueError("Your Google account has no verified email address.")
        now = time.time()
        with self.lock:
            u = self.users.get(email)
            if not u:
                if self.settings.get("signups") != "open" and email not in self.owner_admins:
                    raise ValueError("Sign-ups are closed right now. Ask the admin to let you in.")
                u = self.users[email] = {"email": email, "role": "user", "blocked": False, "created": now}
            if email in self.owner_admins:
                u["role"], u["blocked"] = "admin", False
            if u.get("blocked"):
                raise ValueError("This account has been blocked by the admin.")
            u.update(name=info.get("name") or email.split("@")[0], picture=info.get("picture"), last_login=now)
            self._write(self.users_path, self.users)
        return dict(u), next_url

    # ---------- files ----------

    @staticmethod
    def _read(path, default):
        try:
            with open(path) as f:
                return json.load(f)
        except (FileNotFoundError, ValueError):
            return default

    @staticmethod
    def _write(path, data, raw=False):
        fd = os.open(path + ".tmp", os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as f:
            f.write(data) if raw else json.dump(data, f, indent=1)
        os.replace(path + ".tmp", path)
