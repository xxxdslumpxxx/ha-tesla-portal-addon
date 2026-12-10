#!/bin/sh
set -e

CF_TOKEN=""
BRIDGE_SECRET=""
REGISTER_URL=""
if [ -f /data/options.json ]; then
    CF_TOKEN=$(jq -r '.cloudflare_tunnel_token // empty' /data/options.json)
    BRIDGE_SECRET=$(jq -r '.bridge_secret // empty' /data/options.json)
    REGISTER_URL=$(jq -r '.portal_register_url // empty' /data/options.json)
fi

echo "[Tesla Portal] Avvio tesla_bridge.py sulla porta 8765..."
python3 /app/tesla_bridge.py &
BRIDGE_PID=$!

sleep 2

if [ -n "$CF_TOKEN" ]; then
    echo "[Tesla Portal] Avvio Cloudflare Named Tunnel (URL fisso 24/7)..."
    cloudflared tunnel --no-autoupdate run --token "$CF_TOKEN" &
else
    echo "[Tesla Portal] Avvio Cloudflare Quick Tunnel con auto-sync verso il portale..."
    LOG_FILE="/tmp/cloudflared.log"
    rm -f "$LOG_FILE"
    touch "$LOG_FILE"

    # Watcher che registra automaticamente il nuovo URL Quick Tunnel sul portale Aruba
    (
        LAST_URL=""
        while true; do
            CUR_URL=$(grep -oE 'https://[a-z0-9-]+\.trycloudflare\.com' "$LOG_FILE" | tail -n 1 || true)
            if [ -n "$CUR_URL" ] && [ "$CUR_URL" != "$LAST_URL" ]; then
                echo "[Tesla Portal] Rilevato URL Tunnel: $CUR_URL"
                if [ -n "$REGISTER_URL" ] && [ -n "$BRIDGE_SECRET" ]; then
                    sleep 3
                    RESP=$(curl -sS --max-time 10 -X POST \
                        -H "Authorization: Bearer $BRIDGE_SECRET" \
                        -H "X-Bridge-Secret: $BRIDGE_SECRET" \
                        -H "Content-Type: application/json" \
                        -d "{\"url\":\"$CUR_URL\"}" \
                        "$REGISTER_URL" || true)
                    echo "[Tesla Portal] Auto-sync portale risposta: $RESP"
                    if echo "$RESP" | grep -q '"success":true'; then
                        LAST_URL="$CUR_URL"
                    fi
                else
                    LAST_URL="$CUR_URL"
                fi
            fi
            sleep 5
        done
    ) &

    cloudflared tunnel --no-autoupdate --url http://127.0.0.1:8765 2>&1 | tee -a "$LOG_FILE" &
fi

wait $BRIDGE_PID
