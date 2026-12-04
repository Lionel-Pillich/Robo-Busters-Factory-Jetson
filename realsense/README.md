# Intel RealSense D435f – Dienst neben der Station

Die NormaCore-Station kann die RealSense nicht nutzen: macOS gibt nur den IR-Kanal im Format `2vuy` frei, das die Station nicht kennt. Tiefe kommt dort gar nicht an.
Deshalb gibt es diesen eigenen Dienst (librealsense): **http://localhost:8030**

| Endpunkt | Inhalt |
|---|---|
| `/` | Live-Ansicht Farbe + Tiefe, Klick = Abstand & 3D-Punkt |
| `/api/info` | Gerät, Seriennummer, Firmware, Intrinsics |
| `/api/color.jpg`, `/api/depth.jpg` | neuestes Bild (Tiefe auf Farbe ausgerichtet, eingefärbt) |
| `/api/point?x=..&y=..` | Tiefe (m) + 3D-Punkt in Kamerakoordinaten (X rechts, Y unten, Z vorn) |

Start: macOS `RealSense starten (Mac).command` (**braucht sudo**, sonst „failed to set power state“), Windows `RealSense starten (Windows).cmd`, Linux/Jetson `./realsense_starten_linux.sh --host 0.0.0.0`.
Jetson Nano mit JetPack 4 (Python 3.6): Für `pyrealsense2` gibt es dort kein fertiges Paket → librealsense aus dem Quellcode bauen (mit `-DBUILD_PYTHON_BINDINGS=ON`).
Mindestabstand der D435 ≈ 20 cm, darunter keine Tiefe. USB-3-Port verwenden.
