#!/bin/bash
# Zeigt, welche Dienste laufen, welche Adressen aktiv sind und welche Geraete angeschlossen sind.
ROOT="$(cd "$(dirname "$0")" && pwd)"; source "$ROOT/config.env"
chk(){ printf "%-14s %s\n" "$1" "$(curl -s -o /dev/null -w '%{http_code}' --max-time 3 "$2" | sed 's/^000$/AUS/;s/^[23]..$/OK/;s/^401$/OK (Auth)/')"; }
echo "== Dienste (Modus: ${STACK_MODE:-rua}) =="
chk Station    http://127.0.0.1:18889/
if [ "${STACK_MODE:-rua}" = rua ]; then
  chk RUA-Bridge "http://127.0.0.1:${RUA_BRIDGE_PORT:-8040}/health"
else
  chk IK-API     http://127.0.0.1:8020/docs
  chk Kalibrier. http://127.0.0.1:8090/
  chk RealSense1 http://127.0.0.1:8030/api/cameras
  chk RealSense2 http://127.0.0.1:8031/api/cameras
fi
chk Gateway    "http://127.0.0.1:$GATEWAY_PORT/"

echo; echo "== Verbindungen =="
ip -4 addr show l4tbr0 2>/dev/null | grep -q "${FAST_HOST:-192.168.55.1}" \
  && echo "USB-C Fast:    http://${FAST_HOST:-192.168.55.1}:$GATEWAY_PORT/cell/  (bereit)" \
  || echo "USB-C Fast:    nicht aktiv (Kabel an USB-C Device-Port stecken)"
TS_IP=$(tailscale ip -4 2>/dev/null | head -n 1 || true)
[ -n "$TS_IP" ] && echo "Tailscale:     http://$TS_IP:$GATEWAY_PORT/cell/"
echo "LAN:           http://$(hostname -I | awk '{print $1}'):$GATEWAY_PORT/cell/"

echo; echo "== Geraete =="
echo "Arme (Feetech):  $(ls /dev/ttyACM* 2>/dev/null | tr '\n' ' ')"
echo "Seriell (Lidar): $(ls /dev/ttyUSB* 2>/dev/null | tr '\n' ' ')"
echo "Kameras:         $(ls /dev/video* 2>/dev/null | wc -l) Video-Geraete"
lsusb | grep -iE "8086:|realsense" | sed 's/^/RealSense:       /'
lsusb -t | grep -q "5000M\|10000M" && echo "USB 3: vorhanden" || echo "USB 3: nicht erkannt"
