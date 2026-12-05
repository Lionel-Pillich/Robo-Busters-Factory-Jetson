# Robo Busters Factory – Jetson

Die Jetson-Version der Robo Busters Factory: Norma-Station mit ElRobot-Armen, IK-API, Kalibrierung,
RealSense-Tiefenkameras und ein Passwort-Gateway für das Team. Gedacht für **NVIDIA Jetson (aarch64)**
mit **JetPack 5/6 (Ubuntu 20.04/22.04)**, z. B. Jetson Orin Nano.

> Der alte Jetson Nano (JetPack 4, Ubuntu 18.04) wird nicht offiziell unterstützt: zu altes System, Builds dauern sehr lange.

## Einrichtung (einmalig, auf dem Jetson)

Mit einem einzigen Befehl (prüft System, holt das Repo und startet das Setup):

```bash
bash <(curl -sL https://raw.githubusercontent.com/Lionel-Pillich/Robo-Busters-Factory-Jetson/main/install.sh)
```

Oder klassisch Schritt für Schritt:

```bash
git clone https://github.com/Lionel-Pillich/Robo-Busters-Factory-Jetson.git
cd Robo-Busters-Factory-Jetson
./setup_jetson.sh          # Pakete, Rust, Station bauen, Python, Passwort (30–90 Min.)
# danach einmal ab- und wieder anmelden (USB-Gruppen)
./start.sh
```

Im Browser: `http://<jetson-ip>:8889` → mit dem Team-Passwort anmelden.

Autostart beim Einschalten:

```bash
sudo ./jetson/autostart_einrichten.sh
```

## Befehle

| Befehl | Zweck |
|---|---|
| `./start.sh` | alle Dienste starten |
| `./stop.sh` | alle Dienste stoppen |
| `./status.sh` | welche Dienste laufen, welche Geräte stecken |
| `./setup_jetson.sh station` | nur die Station neu bauen (z. B. nach Norma-Update) |
| `./setup_jetson.sh python` | nur Python-Umgebungen neu einrichten |
| `python3 gateway/gateway.py --set-password` | Team-Passwort ändern |

Einstellungen (Norma-Version, Port, RealSense-Seriennummern, Bildrate) stehen in `config.env`.

## Dienste

Alle Dienste lauschen nur lokal, ins Netzwerk geht nur das Gateway:

| Pfad im Gateway | Dienst | lokaler Port |
|---|---|---|
| `/` | Station + Viewer (Arme, USB-Kameras) | 18889 |
| `/ik/` | IK-API (ElRobot) | 8020 |
| `/kalibrierung/` | Kalibrier-Oberfläche | 8090 |
| `/realsense/`, `/realsense2/` | RealSense 1 und 2 | 8030, 8031 |

## Unterschiede zur Mac-Version

- Die Station wird auf dem Jetson aus dem Norma-Quellcode gebaut (`bin/station`); die Viewer-Oberfläche (`viewer-dist/`) ist unsere angepasste Version und wird mit eingebaut.
- RealSense läuft ohne `sudo` (udev-Regel in `jetson/99-robo-busters.rules`).
- Mehrere RealSense werden nacheinander gestartet, je ein Prozess pro Kamera.
- Der RPLidar C1 bekommt den festen Namen `/dev/rplidar` (460800 Baud).

## Tipps

- **RealSense immer an USB 3** (blauer Port, USB-3-Kabel). Mit USB 2.0 in `config.env` `REALSENSE_FPS=15` setzen.
- Meldet die RealSense `failed to set power state`: Kamera kurz aus- und wieder einstecken, dann `./start.sh`.
- Mehr Leistung: `sudo nvpmodel -m 0 && sudo jetson_clocks`.
- Logs: `logs/`.
