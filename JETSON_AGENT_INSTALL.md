# Jetson Installation Runbook (für KI-Agenten auf dem Jetson)

> **Zweck:** Diese Anleitung ist für einen KI-Agenten (z. B. Codex CLI oder Claude Code) geschrieben, der **direkt auf dem NVIDIA Jetson** läuft und Zugriff auf `~/Robo-Busters-Factory-Jetson` hat.
> **Ziel:** Den Jetson als gemeinsames **Sensor- und 3-Arm-Zentrum** auf Basis von `AtharvaBhorpe/rua` (ROS 2 Jazzy + MoveIt 2 + NormaCore Station) + Team-Gateway (Kontroll-Slot, Warteschlange, App-Deploy, USB-C Fast Connection + Tailscale) einrichten, testen und starten.

---

## Wichtige Sicherheitsregeln (ZUERST LESEN)
1. **Niemals „Auto Calibrate“ in der NormaCore-Station-Weboberfläche ausführen!** Das überschreibt die Servo-Gains und zerstört die `rua`-Kalibrierungen.
2. **Erster Start immer im `read_only`-Modus** (`RUA_CELL_ARGS="read_only:=true"` in `config.env`), bis alle 3 Arme, RealSense-Kameras und MoveIt sauber hochfahren — erst danach nach Rücksprache mit dem Menschen Drehmoment aktivieren (`RUA_CELL_ARGS=""`).
3. **Keine unaufgeforderten Armbewegungen** (`execute`, `pick`, `move_to`) ohne explizite Freigabe des Operators und vorherigen Blick auf ein Kamerabild.
4. **`bin/station` NICHT neu bauen**, falls `bin/station` bereits existiert und ausführbar ist (spart 30–60 Minuten).

---

## Architektur auf dem Jetson
- **NormaCore Station** (`bin/station`, `station/station.rua.yaml`, Ports `127.0.0.1:8888` TCP / `18889` Web): besitzt **nur** die 3 Servo-Busse (`st3215`: orange `5B8E113741`, black `5B79018826`, so101 `5B91029197`). `usb-video` ist bewusst `false`, damit ROS 2 exklusiv die Kameras nutzt.
- **RUA Cell Stack** (`vendor/rua`, `pixi` auf `linux-aarch64`):
  - `pixi run cell` (ROS 2 Jazzy + MoveIt 2 + `station_bridge`)
  - `pixi run cell-camera-d435` (`233522073120`) & `pixi run cell-camera-d435f` (`327122077416`)
  - `pixi run rua serve --cell --world ros` (RPC auf `127.0.0.1:6021`)
- **RUA HTTP/JPEG-Brücke** (`rua_bridge/rua_bridge.py`, `127.0.0.1:8040`): übersetzt HTTP/JSON + JPEG-Streams ins lokale `rua`-RPC.
- **Team-Gateway** (`gateway/gateway.py` + `gateway/cell_service.py`, `0.0.0.0:8889`):
  - Passwort-Login + Cookie / Basic Auth
  - Exklusiver **Kontroll-Slot (gesamte 3-Arm-Zelle)** + Warteschlange + Not-Aus (`/api/cell/stop`)
  - **App-Deploy & Runner** (`/cell/`, `apps/registry.json`, inkl. `rua-kernel` als eingebaute App)
  - Erreichbar über **USB-C Fast Connection** (`http://192.168.55.1:8889/cell/`) **und** **Tailscale/WLAN** (`http://<tailscale-ip>:8889/cell/`).

---

## Schritt-für-Schritt-Installation

### Schritt 1: Repo aktualisieren & Ausgangszustand prüfen
```bash
cd ~/Robo-Busters-Factory-Jetson
git status
git pull --ff-only origin main
ls -lh bin/station
cat /etc/nv_tegra_release; uname -m; df -h /
```
- Prüfe, dass mindestens **10 GB freier Speicher** auf `/` vorhanden ist (für `pixi` + ROS 2 Jazzy + MoveIt 2).
- Prüfe, dass `bin/station` bereits vorhanden ist. Falls nicht: zuerst `./setup_jetson.sh station` laufen lassen.

### Schritt 2: Hardware prüfen (sobald angesteckt)
```bash
ls -la /dev/ttyACM* /dev/ttyUSB* 2>/dev/null || true
lsusb | grep -iE "8086:|realsense|1a86:|0403:|10c4:" || true
lsusb -t
```
- Erwartet (wenn alle Kabel im Jetson stecken): 3 Feetech-Controller (`/dev/ttyACM0..2`) und die RealSense D435 / D435f an USB 3 (`5000M`).
- Falls noch nicht alle 3 Arme angesteckt sind (z. B. SO-101 fehlt), kann in `config.env` temporär z. B. `RUA_CELL_ARGS="read_only:=true so101_hardware:=mock"` gesetzt werden.

### Schritt 3: RUA für ARM64 installieren & bauen
```bash
cd ~/Robo-Busters-Factory-Jetson
./setup_jetson.sh rua
```
Das Skript führt automatisch aus:
1. `pixi` installieren (`~/.pixi/bin/pixi`)
2. `AtharvaBhorpe/rua` inkl. Submodules nach `vendor/rua` klonen
3. `platforms = ["linux-64", "linux-aarch64"]` in `vendor/rua/pixi.toml` aktivieren
4. `bin/station` nach `vendor/rua/bin/station` verlinken
5. `pixi install` + `pixi run build` (`colcon build`)
6. Alle Arm-Kalibrierungen von `vendor/rua/config/calib/*` nach `~/.rua/calib/` kopieren

#### Bekannte ARM64-Stolpersteine (falls `./setup_jetson.sh rua` abbricht):
- **`pixi.lock` passt nicht zu `linux-aarch64`:**
  ```bash
  cd ~/Robo-Busters-Factory-Jetson/vendor/rua
  rm -f pixi.lock
  ~/.pixi/bin/pixi install
  ~/.pixi/bin/pixi run build
  ```
- **OOM / RAM knapp beim `colcon build` auf Jetson Orin Nano (8 GB):**
  Parallelität begrenzen:
  ```bash
  cd ~/Robo-Busters-Factory-Jetson/vendor/rua
  ~/.pixi/bin/pixi run colcon build --symlink-install --base-paths src --parallel-workers 2 --cmake-args -G Ninja
  ```
- **Ein bestimmtes PyPI/Conda-Paket fehlt für `linux-aarch64`** (z. B. `rerun-sdk` oder `transformers`):
  Prüfe die genaue Fehlermeldung von `pixi install`. `rerun-sdk` wird auf dem Jetson selbst nur für `rua view` benötigt (nicht für `rua serve` oder `cell`) — im Notfall aus `vendor/rua/pixi.toml` entfernen und `pixi install` erneut ausführen.

### Schritt 4: Erster sicherer Testlauf (`read_only:=true`)
1. In `config.env` zunächst sicherheitshalber setzen:
   ```bash
   RUA_CELL_ARGS="read_only:=true"
   ```
2. Dienste starten & prüfen:
   ```bash
   cd ~/Robo-Busters-Factory-Jetson
   ./start.sh
   sleep 10
   ./status.sh
   ```
3. Logs auf Fehler prüfen:
   ```bash
   tail -n 30 logs/station.log logs/rua-cell.log logs/rua-serve.log logs/rua-bridge.log logs/gateway.log
   ```
4. API- & Slot-Endpunkte lokal testen:
   ```bash
   curl -s http://127.0.0.1:8889/api/cell/status | python3 -m json.tool
   curl -s http://127.0.0.1:8889/api/cell/apps | python3 -m json.tool
   ```
   Erwartung: `bridge.connected == true` und `bridge.arms` enthält `["black", "orange", "so101"]` (plus `apps` enthält `rua-kernel` und `example-observe`).

### Schritt 5: USB-C Fast Connection & Tailscale verifizieren
```bash
ip -4 addr show l4tbr0 2>/dev/null || true
tailscale ip -4 2>/dev/null || true
```
- **USB-C Fast Connection:** Sobald ein Laptop per USB-C-Datenkabel am Jetson USB-C Device-Port steckt, ist `192.168.55.1` auf `l4tbr0` aktiv → erreichbar unter `http://192.168.55.1:8889/cell/`.
- **Team-Netzwerk (Tailscale):** erreichbar unter `http://<tailscale-ip>:8889/cell/`.

### Schritt 6: Produktivbetrieb (erst nach Freigabe durch den Menschen!)
1. Wenn im `read_only`-Modus alle Arme, MoveIt und Kameras fehlerfrei laufen:
   In `config.env` `RUA_CELL_ARGS=""` setzen (Drehmoment AN) und `./stop.sh && ./start.sh` ausführen.
2. Optional Autostart + volle Jetson-Leistung einrichten:
   ```bash
   sudo ./jetson/autostart_einrichten.sh
   sudo nvpmodel -m 0 && sudo jetson_clocks
   ```

---

## Abschlussbericht an den Menschen
Melde dem Benutzer am Ende kurz und übersichtlich:
1. Status von `./status.sh` (Station, RUA-Bridge, Gateway, USB-C Fast, Tailscale, erkannte Arme & RealSense)
2. Ob `bridge.connected == true` ist und welche Arme gemeldet werden
3. Die beiden fertigen Browser-URLs (`/cell/`) für USB-C und Tailscale
4. Eventuelle Anpassungen, die für ARM64 nötig waren
