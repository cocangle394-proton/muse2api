#!/usr/bin/env bash
# Start Tailscale on this machine and join the tailnet as an exit node.
# Auth key sources, first one found wins:
#   1. $TAILSCALE_AUTHKEY environment variable (e.g. a GitHub Codespace secret)
#   2. $HOME/.config/tailscale-authkey file (chmod 600, never committed)
# With a key, the node joins the tailnet without browser approval.
# Without a key it falls back to interactive login.

set -euo pipefail

if ! command -v tailscale >/dev/null 2>&1; then
  echo "Installing Tailscale..."
  curl -fsSL https://tailscale.com/install.sh | sh
fi

if ! pgrep -f '[t]ailscaled.*tun=userspace-networking' >/dev/null 2>&1; then
  echo "Starting tailscaled..."
  sudo nohup tailscaled --tun=userspace-networking \
    >/tmp/tailscaled.log 2>&1 &
fi

echo "Waiting for tailscaled..."
for attempt in {1..15}; do
  if tailscale ip -4 >/dev/null 2>&1; then
    break
  fi
  sleep 1
done

if ! tailscale ip -4 >/dev/null 2>&1; then
  # Not logged in yet is NOT fatal: the auth-key login below is exactly
  # what brings a logged-out node back. Only give up when no key is
  # available to log in with.
  if [ -z "${TAILSCALE_AUTHKEY:-}" ] && [ ! -f "$HOME/.config/tailscale-authkey" ]; then
    echo "tailscaled did not become ready and no auth key is available (set TAILSCALE_AUTHKEY)." >&2
    echo "Log: /tmp/tailscaled.log" >&2
    exit 1
  fi
  echo "Not logged in yet — will log in with the auth key below."
fi

AUTHKEY="${TAILSCALE_AUTHKEY:-}"
if [ -z "$AUTHKEY" ] && [ -f "$HOME/.config/tailscale-authkey" ]; then
  AUTHKEY="$(tr -d '[:space:]' < "$HOME/.config/tailscale-authkey")"
fi
AUTHKEY="$(printf '%s' "$AUTHKEY" | tr -d '[:space:]')"

if [ -n "$AUTHKEY" ]; then
  echo "Connecting to Tailscale with auth key..."
  sudo tailscale up --reset --auth-key="$AUTHKEY" --ssh --advertise-exit-node
else
  echo "No auth key found (set TAILSCALE_AUTHKEY); connecting interactively..."
  sudo tailscale up --ssh --advertise-exit-node
fi

if ! tailscale ip -4 >/dev/null 2>&1; then
  echo "tailscale up did not connect. Check the auth key and /tmp/tailscaled.log" >&2
  exit 1
fi

echo "Advertising this Codespace as an exit node..."
sudo tailscale set --advertise-exit-node

echo
echo "Tailscale is ready."
echo "Codespace IP: $(tailscale ip -4)"
tailscale status
