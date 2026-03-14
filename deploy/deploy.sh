#!/usr/bin/env bash
#
# Deploy the bot to a droplet.
#
# Usage:
#   bash deploy/deploy.sh --host <ip>
#   bash deploy/deploy.sh --host <ip> --branch feature/triage
#   bash deploy/deploy.sh --host <ip> --runtime finch
#
set -euo pipefail

HOST=""
BRANCH="main"
RUNTIME="docker"

while [[ $# -gt 0 ]]; do
    case "$1" in
        --host)    HOST="$2";    shift 2;;
        --branch)  BRANCH="$2";  shift 2;;
        --runtime) RUNTIME="$2"; shift 2;;
        *) echo "Unknown arg: $1"; exit 1;;
    esac
done

if [ -z "$HOST" ]; then
    echo "Missing required arg: --host"
    exit 1
fi

echo "=== Deploying to $HOST (branch: $BRANCH, runtime: $RUNTIME) ==="

ssh root@"$HOST" bash -s <<REMOTE
set -euo pipefail
cd /opt/telegram-bot
git fetch origin
git checkout $BRANCH
git pull origin $BRANCH
$RUNTIME compose up -d --build
REMOTE

echo ""
echo "=== Deploy complete ==="
echo "  Logs: ssh root@$HOST 'cd /opt/telegram-bot && $RUNTIME compose logs -f'"
