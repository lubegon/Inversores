"""Login Values (ValueClouds).

Este módulo inicia sesión y guarda un `storageState` reutilizable.

Requisitos `.env` (credenciales individuales por operador):
- `VALUES_USER`, `VALUES_PASS`

Opcionales (con defaults integrados para https://www.valueclouds.com/):
- `VALUES_LOGIN_URL`
- `VALUES_SEL_USER`, `VALUES_SEL_PASS`, `VALUES_SEL_SUBMIT`
- `VALUES_SEL_HOME_READY`
"""

from __future__ import annotations

import os
from pathlib import Path

from dotenv import load_dotenv
from playwright.sync_api import sync_playwright

from .common import RunLogger, env_flag, launch_browser, values_credentials, values_login_if_needed, values_login_url


def main() -> None:
    base_dir = Path(__file__).resolve().parents[2]
    load_dotenv(dotenv_path=base_dir / ".env")
    # Creado por Luis G.
    log = RunLogger(base_dir, log_filename="last_values_login.log")

    user, password = values_credentials()
    if not user or not password:
        msg = (
            "Faltan credenciales personales de Values (VALUES_USER / VALUES_PASS). "
            "Configúralas en Configuración -> Cuentas de Scrapers o en .env."
        )
        log.fail(msg)
        raise SystemExit(msg)

    login_url = values_login_url()
    headless = env_flag("HEADLESS", True)

    storage_dir = base_dir / "storage"
    storage_dir.mkdir(parents=True, exist_ok=True)
    storage_state_path = storage_dir / "values.json"
    screenshot_path = storage_dir / "values-after-login.png"

    with sync_playwright() as p:
        log.step(f"Browser={os.getenv('BROWSER') or 'chromium'} headless={headless}")
        browser = launch_browser(p, headless=headless)
        context = browser.new_context(ignore_https_errors=True)
        page = context.new_page()
        page.set_default_timeout(30_000)
        page.set_default_navigation_timeout(60_000)

        try:
            log.step(f"Abriendo login: {login_url}")
            page.goto(login_url, wait_until="domcontentloaded", timeout=60_000)
            values_login_if_needed(page, context=context, base_dir=base_dir, log=log)
        except Exception:
            try:
                page.screenshot(path=str(screenshot_path), full_page=True)
            except Exception:
                pass
            raise
        finally:
            context.close()
            browser.close()

    log.ok("Login OK")
    log.ok(f"Screenshot: {screenshot_path}")
    log.ok(f"Storage state: {storage_state_path}")


if __name__ == "__main__":
    main()
