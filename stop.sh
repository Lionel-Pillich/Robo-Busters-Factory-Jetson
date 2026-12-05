#!/bin/bash
pkill -f "bin/station" 2>/dev/null || true
pkill -f "rua_bridge.py" 2>/dev/null || true
pkill -f "rua serve" 2>/dev/null || true
pkill -f "cell.launch.py" 2>/dev/null || true
pkill -f "rs_launch.py" 2>/dev/null || true
pkill -f "realsense2_camera" 2>/dev/null || true
pkill -f "move_group" 2>/dev/null || true
pkill -f "station_bridge" 2>/dev/null || true
pkill -f "elrobot-ik" 2>/dev/null || true
pkill -f "kalibrierung.py" 2>/dev/null || true
pkill -f "realsense_server.py" 2>/dev/null || true
pkill -f "gateway.py" 2>/dev/null || true
echo "Alle Dienste gestoppt."
