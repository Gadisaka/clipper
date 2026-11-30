# Security

Clipper runs yt-dlp and ffmpeg on a server for anyone who signs in with Google, and it can post to a YouTube channel. This page explains what protects that and how to report a problem.

## Reporting a vulnerability

Please **don't open a public issue** for security problems. Report them privately through [GitHub security advisories](https://github.com/gadisaka/clipper/security/advisories/new) with steps to reproduce, and allow time for a fix before disclosing.

## Threat model

| Threat | Protection |
|---|---|
| Making the server fetch something other than YouTube | Links must be `https` on a YouTube host (`youtube.com`, `www`, `m`, `music`, `youtu.be`) with no user name or port. They're cleaned up first and passed to yt-dlp after `--`, so they can never be read as options. |
| Seeing or deleting someone else's clips | Every clip has an owner. Clip files, previews, thumbnails and text edits are only served after the app checks the owner (or an admin). nginx sends files only through `X-Accel-Redirect` and never serves the media folder directly. |
| Posting to the YouTube channel | Only owner admins (`CLIPPER_ADMINS`) and users an admin promotes can connect or post to the channel. Other users only get Google's basic sign-in scopes. |
| Forged or stolen login cookies | The session cookie is signed with a random secret kept in the data folder, is `HttpOnly`, `SameSite=Lax` and HTTPS-only, and expires after 30 days. Blocked users are signed out on their next request. |
| One user hogging the server | Non-admins keep 5 clips, make one at a time, and share a cap of 3 live buffers. Renders run one at a time, and systemd caps the service at 1.5 CPUs and 1.5 GB of memory. New clips stop when disk space runs low. |
| Secrets leaking | Cookies, the OAuth client and tokens, the session secret and user data live in the data folder, outside the code and outside git. The server address for deploys lives in `deploy/local.env`, also outside git. |
| A compromised service | It runs as its own `clipper` user with `NoNewPrivileges`, `ProtectSystem=full` and `PrivateTmp`, and can only write to `/var/lib/clipper`. |

## What's still up to you

- **YouTube cookies are a logged-in session.** Use a separate Google account for them, not your main one.
- **Signups are open by default.** Anyone with a Google account can use the server's CPU within the limits above. Close signups on the admin page if you don't want that.
- **Respect creators.** Clipping and reposting someone else's stream can break YouTube's terms or copyright. Get permission or stick to your own streams.

> [!IMPORTANT]
> Clipper is a personal project and has **not** had a professional security audit.
