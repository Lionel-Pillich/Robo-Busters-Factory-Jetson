#!/bin/bash
# Zeigt, welche Dienste laufen und welche Geraete angeschlossen sind.
ROOT="$(cd "$(dirname "$0")" && pwd)"; source "$ROOT/config.env"
chk(){ printf "%-14s %s\n" "$1" "$(curl -s -o /dev/null -w '%{http_code}' --max-time 3 "$2" | sed 's/^000$/AUS/;s/^[23]..$/OK/')"; }
echo "== Dienste =="
chk Station    http://127.0.0.1:18889/
chk IK-API     http://127.0.0.1:8020/docs
chk Kalibrier. http://127.0.0.1:8090/
chk RealSense1 http://127.0.0.1:8030/api/cameras
chk RealSense2 http://127.0.0.1:8031/api/cameras
chk Gateway    http://127.0.0.1:$GATEWAY_PORT/
echo; echo "== Geraete =="
echo "Arme (Feetech):  $(ls /dev/ttyACM* 2>/dev/null | tr '\n' ' ')"
echo "Seriell (Lidar): $(ls /dev/ttyUSB* 2>/dev/null | tr '\n' ' ')"
echo "Kameras:         $(ls /dev/video* 2>/dev/null | wc -l) Video-Geraete"
lsusb | grep -iE "8086:|realsense" | sed 's/^/RealSense:       /'
lsusb -t | grep -q "5000M\|10000M" && echo "USB 3: vorhanden" || echo "USB 3: nicht erkannt"
