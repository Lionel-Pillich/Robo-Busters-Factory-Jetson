# ElRobot Kalibrierung (Windows · macOS · Linux/Jetson)

Browser-Oberfläche, Python ≥ 3.6, einzige Abhängigkeit: `pyserial`. Bewegt nie selbst einen Motor.

| System | Start |
|---|---|
| macOS | Doppelklick `Kalibrierung starten (Mac).command` |
| Windows | Doppelklick `Kalibrierung starten (Windows).cmd` (ggf. CH343-Treiber von WCH) |
| Linux/Jetson | `./kalibrierung_starten_linux.sh` · ohne Bildschirm: `--host 0.0.0.0 --no-browser`, dann vom Laptop `http://<jetson-ip>:8090` |

## Ablauf
1. **Verbinden** – *Direkt (USB)*: Station vorher beenden (belegt den Port). *Über Station*: Station läuft (macOS/Jetson).
2. **Vorbereiten** – Arm festhalten → Motoren kraftlos, Offsets 0 (entspricht „Reset“ in der Station).
3. **Gelenke abfahren** – jedes Gelenk von Hand bis zu beiden Anschlägen; Balken wird grün.
4. **Übernehmen** – *Speichern* (JSON in `kalibrierungen/`) und/oder *In Station einfrieren* (entspricht „Freeze“; danach nutzt die IK-API den Arm).

Unter Windows gemessene Dateien können später auf Mac/Jetson im Modus „Über Station“ unter „Gespeicherte Kalibrierungen“ übernommen werden.
Dateiformat: `arcs = [{motor_id, min, max, mid, span}]` in Rohschritten (0–4095, gemessen mit Offset 0) = `FreezeMotorArc` der Station.

Die Gelenknamen (Motor 1–8) in `kalibrierung.py` → `DEFAULT_NAMES` sind Vermutungen; bei Bedarf anpassen.
