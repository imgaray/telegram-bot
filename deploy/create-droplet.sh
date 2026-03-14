#!/usr/bin/env bash
#
# Create a Digital Ocean droplet with Docker and clone the bot repo.
#
# Prerequisites:
#   brew install doctl
#   doctl auth init
#
# Usage:
#   bash deploy/create-droplet.sh \
#     --repo "https://github.com/user/telegram-bot.git" \
#     [--name telegram-bot] \
#     [--region nyc1]
#
set -euo pipefail

NAME="telegram-bot"
REGION="nyc1"
# Docker pre-installed image
SIZE="s-1vcpu-1gb"
IMAGE="docker-20-04"
REPO_URL="https://github.com/imgaray/telegram-bot.git"

while [[ $# -gt 0 ]]; do
    case "$1" in
        --repo)   REPO_URL="$2"; shift 2;;
        --name)   NAME="$2";     shift 2;;
        --region) REGION="$2";   shift 2;;
        *) echo "Unknown arg: $1"; exit 1;;
    esac
done

if [ -z "$REPO_URL" ]; then
    echo "Missing required arg: --repo"
    exit 1
fi

SSH_KEY=$(doctl compute ssh-key list --format ID --no-header | head -1)
if [ -z "$SSH_KEY" ]; then
    echo "Error: No SSH keys found in your DO account."
    echo "Add one: doctl compute ssh-key import mykey --public-key-file ~/.ssh/id_ed25519.pub"
    exit 1
fi

echo "Creating droplet: $NAME ($REGION, $SIZE)"
doctl compute droplet create "$NAME" \
    --region "$REGION" \
    --size "$SIZE" \
    --image "$IMAGE" \
    --ssh-keys "$SSH_KEY" \
    --tag-name telegram-bot \
    --wait

IP=$(doctl compute droplet get "$NAME" --format PublicIPv4 --no-header)
echo "Droplet IP: $IP"

echo "Waiting for SSH..."
for i in $(seq 1 30); do
    ssh -o StrictHostKeyChecking=no -o ConnectTimeout=5 root@"$IP" true 2>/dev/null && break
    sleep 2
done

echo "Cloning repo..."
ssh root@"$IP" "git clone $REPO_URL /opt/telegram-bot"

echo ""
echo "=== Droplet ready ==="
echo "  IP: $IP"
echo ""
echo "Next steps:"
echo "  1. scp .env root@$IP:/opt/telegram-bot/.env"
echo "  2. scp members.jsonl root@$IP:/opt/telegram-bot/"
echo "  3. scp -r agents/ root@$IP:/opt/telegram-bot/agents/"
echo "  4. bash deploy/deploy.sh --host $IP"
