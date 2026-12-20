"""Sistema Values: Discover Monitors + Scrape Voltage.

Ejecuta:
1) Discover monitors (actualiza storage/values-monitors.json)
2) Scrape voltage (recorre monitores y extrae datos)

Muestra el paso a paso en consola y genera:
- storage/values-monitors.json
- Voltage  Values.sqlite
"""

from __future__ import annotations

import os
from pathlib import Path

from providers.values.discover_monitors import main as discover_main
from providers.values.scrape_voltage import main as scrape_main


if __name__ == "__main__":
    os.environ.setdefault("HEADLESS", "true")

    print("=" * 60, flush=True)
    print("PASO 1: Descubrir monitores (actualizar lista)", flush=True)
    print("=" * 60, flush=True)
    try:
        discover_main()
    except (Exception, SystemExit) as exc:
        msg = str(exc or "")
        is_auth_error = "login fallido" in msg.lower() or "faltan credenciales" in msg.lower()
        snap = Path(__file__).resolve().parent / "storage" / "values-monitors.json"
        if not is_auth_error and snap.exists() and snap.stat().st_size > 10:
            print(
                f"[WARN] Descubrimiento de monitores omitido ({exc}); usando cache existente {snap.name}",
                flush=True,
            )
        else:
            raise

    print(flush=True)
    print("=" * 60, flush=True)
    print("PASO 2: Scrape de voltaje (extraer datos)", flush=True)
    print("=" * 60, flush=True)
    scrape_main()
