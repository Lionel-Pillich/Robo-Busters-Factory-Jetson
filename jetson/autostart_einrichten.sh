#!/bin/bash
# Richtet einen systemd-Dienst ein, der alles beim Einschalten startet.  sudo ./jetson/autostart_einrichten.sh
set -e
ROOT="$(cd "$(dirname "$0")/.." && pwd)"; U="${SUDO_USER:-$USER}"
cat > /etc/systemd/system/robo-busters.service <<S
[Unit]
Description=Robo Busters Factory (Station, IK-API, Kalibrierung, RealSense, Gateway)
After=network-online.target
Wants=network-online.target

[Service]
User=$U
WorkingDirectory=$ROOT
ExecStart=$ROOT/start.sh --foreground
ExecStop=$ROOT/stop.sh
Restart=on-failure
RestartSec=10

[Install]
WantedBy=multi-user.target
S
systemctl daemon-reload && systemctl enable --now robo-busters.service
echo "Autostart aktiv. Status: systemctl status robo-busters   Logs: $ROOT/logs/"
