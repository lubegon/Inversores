from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import sqlite3
import unicodedata
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from playwright.sync_api import Error as PlaywrightError

DEFAULT_LOGIN_URL = "https://www.valueclouds.com/#/entry"
DEFAULT_INSPECTION_URL = "https://www.valueclouds.com/#/system/device"
DEFAULT_SEL_USER = "form.eb-form input[type='text']"
DEFAULT_SEL_PASS = "form.eb-form input[type='password']"
DEFAULT_SEL_SUBMIT = (
    "form.eb-form button.eb-button.eb-large.eb-button-widthfull"
    ":not(.eb-secondary):not(.eb-borderless)"
)
CRED_HASH_FILENAME = "values-cred-hash.txt"


# Creado por Luis G.
DEVICE_SEARCH_SELECTOR = (
    "input[placeholder*='nombre del dispositivo'], "
    "input[placeholder*='Pn, SN'], "
    "input[placeholder*='PN or SN'], "
    "input[placeholder*='device name']"
)
_PLACEHOLDER_VALUES = {
    "pon_tu_usuario_values",
    "pon_tu_clave_values",
    "pon_tu_clave_aqui",
    "pon_tu_usuario_aqui",
    "tu_usuario",
    "tu_clave",
}


class RunLogger:
    def __init__(self, base_dir: Path, *, log_filename: str = "last_values_run.log") -> None:
        self.base_dir = base_dir
        self.log_path = base_dir / "storage" / log_filename
        try:
            self.log_path.parent.mkdir(parents=True, exist_ok=True)
        except Exception:
            pass
        self._step = 0

    def _write(self, line: str, level: str = "INFO") -> None:
        print(line, flush=True)
        try:
            with self.log_path.open("a", encoding="utf-8") as f:
                f.write(line + "\n")
        except Exception:
            pass
        try:
            from providers.system_logger import log_sys_event
            log_sys_event(level, "VALUES", line.strip())
        except Exception:
            pass

    def step(self, text: str) -> None:
        self._step += 1
        self._write(f"[{self._step:02d}] {text}", level="INFO")

    def ok(self, text: str) -> None:
        self._write(f"     OK: {text}", level="INFO")

    def warn(self, text: str) -> None:
        self._write(f"   WARN: {text}", level="WARNING")

    def fail(self, text: str) -> None:
        self._write(f"   FAIL: {text}", level="ERROR")


def env_flag(name: str, default: bool) -> bool:
    value = os.getenv(name)
    if value is None or str(value).strip() == "":
        return default
    return str(value).strip().lower() not in {"0", "false", "no", "off"}


def browser_choice() -> str:
    return (os.getenv("BROWSER") or "chromium").strip().lower()


def values_login_url() -> str:
    return (os.getenv("VALUES_LOGIN_URL") or "").strip() or DEFAULT_LOGIN_URL


def values_inspection_url() -> str:
    return (os.getenv("VALUES_INSPECTION_URL") or "").strip() or DEFAULT_INSPECTION_URL


def values_sel_user() -> str:
    return (os.getenv("VALUES_SEL_USER") or "").strip() or DEFAULT_SEL_USER


def values_sel_pass() -> str:
    return (os.getenv("VALUES_SEL_PASS") or "").strip() or DEFAULT_SEL_PASS


def values_sel_submit() -> str:
    return (os.getenv("VALUES_SEL_SUBMIT") or "").strip() or DEFAULT_SEL_SUBMIT


def values_credentials() -> tuple[str, str]:
    user = (os.getenv("VALUES_USER") or "").strip()
    password = (os.getenv("VALUES_PASS") or "").strip()
    if user.lower() in _PLACEHOLDER_VALUES:
        user = ""
    if password.lower() in _PLACEHOLDER_VALUES:
        password = ""
    return user, password


def values_cred_fingerprint(user: str, password: str) -> str:
    raw = f"{user}\x00{password}".encode("utf-8")
    return hashlib.sha256(raw).hexdigest()[:16]


def invalidate_values_session(base_dir: Path) -> None:
    storage_dir = base_dir / "storage"
    for fname in ("values.json", CRED_HASH_FILENAME, "values-monitors.json", "last-status-grid-values.json"):
        try:
            (storage_dir / fname).unlink(missing_ok=True)
        except Exception:
            pass


def ensure_fresh_storage_state_path(base_dir: Path) -> Path | None:
    storage_dir = base_dir / "storage"
    state_path = storage_dir / "values.json"
    hash_path = storage_dir / CRED_HASH_FILENAME

    if not state_path.exists() or state_path.stat().st_size < 10:
        return None

    user, password = values_credentials()
    if not user or not password:
        invalidate_values_session(base_dir)
        return None

    expected = values_cred_fingerprint(user, password)
    if not hash_path.exists():
        invalidate_values_session(base_dir)
        return None

    try:
        stored = hash_path.read_text(encoding="utf-8").strip()
    except Exception:
        invalidate_values_session(base_dir)
        return None

    if stored != expected:
        invalidate_values_session(base_dir)
        return None

    return state_path


def save_values_storage_state(context, base_dir: Path) -> Path:
    storage_dir = base_dir / "storage"
    storage_dir.mkdir(parents=True, exist_ok=True)
    state_path = storage_dir / "values.json"
    context.storage_state(path=str(state_path))

    user, password = values_credentials()
    if user and password:
        hash_path = storage_dir / CRED_HASH_FILENAME
        hash_path.write_text(values_cred_fingerprint(user, password), encoding="utf-8")
    return state_path


def update_sync_status(
    provider: str,
    current: int,
    total: int,
    status: str = "syncing",
    base_dir: Path | None = None,
) -> None:
    try:
        if base_dir is None:
            base_dir = Path(__file__).resolve().parents[2]
        status_file = base_dir / "storage" / "sync_status.json"
        status_file.parent.mkdir(parents=True, exist_ok=True)
        status_file.write_text(
            json.dumps(
                {
                    "provider": provider,
                    "total": total,
                    "current": current,
                    "percentage": int((current / total) * 100) if total > 0 else 100,
                    "status": status,
                    "timestamp": datetime.now(timezone.utc).isoformat(),
                }
            ),
            encoding="utf-8",
        )
    except Exception:
        pass


FIREWALL_SAFE_ARGS = [
    "--no-sandbox",
    "--disable-setuid-sandbox",
    "--disable-dev-shm-usage",
    "--no-first-run",
    "--no-zygote",
    "--ignore-certificate-errors",
    "--disable-gpu",
    "--disable-software-rasterizer",
]


def launch_browser(p, *, headless: bool):
    project_root = Path(__file__).resolve().parents[2]
    local_browsers = project_root / "playwright_browsers"
    if local_browsers.exists():
        os.environ["PLAYWRIGHT_BROWSERS_PATH"] = str(local_browsers)

    choice = browser_choice()
    use_edge = choice in {"edge", "msedge"}

    try:
        if use_edge:
            return p.chromium.launch(headless=headless, channel="msedge", args=FIREWALL_SAFE_ARGS)
        return p.chromium.launch(headless=headless, args=FIREWALL_SAFE_ARGS)
    except PlaywrightError:
        # Fallback para PCs con Windows 10 restringidas sin permisos de administrador:
        # Usar el Microsoft Edge preinstalado en el sistema
        try:
            return p.chromium.launch(headless=headless, channel="msedge", args=FIREWALL_SAFE_ARGS)
        except Exception:
            try:
                return p.chromium.launch(headless=headless, channel="chrome", args=FIREWALL_SAFE_ARGS)
            except Exception:
                if use_edge:
                    return p.chromium.launch(headless=headless, args=FIREWALL_SAFE_ARGS)
                raise


def dump_debug(page, run_dir: Path, name: str) -> None:
    try:
        run_dir.mkdir(parents=True, exist_ok=True)
    except Exception:
        return

    try:
        (run_dir / f"{name}.url.txt").write_text(page.url or "", encoding="utf-8")
    except Exception:
        pass
    try:
        (run_dir / f"{name}.html").write_text(page.content(), encoding="utf-8")
    except Exception:
        pass
    try:
        page.screenshot(path=str(run_dir / f"{name}.png"), full_page=True)
    except Exception:
        pass


def _extract_login_error(page) -> str:
    try:
        msgs = page.eval_on_selector_all(
            ".el-message--error, .el-message, .el-form-item__error, .el-notification__content",
            "els => els.map(e => (e.innerText || '').trim()).filter(Boolean)",
        )
        if msgs:
            return " | ".join(dict.fromkeys(msgs))[:240]
    except Exception:
        pass
    try:
        body_text = page.inner_text("body")
        for line in body_text.splitlines():
            clean = " ".join(line.split()).strip()
            low = clean.lower()
            if any(k in low for k in ("incorrecta", "incorrect", "wrong", "invalid", "no existe", "error")):
                return clean[:240]
    except Exception:
        pass
    return "Verifica usuario y contraseña en ValueClouds"


def _is_login_screen(page, sel_pass: str) -> bool:
    url = (page.url or "").lower()
    if "#/entry" in url or "entry?redirect" in url:
        return True
    try:
        for cand in (sel_pass, DEFAULT_SEL_PASS):
            if not cand:
                continue
            loc = page.locator(cand).first
            if loc.count() > 0 and loc.is_visible():
                return True
    except Exception:
        pass
    return False


def values_login_if_needed(
    page,
    *,
    context=None,
    base_dir: Path | None = None,
    log: RunLogger | None = None,
) -> bool:
    """Hace login in-place en ValueClouds si el sitio pide autenticación.

    Retorna True si realizó login en esta llamada, False si la sesión ya estaba activa.
    Lanza RuntimeError si faltan credenciales individuales o si ValueClouds las rechaza.
    """
    if context is None:
        context = page.context
    if base_dir is None:
        base_dir = Path(__file__).resolve().parents[2]

    sel_user = values_sel_user()
    sel_pass = values_sel_pass()
    sel_submit = values_sel_submit()
    sel_home_ready = (os.getenv("VALUES_SEL_HOME_READY") or "").strip()

    # Esperar a que el router SPA (Vue) monte la vista real: o redirige a #/entry o carga el layout autenticado.
    if not _is_login_screen(page, sel_pass):
        try:
            page.wait_for_function(
                """() => {
                    const href = (location.href || '').toLowerCase();
                    if (href.includes('#/entry') || href.includes('entry?redirect')) return true;
                    const pwd = document.querySelector("form.eb-form input[type='password']");
                    if (pwd && pwd.offsetParent !== null) return true;
                    if (document.querySelector('div.device-detail-tree-box-left, div.el-tree, .el-menu')) return true;
                    return false;
                }""",
                timeout=15_000,
            )
        except Exception:
            pass

    if not _is_login_screen(page, sel_pass):
        return False

    user, password = values_credentials()
    if not user or not password:
        msg = (
            "Faltan credenciales personales de Values (VALUES_USER / VALUES_PASS). "
            "Configúralas en Configuración -> Cuentas de Scrapers o en .env."
        )
        if log:
            log.fail(msg)
        raise RuntimeError(msg)

    if log:
        log.step(f"Iniciando sesión automática en ValueClouds para '{user}'")

    user_loc = page.locator(sel_user).first
    pass_loc = page.locator(sel_pass).first
    user_loc.wait_for(state="visible", timeout=30_000)
    pass_loc.wait_for(state="visible", timeout=30_000)
    user_loc.fill(user)
    pass_loc.fill(password)

    clicked = False
    for cand in (
        sel_submit,
        "form.eb-form button:has-text('Iniciar sesión')",
        "form.eb-form button:has-text('Sign in')",
        "form.eb-form button:has-text('Login')",
        "button:has-text('Iniciar sesión')",
        "button:has-text('Sign in')",
    ):
        if not cand:
            continue
        try:
            loc = page.locator(cand).first
            if loc.count() > 0 and loc.is_visible():
                loc.click(timeout=8_000)
                clicked = True
                break
        except Exception:
            continue

    if not clicked:
        pass_loc.press("Enter")

    # Espera inteligente: sale de #/entry, aparece el layout autenticado o se muestra error explícito
    try:
        page.wait_for_function(
            """() => {
                const href = (location.href || '').toLowerCase();
                const inEntry = href.includes('#/entry') || href.includes('entry?redirect');
                const pwd = document.querySelector("form.eb-form input[type='password']");
                const pwdVisible = !!(pwd && pwd.offsetParent !== null);
                if (!inEntry && !pwdVisible) return true;
                if (document.querySelector('div.device-detail-tree-box-left, div.el-tree, .el-menu')) return true;
                const errEl = document.querySelector('.el-message--error, .el-form-item__error');
                if (errEl && (errEl.innerText || '').trim()) return true;
                const txt = ((document.body && document.body.innerText) || '').toLowerCase();
                if (txt.includes('incorrecta') || txt.includes('incorrect') || txt.includes('wrong') || txt.includes('invalid') || txt.includes('no existe')) {
                    return true;
                }
                return false;
            }""",
            timeout=25_000,
        )
    except Exception:
        pass

    page.wait_for_timeout(1_200)

    screenshot_path = base_dir / "storage" / "values-after-login.png"
    try:
        screenshot_path.parent.mkdir(parents=True, exist_ok=True)
    except Exception:
        pass

    if _is_login_screen(page, sel_pass):
        err_text = _extract_login_error(page)
        invalidate_values_session(base_dir)
        try:
            page.screenshot(path=str(screenshot_path), full_page=True)
        except Exception:
            pass
        msg = (
            f"Login fallido en ValueClouds para '{user}': {err_text}. "
            "Verifica tus credenciales individuales en Configuración -> Cuentas de Scrapers."
        )
        if log:
            log.fail(msg)
        raise RuntimeError(msg)

    if sel_home_ready:
        try:
            page.locator(sel_home_ready).first.wait_for(state="visible", timeout=20_000)
        except Exception:
            pass

    try:
        page.screenshot(path=str(screenshot_path), full_page=True)
    except Exception:
        pass

    save_values_storage_state(context, base_dir)
    if log:
        log.ok(f"Login OK en ValueClouds; sesión guardada en storage/values.json ({user})")
    return True


def test_values_credentials(
    user: str,
    password: str,
    *,
    login_url: str | None = None,
) -> tuple[bool, str]:
    """Prueba credenciales de ValueClouds en un contexto aislado sin modificar .env ni storage/."""
    user = str(user or "").strip()
    password = str(password or "").strip()
    if not user or not password:
        return False, "Debes ingresar usuario y contraseña."

    from playwright.sync_api import sync_playwright

    target_url = (login_url or "").strip() or values_login_url()
    sel_user = values_sel_user()
    sel_pass = values_sel_pass()
    sel_submit = values_sel_submit()
    headless = env_flag("HEADLESS", True)

    try:
        with sync_playwright() as p:
            browser = launch_browser(p, headless=headless)
            context = browser.new_context(ignore_https_errors=True)
            page = context.new_page()
            page.set_default_timeout(20_000)
            page.set_default_navigation_timeout(45_000)
            try:
                page.goto(target_url, wait_until="domcontentloaded", timeout=45_000)
                user_loc = page.locator(sel_user).first
                pass_loc = page.locator(sel_pass).first
                user_loc.wait_for(state="visible", timeout=20_000)
                pass_loc.wait_for(state="visible", timeout=20_000)
                user_loc.fill(user)
                pass_loc.fill(password)

                clicked = False
                for cand in (
                    sel_submit,
                    "form.eb-form button:has-text('Iniciar sesión')",
                    "form.eb-form button:has-text('Sign in')",
                    "button:has-text('Iniciar sesión')",
                    "button:has-text('Sign in')",
                ):
                    if not cand:
                        continue
                    try:
                        loc = page.locator(cand).first
                        if loc.count() > 0 and loc.is_visible():
                            loc.click(timeout=6_000)
                            clicked = True
                            break
                    except Exception:
                        continue
                if not clicked:
                    pass_loc.press("Enter")

                try:
                    page.wait_for_function(
                        """() => {
                            const href = (location.href || '').toLowerCase();
                            const inEntry = href.includes('#/entry') || href.includes('entry?redirect');
                            const pwd = document.querySelector("form.eb-form input[type='password']");
                            const pwdVisible = !!(pwd && pwd.offsetParent !== null);
                            if (!inEntry && !pwdVisible) return true;
                            if (document.querySelector('div.device-detail-tree-box-left, div.el-tree, .el-menu')) return true;
                            const errEl = document.querySelector('.el-message--error, .el-form-item__error');
                            if (errEl && (errEl.innerText || '').trim()) return true;
                            const txt = ((document.body && document.body.innerText) || '').toLowerCase();
                            if (txt.includes('incorrecta') || txt.includes('incorrect') || txt.includes('wrong') || txt.includes('invalid') || txt.includes('no existe')) {
                                return true;
                            }
                            return false;
                        }""",
                        timeout=25_000,
                    )
                except Exception:
                    pass

                page.wait_for_timeout(1_000)
                if _is_login_screen(page, sel_pass):
                    return False, _extract_login_error(page)
                return True, "Acceso válido en ValueClouds."
            finally:
                try:
                    context.close()
                except Exception:
                    pass
                try:
                    browser.close()
                except Exception:
                    pass
    except Exception as exc:
        return False, f"Error probando acceso: {type(exc).__name__}: {exc}"


def values_open_inspection_from_menu(page) -> None:
    """Best-effort: abre 'Equipo' -> 'Inspección de equipos' desde el menú."""
    try:
        url_low = (page.url or "").lower()
        if "#/system/device" in url_low and (
            page.locator(".el-table__body-wrapper tbody tr, .el-table__fixed-body-wrapper tbody tr").count() > 0
            or page.locator("div.device-detail-tree-box-left").count() > 0
        ):
            return
    except Exception:
        pass

    try:
        page.locator(
            ".el-menu, .eb-menu, span:has-text('Equipo'), span:has-text('Device')"
        ).first.wait_for(state="attached", timeout=15_000)
    except Exception:
        pass

    try:
        menu = page.locator(
            "xpath=//span[normalize-space(.)='Equipo' or normalize-space(.)='Device']"
        ).first
        if menu.count() == 0:
            return
        try:
            menu.click(timeout=4_000)
        except Exception:
            menu.click(timeout=4_000, force=True)
        page.wait_for_timeout(400)

        insp = page.locator(
            "xpath=//span[contains(normalize-space(.), 'Inspección de equipos') "
            "or contains(normalize-space(.), 'Device inspection') "
            "or normalize-space(.)='Inspection']"
        ).first
        if insp.count() == 0:
            return
        try:
            insp.click(timeout=4_000)
        except Exception:
            insp.click(timeout=4_000, force=True)
        page.wait_for_timeout(600)
        try:
            page.locator(
                ".el-table__body-wrapper tbody tr, div.device-detail-tree-box-left, div.el-tree"
            ).first.wait_for(state="attached", timeout=15_000)
        except Exception:
            pass
    except Exception:
        return


def safe_identifier(value: str) -> str:
    value = unicodedata.normalize("NFKD", value)
    value = "".join(ch for ch in value if not unicodedata.combining(ch))
    value = value.strip()
    value = re.sub(r"\s+", "_", value)
    value = re.sub(r"[^a-zA-Z0-9_]+", "_", value)
    value = re.sub(r"_+", "_", value).strip("_")
    return value or "x"


def stable_suffix(value: str, *, length: int = 8) -> str:
    return hashlib.sha1(value.encode("utf-8"), usedforsecurity=False).hexdigest()[: max(4, length)]


@dataclass(frozen=True)
class MonitorRef:
    name: str
    url: str | None = None
    external_id: str | None = None


def read_json(path: Path) -> Any:
    return json.loads(path.read_text(encoding="utf-8"))


def write_json(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")


def db_path(base_dir: Path) -> Path:
    primary = base_dir / "Voltage  Values.sqlite"
    if not primary.exists() or primary.stat().st_size == 0:
        fallback = base_dir / "Captura_Inversores_Deploy" / "Voltage  Values.sqlite"
        if fallback.exists() and fallback.stat().st_size > 0:
            try:
                shutil.copy2(fallback, primary)
            except Exception:
                pass
    return primary


def connect_db(base_dir: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(str(db_path(base_dir)), timeout=30.0, check_same_thread=False)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA synchronous=NORMAL")
    conn.execute("PRAGMA busy_timeout=30000")
    return conn


def ensure_meta_tables(conn: sqlite3.Connection) -> None:
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS meta_monitors (
            monitor_key TEXT PRIMARY KEY,
            monitor_name TEXT NOT NULL,
            table_name TEXT NOT NULL,
            last_seen_at TEXT NOT NULL
        )
        """
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS meta_columns (
            table_name TEXT NOT NULL,
            header_text TEXT NOT NULL,
            column_name TEXT NOT NULL,
            PRIMARY KEY (table_name, header_text)
        )
        """
    )


def _existing_columns(conn: sqlite3.Connection, table_name: str) -> set[str]:
    rows = conn.execute(f"PRAGMA table_info({table_name})").fetchall()
    return {r[1] for r in rows}


def ensure_monitor_table(
    conn: sqlite3.Connection,
    *,
    table_name: str,
    column_names: list[str],
) -> None:
    conn.execute(
        f"""
        CREATE TABLE IF NOT EXISTS {table_name} (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            captured_at TEXT NOT NULL,
            row_timestamp TEXT
        )
        """
    )

    existing = _existing_columns(conn, table_name)
    for col in column_names:
        if col in existing:
            continue
        conn.execute(f"ALTER TABLE {table_name} ADD COLUMN {col} TEXT")


def monitor_table_name(monitor_name: str) -> str:
    base = safe_identifier(monitor_name)
    return f"m_{base}_{stable_suffix(monitor_name)}"
