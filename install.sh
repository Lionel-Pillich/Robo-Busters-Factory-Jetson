#!/bin/bash
# Ein-Befehl-Installer fuer den Jetson: System pruefen, Repo holen/aktualisieren und Setup starten.
set -euo pipefail

REPO_URL="https://github.com/Lionel-Pillich/Robo-Busters-Factory-Jetson.git"
DIR="$HOME/Robo-Busters-Factory-Jetson"

echo "== Systeminfo =="
cat /etc/nv_tegra_release 2>/dev/null || echo "Kein nv_tegra_release gefunden"
lsb_release -ds 2>/dev/null || grep PRETTY_NAME /etc/os-release || true
echo "Architektur: $(uname -m)"
df -h / | awk 'NR==2{print "Freier Speicher (/): " $4 " von " $2}'
echo "IP-Adresse(n): $(hostname -I)"
echo

if ! command -v git >/dev/null 2>&1; then
  echo "== git installieren =="
  sudo apt-get update && sudo apt-get install -y git
fi

if [ -d "$DIR/.git" ]; then
  echo "== Repo aktualisieren ($DIR) =="
  git -C "$DIR" pull --ff-only
else
  echo "== Repo klonen nach $DIR =="
  git clone "$REPO_URL" "$DIR"
fi

cd "$DIR"
exec ./setup_jetson.sh "$@"
