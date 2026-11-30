#!/usr/bin/env bash
# Push the code to the VPS and restart the service. Safe to re-run.
set -euo pipefail
cd "$(dirname "$0")/.."
# Your server's address stays out of git: put CLIPPER_HOST (and optionally CLIPPER_KEY) in deploy/local.env.
# shellcheck disable=SC1091
[ -f deploy/local.env ] && . deploy/local.env
HOST="${CLIPPER_HOST:?Set CLIPPER_HOST, e.g. root@203.0.113.5, in deploy/local.env or the environment}"
KEY="${CLIPPER_KEY:-$HOME/.ssh/clipper_vps}"
SSH="ssh -i $KEY -o IdentitiesOnly=yes"

rsync -az --delete -e "$SSH" \
  --exclude .venv --exclude data --exclude clips --exclude bin --exclude __pycache__ --exclude '.DS_Store' \
  --exclude .git --exclude .github --exclude DASHBOARD_LOGIN.txt --exclude deploy/local.env \
  ./ "$HOST:/opt/clipper/"

$SSH "$HOST" bash -s <<'REMOTE'
set -euo pipefail
cd /opt/clipper
[ -d .venv ] || python3 -m venv .venv
.venv/bin/pip install -q --disable-pip-version-check -U -r requirements.txt
chown -R clipper:clipper /opt/clipper
install -m 644 deploy/clipper.service /etc/systemd/system/clipper.service
systemctl daemon-reload
systemctl enable -q clipper
systemctl restart clipper
sleep 2
systemctl is-active clipper
REMOTE
