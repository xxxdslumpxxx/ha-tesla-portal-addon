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
    wait $BRIDGE_PID
    exit $?
fi

echo "[Tesla Portal] Avvio Cloudflare Quick Tunnel con Auto-Sync + Watchdog Self-Healing..."
LOG_FILE="/tmp/cloudflared.log"

register_url() {
    URL="$1"
    if [ -n "$REGISTER_URL" ] && [ -n "$BRIDGE_SECRET" ]; then
        RESP=$(curl -sS --max-time 10 -X POST \
            -H "Authorization: Bearer $BRIDGE_SECRET" \
            -H "X-Bridge-Secret: $BRIDGE_SECRET" \
            -H "Content-Type: application/json" \
            -d "{\"url\":\"$URL\"}" \
            "$REGISTER_URL" || true)
        echo "[Tesla Portal] Auto-sync portale risposta: $RESP"
        echo "$RESP" | grep -q '"success":true'
        return $?
    fi
    return 0
}

# Loop supervisore self-healing: riavvia automaticamente cloudflared se il Quick Tunnel scade ("Tunnel not found") o non risponde su /health
while kill -0 "$BRIDGE_PID" 2>/dev/null; do
    rm -f "$LOG_FILE"
    touch "$LOG_FILE"

    cloudflared tunnel --no-autoupdate --url http://127.0.0.1:8765 >"$LOG_FILE" 2>&1 &
    CF_PID=$!
    echo "[Tesla Portal] Avviato cloudflared (PID=$CF_PID)"

    LAST_URL=""
    FAIL_COUNT=0
    TICK=0

    while kill -0 "$CF_PID" 2>/dev/null && kill -0 "$BRIDGE_PID" 2>/dev/null; do
        sleep 5
        TICK=$((TICK + 1))

        CUR_URL=$(grep -oE 'https://[a-z0-9-]+\.trycloudflare\.com' "$LOG_FILE" | tail -n 1 || true)

        # 1) Registra subito il nuovo URL su Aruba appena appare
        if [ -n "$CUR_URL" ] && [ "$CUR_URL" != "$LAST_URL" ]; then
            echo "[Tesla Portal] Rilevato nuovo URL Tunnel: $CUR_URL"
            sleep 3
            if register_url "$CUR_URL"; then
                LAST_URL="$CUR_URL"
                FAIL_COUNT=0
            fi
        fi

        # 2) Controllo immediato se Cloudflare segnala tunnel scaduto/revocato ("Tunnel not found")
        if tail -n 20 "$LOG_FILE" | grep -qE "Tunnel not found|Unauthorized: Tunnel"; then
            echo "[Tesla Portal] [SELF-HEAL] Rilevato tunnel scaduto nei log ('Tunnel not found') -> ricreo subito un nuovo tunnel!"
            break
        fi

        # 3) Healthcheck attivo end-to-end ogni 60s (12 tick * 5s)
        if [ $((TICK % 12)) -eq 0 ]; then
            if [ -z "$LAST_URL" ]; then
                FAIL_COUNT=$((FAIL_COUNT + 1))
                echo "[Tesla Portal] [SELF-HEAL] Nessun URL tunnel ancora attivo (fail $FAIL_COUNT/2)"
            else
                if curl -sf --max-time 8 "$LAST_URL/health" | grep -q '"ok": true'; then
                    FAIL_COUNT=0
                else
                    FAIL_COUNT=$((FAIL_COUNT + 1))
                    echo "[Tesla Portal] [SELF-HEAL] Healthcheck fallito su $LAST_URL/health (fail $FAIL_COUNT/2)"
                fi
            fi

            if [ "$FAIL_COUNT" -ge 2 ]; then
                echo "[Tesla Portal] [SELF-HEAL] Tunnel non raggiungibile dopo 2 check consecutivi -> riavvio cloudflared!"
                break
            fi
        fi

        # 4) Heartbeat re-sync ogni 30 minuti (360 tick * 5s) per sicurezza
        if [ $((TICK % 360)) -eq 0 ] && [ -n "$LAST_URL" ]; then
            register_url "$LAST_URL" || true
        fi
    done

    echo "[Tesla Portal] Termino cloudflared (PID=$CF_PID) e riavvio tra 5s..."
    kill "$CF_PID" 2>/dev/null || true
    wait "$CF_PID" 2>/dev/null || true
    sleep 5
done

exit 1
