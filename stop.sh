#!/bin/bash
pkill -f "bin/station --web"; pkill -f elrobot-ik; pkill -f kalibrierung.py; pkill -f realsense_server.py; pkill -f gateway.py
echo "Alle Dienste gestoppt."
