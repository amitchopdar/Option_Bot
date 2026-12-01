#!/usr/bin/env bash
# Run from your Mac inside /Users/kamalasahu/Option-Bot to sync code to your OCI VM.
# Usage: ./scripts/deploy_to_oci.sh <OCI_RESERVED_IP> [SSH_KEY_PATH] [SSH_USER]
set -euo pipefail

if [[ $# -lt 1 ]]; then
  echo "Usage: $0 <OCI_RESERVED_IP> [SSH_KEY_PATH] [SSH_USER]"
  exit 1
fi

OCI_IP="$1"
SSH_KEY="${2:-}"
SSH_USER="${3:-ubuntu}"
LOCAL_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
REMOTE_DIR="~/Option-Bot"

SSH_OPTS=(-o StrictHostKeyChecking=accept-new)
if [[ -n "${SSH_KEY}" ]]; then
  SSH_OPTS+=(-i "${SSH_KEY}")
fi

echo "==> Creating ${REMOTE_DIR} on ${SSH_USER}@${OCI_IP}..."
ssh "${SSH_OPTS[@]}" "${SSH_USER}@${OCI_IP}" "mkdir -p ${REMOTE_DIR}"

echo "==> Syncing Option-Bot files (excluding .env, venv, data, keys, caches)..."
rsync -avz \
  --exclude='.env' \
  --exclude='venv/' \
  --exclude='data/' \
  --exclude='*.key' \
  --exclude='*.pem' \
  --exclude='__pycache__/' \
  --exclude='.pytest_cache/' \
  -e "ssh ${SSH_OPTS[*]}" \
  "${LOCAL_DIR}/" "${SSH_USER}@${OCI_IP}:${REMOTE_DIR}/"

echo "==> Done! If this is your first deploy, SSH in and run:"
echo "    cd ~/Option-Bot && bash scripts/setup_oci.sh"
