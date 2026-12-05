#!/bin/bash
# Startet alle Dienste. Nur das Gateway ist im Netzwerk erreichbar: http://<jetson-ip>:GATEWAY_PORT
# Vordergrund (fuer systemd):  ./start.sh --foreground
ROOT="$(cd "$(dirname "$0")" && pwd)"; cd "$ROOT"; source config.env
export PATH="$HOME/.pixi/bin:$HOME/.local/bin:$HOME/.cargo/bin:$PATH"
LOG="$ROOT/logs"; mkdir -p "$LOG" apps
[ -x bin/station ] || { echo "bin/station fehlt -> zuerst ./setup_jetson.sh"; exit 1; }
"$ROOT/stop.sh" >/dev/null 2>&1; sleep 1

MODE="${STACK_MODE:-rua}"

if [ "$MODE" = rua ]; then
  [ -d vendor/rua ] || { echo "vendor/rua fehlt -> zuerst ./setup_jetson.sh rua"; exit 1; }

  # 1. NormaCore Station (nur Servo-Busse; Kameras bleiben frei fuer ROS 2)
  ( cd station && exec ../bin/station --config "$ROOT/station/station.rua.yaml" \
      --web 127.0.0.1:18889 --tcp 127.0.0.1:8888 \
      --static-path "$ROOT/viewer-dist" ) > "$LOG/station.log" 2>&1 &
  sleep 3

  # 2. ROS 2 Jazzy + MoveIt 2 fuer die 3-Arm-Zelle
  ( cd vendor/rua && RUA_CELL_ARGS="${RUA_CELL_ARGS:-}" exec pixi run cell ) > "$LOG/rua-cell.log" 2>&1 &
  sleep 5

  # 3. RealSense-Kameras nacheinander starten (verhindert USB-Power-State-Fehler)
  for CAM in ${RUA_CAMERAS:-}; do
    case "$CAM" in
      d435)  ( cd vendor/rua && exec pixi run cell-camera-d435 )  > "$LOG/camera-d435.log" 2>&1 & ;;
      d435f) ( cd vendor/rua && exec pixi run cell-camera-d435f ) > "$LOG/camera-d435f.log" 2>&1 & ;;
      overhead) ( cd vendor/rua && exec pixi run elrobot-camera-scene ) > "$LOG/camera-overhead.log" 2>&1 & ;;
    esac
    sleep 6
  done

  # 4. RUA Harness Server (lokales RPC auf 127.0.0.1:6021)
  ( cd vendor/rua && exec pixi run rua serve --cell --world "${RUA_WORLD:-ros}" ) > "$LOG/rua-serve.log" 2>&1 &
  sleep 3

  # 5. HTTP/JSON + JPEG Bruecke (127.0.0.1:8040) im pixi-Env
  ( cd vendor/rua && exec pixi run python -u "$ROOT/rua_bridge/rua_bridge.py" \
      --host 127.0.0.1 --port "${RUA_BRIDGE_PORT:-8040}" ) > "$LOG/rua-bridge.log" 2>&1 &
  sleep 1
else
  # Legacy-Modus: Station mit usb-video + IK-API + Kalibrierung + RealSense-Server
  ( cd station && exec ../bin/station --web 127.0.0.1:18889 --tcp 127.0.0.1:8888 \
      --static-path "$ROOT/viewer-dist" ) > "$LOG/station.log" 2>&1 &
  sleep 3
  ( cd vendor/norma-core/software/station/examples/elrobot-ik-api && \
    STATION_URL=ws://127.0.0.1:18889/api IK_HOST=127.0.0.1 IK_PORT=8020 exec uv run elrobot-ik ) > "$LOG/ik-api.log" 2>&1 &
  ( cd kalibrierung && exec ../.venv/bin/python -u kalibrierung.py --no-browser ) > "$LOG/kalibrierung.log" 2>&1 &

  PORT=8030; N=1
  for SN in ${REALSENSE_SERIALS:-auto}; do
    ARGS=(--port $PORT --fps "$REALSENSE_FPS"); [ "$SN" = auto ] || ARGS+=(--serial "$SN")
    ( cd realsense && exec ../.venv/bin/python -u realsense_server.py "${ARGS[@]}" ) > "$LOG/realsense$N.log" 2>&1 &
    sleep 8; PORT=$((PORT+1)); N=$((N+1))
  done
fi

# 6. Team-Gateway (Passwort + Kontroll-Slot + Queue + Apps + Studio)
GATEWAY_ARGS=(--port "$GATEWAY_PORT")
[ "${GATEWAY_REQUIRE_AUTH:-0}" != 1 ] || GATEWAY_ARGS+=(--require-auth)
( cd gateway && RUA_BRIDGE_PORT="${RUA_BRIDGE_PORT:-8040}" SLOT_TTL_SECONDS="${SLOT_TTL_SECONDS:-600}" \
    exec python3 gateway.py "${GATEWAY_ARGS[@]}" ) > "$LOG/gateway.log" 2>&1 &
sleep 1

LAN_IP=$(hostname -I | awk '{print $1}')
TS_IP=$(tailscale ip -4 2>/dev/null | head -n 1 || true)
echo "Modus:     $MODE"
echo "Lokal:     http://localhost:$GATEWAY_PORT/cell/"
echo "USB-C:     http://${FAST_HOST:-192.168.55.1}:$GATEWAY_PORT/cell/   (Fast Connection)"
[ -n "$TS_IP" ] && echo "Tailscale: http://$TS_IP:$GATEWAY_PORT/cell/   (Team WLAN/Remote)"
echo "LAN:       http://$LAN_IP:$GATEWAY_PORT/cell/"
echo "Logs:      $LOG    Beenden: ./stop.sh"
[ "${1:-}" = --foreground ] && wait
exit 0
