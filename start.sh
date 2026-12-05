#!/bin/bash
# Startet alle Dienste. Nur das Gateway ist im Netzwerk erreichbar: http://<jetson-ip>:GATEWAY_PORT
# Vordergrund (fuer systemd):  ./start.sh --foreground
ROOT="$(cd "$(dirname "$0")" && pwd)"; cd "$ROOT"; source config.env
export PATH="$HOME/.local/bin:$HOME/.cargo/bin:$PATH"
LOG="$ROOT/logs"; mkdir -p "$LOG"
[ -x bin/station ] || { echo "bin/station fehlt -> zuerst ./setup_jetson.sh"; exit 1; }
"$ROOT/stop.sh" >/dev/null 2>&1; sleep 1

( cd station && exec ../bin/station --web 127.0.0.1:18889 --tcp 127.0.0.1:8888 \
    --static-path "$ROOT/viewer-dist" ) > "$LOG/station.log" 2>&1 &
sleep 3
( cd vendor/norma-core/software/station/examples/elrobot-ik-api && \
  STATION_URL=ws://127.0.0.1:18889/api IK_HOST=127.0.0.1 IK_PORT=8020 exec uv run elrobot-ik ) > "$LOG/ik-api.log" 2>&1 &
( cd kalibrierung && exec ../.venv/bin/python -u kalibrierung.py --no-browser ) > "$LOG/kalibrierung.log" 2>&1 &

# RealSense: ein Prozess je Kamera, nacheinander starten (sonst "failed to set power state")
PORT=8030; N=1
for SN in ${REALSENSE_SERIALS:-auto}; do
  ARGS=(--port $PORT --fps "$REALSENSE_FPS"); [ "$SN" = auto ] || ARGS+=(--serial "$SN")
  ( cd realsense && exec ../.venv/bin/python -u realsense_server.py "${ARGS[@]}" ) > "$LOG/realsense$N.log" 2>&1 &
  sleep 8; PORT=$((PORT+1)); N=$((N+1))
done

GATEWAY_ARGS=(--port "$GATEWAY_PORT")
[ "${GATEWAY_REQUIRE_AUTH:-0}" != 1 ] || GATEWAY_ARGS+=(--require-auth)
( cd gateway && exec python3 gateway.py "${GATEWAY_ARGS[@]}" ) > "$LOG/gateway.log" 2>&1 &
sleep 1
IP=$(hostname -I | awk '{print $1}')
echo "Gateway: http://localhost:$GATEWAY_PORT   (Team: http://$IP:$GATEWAY_PORT)"
echo "Logs:    $LOG    Beenden: ./stop.sh"
[ "${1:-}" = --foreground ] && wait
exit 0
