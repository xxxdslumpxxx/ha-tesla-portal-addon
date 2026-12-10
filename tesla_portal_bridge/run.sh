#!/bin/sh
set -e

CF_TOKEN=""
if [ -f /data/options.json ]; then
    CF_TOKEN=$(jq -r '.cloudflare_tunnel_token // empty' /data/options.json)
fi

echo "[Tesla Portal] Avvio tesla_bridge.py sulla porta 8765..."
python3 /app/tesla_bridge.py &
BRIDGE_PID=$!

sleep 2

if [ -n "$CF_TOKEN" ]; then
    echo "[Tesla Portal] Avvio Cloudflare Named Tunnel (URL fisso 24/7)..."
    cloudflared tunnel --no-autoupdate run --token "$CF_TOKEN" &
else
    echo "[Tesla Portal] Avvio Cloudflare Quick Tunnel..."
    cloudflared tunnel --no-autoupdate --url http://127.0.0.1:8765 &
fi

wait $BRIDGE_PID
