#!/bin/bash
# Einmalige Einrichtung auf dem Jetson (Ubuntu 20.04/22.04, JetPack 5/6, aarch64).
# Aufruf:  ./setup_jetson.sh            alles (System + Station + RUA + Passwort)
#          ./setup_jetson.sh rua        nur RUA (ROS 2 Jazzy + MoveIt 2 + Kalibrierungen)
#          ./setup_jetson.sh station    nur NormaCore Station neu bauen
#          ./setup_jetson.sh python     nur Legacy-Python-Umgebung (Kalibrierung/RealSense/IK)
set -euo pipefail
ROOT="$(cd "$(dirname "$0")" && pwd)"; cd "$ROOT"; source config.env
STEP="${1:-all}"
log(){ echo -e "\n\033[1;34m==> $*\033[0m"; }
[ "$(uname -m)" = aarch64 ] || echo "Warnung: kein aarch64 ($(uname -m)) - gedacht fuer Jetson."
mkdir -p vendor bin logs apps

pakete(){
  log "Systempakete"
  sudo apt-get update
  sudo apt-get install -y git curl build-essential pkg-config cmake nasm clang libclang-dev \
    protobuf-compiler libssl-dev libudev-dev libusb-1.0-0-dev libv4l-dev v4l-utils \
    python3 python3-venv python3-pip
  log "Benutzer $USER in Gruppen dialout, video, plugdev"
  sudo usermod -aG dialout,video,plugdev "$USER"
  log "udev-Regeln (RealSense, Feetech-Boards, RPLidar)"
  sudo cp "$ROOT/jetson/99-robo-busters.rules" /etc/udev/rules.d/
  sudo udevadm control --reload-rules && sudo udevadm trigger
}

uv_install(){
  command -v uv >/dev/null || [ -x "$HOME/.local/bin/uv" ] || { log "uv installieren"; curl -LsSf https://astral.sh/uv/install.sh | sh; }
  export PATH="$HOME/.local/bin:$HOME/.cargo/bin:$HOME/.pixi/bin:$PATH"
}

pixi_install(){
  if ! command -v pixi >/dev/null && [ ! -x "$HOME/.pixi/bin/pixi" ]; then
    log "pixi installieren"
    curl -fsSL https://pixi.sh/install.sh | sh
  fi
  export PATH="$HOME/.pixi/bin:$HOME/.local/bin:$HOME/.cargo/bin:$PATH"
}

norma(){
  log "Norma-Core holen ($NORMA_COMMIT)"
  [ -d vendor/norma-core/.git ] || git clone "$NORMA_REPO" vendor/norma-core
  git -C vendor/norma-core fetch -q origin && git -C vendor/norma-core checkout -q "$NORMA_COMMIT"
}

station(){
  log "Rust installieren/aktualisieren"
  command -v rustup >/dev/null || [ -x "$HOME/.cargo/bin/rustup" ] || curl --proto '=https' -sSf https://sh.rustup.rs | sh -s -- -y
  export PATH="$HOME/.cargo/bin:$PATH"; rustup update stable
  log "Station bauen (dauert auf dem Jetson 20-60 Minuten)"
  D=vendor/norma-core/software/station/clients/station-viewer/dist
  rm -rf "$D"; mkdir -p "$D"; cp -R viewer-dist/. "$D"/   # eingebettete Oberflaeche = unsere angepasste
  ( cd vendor/norma-core && ulimit -n 10240 && CARGO_BUILD_JOBS="${JOBS:-2}" cargo build --release --package=station )
  cp vendor/norma-core/target/release/station bin/station
  log "Station gebaut: bin/station"
}

rua_setup(){
  pixi_install
  log "RUA holen ($RUA_REPO @ $RUA_COMMIT)"
  if [ ! -d vendor/rua/.git ]; then
    git clone --recurse-submodules "$RUA_REPO" vendor/rua
  fi
  git -C vendor/rua fetch -q origin
  git -C vendor/rua checkout -q "$RUA_COMMIT"
  git -C vendor/rua submodule update --init --recursive

  # ARM64 (Jetson) in pixi.toml aktivieren, falls noch nicht vorhanden
  if ! grep -q 'linux-aarch64' vendor/rua/pixi.toml; then
    log "pixi.toml fuer Jetson (linux-aarch64) freischalten"
    python3 - <<'PY'
from pathlib import Path
p = Path("vendor/rua/pixi.toml")
txt = p.read_text()
txt = txt.replace('platforms = ["linux-64"]', 'platforms = ["linux-64", "linux-aarch64"]')
p.write_text(txt)
PY
  fi

  # Unsere gebaute ARM64-Station in vendor/rua/bin/station verlinken
  if [ -x "$ROOT/bin/station" ]; then
    mkdir -p vendor/rua/bin
    ln -sf "$ROOT/bin/station" vendor/rua/bin/station
  fi

  log "RUA pixi-Umgebung installieren (ROS 2 Jazzy + MoveIt 2 + RealSense)"
  ( cd vendor/rua && pixi install )

  log "RUA ROS-2-Pakete bauen (colcon build)"
  ( cd vendor/rua && pixi run build )

  # Arm-Kalibrierungen aus RUA nach ~/.rua/calib uebernehmen (ohne bestehende zu ueberschreiben)
  if [ -d vendor/rua/config/calib ]; then
    log "Arm-Kalibrierungen nach ~/.rua/calib kopieren"
    mkdir -p "$HOME/.rua/calib"
    for d in vendor/rua/config/calib/*; do
      [ -d "$d" ] || continue
      name="$(basename "$d")"
      if [ ! -d "$HOME/.rua/calib/$name" ]; then
        cp -R "$d" "$HOME/.rua/calib/$name"
        echo "  kopiert: ~/.rua/calib/$name"
      else
        echo "  vorhanden (behalten): ~/.rua/calib/$name"
      fi
    done
  fi
  log "RUA bereit."
}

python_envs(){
  uv_install
  log "Python-Umgebung Kalibrierung + RealSense (Legacy)"
  [ -x .venv/bin/python ] || uv venv --python 3.12 --system-site-packages .venv
  uv pip install --python .venv/bin/python -r kalibrierung/requirements.txt numpy Pillow
  if .venv/bin/python -c "import pyrealsense2" 2>/dev/null || uv pip install --python .venv/bin/python pyrealsense2; then
    echo "pyrealsense2 ok"
  else
    log "pyrealsense2 nicht als Paket verfuegbar -> aus Quellcode bauen"
    librealsense_bauen
  fi
  log "IK-API (Python 3.12 via uv)"
  ( cd vendor/norma-core/software/station/examples/elrobot-ik-api && uv sync )
}

librealsense_bauen(){
  V=v2.56.3
  [ -d vendor/librealsense ] || git clone --depth 1 -b $V https://github.com/IntelRealSense/librealsense.git vendor/librealsense
  mkdir -p vendor/librealsense/build && cd vendor/librealsense/build
  cmake .. -DFORCE_RSUSB_BACKEND=ON -DBUILD_PYTHON_BINDINGS=ON -DBUILD_EXAMPLES=OFF -DBUILD_GRAPHICAL_EXAMPLES=OFF \
    -DCMAKE_BUILD_TYPE=Release -DPYTHON_EXECUTABLE="$ROOT/.venv/bin/python"
  make -j"${JOBS:-2}" && sudo make install
  cd "$ROOT"
  SP=$(.venv/bin/python -c "import site;print(site.getsitepackages()[0])")
  cp vendor/librealsense/build/Release/pyrealsense2*.so "$SP/" 2>/dev/null || cp vendor/librealsense/build/wrappers/python/pyrealsense2*.so "$SP/"
  .venv/bin/python -c "import pyrealsense2; print('pyrealsense2 gebaut')"
}

passwort(){
  [ -f gateway/config.json ] && return
  log "Gateway-Passwort fuer das Team setzen"
  python3 gateway/gateway.py --set-password
}

case "$STEP" in
  station) norma; station ;;
  rua)     rua_setup; passwort ;;
  python)  norma; python_envs ;;
  all)     pakete; norma; station; rua_setup; passwort
           log "Fertig. Einmal ab- und wieder anmelden (Gruppen), dann ./start.sh"
           echo "Autostart beim Einschalten: sudo ./jetson/autostart_einrichten.sh" ;;
  *) echo "Unbekannt: $STEP (all|rua|station|python)"; exit 1 ;;
esac
