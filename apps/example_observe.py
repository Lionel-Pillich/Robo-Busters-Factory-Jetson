#!/usr/bin/env python3
"""Beispiel-App fuer den Jetson (oder Laptop): liest Zell-Status und Arm-Positionen.

Kann direkt in der Web-Oberflaeche (/cell/) unter "Apps auf dem Jetson" gestartet werden
oder vom Laptop aus:
    RBF_PASSWORD=... python3 apps/example_observe.py
"""
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "client"))
from rbf_client import CellClient


def main():
    client = CellClient(app="example_observe")
    print(f"Verbunden ueber: {client.connection_mode} ({client.url})", flush=True)
    desc = client.describe()
    print("Zelle:", json.dumps(desc, indent=2), flush=True)
    for arm in sorted(desc.keys()):
        obs = client.call(f"{arm}.observe")
        print(f"Arm {arm} TCP:", obs.get("tcp"), flush=True)


if __name__ == "__main__":
    main()
